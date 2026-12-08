# -*- coding: utf-8 -*-
"""一次性数据修复：工人保险清单 2 条真实异常（2026-12-08 体检 + PDF 核对）

⚠️ 已被排除的两类「假异常」（**不改数据**，改的是审计口径，见 audit_workers.py）
-----------------------------------------------------------------------------
1. 起=止 的 10 条 —— 不是倒挂：
   · 大地 `PEIC26310921000000044931` 7 条：PDF 明写「保险期间：2026-12-04 日零时起
     2026-12-04 日二十四时止」→ 单日保单
   · 严四向 / 韩学豪 / 杨廷林 3 条：批单原文是「换出严四向」「减少人员明细：韩学豪」
     → 减保人员自生效日零时退出，当天终止，状态=失效 正确。
     （若把止期改成主保单止期，会把已退保的人算成在保 → 危险）
2. 同名不同证件号 18 组 —— 用掩码可见的「前6+后4」比对，全部是重名不同人。
   例：王伟 `500223198603237059` / `512323198311187415` 在同一份华安保单里
   分别是序号 20 和 84，确实是两个人。

真实要改的 2 条
---------------
| record_id        | 姓名   | 问题 | 处理 |
|------------------|--------|------|------|
| reczz28fjZ691Hfc | 李光亮 | 保单号/批单号为空 | 回填 6130104121920260000000162 / …-019 |
| reczz28gcHzJxgoM | 李崇卿 | 证件号位差重复行（1977 ≠ PDF 的 1967） | 删除该行，并把岗位/公司名合并到保留行 |
| reczz28gwBA9V8i5 | 李崇卿 | 正确行（1967），缺岗位名称 | 补岗位 + 规范公司名 |

依据
----
- 李光亮：「保险单」表全表附件名唯一命中 `筑起·李光亮.pdf`（recvvIV1zNQtWr）
- 李崇卿：太保保单 PDF 正文「17 李崇卿 身份证 362331196709281316 砌筑、砌砖工-6类
  2026-12-04 ~ 2027-01-04」→ 1967 正确，1977 是 AI 位差

安全措施：写锁 + 备份到 `_backup_fix_worker_anomalies.json` + 默认 dry-run

用法::

    python -m policy_analysis.fix_worker_anomalies            # 预览
    python -m policy_analysis.fix_worker_anomalies --apply    # 执行
"""

import argparse
import datetime
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from .config import WORKER_INSURANCE_TABLE, load_feishu_config  # noqa: E402
from .file_lock import cross_process_lock  # noqa: E402
from .worker_status import _text, to_ms  # noqa: E402
from .writer import WORKER_WRITE_LOCK  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKUP = os.path.join(REPO, "_backup_fix_worker_anomalies.json")

UPDATES = {
    # 李光亮：补保单号 / 批单号
    "reczz28fjZ691Hfc": {
        "why": "保单号/批单号为空 → 依据「保险单」表附件 筑起·李光亮.pdf 唯一命中回填",
        "fields": {
            "保单号": "6130104121920260000000162",
            "批单号": "6130104121920260000000162-019",
        },
    },
    # 李崇卿：保留行补岗位 + 规范公司名
    "reczz28gwBA9V8i5": {
        "why": "证件号 1967 正确（PDF 核对），补岗位名称 + 规范保险公司名",
        "fields": {
            "岗位名称": "砌筑、砌砖工-6类",
            "保险公司": "中国太平洋财产保险股份有限公司",
        },
    },
}

DELETES = {
    # 李崇卿：证件号位差重复行（1977 ≠ PDF 1967），同保单同期间
    "reczz28gcHzJxgoM": "证件号 362331197709281316 与 PDF 的 …1967… 不符，属重复行",
}


def _fmt_ms(ms):
    if not ms:
        return ""
    return datetime.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d")


def _snapshot(f):
    return {
        "姓名": _text(f.get("姓名")),
        "证件号码": _text(f.get("证件号码")),
        "保单号": _text(f.get("保单号")),
        "批单号": _text(f.get("批单号")),
        "起始时间": _fmt_ms(to_ms(f.get("起始时间"))),
        "起止时间": _fmt_ms(to_ms(f.get("起止时间"))),
        "状态": _text(f.get("状态")),
        "岗位名称": _text(f.get("岗位名称")),
        "保险公司": _text(f.get("保险公司")),
    }


def main():
    ap = argparse.ArgumentParser(description="修复工人保险清单 2 条真实异常")
    ap.add_argument("--apply", action="store_true", help="真写（默认 dry-run）")
    args = ap.parse_args()

    from insurance_agent.infrastructure.feishu_bitable_client import load_client_from_config
    client = load_client_from_config(load_feishu_config())

    recs = client.list_records(WORKER_INSURANCE_TABLE, page_size=500)
    by_id = {r.get("record_id"): (r.get("fields") or {}) for r in recs}

    updates, deletes, missing = [], [], []
    for rid, spec in UPDATES.items():
        f = by_id.get(rid)
        if f is None:
            missing.append(rid)
            continue
        updates.append({"record_id": rid, "before": _snapshot(f),
                        "fields": spec["fields"], "why": spec["why"]})
    for rid, why in DELETES.items():
        f = by_id.get(rid)
        if f is None:
            missing.append(rid)
            continue
        deletes.append({"record_id": rid, "before": _snapshot(f), "why": why})

    print("=" * 74)
    print("【更新 %d 行】" % len(updates))
    for t in updates:
        b = t["before"]
        print("  %s %s(%s)" % (t["record_id"], b["姓名"], b["证件号码"]))
        print("     现状: 保单=%s 批单=%s 岗位=%s 公司=%s"
              % (b["保单号"] or "(空)", b["批单号"] or "(空)",
                 b["岗位名称"] or "(空)", b["保险公司"] or "(空)"))
        print("     修复: %s → %s" % (t["why"], json.dumps(t["fields"], ensure_ascii=False)))
    print("【删除 %d 行】" % len(deletes))
    for t in deletes:
        b = t["before"]
        print("  %s %s(%s) %s~%s %s" % (t["record_id"], b["姓名"], b["证件号码"],
                                        b["起始时间"], b["起止时间"], b["状态"]))
        print("     原因: %s" % t["why"])
    if missing:
        print("!! 找不到记录: %s" % missing)
    print("=" * 74)

    if not args.apply:
        print("dry-run：未写入。加 --apply 执行。")
        return 0

    with cross_process_lock(WORKER_WRITE_LOCK, timeout=600.0) as acquired:
        if not acquired:
            print("❌ 未拿到「工人保险清单」写锁（监听正在写），已中止。")
            return 1
        with open(BACKUP, "w", encoding="utf-8") as fh:
            json.dump({"updates": updates, "deletes": deletes}, fh,
                      ensure_ascii=False, indent=2)
        print("备份原行 → %s" % BACKUP)

        if updates:
            client.batch_update(
                [{"record_id": t["record_id"], "fields": t["fields"]} for t in updates],
                table_id=WORKER_INSURANCE_TABLE)
            print("✅ 更新 %d 行" % len(updates))
        if deletes:
            # ⚠️ batch_delete 传 record_id 字符串数组；传对象数组报 9499
            client.batch_delete([t["record_id"] for t in deletes],
                                table_id=WORKER_INSURANCE_TABLE)
            print("✅ 删除 %d 行" % len(deletes))

    # 回读校验
    recs2 = client.list_records(WORKER_INSURANCE_TABLE, page_size=500)
    by2 = {r.get("record_id"): (r.get("fields") or {}) for r in recs2}
    print("-" * 74)
    ok = True
    for t in updates:
        f = by2.get(t["record_id"], {})
        b = t["before"]
        for k, v in t["fields"].items():
            got = _text(f.get(k))
            mark = "✅" if got == v else "❌"
            if got != v:
                ok = False
            print("  %s %s.%s = %s %s" % (mark, b["姓名"], k, got or "(空)",
                                          "" if got == v else "（期望 %s）" % v))
    for t in deletes:
        gone = t["record_id"] not in by2
        ok = ok and gone
        print("  %s %s 重复行已删除" % ("✅" if gone else "❌", t["before"]["姓名"]))

    # 全局复核：李崇卿应只剩 1 行
    lcq = [r.get("fields") or {} for r in recs2
           if _text((r.get("fields") or {}).get("姓名")) == "李崇卿"]
    print("  李崇卿 剩余行数：%d（期望 1）%s" % (len(lcq), "✅" if len(lcq) == 1 else "❌"))
    ok = ok and len(lcq) == 1
    print("=" * 74)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
