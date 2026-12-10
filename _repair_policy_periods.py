# -*- coding: utf-8 -*-
"""回填「保险单」表缺失的 保单类型 / 起始时间 / 起止时间

背景（2026-12-11 用户反馈）
--------------------------
「保险单」表里有 23 行**只落了保单号**，类型、起始、起止全空。这些行没走过
完整的分析流程（不是本机 watcher 写的，也不是批量导入写的），结果就是：

  判期读到空值 → 旧闸门「空值即放行」→ 人员提前进了「工人保险清单」
  （实测 12.13 / 12.15 起期的 7 人 12-09 就已入库）

闸门已在 12-11 改成「三级来源全空则暂存」，但**表里的空行还留着** ——
空期间会让判期多绕一圈（走主保单解析），也影响人工核对，所以补一个回填工具。

回填口径（只补空，不覆盖已有值）
------------------------------
1. 保单类型：空 → 有批单号则「批单」，否则「保单」
2. 起始/起止：空 → `PolicyPeriodResolver.resolve(主保单号, 批单号)`
   批单走主保单期间（批单 PDF 本身没有期间）；主保单号缺失时由批单号推导
3. 三级来源（保险单表 / 本地库 / 工人清单）都取不到 → 跳过并列入报告，
   需人工核对或重新分析原 PDF

用法::

    .venv/Scripts/python.exe _repair_policy_periods.py            # dry-run（默认）
    .venv/Scripts/python.exe _repair_policy_periods.py --apply    # 真正回写
"""

import argparse
import os
import sys
import time
from typing import Any, Dict, List

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dotenv import load_dotenv                       # noqa: E402
from insurance_agent.infrastructure.feishu_bitable_client import (  # noqa: E402
    load_client_from_config,
)
from policy_analysis.config import (                  # noqa: E402
    INSURANCE_POLICY_TABLE,
    POLICY_NO_FIELD,
    BATCH_NO_FIELD,
    POLICY_TYPE_FIELD,
    POLICY_START_FIELD,
    POLICY_END_FIELD,
    POLICY_TYPE_OPTION_MAIN,
    POLICY_TYPE_OPTION_BATCH,
    load_feishu_config,
)
from policy_analysis.policy_period import PolicyPeriodResolver, millis_to_date_str  # noqa: E402
from policy_analysis.writer import text_value, to_date_millis, _batch_with_fallback  # noqa: E402


def _client():
    return load_client_from_config(load_feishu_config())


def scan(client) -> List[Dict[str, Any]]:
    """找出类型/期间有缺失的行"""
    recs = client.list_records(INSURANCE_POLICY_TABLE, page_size=100)
    out = []
    for r in recs:
        f = r.get("fields") or {}
        main = text_value(f.get(POLICY_NO_FIELD)).strip()
        batch = text_value(f.get(BATCH_NO_FIELD)).strip()
        ptype = text_value(f.get(POLICY_TYPE_FIELD)).strip()
        start = millis_to_date_str(f.get(POLICY_START_FIELD))
        end = millis_to_date_str(f.get(POLICY_END_FIELD))
        missing = []
        if not ptype:
            missing.append("保单类型")
        if not start:
            missing.append("起始时间")
        if not end:
            missing.append("起止时间")
        if not missing:
            continue
        out.append({
            "record_id": r.get("record_id"),
            "main": main, "batch": batch, "type": ptype,
            "start": start, "end": end, "missing": missing,
        })
    return out


def plan(rows: List[Dict[str, Any]], resolver: PolicyPeriodResolver) -> Dict[str, Any]:
    """给每个缺失行给出回填方案"""
    fill: List[Dict[str, Any]] = []
    unresolved: List[Dict[str, Any]] = []
    no_number: List[Dict[str, Any]] = []

    for row in rows:
        if not row["main"] and not row["batch"]:
            no_number.append(row)          # 连保单号都没有 → 只能重新分析 PDF
            continue

        fields: Dict[str, Any] = {}
        if "保单类型" in row["missing"]:
            fields[POLICY_TYPE_FIELD] = (
                POLICY_TYPE_OPTION_BATCH if row["batch"] else POLICY_TYPE_OPTION_MAIN)

        period = resolver.resolve(row["main"], row["batch"])
        if "起始时间" in row["missing"] and period.start_date:
            fields[POLICY_START_FIELD] = to_date_millis(period.start_date)
        if "起止时间" in row["missing"] and period.end_date:
            fields[POLICY_END_FIELD] = to_date_millis(period.end_date)

        item = dict(row)
        item["fields"] = fields
        item["period"] = period.as_dict()
        if not period.found:
            unresolved.append(item)
        elif fields:
            fill.append(item)

    return {"fill": fill, "unresolved": unresolved, "no_number": no_number}


def main():
    ap = argparse.ArgumentParser(description="回填保险单表缺失的类型/期间")
    ap.add_argument("--apply", action="store_true", help="真正写回飞书（默认 dry-run）")
    args = ap.parse_args()

    client = _client()
    rows = scan(client)
    print("「保险单」表类型/期间缺失行：%d" % len(rows))

    resolver = PolicyPeriodResolver(client=client)
    p = plan(rows, resolver)

    print("\n可回填 %d 行，期间解析不出 %d 行，无保单号 %d 行"
          % (len(p["fill"]), len(p["unresolved"]), len(p["no_number"])))

    print("\n--- 可回填明细 ---")
    for it in p["fill"]:
        print("  %s | 主=%s 批=%s | 期间 %s~%s（%s）| 回写 %s"
              % (it["record_id"], it["main"] or "-", it["batch"] or "-",
                 it["period"]["start_date"] or "-", it["period"]["end_date"] or "-",
                 it["period"]["source"] or "-", ",".join(sorted(it["fields"].keys()))))

    if p["unresolved"]:
        print("\n--- 期间仍解析不出（需人工核对/重新分析 PDF） ---")
        for it in p["unresolved"]:
            print("  %s | 主=%s 批=%s | 缺 %s"
                  % (it["record_id"], it["main"] or "-", it["batch"] or "-",
                     ",".join(it["missing"])))

    if p["no_number"]:
        print("\n--- 连保单号都没有（只能重新分析原 PDF） ---")
        for it in p["no_number"]:
            print("  %s | 缺 %s" % (it["record_id"], ",".join(it["missing"])))

    if not args.apply:
        print("\n[DRY-RUN] 未写入任何数据；加 --apply 执行回写")
        return

    ok = fail = 0
    for it in p["fill"]:
        rec = {"record_id": it["record_id"], "fields": it["fields"]}
        try:
            _batch_with_fallback(client.batch_update, [rec],
                                 INSURANCE_POLICY_TABLE, "回填保险单期间")
            ok += 1
            print("  ✓ %s → %s" % (it["record_id"], it["fields"]))
        except Exception as e:
            fail += 1
            print("  ✗ %s: %s" % (it["record_id"], e))
        time.sleep(0.2)                     # 轻微限速，避免触发频率限制
    print("\n回填完成：成功 %d，失败 %d" % (ok, fail))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
    main()
