# -*- coding: utf-8 -*-
"""写回「人工核实的保单字段修正值」

背景（2026-12-08）
------------------
`reanalyze_pending.py` 能自动重跑 AI 提取，但有 13 条记录**人工核对 PDF 原件后
已得到确定值**，再跑一次 AI 反而可能把对的改错（扫描件 OCR 会丢位、
条款页会触发内容审核）。故把这批确定值固化为 `manual_fixes.json`，
由本工具直接写回「保险单」表。

覆盖的字段：保险单号 / 批单号 / 保单类型 / 起始时间 / 起止时间。

用法
----
    # 1. 试跑（只打印将要写入的内容，不改任何表）
    python -m policy_analysis.apply_manual_fixes

    # 2. 真写（自动备份原字段 → 写回 → 同步状态文件）
    python -m policy_analysis.apply_manual_fixes --apply

    # 3. 只处理指定记录
    python -m policy_analysis.apply_manual_fixes --record reczz28gtoWU6nXa --apply

安全措施
--------
* 默认 dry-run，不加 `--apply` 一律不写表
* 写入前自动备份原字段到 `_backup_manual_fixes_<ts>.json`
* 「保单类型」是**单选**字段，值必须是 `保单` / `批单`，否则跳过该条
* 日期字段必须转 13 位毫秒 int（飞书只接受这个格式）
* 写入后逐条回读校验
"""

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from .config import (  # noqa: E402
    BATCH_NO_FIELD,
    INSURANCE_POLICY_TABLE,
    POLICY_END_FIELD,
    POLICY_NO_FIELD,
    POLICY_START_FIELD,
    POLICY_TYPE_FIELD,
    PROJECT_ROOT,
)
from .policy_period import millis_to_date_str  # noqa: E402
from .writer import text_value, to_date_millis  # noqa: E402

logger = logging.getLogger("manual_fixes")

MANUAL_FIXES_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 "manual_fixes.json")

# 「保单类型」是单选字段，只允许这两个值
_VALID_TYPES = ("保单", "批单")

# 要写入的字段 → JSON 里的键
_FIELD_MAP = (
    (POLICY_NO_FIELD, "policy_number"),
    (BATCH_NO_FIELD, "batch_policy_number"),
    (POLICY_TYPE_FIELD, "policy_type"),
    (POLICY_START_FIELD, "start_date"),
    (POLICY_END_FIELD, "end_date"),
)


def _setup_logging(verbose: bool = True) -> None:
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = logging.FileHandler(os.path.join(PROJECT_ROOT, "manual_fixes.log"),
                             encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    logger.addHandler(sh)


def load_fixes(path: str = MANUAL_FIXES_PATH) -> tuple:
    """读取人工核实修正值

    Returns:
        (items, worker_items) —— 分别是「保险单」表和「工人保险清单」表的修正项
    """
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    items = data.get("items") or []
    worker_items = data.get("worker_items") or []
    logger.info("已加载人工修正值：保险单表 %d 条，工人表 %d 条（%s）",
                len(items), len(worker_items), path)
    return items, worker_items


def _build_fields(item: dict) -> tuple:
    """把一条修正值转成飞书字段 dict

    Returns:
        (fields, errors) —— errors 非空时该条应跳过
    """
    fields = {}
    errors = []

    ptype = str(item.get("policy_type", "") or "").strip()
    if ptype and ptype not in _VALID_TYPES:
        errors.append("保单类型非法: %r（只允许 %s）" % (ptype, "/".join(_VALID_TYPES)))
    else:
        if ptype:
            fields[POLICY_TYPE_FIELD] = ptype

    for field, key in ((POLICY_NO_FIELD, "policy_number"),
                       (BATCH_NO_FIELD, "batch_policy_number")):
        val = str(item.get(key, "") or "").strip()
        if val:
            fields[field] = val

    for field, key in ((POLICY_START_FIELD, "start_date"),
                       (POLICY_END_FIELD, "end_date")):
        val = str(item.get(key, "") or "").strip()
        if not val:
            continue
        ms = to_date_millis(val)
        if not ms:
            errors.append("%s 日期无法转换: %r" % (key, val))
            continue
        fields[field] = ms

    # 批单必须带批单号（单选字段的完整性约束）
    if fields.get(POLICY_TYPE_FIELD) == "批单" and not fields.get(BATCH_NO_FIELD):
        errors.append("保单类型=批单 但缺批单号")

    return fields, errors


def main():
    ap = argparse.ArgumentParser(description="写回人工核实的保单字段修正值")
    ap.add_argument("--record", action="append", default=[], help="只处理指定 record_id")
    ap.add_argument("--apply", action="store_true", help="真正写入（默认 dry-run）")
    ap.add_argument("--file", default=MANUAL_FIXES_PATH, help="修正值文件路径")
    args = ap.parse_args()

    _setup_logging()
    items, worker_items = load_fixes(args.file)
    if args.record:
        keep = set(args.record)
        items = [it for it in items if it.get("record_id") in keep]
        worker_items = [it for it in worker_items if it.get("record_id") in keep]
        if not items and not worker_items:
            print("没有匹配的记录")
            return

    from dotenv import load_dotenv
    load_dotenv(os.path.join(PROJECT_ROOT, "H-AGENT", ".env"))
    from insurance_agent.infrastructure.feishu_bitable_client import load_client_from_config
    from .config import load_feishu_config
    from .writer import _batch_with_fallback

    client = load_client_from_config(load_feishu_config())
    recs = {r["record_id"]: r for r in client.list_records(INSURANCE_POLICY_TABLE,
                                                          page_size=500)}

    # ---------- 备份 ----------
    backup = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "records": {}}
    for it in items:
        rec = recs.get(it["record_id"])
        if not rec:
            continue
        f = rec.get("fields") or {}
        backup["records"][it["record_id"]] = {
            POLICY_NO_FIELD: text_value(f.get(POLICY_NO_FIELD)),
            BATCH_NO_FIELD: text_value(f.get(BATCH_NO_FIELD)),
            POLICY_TYPE_FIELD: text_value(f.get(POLICY_TYPE_FIELD)),
            POLICY_START_FIELD: millis_to_date_str(f.get(POLICY_START_FIELD)),
            POLICY_END_FIELD: millis_to_date_str(f.get(POLICY_END_FIELD)),
        }

    # ---------- 逐条处理 ----------
    planned = []
    print("=" * 108)
    print("%-20s %-46s %s" % ("record_id", "附件", "变更"))
    print("-" * 108)
    for it in items:
        rid = it["record_id"]
        rec = recs.get(rid)
        if not rec:
            print("%-20s ⚠️ 记录不存在" % rid)
            continue

        fields, errors = _build_fields(it)
        if errors:
            print("%-20s ❌ 跳过：%s" % (rid, "; ".join(errors)))
            continue

        f = rec.get("fields") or {}
        before = {
            POLICY_NO_FIELD: text_value(f.get(POLICY_NO_FIELD)),
            BATCH_NO_FIELD: text_value(f.get(BATCH_NO_FIELD)),
            POLICY_TYPE_FIELD: text_value(f.get(POLICY_TYPE_FIELD)),
            POLICY_START_FIELD: millis_to_date_str(f.get(POLICY_START_FIELD)),
            POLICY_END_FIELD: millis_to_date_str(f.get(POLICY_END_FIELD)),
        }
        after = dict(before)
        for field, key in _FIELD_MAP:
            if field in fields:
                if field in (POLICY_START_FIELD, POLICY_END_FIELD):
                    after[field] = millis_to_date_str(fields[field])
                else:
                    after[field] = fields[field]

        changed = {k: (before.get(k), after.get(k)) for k in before
                   if (before.get(k) or "") != (after.get(k) or "")}
        atts = f.get("保单") or []
        name = atts[0].get("name", "") if atts else ""
        print("%-20s %-46s %s" % (rid, name[:46],
                                  ("  ".join("%s: %s→%s" % (k, v[0] or "-", v[1] or "-")
                                             for k, v in changed.items()) or "无变化")))
        if changed:
            planned.append((rid, fields, changed, it.get("note", "")))

    print("=" * 108)
    print("待写入 %d 条（共 %d 条）" % (len(planned), len(items)))

    # ---------- 工人保险清单 的修正项 ----------
    worker_planned = []
    if worker_items:
        from .config import WORKER_INSURANCE_TABLE
        wrows = {r["record_id"]: r for r in
                 client.search_records(WORKER_INSURANCE_TABLE,
                                       field_names=["姓名", "证件号码", "保单号",
                                                    "批单号", "保单类型"],
                                       page_size=500)}
        print("\n===== 「工人保险清单」修正项 =====")
        for it in worker_items:
            rid = it["record_id"]
            rec = wrows.get(rid)
            if not rec:
                print("%-20s ⚠️ 记录不存在" % rid)
                continue
            f = rec.get("fields") or {}
            wfields = {}
            if it.get("policy_number"):
                wfields["保单号"] = it["policy_number"]
            if it.get("batch_policy_number"):
                wfields["批单号"] = it["batch_policy_number"]
            if not wfields:
                print("%-20s 无需修改" % rid)
                continue
            changed = {}
            for k, v in wfields.items():
                old = text_value(f.get(k))
                if old != v:
                    changed[k] = (old, v)
            print("%-20s %-12s %s" % (rid, it.get("person", ""),
                                      ("  ".join("%s: %s→%s" % (k, v[0] or "-", v[1])
                                                 for k, v in changed.items()) or "无变化")))
            if changed:
                worker_planned.append((rid, wfields, changed, it.get("note", "")))

    if not args.apply:
        print("\n[dry-run] 未加 --apply，未写入任何数据。")
        for rid, _f, changed, note in planned:
            if note:
                print("  %s: %s" % (rid, note))
        for rid, _f, changed, note in worker_planned:
            if note:
                print("  [工人表] %s: %s" % (rid, note))
        return

    if not planned and not worker_planned:
        print("无变更，无需写入。")
        return

    # ---------- 备份落盘 ----------
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    bp = os.path.join(PROJECT_ROOT, "_backup_manual_fixes_%s.json" % ts)
    with open(bp, "w", encoding="utf-8") as f:
        json.dump(backup, f, ensure_ascii=False, indent=2)
    logger.info("已备份原字段 → %s", bp)
    print("已备份原字段 → %s" % bp)

    # ---------- 写入 ----------
    ok = 0
    fail = 0
    for rid, fields, changed, note in planned:
        try:
            _batch_with_fallback(
                client.batch_update,
                [{"record_id": rid, "fields": fields}],
                INSURANCE_POLICY_TABLE, "人工核实修正",
            )
            ok += 1
            print("  ✅ %s 已写入" % rid)
        except Exception as e:
            fail += 1
            print("  ❌ %s 写入失败: %s" % (rid, str(e)[:160]))
            logger.exception("写入 %s 失败", rid)

    # ---------- 工人表写入 ----------
    w_ok = w_fail = 0
    if worker_planned:
        from .config import WORKER_INSURANCE_TABLE
        print("\n----- 写入「工人保险清单」 -----")
        for rid, wfields, changed, note in worker_planned:
            try:
                _batch_with_fallback(
                    client.batch_update,
                    [{"record_id": rid, "fields": wfields}],
                    WORKER_INSURANCE_TABLE, "人工核实修正",
                )
                w_ok += 1
                print("  ✅ %s 已写入" % rid)
            except Exception as e:
                w_fail += 1
                print("  ❌ %s 写入失败: %s" % (rid, str(e)[:160]))
                logger.exception("写入工人表 %s 失败", rid)

    # ---------- 回读校验 ----------
    print("\n===== 回读校验 =====")
    fresh = {r["record_id"]: r for r in client.list_records(INSURANCE_POLICY_TABLE,
                                                             page_size=500)}
    all_ok = True
    for rid, fields, changed, note in planned:
        rec = fresh.get(rid)
        if not rec:
            print("  ❌ %s 回读不到" % rid)
            all_ok = False
            continue
        f = rec.get("fields") or {}
        now = {
            POLICY_NO_FIELD: text_value(f.get(POLICY_NO_FIELD)),
            BATCH_NO_FIELD: text_value(f.get(BATCH_NO_FIELD)),
            POLICY_TYPE_FIELD: text_value(f.get(POLICY_TYPE_FIELD)),
            POLICY_START_FIELD: millis_to_date_str(f.get(POLICY_START_FIELD)),
            POLICY_END_FIELD: millis_to_date_str(f.get(POLICY_END_FIELD)),
        }
        bad = [k for k, v in fields.items()
               if k in (POLICY_START_FIELD, POLICY_END_FIELD)
               and now.get(k) != millis_to_date_str(v)]
        bad += [k for k, v in fields.items()
                if k not in (POLICY_START_FIELD, POLICY_END_FIELD)
                and now.get(k) != v]
        if bad:
            all_ok = False
            print("  ❌ %s 校验不通过: %s" % (rid, bad))
        else:
            print("  ✅ %s  %s / %s / %s | %s ~ %s" % (
                rid, now[POLICY_NO_FIELD], now[BATCH_NO_FIELD] or "-",
                now[POLICY_TYPE_FIELD], now[POLICY_START_FIELD], now[POLICY_END_FIELD]))

    if worker_planned:
        from .config import WORKER_INSURANCE_TABLE
        wfresh = {r["record_id"]: r for r in
                  client.search_records(WORKER_INSURANCE_TABLE,
                                        field_names=["姓名", "证件号码", "保单号",
                                                     "批单号"],
                                        page_size=500)}
        for rid, wfields, changed, note in worker_planned:
            rec = wfresh.get(rid)
            if not rec:
                print("  ❌ [工人表] %s 回读不到" % rid)
                all_ok = False
                continue
            f = rec.get("fields") or {}
            bad = [k for k, v in wfields.items() if text_value(f.get(k)) != v]
            if bad:
                all_ok = False
                print("  ❌ [工人表] %s 校验不通过: %s" % (rid, bad))
            else:
                print("  ✅ [工人表] %s %s | 单号 %s | 批单 %s" % (
                    rid, text_value(f.get("姓名")),
                    text_value(f.get("保单号")), text_value(f.get("批单号"))))

    print("\n写入成功：保险单表 %d 条（失败 %d），工人表 %d 条（失败 %d），校验%s" %
          (ok, fail, w_ok, w_fail, "全部通过" if all_ok else "有不通过项"))
    print("备份: %s" % bp)


if __name__ == "__main__":
    main()
