# -*- coding: utf-8 -*-
"""回填「保险单」表中「有保险单号但缺 保单类型/起始时间/起止时间」的记录。

背景（2026-12-12）
------------------
同一份保单可能被上传两次，形成两行：
  - 批量导入行（85502_ 前缀）：导入时只写了保险单号，三字段空，
    且不在 processed 状态文件里 → watcher 的 _needs_work 判定「有单号且无
    incomplete 标记」→ 跳过，永远补不齐。
  - 手工重传行：走完整 AI 提取 + 回写，三字段齐全。
两行保险单号相同，值确定，可从完整行直接复制。

策略
----
1. 扫描「保险单」表，找出「保险单号非空 且 三字段任一为空」的目标行
2. 按保险单号找同表里三字段齐全的源行；源唯一且值一致才回填（防歧义）
3. dry-run 默认；--apply 才写；写前备份原字段到 data/snapshots/
4. 写入用 batch_update（一次批量），写完回读校验
5. 批单号也顺带补（若目标空且源非空）

用法
----
    H-AGENT/.venv/Scripts/python.exe tools/backfill_policy_fields.py
    H-AGENT/.venv/Scripts/python.exe tools/backfill_policy_fields.py --apply
"""

import argparse
import json
import os
import sys
from datetime import datetime

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from policy_analysis.config import (  # noqa: E402
    BATCH_NO_FIELD,
    INSURANCE_POLICY_TABLE,
    POLICY_END_FIELD,
    POLICY_NO_FIELD,
    POLICY_START_FIELD,
    POLICY_TYPE_FIELD,
    load_feishu_config,
)
from insurance_agent.infrastructure.feishu_bitable_client import (  # noqa: E402
    load_client_from_config,
)

FIELDS = (POLICY_TYPE_FIELD, POLICY_START_FIELD, POLICY_END_FIELD, BATCH_NO_FIELD)
SNAPSHOT_DIR = os.path.join(PROJECT_ROOT, "data", "snapshots")


def _empty(v):
    return (
        v is None
        or (isinstance(v, str) and not v.strip())
        or (isinstance(v, (list, tuple, dict)) and len(v) == 0)
    )


def _fmt_date(ms):
    try:
        return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d")
    except Exception:
        return str(ms)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正写表（默认 dry-run）")
    ap.add_argument("--date", default=datetime.now().strftime("%Y%m%d_%H%M%S"))
    args = ap.parse_args()

    client = load_client_from_config(load_feishu_config())
    records = client.list_records(INSURANCE_POLICY_TABLE, page_size=500)
    print("保险单表记录数:", len(records))

    # 按保险单号分组
    by_policy = {}
    for r in records:
        f = r.get("fields") or {}
        pn = str(f.get(POLICY_NO_FIELD) or "").strip()
        if pn:
            by_policy.setdefault(pn, []).append(r)

    targets = []  # (target_record, source_record, fields_to_fill)
    for r in records:
        f = r.get("fields") or {}
        pn = str(f.get(POLICY_NO_FIELD) or "").strip()
        if not pn:
            continue
        missing = [k for k in FIELDS if _empty(f.get(k))]
        if not missing:
            continue
        # 三字段（类型/起/止）全空才算目标（只缺批单号不算）
        if not all(k in missing for k in (POLICY_TYPE_FIELD, POLICY_START_FIELD, POLICY_END_FIELD)):
            continue
        # 找源行：同保单号、三字段齐全、且不是自己
        sources = [
            s for s in by_policy.get(pn, [])
            if s["record_id"] != r["record_id"]
            and all(not _empty((s.get("fields") or {}).get(k))
                    for k in (POLICY_TYPE_FIELD, POLICY_START_FIELD, POLICY_END_FIELD))
        ]
        # 源必须唯一且值一致
        if len(sources) != 1:
            print("  ⚠️ 跳过 %s %s：可用源行数=%d" % (
                r["record_id"][:20], pn, len(sources)))
            continue
        sf = sources[0].get("fields") or {}
        fill = {k: sf[k] for k in missing if not _empty(sf.get(k))}
        targets.append((r, sources[0], fill))

    print("可回填目标:", len(targets))
    print("=" * 78)
    for r, s, fill in targets:
        f = r.get("fields") or {}
        pn = f.get(POLICY_NO_FIELD)
        print(" 保单 %s | 目标 %s | 源 %s" % (
            pn, r["record_id"][:20], s["record_id"][:20]))
        for k, v in fill.items():
            shown = _fmt_date(v) if k in (POLICY_START_FIELD, POLICY_END_FIELD) else v
            print("     %s = %s" % (k, shown))
    print("=" * 78)

    if not targets:
        print("无目标，退出。")
        return
    if not args.apply:
        print("[dry-run] 未写表。加 --apply 执行。")
        return

    # 写前备份
    os.makedirs(SNAPSHOT_DIR, exist_ok=True)
    bak = os.path.join(SNAPSHOT_DIR, "policy_fields_backfill_%s.json" % args.date)
    backup = [
        {
            "record_id": r["record_id"],
            "policy_number": (r.get("fields") or {}).get(POLICY_NO_FIELD),
            "before": {k: (r.get("fields") or {}).get(k) for k in FIELDS},
        }
        for r, _, _ in targets
    ]
    with open(bak, "w", encoding="utf-8") as fp:
        json.dump(backup, fp, ensure_ascii=False, indent=2)
    print("备份:", bak)

    # 批量写入
    payload = [{"record_id": r["record_id"], "fields": fill} for r, _, fill in targets]
    updated = client.batch_update(payload, table_id=INSURANCE_POLICY_TABLE)
    print("写入完成，服务端返回更新记录数:", len(updated))

    # 回读校验
    after = {x["record_id"]: (x.get("fields") or {})
             for x in client.list_records(INSURANCE_POLICY_TABLE, page_size=500)}
    ok = 0
    for r, _, fill in targets:
        af = after.get(r["record_id"], {})
        bad = [k for k, v in fill.items() if af.get(k) != v]
        if bad:
            print("  ❌ 校验失败 %s %s 字段=%s" % (
                r["record_id"][:20], (r.get("fields") or {}).get(POLICY_NO_FIELD), bad))
        else:
            ok += 1
    print("回读校验通过: %d/%d" % (ok, len(targets)))


if __name__ == "__main__":
    main()
