# -*- coding: utf-8 -*-
"""回填「工人保险清单」/「保险单」表缺失的起始时间 / 起止时间

背景（2026-12-04 用户需求）
--------------------------
批单 PDF 里**没有保险期间**，只有「批单生效日期」，
→ 批单产生的人员行「起止时间」为空。
用户要求：「之后可以根据保单、批单号去找和填充工人保险清单中的起始、起止时间」。

回填数据源（按优先级）
----------------------
1. 飞书「保险单」表里该**主保单**行的「起始时间/起止时间」（新逻辑回写后最准）
2. 本地保单库索引 `policy_library/index_main.json`（428 条主保单，含期间）

回填口径
--------
「工人保险清单」
    起止时间 = 主保单的保险期间终止日
    起始时间 = 缺失时用主保单起始日兜底（⚠️ 批单行更准确的值是批单生效日，
             但历史行已填的起始时间不动 —— 只补空缺，绝不覆盖已有值）
「保险单」
    保单类型 = 有批单号 → "批单"；无批单号 → "保单"（单选字段）
    起始时间/起止时间 = 主保单行取自身期间；批单行取**主保单的期间**

⚠️ 只补**空缺**，绝不覆盖已有值。
⚠️ 破坏性操作，默认 dry-run；`--apply` 才真写（写前自动备份）。

用法::

    python -m policy_analysis.fill_worker_dates --dry-run
    python -m policy_analysis.fill_worker_dates --target policy --dry-run
    python -m policy_analysis.fill_worker_dates --apply
"""

import argparse
import json
import os
import sys
from datetime import datetime
from typing import Any, Dict, List, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from .config import (
    INSURANCE_POLICY_TABLE,
    WORKER_INSURANCE_TABLE,
    POLICY_NO_FIELD,
    BATCH_NO_FIELD,
    POLICY_TYPE_FIELD,
    POLICY_START_FIELD,
    POLICY_END_FIELD,
    POLICY_TYPE_OPTION_MAIN,
    POLICY_TYPE_OPTION_BATCH,
    load_feishu_config,
)
from .file_lock import cross_process_lock
from .policy_period import PolicyPeriodResolver, millis_to_date_str
from .writer import text_value, to_date_millis

BACKUP_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "_backup_fill_worker_dates.json",
)

# 「工人保险清单」写锁（与 writer 一致，避免与监听/导入并发写入）
WORKER_WRITE_LOCK = "worker_insurance"
WRITE_LOCK_TIMEOUT = 300.0

# 「工人保险清单」需要的字段
_WORKER_FIELDS = ["姓名", "证件号码", "保单号", "批单号", "起始时间", "起止时间"]
# 「保险单」需要的字段
_POLICY_FIELDS = [POLICY_NO_FIELD, BATCH_NO_FIELD, POLICY_TYPE_FIELD,
                  POLICY_START_FIELD, POLICY_END_FIELD]


def _fmt(ms: Any) -> str:
    """毫秒 → 'YYYY-MM-DD'（空值返回 ''）"""
    return millis_to_date_str(ms)


# ==================== 工人保险清单 ====================

def plan_worker_fills(client, resolver: PolicyPeriodResolver) -> Tuple[List[dict], List[str]]:
    """扫描「工人保险清单」，算出需要回填的行

    Returns:
        (待更新列表, 跳过说明列表)
    """
    recs = client.search_records(
        WORKER_INSURANCE_TABLE, field_names=_WORKER_FIELDS, page_size=500
    )
    print("「工人保险清单」记录数: %d" % len(recs))

    to_fill: List[dict] = []
    skipped: List[str] = []
    period_cache: Dict[str, Any] = {}

    for r in recs:
        f = r.get("fields") or {}
        rid = r.get("record_id", "")
        main_no = text_value(f.get("保单号"))
        batch_no = text_value(f.get("批单号"))
        cur_start = _fmt(f.get("起始时间"))
        cur_end = _fmt(f.get("起止时间"))

        if cur_start and cur_end:
            continue  # 齐全，不动
        if not main_no and not batch_no:
            skipped.append("%s: 无保单号/批单号，无法定位主保单" % rid)
            continue

        key = main_no or batch_no
        if key not in period_cache:
            period_cache[key] = resolver.resolve(main_no, batch_no)
        period = period_cache[key]
        if not period.found:
            skipped.append("%s: 主保单 %s 未找到期间" % (rid, main_no or batch_no))
            continue

        fields: Dict[str, Any] = {}
        if not cur_start and period.start_date:
            fields["起始时间"] = to_date_millis(period.start_date)
        if not cur_end and period.end_date:
            fields["起止时间"] = to_date_millis(period.end_date)
        if not fields:
            skipped.append("%s: 主保单期间不完整（起=%s 止=%s）"
                           % (rid, period.start_date, period.end_date))
            continue

        to_fill.append({
            "record_id": rid,
            "fields": fields,
            "_name": text_value(f.get("姓名")),
            "_main": main_no,
            "_batch": batch_no,
            "_src": period.source,
            "_period": "%s ~ %s" % (period.start_date, period.end_date),
        })
    return to_fill, skipped


# ==================== 保险单 ====================

def plan_policy_fills(client, resolver: PolicyPeriodResolver) -> Tuple[List[dict], List[str]]:
    """扫描「保险单」，算出需要回填的三字段"""
    recs = client.search_records(
        INSURANCE_POLICY_TABLE, field_names=_POLICY_FIELDS, page_size=500
    )
    print("「保险单」记录数: %d" % len(recs))

    to_fill: List[dict] = []
    skipped: List[str] = []
    period_cache: Dict[str, Any] = {}

    for r in recs:
        f = r.get("fields") or {}
        rid = r.get("record_id", "")
        main_no = text_value(f.get(POLICY_NO_FIELD))
        batch_no = text_value(f.get(BATCH_NO_FIELD))
        cur_type = text_value(f.get(POLICY_TYPE_FIELD))
        cur_start = _fmt(f.get(POLICY_START_FIELD))
        cur_end = _fmt(f.get(POLICY_END_FIELD))

        fields: Dict[str, Any] = {}
        # 1) 保单类型（单选）
        want_type = POLICY_TYPE_OPTION_BATCH if batch_no else POLICY_TYPE_OPTION_MAIN
        if cur_type != want_type:
            fields[POLICY_TYPE_FIELD] = want_type

        # 2) 期间
        if (not cur_start or not cur_end) and main_no:
            key = main_no
            if key not in period_cache:
                period_cache[key] = resolver.resolve(main_no, batch_no)
            period = period_cache[key]
            if not cur_start and period.start_date:
                fields[POLICY_START_FIELD] = to_date_millis(period.start_date)
            if not cur_end and period.end_date:
                fields[POLICY_END_FIELD] = to_date_millis(period.end_date)
        elif not main_no:
            skipped.append("%s: 无保险单号" % rid)

        if not fields:
            continue
        to_fill.append({
            "record_id": rid,
            "fields": fields,
            "_main": main_no,
            "_batch": batch_no,
        })
    return to_fill, skipped


def main():
    ap = argparse.ArgumentParser(description="回填起始/起止时间")
    ap.add_argument("--target", choices=["worker", "policy", "both"], default="worker",
                    help="回填目标：worker=工人保险清单 / policy=保险单 / both=两者")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    from insurance_agent.infrastructure.feishu_bitable_client import load_client_from_config

    client = load_client_from_config(load_feishu_config())
    resolver = PolicyPeriodResolver(client=client)

    all_updates: List[Tuple[str, dict]] = []   # (table_id, [{record_id, fields}])

    if args.target in ("worker", "both"):
        print("\n===== 「工人保险清单」 =====")
        fills, skipped = plan_worker_fills(client, resolver)
        for it in fills:
            print("   %s %s ← %s（%s）%s" % (
                it["record_id"], it["_name"], it["_period"], it["_src"], it["fields"]))
        if skipped:
            print("   跳过 %d 条，示例：" % len(skipped))
            for s in skipped[:10]:
                print("      %s" % s)
        print("   待回填: %d 条" % len(fills))
        if fills:
            all_updates.append((WORKER_INSURANCE_TABLE, fills))

    if args.target in ("policy", "both"):
        print("\n===== 「保险单」 =====")
        fills, skipped = plan_policy_fills(client, resolver)
        for it in fills[:20]:
            print("   %s 主=%s 批=%s ← %s" % (
                it["record_id"], it["_main"], it["_batch"], it["fields"]))
        if len(fills) > 20:
            print("   ... 其余 %d 条省略" % (len(fills) - 20))
        print("   待回填: %d 条" % len(fills))
        if fills:
            all_updates.append((INSURANCE_POLICY_TABLE, fills))

    total = sum(len(u[1]) for u in all_updates)
    print("\n合计待回填: %d 条" % total)

    if not args.apply:
        print("\n[dry-run] 未执行。加 --apply 执行。")
        return
    if not all_updates:
        print("无需回填。")
        return

    backup = {
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "items": [
            {"table_id": tid, "record_id": it["record_id"], "fields": it["fields"]}
            for tid, items in all_updates for it in items
        ],
    }
    with open(BACKUP_PATH, "w", encoding="utf-8") as f:
        json.dump(backup, f, ensure_ascii=False, indent=2)
    print("已备份 → %s" % BACKUP_PATH)

    for tid, items in all_updates:
        payload = [{"record_id": it["record_id"], "fields": it["fields"]} for it in items]
        lock_name = WORKER_WRITE_LOCK if tid == WORKER_INSURANCE_TABLE else "insurance_policy"
        with cross_process_lock(lock_name, timeout=WRITE_LOCK_TIMEOUT) as acquired:
            if not acquired:
                print("未获取到写锁(%s)，跳过该表" % lock_name)
                continue
            client.batch_update(payload, table_id=tid)
        print("已回填 %s: %d 条" % (tid, len(payload)))

    print("完成。")


if __name__ == "__main__":
    main()
