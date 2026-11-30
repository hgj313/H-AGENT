# -*- coding: utf-8 -*-
"""补全「保险单」表中缺失的「保险单号」—— 按批单号推导 + 表内交叉验证

背景
----
「保险单」表里有些记录**只有批单号、没有主保单号，也没有保单附件**
（人工在飞书里直接新建的行、或附件被删掉的行）。
监听链路要求「有附件才分析」，因此这类行的「保险单号」会一直空着。

处理方式
--------
1. 从批单号用 `derive_main_from_batch()` 去掉末尾批改序号 → 候选主保单号；
2. **交叉验证**：候选主号必须已在表内其它记录的「保险单号」中出现
   （即确实存在这样一张主保单），否则不写；
3. 只写「保险单号」为空的行，绝不覆盖已有值。

⚠️ 破坏性操作，默认 dry-run；`--apply` 才真写。

用法::

    python -m policy_analysis.fill_missing_policy_no --dry-run
    python -m policy_analysis.fill_missing_policy_no --apply
"""

import argparse
import json
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from .config import (
    INSURANCE_POLICY_TABLE,
    POLICY_NO_FIELD,
    BATCH_NO_FIELD,
    load_feishu_config,
)
from .policy_number_rules import derive_main_from_batch

BACKUP_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "_backup_fill_missing_policy_no.json",
)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    from insurance_agent.infrastructure.feishu_bitable_client import load_client_from_config

    client = load_client_from_config(load_feishu_config())
    recs = client.list_records(INSURANCE_POLICY_TABLE, page_size=500)
    print("「保险单」表记录数: %d" % len(recs))

    # 表内已知的主保单号集合（用于交叉验证）
    known_main = set()
    for r in recs:
        v = str((r.get("fields") or {}).get(POLICY_NO_FIELD, "") or "").strip()
        if v:
            known_main.add(v)

    # 同批单号 → 主保单号（表内已有的完整记录）
    by_batch = defaultdict(set)
    for r in recs:
        f = r.get("fields") or {}
        b = str(f.get(BATCH_NO_FIELD, "") or "").strip()
        m = str(f.get(POLICY_NO_FIELD, "") or "").strip()
        if b and m:
            by_batch[b].add(m)

    to_fill = []
    skipped = []
    for r in recs:
        f = r.get("fields") or {}
        if str(f.get(POLICY_NO_FIELD, "") or "").strip():
            continue  # 已有主号
        batch = str(f.get(BATCH_NO_FIELD, "") or "").strip()
        if not batch:
            skipped.append((r["record_id"], "既无主号也无批单号"))
            continue

        # 优先用「同批单号的其它记录」给出的主号（最硬的证据）
        candidates = set(by_batch.get(batch, set()))
        derived = derive_main_from_batch(batch)
        if derived:
            candidates.add(derived)
        candidates = {c for c in candidates if c in known_main}
        if len(candidates) == 1:
            to_fill.append((r["record_id"], next(iter(candidates)), batch))
        elif not candidates:
            skipped.append((r["record_id"], "批单号 %s 推导的主号在表内不存在" % batch))
        else:
            skipped.append((r["record_id"], "主号候选不唯一: %s" % sorted(candidates)))

    print("待补全: %d 条" % len(to_fill))
    for rid, main, batch in to_fill:
        print("   %s  保险单号=%s（依据批单号 %s）" % (rid, main, batch))
    if skipped:
        print("跳过 %d 条:" % len(skipped))
        for rid, why in skipped[:10]:
            print("   %s  %s" % (rid, why))

    if not args.apply:
        print("\n[dry-run] 未执行。加 --apply 执行。")
        return
    if not to_fill:
        print("无需补全。")
        return

    backup = {
        "table_id": INSURANCE_POLICY_TABLE,
        "created_at": __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "items": [{"record_id": rid, "policy_no": main, "batch_no": batch}
                  for rid, main, batch in to_fill],
    }
    with open(BACKUP_PATH, "w", encoding="utf-8") as f:
        json.dump(backup, f, ensure_ascii=False, indent=2)
    print("\n已备份 → %s" % BACKUP_PATH)

    client.batch_update(
        [{"record_id": rid, "fields": {POLICY_NO_FIELD: main}}
         for rid, main, _ in to_fill],
        table_id=INSURANCE_POLICY_TABLE,
    )
    print("已补全 %d 条" % len(to_fill))

    recs2 = client.list_records(INSURANCE_POLICY_TABLE, page_size=500)
    empty = [r for r in recs2
             if not str((r.get("fields") or {}).get(POLICY_NO_FIELD, "") or "").strip()]
    print("补全后「保险单号」为空: %d 条" % len(empty))


if __name__ == "__main__":
    main()
