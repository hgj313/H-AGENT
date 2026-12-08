# -*- coding: utf-8 -*-
"""「工人保险清单」数据体检（**只读**，不改任何数据）

排查的 7 类异常
--------------
1. **完全重复行** —— 同一(证件号, 起始, 止期, 保单号, 批单号, 状态)出现多行
   （并发写表竞态残留，`file_lock` 已修根因，历史残留需清）
2. **一人多行** —— 同证件号 >1 行（期中续保的正常形态，但要看是否有冲突）
3. **过期仍在保** —— 状态=正常，但「起止时间」已过今天 → 口径上应判失效
4. **未生效却在保** —— 状态=正常，但「起始时间」在未来
5. **期间倒挂** —— 起止时间 **早于** 起始时间（严格倒挂）。
   起=止 是合法形态：单日保单、批单「换出/减少」人员当天退出
6. **关键字段缺失** —— 证件号码 / 姓名 / 起始时间 / 起止时间 / 保单号 为空
7. **姓名疑似表头词** —— AI 把「居民身份」之类列名当成人名写进表里
8. **状态冲突组** —— 组内最新一行是「失效」，但存在止期未到的「正常」行
   → 按 `worker_status`「起始时间最新」口径会被判为未参保，可能误判

用法::

    python -m policy_analysis.audit_workers                # 控制台汇总 + 落盘报告
    python -m policy_analysis.audit_workers --today 2026-12-08
    python -m policy_analysis.audit_workers --no-excel
"""

import argparse
import json
import os
import sys
from collections import defaultdict
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from .config import WORKER_INSURANCE_TABLE, load_feishu_config  # noqa: E402
from .dedup_workers import SUSPECT_NAME_TOKENS  # noqa: E402
from .worker_status import to_ms, _text  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_JSON = os.path.join(REPO, "_audit_workers_report.json")
OUT_MD = os.path.join(REPO, "_audit_workers_report.md")
OUT_XLSX = os.path.join(REPO, "_audit_workers_report.xlsx")

BASE_FIELDS = ["姓名", "证件号码", "状态", "起始时间", "起止时间", "保单号", "批单号", "岗位名称"]
EXTRA_FIELDS = BASE_FIELDS + ["保险公司", "保单类型"]

STATUS_NORMAL = "正常"
DAY_MS = 86400000

# Markdown 表头中文映射（xlsx 里另有独立表头）
HEAD_CN = {
    "record_id": "record_id", "id_number": "证件号码", "name": "姓名",
    "start": "起始时间", "end": "起止时间", "policy_no": "保单号",
    "batch_no": "批单号", "status": "状态", "days": "已过期天数", "n": "行数",
    "company": "保险公司", "policy_type": "保单类型",
    "prev_period": "前一份期间", "prev_policy": "前一份保单号",
    "cur_period": "后一份期间", "cur_policy": "后一份保单号",
    "ids": "涉及证件号", "mark": "标记",
    "latest_start": "最新起始", "latest_end": "最新止期",
    "latest_status": "最新状态", "normal_rows": "组内未到期正常行",
    "prev": "前一份期间", "cur": "后一份期间",
}


# ---------------------------------------------------------------- 取数
def fetch_records(client):
    """优先轻量检索（只取需要列），失败回退整表拉取"""
    search = getattr(client, "search_records", None)
    if callable(search):
        for fields in (EXTRA_FIELDS, BASE_FIELDS):
            try:
                return search(WORKER_INSURANCE_TABLE, field_names=fields, page_size=500), fields
            except Exception:
                continue
    return client.list_records(WORKER_INSURANCE_TABLE, page_size=500), None


def build_rows(records):
    rows = []
    for r in records:
        f = r.get("fields") or {}
        start_ms = to_ms(f.get("起始时间"))
        end_ms = to_ms(f.get("起止时间"))
        rows.append({
            "record_id": r.get("record_id", "") or "",
            "name": _text(f.get("姓名")),
            "id_number": _text(f.get("证件号码")),
            "status": _text(f.get("状态")),
            "start_ms": start_ms,
            "end_ms": end_ms,
            "start": _fmt(start_ms),
            "end": _fmt(end_ms),
            "policy_no": _text(f.get("保单号")),
            "batch_no": _text(f.get("批单号")),
            "job_title": _text(f.get("岗位名称")),
            "company": _text(f.get("保险公司")),
            "policy_type": _text(f.get("保单类型")),
        })
    return rows


def _fmt(ms):
    if not ms:
        return ""
    try:
        return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d")
    except (ValueError, OSError, OverflowError):
        return ""


# ---------------------------------------------------------------- 体检
def audit(rows, today_ms):
    res = {}

    # ① 完全重复行
    buckets = defaultdict(list)
    for r in rows:
        key = (r["id_number"], r["start_ms"], r["end_ms"], r["policy_no"],
               r["batch_no"], r["status"])
        buckets[key].append(r)
    dups = [v for v in buckets.values() if len(v) > 1]

    # ② 一人多行
    by_id = defaultdict(list)
    for r in rows:
        by_id[r["id_number"] or ("__name__:" + r["name"])].append(r)
    multi = {k: v for k, v in by_id.items() if len(v) > 1}

    # ③ 过期仍在保
    expired = [r for r in rows
               if r["status"] == STATUS_NORMAL and r["end_ms"] and r["end_ms"] < today_ms]

    # ④ 未生效却在保
    future = [r for r in rows
              if r["status"] == STATUS_NORMAL and r["start_ms"] and r["start_ms"] > today_ms]

    # ⑤ 期间倒挂（止期 **早于** 起始 —— 严格倒挂）
    #    ⚠️ 起=止 是合法形态，不算倒挂：
    #      · 单日保单（如大地「2026-12-04 零时起 ~ 12-04 二十四时止」）
    #      · 批单「换出/减少」人员（自生效日零时退出，当天终止）
    inverted = [r for r in rows
                if r["start_ms"] and r["end_ms"] and r["end_ms"] < r["start_ms"]]
    single_day = [r for r in rows
                  if r["start_ms"] and r["end_ms"] and r["end_ms"] == r["start_ms"]]

    # ⑥ 关键字段缺失
    missing = {
        "证件号码为空": [r for r in rows if not r["id_number"]],
        "姓名为空": [r for r in rows if not r["name"]],
        "起始时间为空": [r for r in rows if not r["start_ms"]],
        "起止时间为空": [r for r in rows if not r["end_ms"]],
        "保单号为空": [r for r in rows if not r["policy_no"]],
    }

    # ⑦ 姓名疑似表头词
    suspect = [r for r in rows if r["name"] and any(t in r["name"] for t in SUSPECT_NAME_TOKENS)]

    # ⑧ 状态冲突组：最新行失效，但组内存在止期未到/为空的正常行
    conflicts = []
    for key, items in by_id.items():
        items_sorted = sorted(items, key=lambda x: (x["start_ms"], x["record_id"]), reverse=True)
        latest = items_sorted[0]
        if latest["status"] != STATUS_NORMAL:
            alive = [x for x in items_sorted[1:]
                     if x["status"] == STATUS_NORMAL and (not x["end_ms"] or x["end_ms"] >= today_ms)]
            if alive:
                conflicts.append({"key": key, "latest": latest, "normal_alive": alive})

    # ⑨ 期间重叠组：同证件号多行、**两份都标正常**且期间重叠（真重复）
    #    ⚠️ 续保常见「旧止期 12-02 / 新起始 12-02」重叠 1 天，但旧行已标失效 → 不算
    overlaps = []
    for key, items in by_id.items():
        if len(items) < 2:
            continue
        items_sorted = sorted(items, key=lambda x: (x["start_ms"], x["end_ms"]))
        for prev, cur in zip(items_sorted, items_sorted[1:]):
            if (prev["status"] == STATUS_NORMAL and cur["status"] == STATUS_NORMAL
                    and prev["end_ms"] and cur["start_ms"] and cur["start_ms"] <= prev["end_ms"]):
                overlaps.append({"id_number": key, "prev": prev, "cur": cur})

    # ⑩ 证件号被掩码：含 * → 无法与打卡数据/其它保单匹配
    masked = [r for r in rows if "*" in r["id_number"]]

    # ⑪ 同名但证件号不一致（含掩码）→ 用掩码保留的「前6位+后4位」判断是否同一人
    #    （掩码形如 622723********3216，前6后4 可见；不同则只是同名，不必处理）
    name2ids = defaultdict(set)
    for r in rows:
        if r["name"]:
            name2ids[r["name"]].add(r["id_number"])
    same_name, same_name_only = [], []
    for n, v in name2ids.items():
        if len(v) < 2:
            continue
        hints = {_id_hint(i) for i in v}
        item = {"name": n, "ids": sorted(v),
                "same_person": len(hints) == 1}
        (same_name if item["same_person"] else same_name_only).append(item)

    # ⑫ 状态=失效但止期还没到（口径反了，会导致误判未参保）
    failed_alive = [r for r in rows
                    if r["status"] != STATUS_NORMAL and r["status"] and r["end_ms"]
                    and r["end_ms"] >= today_ms]

    # ⑬ 近似重复行：同名 + 同保单号 + 同期间，但证件号不同
    #    AI 从不同附件里提取同一人时证件号偶发"位差"（实测 李崇卿 1967/1977），
    #    按「姓名|证件号」去重键会漏掉 → 建出两行。
    approx = defaultdict(list)
    for r in rows:
        if r["name"] and r["policy_no"] and r["start_ms"] and r["end_ms"]:
            approx[(r["name"], r["policy_no"], r["start_ms"], r["end_ms"])].append(r)
    approx_dups = [{"name": k[0], "policy_no": k[1], "start": _fmt(k[2]), "end": _fmt(k[3]),
                    "rows": v} for k, v in approx.items()
                   if len({x["id_number"] for x in v}) > 1
                   # 证件号「前6+后4」不同 → 同一份保单里的两个同名的人（实测王伟 20/84 号），
                   # 不是重复行，不能算异常
                   and len({_id_hint(x["id_number"]) for x in v}) == 1]

    # 社保（社会保险）本来就没有商业保单号 → 单列豁免，不计入异常
    social = [r for r in missing["保单号为空"] if "社保" in (r["company"] or "")]
    missing["商业保单号为空"] = [r for r in missing["保单号为空"] if "社保" not in (r["company"] or "")]
    missing.pop("保单号为空", None)

    res.update(
        total=len(rows),
        social_no_policy=social,
        persons=len(by_id),
        status_count=_count(rows, "status"),
        duplicates=dups,
        multi=multi,
        expired=expired,
        future=future,
        inverted=inverted,
        missing=missing,
        suspect=suspect,
        conflicts=conflicts,
        overlaps=overlaps,
        masked=masked,
        same_name=same_name,
        same_name_only=same_name_only,
        approx_dups=approx_dups,
        failed_alive=failed_alive,
        single_day=single_day,
    )
    return res


def _id_hint(id_number):
    """取证件号的「可见指纹」：前 6 位 + 后 4 位

    保险公司脱敏清单形如 `622723********3216`，前6后4 可见 →
    同名前缀/后缀一致才可能是同一人，不一致就是重名。
    """
    s = str(id_number or "").strip().upper()
    if not s:
        return ("", "")
    return (s[:6], s[-4:])


def _count(rows, field):
    out = defaultdict(int)
    for r in rows:
        out[r[field] or "(空)"] += 1
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))


def _days_between(ms, today_ms):
    return int(round((today_ms - ms) / DAY_MS))


# ---------------------------------------------------------------- 输出
def print_summary(res):
    print("=" * 62)
    print("工人保险清单 数据体检")
    print("=" * 62)
    print("总记录 %d 条 / 证件号 %d 个 / 一人多行 %d 组"
          % (res["total"], res["persons"], len(res["multi"])))
    print("状态分布: %s" % ", ".join("%s=%d" % kv for kv in res["status_count"].items()))
    print("-" * 62)
    checks = [
        ("① 完全重复行（组数/多余行数）", len(res["duplicates"]),
         sum(len(g) - 1 for g in res["duplicates"])),
        ("② 期间重叠（同人两份都有效）", len(res["overlaps"]), None),
        ("③ 过期仍在保", len(res["expired"]), None),
        ("④ 未生效却在保", len(res["future"]), None),
        ("⑤ 期间倒挂（止期 < 起始）", len(res["inverted"]), None),
        ("   其中 单日有效（起=止，合法）", len(res["single_day"]), None),
        ("⑦ 姓名疑似表头词", len(res["suspect"]), None),
        ("⑧ 状态冲突组", len(res["conflicts"]), None),
        ("⑨ 证件号被掩码(含*)", len(res["masked"]), None),
        ("⑩ 疑似同一人两条记录（同名且证件号指纹一致）", len(res["same_name"]), None),
        ("⑬ 近似重复行（同人同保单同期间，证件号有位差）", len(res["approx_dups"]), None),
        ("⑪ 失效但止期未到", len(res["failed_alive"]), None),
    ]
    for label, n, extra in checks:
        flag = "⚠️" if n else "✅"
        tail = "" if extra is None else "（多余 %d 行）" % extra
        print("%s %-32s %d%s" % (flag, label, n, tail))
    for k, v in res["missing"].items():
        print("%s %-32s %d" % ("⚠️" if v else "✅", "⑥ " + k, len(v)))
    if res.get("social_no_policy"):
        print("ℹ️ %-32s %d（社保无商业保单号，属正常）"
              % ("⑥ 保单号为空-社保豁免", len(res["social_no_policy"])))


def write_markdown(res):
    L = []
    L.append("# 工人保险清单 数据体检报告\n")
    L.append("- 总记录：**%d** 条" % res["total"])
    L.append("- 证件号：**%d** 个（一人多行 **%d** 组）" % (res["persons"], len(res["multi"])))
    L.append("- 状态分布：%s\n" % "，".join("%s %d" % kv for kv in res["status_count"].items()))

    def table(title, items, cols):
        L.append("\n## %s（%d）\n" % (title, len(items)))
        if not items:
            L.append("无一例。\n")
            return
        L.append("| " + " | ".join(HEAD_CN.get(c, c) for c in cols) + " |")
        L.append("|" + "|".join(["---"] * len(cols)) + "|")
        for it in items:
            L.append("| " + " | ".join(str(it.get(c, "")) for c in cols) + " |")
        L.append("")

    table("① 完全重复行", [dict(rows=g, n=len(g)) for g in res["duplicates"]],
          ["id_number", "name", "start", "end", "policy_no", "batch_no", "status", "n"])

    expired = [dict(r, days=str(_days_between(r["end_ms"], res["today_ms"]))) for r in res["expired"]]
    table("③ 过期仍在保（起止时间已过今天，状态仍为正常）", expired,
          ["id_number", "name", "start", "end", "days", "policy_no", "status"])

    table("④ 未生效却在保", res["future"],
          ["id_number", "name", "start", "end", "policy_no", "status"])

    table("⑤ 期间倒挂（止期早于起始，严格倒挂）", res["inverted"],
          ["id_number", "name", "start", "end", "policy_no", "status"])

    table("⑦ 姓名疑似表头词", res["suspect"],
          ["id_number", "name", "start", "end", "policy_no"])

    for k, v in res["missing"].items():
        table("⑥ " + k, v, ["record_id", "id_number", "name", "start", "end", "policy_no"])

    table("⑥ 保单号为空-社保豁免（社保无商业保单号，属正常）", res.get("social_no_policy", []),
          ["record_id", "id_number", "name", "start", "end", "company"])

    conflict_rows = []
    for c in res["conflicts"]:
        lt = c["latest"]
        conflict_rows.append(dict(
            id_number=c["key"], name=lt["name"], latest_start=lt["start"], latest_end=lt["end"],
            latest_status=lt["status"],
            normal_rows="; ".join("%s~%s" % (x["start"], x["end"] or "长期") for x in c["normal_alive"]),
        ))
    table("⑧ 状态冲突组（最新行失效，但组内仍有未到期的正常行）", conflict_rows,
          ["id_number", "name", "latest_start", "latest_end", "latest_status", "normal_rows"])

    overlap_rows = []
    for o in res["overlaps"]:
        p, c = o["prev"], o["cur"]
        overlap_rows.append(dict(
            id_number=o["id_number"], name=c["name"],
            prev_period="%s~%s" % (p["start"], p["end"]), prev_policy=p["policy_no"],
            cur_period="%s~%s" % (c["start"], c["end"]), cur_policy=c["policy_no"],
        ))
    table("② 期间重叠（同一人两份保单同时有效）", overlap_rows,
          ["id_number", "name", "prev_period", "prev_policy", "cur_period", "cur_policy"])

    table("⑨ 证件号被掩码（含 *，无法与打卡/其它保单匹配）", res["masked"],
          ["id_number", "name", "policy_no", "company", "start", "end", "status"])

    sn_rows = [{"name": x["name"], "ids": " / ".join(x["ids"])} for x in res["same_name"]]
    only_rows = [{"name": x["name"], "ids": " / ".join(x["ids"])} for x in res["same_name_only"]]
    table("⑩ 疑似同一人两条记录（同名且证件号前6/后4 一致）", sn_rows, ["name", "ids"])
    table("⑩-补充 仅重名（证件号指纹不同，无需处理）", only_rows, ["name", "ids"])
    table("⑤-补充 单日有效（起=止，合法形态）", res["single_day"],
          ["id_number", "name", "start", "end", "policy_no", "batch_no", "status"])

    ap_rows = []
    for a in res["approx_dups"]:
        for r in a["rows"]:
            ap_rows.append(dict(r, group="%s / %s~%s" % (a["name"], a["start"], a["end"]),
                                n=len(a["rows"])))
    table("⑬ 近似重复行（同名+同保单+同期间，证件号位差）", ap_rows,
          ["record_id", "id_number", "name", "start", "end", "policy_no", "status", "group"])

    table("⑪ 状态=失效但止期未到", res["failed_alive"],
          ["id_number", "name", "start", "end", "policy_no", "status"])

    with open(OUT_MD, "w", encoding="utf-8") as f:
        f.write("\n".join(L))


def write_excel(res):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    head_font = Font(bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", fgColor="4472C4")

    def sheet(title, rows, cols, headers=None):
        ws = wb.create_sheet(title[:31])
        headers = headers or cols
        ws.append(headers)
        for c in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=c)
            cell.font = head_font
            cell.fill = head_fill
            cell.alignment = Alignment(horizontal="center")
        for r in rows:
            ws.append([r.get(c, "") for c in cols])
        for i, _ in enumerate(headers, start=1):
            width = max([len(str(headers[i - 1]))] + [len(str(r.get(cols[i - 1], ""))) for r in rows[:200]])
            ws.column_dimensions[get_column_letter(i)].width = min(max(width * 1.6, 10), 42)
        ws.freeze_panes = "A2"
        return ws

    # 汇总
    ws = wb.active
    ws.title = "汇总"
    ws.append(["检查项", "数量", "说明"])
    for c in range(1, 4):
        ws.cell(row=1, column=c).font = head_font
        ws.cell(row=1, column=c).fill = head_fill
    summary = [
        ("总记录", res["total"], "「工人保险清单」表全部行数"),
        ("证件号数", res["persons"], "去重后人数"),
        ("一人多行（组）", len(res["multi"]), "同证件号出现多行"),
        ("① 完全重复行（多余行）", sum(len(g) - 1 for g in res["duplicates"]), "同一保单同一期间完全重复"),
        ("③ 过期仍在保", len(res["expired"]), "起止时间已过今天，状态仍为正常"),
        ("④ 未生效却在保", len(res["future"]), "起始时间在未来，状态却为正常"),
        ("⑤ 期间倒挂", len(res["inverted"]), "止期早于起始（起=止 是合法的单日/退保当天）"),
        ("⑥ 证件号码为空", len(res["missing"]["证件号码为空"]), "无法定位到人"),
        ("⑥ 姓名为空", len(res["missing"]["姓名为空"]), "同上"),
        ("⑥ 起始时间为空", len(res["missing"]["起始时间为空"]), "无法判定期次"),
        ("⑥ 起止时间为空", len(res["missing"]["起止时间为空"]), "无法判定是否到期"),
        ("⑥ 商业保单号为空", len(res["missing"]["商业保单号为空"]), "无法关联保单（社保除外）"),
        ("⑥ 社保无保单号", len(res["social_no_policy"]), "社保本无商业保单号，属正常"),
        ("⑦ 姓名疑似表头词", len(res["suspect"]), "如「居民身份」被当成人名"),
        ("⑧ 状态冲突组", len(res["conflicts"]), "最新行失效但组内仍有未到期正常行"),
        ("② 期间重叠", len(res["overlaps"]), "同一人两份保单期间重叠"),
        ("⑨ 证件号被掩码", len(res["masked"]), "含 *，无法与打卡数据匹配"),
        ("⑩ 疑似同一人两条", len(res["same_name"]), "同名且证件号前6/后4 一致"),
        ("⑩-补充 仅重名", len(res["same_name_only"]), "同名但证件号指纹不同，无需处理"),
        ("⑬ 近似重复行", len(res["approx_dups"]), "同人同保单同期间但证件号不同"),
        ("⑪ 失效但止期未到", len(res["failed_alive"]), "状态口径反了"),
    ]
    for row in summary:
        ws.append(list(row))
    ws.column_dimensions["A"].width = 26
    ws.column_dimensions["B"].width = 10
    ws.column_dimensions["C"].width = 44
    ws.freeze_panes = "A2"

    cols = ["record_id", "id_number", "name", "start", "end", "policy_no", "batch_no", "status"]
    heads = ["record_id", "证件号码", "姓名", "起始时间", "起止时间", "保单号", "批单号", "状态"]

    dup_rows = []
    for g in res["duplicates"]:
        for i, r in enumerate(g):
            dup_rows.append(dict(r, mark="保留" if i == 0 else "重复"))
    sheet("① 完全重复行", dup_rows, cols + ["mark"], heads + ["标记"])

    exp_rows = [dict(r, days=_days_between(r["end_ms"], res["today_ms"])) for r in res["expired"]]
    exp_rows.sort(key=lambda r: r["days"], reverse=True)
    sheet("③ 过期仍在保", exp_rows, cols + ["days"], heads + ["已过期天数"])

    sheet("④ 未生效却在保", res["future"], cols, heads)
    sheet("⑤ 期间倒挂", res["inverted"], cols, heads)
    sheet("⑤-单日有效(合法)", res["single_day"], cols, heads)
    sheet("⑦ 姓名疑似表头", res["suspect"], cols, heads)
    sheet("⑥ 证件号码为空", res["missing"]["证件号码为空"], cols, heads)
    sheet("⑥ 社保无保单号", res.get("social_no_policy", []), cols + ["company"], heads + ["保险公司"])
    sheet("⑥ 关键期次缺失",
          res["missing"]["起始时间为空"] + res["missing"]["起止时间为空"], cols, heads)

    cf = []
    for c in res["conflicts"]:
        lt = c["latest"]
        cf.append(dict(lt, normal_rows="; ".join(
            "%s~%s" % (x["start"], x["end"] or "长期") for x in c["normal_alive"])))
    sheet("⑧ 状态冲突组", cf, cols + ["normal_rows"], heads + ["组内未到期的正常行"])
    sheet("⑨ 证件号被掩码", res["masked"], cols + ["company"], heads + ["保险公司"])
    sheet("⑩ 同名不同证件号",
          [{"name": x["name"], "ids": " / ".join(x["ids"])} for x in res["same_name"]],
          ["name", "ids"], ["姓名", "涉及证件号"])
    ap = []
    for a in res["approx_dups"]:
        for r in a["rows"]:
            ap.append(dict(r, group="%s / %s~%s" % (a["name"], a["start"], a["end"])))
    sheet("⑬ 近似重复行", ap, cols + ["group"], heads + ["分组"])
    sheet("⑪ 失效但止期未到", res["failed_alive"], cols, heads)

    ov = []
    for o in res["overlaps"]:
        p, c = o["prev"], o["cur"]
        ov.append({"id_number": o["id_number"], "name": c["name"],
                   "prev": "%s~%s" % (p["start"], p["end"]), "prev_policy": p["policy_no"],
                   "cur": "%s~%s" % (c["start"], c["end"]), "cur_policy": c["policy_no"]})
    sheet("② 期间重叠", ov, ["id_number", "name", "prev", "prev_policy", "cur", "cur_policy"],
          ["证件号码", "姓名", "前一份期间", "前一份保单号", "后一份期间", "后一份保单号"])

    wb.save(OUT_XLSX)


def main():
    ap = argparse.ArgumentParser(description="工人保险清单数据体检（只读）")
    ap.add_argument("--today", default=None, help="基准日 YYYY-MM-DD，默认今天")
    ap.add_argument("--no-excel", action="store_true", help="不生成 xlsx")
    args = ap.parse_args()

    today = (datetime.strptime(args.today, "%Y-%m-%d") if args.today else
             datetime.now().replace(hour=0, minute=0, second=0, microsecond=0))
    today_ms = int(today.timestamp() * 1000)

    from insurance_agent.infrastructure.feishu_bitable_client import load_client_from_config
    client = load_client_from_config(load_feishu_config())

    records, used_fields = fetch_records(client)
    print("拉取 %d 条记录（字段集: %s）" % (len(records), "扩展" if used_fields is EXTRA_FIELDS
                                           else ("基础" if used_fields else "整表")))
    res = audit(build_rows(records), today_ms)
    res["today_ms"] = today_ms
    res["today"] = today.strftime("%Y-%m-%d")

    print_summary(res)
    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=2, default=str)
    write_markdown(res)
    if not args.no_excel:
        try:
            write_excel(res)
        except Exception as e:
            print("!! xlsx 生成失败: %r" % (e,))
    print("-" * 62)
    print("报告: %s" % OUT_MD)
    if not args.no_excel:
        print("      %s" % OUT_XLSX)
    print("      %s" % OUT_JSON)
    return 0


if __name__ == "__main__":
    sys.exit(main())
