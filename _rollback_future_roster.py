# -*- coding: utf-8 -*-
"""清理「未起期就入库」的人员行（2026-12-11）

背景
----
12-09 那批 12-13 / 12-15 起期的保单，在「保险单」表期间为空 + 闸门「空值即放行」
的双重条件下，人员被**提前写进**「工人保险清单」。判定在保时只看
`状态=正常`、**不比较今天与起止**（`worker_status.WorkerStatusIndex.is_normal`），
所以这些未来起期的行现在就会被算成「在保」→ 掩盖真正未参保的人。

处理顺序（缺一不可）
------------------
1. **先转存**：把这些人按保单写进 `policy_roster_pending.json`
   （起始时间 = 原行起始），到期由 watcher `_flush_due_rosters` 自动重建
2. **再备份**：删除前把整行字段 dump 到 `_backup_future_roster_<时间>.json`
3. **后删除**：删掉起期在未来的人员行
4. 可选 `--restore-liao`：从 `_backup_merge_dup_20261210_100146.json` 恢复
   廖世炳被 12-10 去重合并误删的 11-15~12-14 行（他当前唯一有效的在保期）

⚠️ 顺序反了（先删后转存）会丢数据：监听对每条记录只处理一次，删掉的行走
   不回来，只能等 pending 重建。

用法::

    .venv/Scripts/python.exe _rollback_future_roster.py           # dry-run
    .venv/Scripts/python.exe _rollback_future_roster.py --apply
    .venv/Scripts/python.exe _rollback_future_roster.py --apply --restore-liao
"""

import argparse
import json
import os
import sys
import time
from datetime import date, datetime
from typing import Any, Dict, List

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dotenv import load_dotenv                                  # noqa: E402
from insurance_agent.infrastructure.feishu_bitable_client import (  # noqa: E402
    load_client_from_config,
)
from policy_analysis.config import (                            # noqa: E402
    WORKER_INSURANCE_TABLE,
    load_feishu_config,
)
from policy_analysis.policy_period import millis_to_date_str     # noqa: E402
from policy_analysis.writer import text_value                    # noqa: E402
from policy_analysis import roster_gate as G                     # noqa: E402

MERGE_BACKUP = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "_backup_merge_dup_20261210_100146.json")
BACKUP_TMPL = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "_backup_future_roster_%s.json")


def _row_time_ms(f: Dict[str, Any], key: str) -> int:
    v = f.get(key)
    return int(v) if isinstance(v, (int, float)) else 0


def find_future_rows(client) -> List[Dict[str, Any]]:
    """起始时间在今天之后的人员行"""
    rows = client.list_records(WORKER_INSURANCE_TABLE, page_size=100)
    today = date.today()
    out: List[Dict[str, Any]] = []
    for r in rows:
        f = r.get("fields") or {}
        start_ms = _row_time_ms(f, "起始时间")
        if not start_ms:
            continue
        start = datetime.fromtimestamp(start_ms / 1000).date()
        if start <= today:
            continue
        out.append({
            "record_id": r.get("record_id"),
            "name": text_value(f.get("姓名")),
            "id_number": text_value(f.get("证件号码")),
            "policy_no": text_value(f.get("保单号")),
            "batch_no": text_value(f.get("批单号")),
            "policy_type": text_value(f.get("保单类型")),
            "company": text_value(f.get("保险公司")),
            "status": text_value(f.get("状态")),
            "job_title": text_value(f.get("岗位名称")),
            "start_ms": start_ms,
            "end_ms": _row_time_ms(f, "起止时间"),
            "fields": f,
        })
    return out


def group_by_policy(rows: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    g: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        g.setdefault(r["policy_no"] or "(无保单号)", []).append(r)
    return g


def to_person(r: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "name": r["name"],
        "id_number": r["id_number"],
        "start_date": millis_to_date_str(r["start_ms"]),
        "end_date": millis_to_date_str(r["end_ms"]),
        "status": r["status"] or "正常",
        "job_title": r["job_title"],
        "company": r["company"],
    }


def liao_rows() -> List[Dict[str, Any]]:
    """从合并备份里找出廖世炳被删的那行（11-15~12-14）"""
    if not os.path.exists(MERGE_BACKUP):
        return []
    with open(MERGE_BACKUP, "r", encoding="utf-8") as f:
        data = json.load(f)
    out = []
    for p in data.get("plan") or []:
        if not str(p.get("key", "")).startswith("廖世炳"):
            continue
        for d in p.get("drop") or []:
            out.append({"record_id": d.get("record_id"), "fields": d.get("fields") or {}})
    return out


def main():
    ap = argparse.ArgumentParser(description="清理未起期就入库的人员行")
    ap.add_argument("--apply", action="store_true", help="真正执行（默认 dry-run）")
    ap.add_argument("--restore-liao", action="store_true",
                    help="同时恢复廖世炳被误删的 11-15~12-14 行")
    args = ap.parse_args()

    client = load_client_from_config(load_feishu_config())
    rows = find_future_rows(client)
    groups = group_by_policy(rows)

    print("起始时间在今天（%s）之后的人员行：%d 行，涉及 %d 张保单"
          % (date.today().isoformat(), len(rows), len(groups)))
    for no, items in sorted(groups.items()):
        print("\n  保单 %s（%s）" % (no, items[0]["company"] or "-"))
        for it in items:
            print("    %-6s 起始 %s 止 %s | %s | record_id=%s | 附件=%s"
                  % (it["name"], millis_to_date_str(it["start_ms"]),
                     millis_to_date_str(it["end_ms"]), it["policy_type"] or "-",
                     it["record_id"], "有" if it["fields"].get("保险单") else "无"))

    liao = liao_rows()
    print("\n待恢复（合并备份里廖世炳被删的行）：%d 行" % len(liao))
    for it in liao:
        f = it["fields"]
        print("    %s 起始 %s 止 %s | 保单 %s"
              % (text_value(f.get("姓名")), millis_to_date_str(f.get("起始时间")),
                 millis_to_date_str(f.get("起止时间")), text_value(f.get("保单号"))))

    if not args.apply:
        print("\n[DRY-RUN] 未做任何改动。执行顺序：转存 pending → 备份 → 删除 → (可选)恢复")
        return

    # 1) 备份（先备份，后删除）
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = BACKUP_TMPL % ts
    with open(backup_path, "w", encoding="utf-8") as f:
        json.dump({"at": ts, "rows": rows}, f, ensure_ascii=False, indent=1)
    print("\n① 已备份 %d 行 → %s" % (len(rows), backup_path))

    # 2) 转存到待补写队列（到期自动重建）
    for no, items in groups.items():
        info = {
            "main_policy_number": no if no != "(无保单号)" else "",
            "batch_policy_number": items[0]["batch_no"],
            "policy_type": items[0]["policy_type"],
            "insurance_company": items[0]["company"],
            "overall_start_date": millis_to_date_str(items[0]["start_ms"]),
            "overall_end_date": millis_to_date_str(items[0]["end_ms"]),
        }
        persons = [to_person(it) for it in items]
        start = G.earliest_start(persons, G.parse_date(info["overall_start_date"]))
        key = "policy:%s:%s" % (no, start)
        G.defer_persons(key, "", info, persons, start_raw=start)
        print("② 转存 %d 人 → 队列键 %s（起始 %s）" % (len(persons), key, start))

    # 3) 删除未来起期行
    ids = [it["record_id"] for it in rows]
    deleted = client.batch_delete(ids, table_id=WORKER_INSURANCE_TABLE)
    print("③ 已删除 %d 行" % deleted)

    # 4) 恢复廖世炳被误删的有效行
    if args.restore_liao and liao:
        created = 0
        for it in liao:
            f = dict(it["fields"])
            # 只保留非空字段，附件/人员关联等字段不还原（避免 file_token 失效）
            f.pop("保险单", None)
            f.pop("新增时间", None)
            payload = {k: v for k, v in f.items() if v not in ("", None, [])}
            client.batch_create([{"fields": payload}], table_id=WORKER_INSURANCE_TABLE)
            created += 1
        print("④ 已恢复 %d 行（廖世炳 11-15~12-14）" % created)

    time.sleep(1)
    left = find_future_rows(client)
    print("\n校验：仍存在的未来起期行 %d 行（应为 0）" % len(left))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
    main()
