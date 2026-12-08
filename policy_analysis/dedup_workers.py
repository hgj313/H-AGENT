# -*- coding: utf-8 -*-
"""工人保险清单 重复行清理（同一人多条历史行 → 保留一条）

背景
----
「工人保险清单」里同一个人（同一证件号）会出现多行：

1. **历史保单周期遗留** —— 每轮续期新增一行，旧行不删；
2. **并发写表竞态（2026-11-30 实测 83 组）** —— 常驻监听与批量导入两个进程
   各自基于旧快照判定「此人不存在」→ 同时建行。
   根因已由 `policy_analysis.file_lock` 的跨进程写锁修复。

两种重复在数据上表现相同（同一证件号多行），统一在此清理。

处理策略
--------
1. **按证件号码分组**（证件号为空时退化为按姓名分组）。
   ⚠️ 不能只按「姓名|证件号」：AI 偶发把姓名误填成表头词
   （实测 `51011219850711091X` 有一行姓名写成「居民身份」），
   按复合键分组会漏掉这一组。

2. **先按「保单身份」分桶再删**（2026-12-08 起）——
   身份键 = `(保单号, 批单号, 起始时间, 起止时间)`。
   只有**四项全同**的行才算重复行（内容一模一样），删到只剩一条。
   ⚠️ 同一个人若有**不同保单**（续保、换保险公司、不同期次，
   实测 13 组：李光亮 9 月单 `…162` + 10 月单 `…182`；
   太保 `FT0017BM` + `FN008VJV` 并存），各保单**至少保留一行**，绝不跨保单删。

   同一份保单内的重复行，保留：
   「状态=正常」优先 → 新增时间最新 → 字段最全 → record_id 最大。

   （旧口径「跨度最长」仅用于历史审计，见 `pick_keep`；它会把
   失效行留下、把正常行删掉，故不再用于删除决策。）

3. **合并**：主行缺失的字段用同组其它行补齐（仅限白名单字段，
   且「批单号」只在主保单号相同时才补）。
   → 避免「保留的这条刚好缺批单号/附件」的信息损失。

4. **修正误填姓名**：主行姓名疑似表头词（如「居民身份」）而同组有正常姓名时，
   用正常姓名覆盖。

5. **一致性校验**：若某组原本有「状态=正常」的行，而按规则保留的主行是
   「失效」，则该组不自动删除（标记 `conflict`），人工确认后再处理。
   （实测 83 组中无此情况。）

⚠️ 破坏性操作，默认 dry-run；`--apply` 才真删。
执行前自动备份被删行的完整内容到 `_backup_dedup_workers.json`。

用法::

    python -m policy_analysis.dedup_workers --dry-run
    python -m policy_analysis.dedup_workers --apply
"""

import argparse
import json
import os
import re
import sys
from collections import defaultdict
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from .config import WORKER_INSURANCE_TABLE, load_feishu_config
from .file_lock import cross_process_lock
from .writer import WORKER_WRITE_LOCK

BACKUP_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "_backup_dedup_workers.json",
)

# 疑似「把表头当姓名」的取值 —— AI 提取 PDF 时把列名当成了人名
SUSPECT_NAME_TOKENS = (
    "身份", "证件", "姓名", "号码", "人员", "序号", "性别", "年龄", "工种",
    "职业", "岗位", "单位", "部门", "地址", "电话", "被保险", "投保", "雇员",
    "员工", "险种", "备注", "合计", "小计", "以下", "以上",
)

# 允许从同组其它行补齐到主行的字段（保单号/状态/起止时间等**不**合并，
# 它们标识的是「哪一期保单」，必须以主行为准）
MERGEABLE_FIELDS = (
    "保险单", "批单号", "岗位名称", "保险公司", "保单类型",
    "出生日期", "所属公司", "证件类型",
)


def _to_ms(raw) -> int:
    """把日期值转成可比较的毫秒数；无法解析返回 0

    飞书日期字段（type=5）返回 13 位毫秒 int；
    历史字符串写法（'2026/10/18'）也要能比较。
    """
    if raw is None or raw == "":
        return 0
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, (int, float)):
        v = int(raw)
        return v * 1000 if v < 10_000_000_000 else v
    s = str(raw).strip().replace("/", "-").replace(".", "-")
    if s.isdigit() and len(s) in (10, 13):
        v = int(s)
        return v * 1000 if len(s) == 10 else v
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if not m:
        return 0
    try:
        dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return 0
    return int(dt.timestamp() * 1000)


def _is_suspicious_name(name: str) -> bool:
    """姓名是否像「把表头当成了人名」"""
    n = (name or "").strip()
    if not n:
        return True
    return any(tok in n for tok in SUSPECT_NAME_TOKENS)


def _field_nonempty(f: dict, key: str) -> bool:
    v = f.get(key)
    if v is None:
        return False
    if isinstance(v, str):
        return bool(v.strip())
    if isinstance(v, (list, tuple, dict)):
        return len(v) > 0
    return True


def group_records(recs):
    """按证件号码分组；证件号为空时按姓名分组"""
    by_person = defaultdict(list)
    for r in recs:
        f = r.get("fields") or {}
        id_no = str(f.get("证件号码", "") or "").strip()
        name = str(f.get("姓名", "") or "").strip()
        key = ("id", id_no) if id_no else ("name", name)
        if key[1]:
            by_person[key].append(r)
    return by_person


def pick_keep(items):
    """挑主行：**保险期间跨度最长**（起止时间覆盖天数最多）

    排序优先级（2026-12-07 用户指定）：
      1. 跨度 = 起止时间 − 起始时间（越大越好）
      2. 起始时间最新（跨度打平时的兜底）
      3. 新增时间最新
      4. 字段最全
      5. record_id 最大

    ⚠️ 与 `worker_status` 的判定口径**不同**：
       本函数用于「清理重复行、留哪一条」，用户要求留覆盖期间最长的；
       而「当前是否正常参保」必须看**起始时间最新**的一条（`worker_status`）。
       两者不要混用。
    """
    def sort_key(r):
        f = r.get("fields") or {}
        filled = sum(1 for k in f if _field_nonempty(f, k))
        start = _to_ms(f.get("起始时间"))
        end = _to_ms(f.get("起止时间"))
        span = (end - start) if (start and end) else 0
        return (
            span,
            start,
            _to_ms(f.get("新增时间")),
            filled,
            r.get("record_id", ""),
        )

    return sorted(items, key=sort_key)[-1]


def policy_identity(f: dict):
    """「同一份保单」的身份键 —— 只有四项全同才算重复行

    组成：`(保单号, 批单号, 起始时间, 起止时间)`

    ⚠️ 2026-12-08 修：此前按「证件号」分组后直接删「跨度最短」的行，
    会把**同一个人不同保单/不同期次**的历史行误删（实测 13 组，
    如李光亮同时有 9 月保单 `...162` 与 10 月保单 `...182`，
    太保 `FT0017BM` 与 `FN008VJV` 两份并存）。
    这类「一人多保单」是合法历史，必须保留。
    """
    return (
        str(f.get("保单号", "") or "").strip(),
        str(f.get("批单号", "") or "").strip(),
        _to_ms(f.get("起始时间")),
        _to_ms(f.get("起止时间")),
    )


def pick_keep_same_policy(items):
    """在同一份保单的重复行里挑主行

    身份键已锁定单号与起止，所以这里只需比：
      1. 状态为「正常」优先（别留下失效行）
      2. 新增时间最新
      3. 字段最全
      4. record_id 最大
    """
    def sort_key(r):
        f = r.get("fields") or {}
        filled = sum(1 for k in f if _field_nonempty(f, k))
        is_normal = 1 if str(f.get("状态", "") or "") == "正常" else 0
        return (
            is_normal,
            _to_ms(f.get("新增时间")),
            filled,
            r.get("record_id", ""),
        )

    return sorted(items, key=sort_key)[-1]


def plan_merge(keep: dict, others: list):
    """算出主行需要补齐的字段，以及要修正的姓名"""
    f_keep = keep.get("fields") or {}
    patch = {}

    # 1) 姓名修正：主行姓名疑似表头词 → 用同组正常姓名
    if _is_suspicious_name(str(f_keep.get("姓名", "") or "")):
        for r in others:
            nm = str((r.get("fields") or {}).get("姓名", "") or "").strip()
            if nm and not _is_suspicious_name(nm):
                patch["姓名"] = nm
                break

    # 2) 字段补齐（仅主行为空的字段）
    for r in others:
        f_o = r.get("fields") or {}
        for key in MERGEABLE_FIELDS:
            if key in patch:
                continue
            if _field_nonempty(f_keep, key):
                continue
            if not _field_nonempty(f_o, key):
                continue
            # 批单号必须与主行同属一个主保单号，否则是另一期保单的信息
            if key == "批单号":
                if str(f_keep.get("保单号", "") or "") != str(f_o.get("保单号", "") or ""):
                    continue
            patch[key] = f_o[key]

    return patch


def build_plan(recs):
    """根据记录集算出清理计划（纯计算，不写表）

    返回 dict：
      total        总记录数
      groups       重复分组数（同一证件号多行）
      involved     涉及条数
      to_delete    待删记录（[{record_id, fields}, ...]）
      patches      待修正 [(record_id, {字段: 值})]
      conflicts    状态冲突被跳过的组
      multi_policy 同一人多份保单的组（只组内去重，跨保单不删）
      kept         主行摘要

    ⚠️ 2026-12-08 起：先按 `policy_identity` 分桶，**只删同一份保单内的
    重复行**；同一个人若有多份保单（续保、不同保险公司、不同期次），
    各保单至少保留一行。
    """
    by_person = group_records(recs)
    multi = {k: v for k, v in by_person.items() if len(v) > 1}

    to_delete = []
    patches = []          # [(record_id, {字段: 值})]
    conflicts = []
    multi_policy = []
    kept_summary = []

    for key, items in multi.items():
        # --- 按「保单身份」分桶 ---
        buckets = defaultdict(list)
        for r in items:
            buckets[policy_identity(r.get("fields") or {})].append(r)

        if len(buckets) > 1:
            multi_policy.append({
                "id_no": key[1],
                "name": str((items[0].get("fields") or {}).get("姓名", "") or ""),
                "policies": [list(b) for b in buckets.keys()],
                "rows": [r["record_id"] for r in items],
            })

        for ident, rows in buckets.items():
            if len(rows) < 2:
                continue          # 该保单只有一行 → 无需处理，原样保留

            keep = pick_keep_same_policy(rows)
            others = [r for r in rows if r["record_id"] != keep["record_id"]]
            f_keep = keep.get("fields") or {}
            st_keep = str(f_keep.get("状态", "") or "")

            # 状态一致性校验：同为一份保单却状态矛盾 → 不自动删
            statuses = set(str((r.get("fields") or {}).get("状态", "") or "") for r in rows)
            if len(statuses) > 1:
                conflicts.append({
                    "key": key,
                    "keep": keep["record_id"],
                    "keep_status": st_keep,
                    "statuses": sorted(statuses),
                    "keep_span_days": round(
                        (_to_ms(f_keep.get("起止时间")) - _to_ms(f_keep.get("起始时间"))) / 86400000.0, 1)
                    if _to_ms(f_keep.get("起始时间")) and _to_ms(f_keep.get("起止时间")) else 0,
                })
                continue

            patch = plan_merge(keep, others)
            if patch:
                patches.append((keep["record_id"], patch))
            to_delete.extend(others)
            kept_summary.append({
                "id_no": key[1],
                "keep": keep["record_id"],
                "name": str(f_keep.get("姓名", "") or ""),
                "status": st_keep,
                "start": f_keep.get("起始时间"),
                "drop": [r["record_id"] for r in others],
            })

    return {
        "total": len(recs),
        "groups": len(multi),
        "involved": sum(len(v) for v in multi.values()),
        "to_delete": to_delete,
        "patches": patches,
        "conflicts": conflicts,
        "multi_policy": multi_policy,
        "kept": kept_summary,
    }


def print_plan(plan):
    print("总记录数: %d" % plan["total"])
    print("重复分组: %d 组，涉及 %d 条" % (plan["groups"], plan["involved"]))
    print("\n将保留 %d 条，删除 %d 条" % (len(plan["kept"]), len(plan["to_delete"])))

    if plan["conflicts"]:
        print("\n⚠️ 状态冲突需人工确认，跳过 %d 组（按「跨度最长」会留下失效行，"
              "但组内有正常行）:" % len(plan["conflicts"]))
        for c in plan["conflicts"][:10]:
            print("   %s keep=%s(%s 跨度%.0f天) statuses=%s" % (
                c["key"][1], c["keep"], c["keep_status"],
                c["keep_span_days"], c["statuses"]))
        if len(plan["conflicts"]) > 10:
            print("   ... 其余 %d 组" % (len(plan["conflicts"]) - 10))

    if plan.get("multi_policy"):
        print("\nℹ️ 同一人多份保单（跨保单不删，各保单各留一行）: %d 组"
              % len(plan["multi_policy"]))
        for m in plan["multi_policy"][:5]:
            print("   %s %s → %s" % (m["name"], m["id_no"],
                                     [p[0] or "(无单号)" for p in m["policies"]]))
        if len(plan["multi_policy"]) > 5:
            print("   ... 其余 %d 组" % (len(plan["multi_policy"]) - 5))

    print("\n--- 姓名修正 / 字段补齐（%d 条）---" % len(plan["patches"]))
    for rid, patch in plan["patches"][:20]:
        print("   %s → %s" % (rid, {k: (v if k != "保险单" else "<附件>")
                                   for k, v in patch.items()}))

    print("\n--- 前 15 条待删除 ---")
    for r in plan["to_delete"][:15]:
        f = r["fields"]
        print("   %s  %s %s 状态=%r 起始=%r 保单=%r" % (
            r["record_id"], f.get("姓名"), f.get("证件号码"),
            f.get("状态"), f.get("起始时间"), f.get("保单号")))
    if len(plan["to_delete"]) > 15:
        print("   ... 其余 %d 条" % (len(plan["to_delete"]) - 15))


def _write_backup(to_delete, patches):
    backup = {
        "table_id": WORKER_INSURANCE_TABLE,
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "deleted": [{"record_id": r["record_id"], "fields": r["fields"]} for r in to_delete],
        "patched": [{"record_id": rid, "fields": p} for rid, p in patches],
    }
    with open(BACKUP_PATH, "w", encoding="utf-8") as f:
        json.dump(backup, f, ensure_ascii=False, indent=2)
    return backup


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    from insurance_agent.infrastructure.feishu_bitable_client import load_client_from_config

    client = load_client_from_config(load_feishu_config())
    recs = client.list_records(WORKER_INSURANCE_TABLE, page_size=500)
    plan = build_plan(recs)
    print_plan(plan)

    if not args.apply:
        print("\n[dry-run] 未执行。加 --apply 执行。")
        return

    # ⚠️ 清理是破坏性写表操作，必须与常驻监听**互斥**：
    #   `policy_analysis` 监听也写「工人保险清单」（替换语义）。
    #   如果监听起来在计划算完之后对某人做了 batch_update 替换，
    #   我们手里这份计划可能把刚被更新的行当成「多余行」删掉 → 该人数据丢失。
    #   → 在跨进程写锁内**重新拉表并重算计划**，再执行。
    with cross_process_lock(WORKER_WRITE_LOCK, timeout=600.0) as acquired:
        if not acquired:
            print("\n❌ 未获取到「工人保险清单」写锁（监听正在写），已中止，请稍后重试。")
            return

        print("\n已获取写锁，锁内重新拉表并重算计划 ...")
        recs = client.list_records(WORKER_INSURANCE_TABLE, page_size=500)
        plan = build_plan(recs)
        to_delete, patches = plan["to_delete"], plan["patches"]
        print("锁内计划：删除 %d 条，修正 %d 条，跳过冲突 %d 组"
              % (len(to_delete), len(patches), len(plan["conflicts"])))

        if not to_delete and not patches:
            print("无需处理。")
            return

        _write_backup(to_delete, patches)
        print("已备份 %d 条删除 + %d 条修正 → %s"
              % (len(to_delete), len(patches), BACKUP_PATH))

        if patches:
            client.batch_update(
                [{"record_id": rid, "fields": p} for rid, p in patches],
                table_id=WORKER_INSURANCE_TABLE,
            )
            print("已修正 %d 条" % len(patches))

        deleted = client.batch_delete([r["record_id"] for r in to_delete],
                                       table_id=WORKER_INSURANCE_TABLE)
        print("已删除 %d 条" % deleted)

    recs2 = client.list_records(WORKER_INSURANCE_TABLE, page_size=500)
    by2 = group_records(recs2)
    dup2 = {k: v for k, v in by2.items() if len(v) > 1}
    print("\n清理后总记录数: %d，剩余重复分组: %d（含跳过的冲突组）"
          % (len(recs2), len(dup2)))


if __name__ == "__main__":
    main()
