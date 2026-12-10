# -*- coding: utf-8 -*-
"""工人保险清单 —— 同一个人「续期重复」合并（保留最新一期，删除旧期行）

与 `dedup_workers.py` 的区别
---------------------------
`dedup_workers.py` 的口径是「**同一保单内**的去重，一人多保单各留一行，绝不跨保单删」。
本工具解决的是另一个问题（2026-12-10 用户提出）：

    同一个人换了新保单期次后，旧期那一行**没有被替换**，表里同时存在
    「旧期已失效」+「新期正常」两行，导致一人多条、统计口径错乱。

判定
----
1. 按 `姓名|证件号` 分组（证件号为空则仅姓名）
2. 每组保留一行：
   - 起止时间最晚
   - 起止相同 → 状态「正常」优先
   - 仍并列 → record_id 较大者（后创建）
3. **安全阀**：若待删行与保留行**期间重叠且两行都是「正常」**
   → 视为「一人两保」，跳过该组，只报告不删
4. **附件保护**：待删行带「保险单」附件而保留行没有 → 跳过该组（避免丢附件）

写操作默认 dry-run，加 `--apply` 才落库，并自动把被删行备份到
`_backup_merge_dup_<时间戳>.json`。
"""

import argparse
import json
import logging
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from .config import PROJECT_ROOT, WORKER_INSURANCE_TABLE, load_feishu_config

logger = logging.getLogger("merge_dup_persons")
TZ = timezone(timedelta(hours=8))


def _ms(v: Any) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _txt(v: Any) -> str:
    """飞书文本字段 → 纯字符串（兼容 [{text:...}] / {"value":[...]} / 裸值）"""
    if v is None:
        return ""
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        return "".join(_txt(x) for x in v).strip()
    if isinstance(v, dict):
        if "text" in v:
            return _txt(v.get("text"))
        if "value" in v:
            return _txt(v.get("value"))
        if "name" in v:
            return _txt(v.get("name"))
    return str(v).strip()


def _day(ms_val: Any) -> str:
    v = _ms(ms_val)
    if not v:
        return "-"
    try:
        return datetime.fromtimestamp(v / 1000, TZ).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return "-"


def _group_key(f: Dict[str, Any]) -> str:
    name = _txt(f.get("姓名"))
    id_no = _txt(f.get("证件号码"))
    if not name and not id_no:
        return ""
    return "%s|%s" % (name, id_no)


def _overlap(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    """两行保险期间是否重叠（缺日期视为不重叠）"""
    a_s, a_e = _ms(a.get("起始时间")), _ms(a.get("起止时间"))
    b_s, b_e = _ms(b.get("起始时间")), _ms(b.get("起止时间"))
    if not (a_s and a_e and b_s and b_e):
        return False
    return a_s <= b_e and b_s <= a_e


def build_plan(rows: List[Dict[str, Any]]) -> Tuple[List[dict], List[dict]]:
    """返回 (可执行计划, 跳过组)"""
    groups: Dict[str, List[Tuple[str, Dict[str, Any]]]] = defaultdict(list)
    for r in rows:
        f = r.get("fields") or {}
        key = _group_key(f)
        if key:
            groups[key].append((r.get("record_id"), f))

    plan: List[dict] = []
    skipped: List[dict] = []

    for key, items in groups.items():
        if len(items) < 2:
            continue

        def sort_key(it):
            rid, f = it
            return (_ms(f.get("起止时间")),
                    1 if _txt(f.get("状态")) == "正常" else 0,
                    rid or "")

        ordered = sorted(items, key=sort_key, reverse=True)
        keep_rid, keep_f = ordered[0]
        drop = ordered[1:]

        # 安全阀 1：一人两保（期间重叠且都正常）
        conflict = [rid for rid, f in drop
                    if _txt(f.get("状态")) == "正常"
                    and _txt(keep_f.get("状态")) == "正常"
                    and _overlap(f, keep_f)]
        if conflict:
            skipped.append({"key": key, "reason": "期间重叠且都正常（疑似一人两保）",
                            "keep": keep_rid, "drop": [r for r, _ in drop]})
            continue

        # 安全阀 2：待删行有附件而保留行没有
        loses_att = [rid for rid, f in drop
                     if f.get("保险单") and not keep_f.get("保险单")]
        if loses_att:
            skipped.append({"key": key, "reason": "待删行带附件、保留行无附件",
                            "keep": keep_rid, "drop": [r for r, _ in drop]})
            continue

        plan.append({
            "key": key,
            "keep": keep_rid,
            "keep_fields": keep_f,
            "fill": _fill_fields(keep_f, [f for _, f in drop]),
            "drop": [{"record_id": rid, "fields": f} for rid, f in drop],
        })

    return plan, skipped


# 允许从待删行回填的字段：只限「与保单期次无关」的人员属性。
# ⚠️ 保单号 / 批单号 / 状态 / 起止时间 / 保险公司 一律不回填 ——
#    那些正是新旧两期不同的地方，回填会造成张冠李戴。
FILLABLE = ("岗位名称", "出生日期", "所属公司", "证件类型")


def _fill_fields(keep: Dict[str, Any], drops: List[Dict[str, Any]]) -> Dict[str, Any]:
    """保留行缺失、而待删行有值的人员属性 → 用于回填"""
    out: Dict[str, Any] = {}
    for name in FILLABLE:
        if _txt(keep.get(name)):
            continue
        for f in drops:
            val = _txt(f.get(name))
            if val:
                out[name] = val
                break
    return out


def _dump_line(tag: str, rid: str, f: Dict[str, Any]) -> str:
    return ("   %s %s 保单=%s 起=%s 止=%s 状态=%s 附件=%s"
            % (tag, rid,
               _txt(f.get("保单号"))[:26] or "-",
               _day(f.get("起始时间")), _day(f.get("起止时间")),
               _txt(f.get("状态")) or "-",
               "有" if f.get("保险单") else "无"))


def main() -> int:
    ap = argparse.ArgumentParser(description="工人保险清单：同人续期重复合并（保留最新一期）")
    ap.add_argument("--apply", action="store_true", help="真正删除（默认 dry-run）")
    ap.add_argument("--limit", type=int, default=0, help="仅处理前 N 组（调试用）")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    from insurance_agent.infrastructure.feishu_bitable_client import load_client_from_config
    from .writer import WORKER_WRITE_LOCK
    from .file_lock import cross_process_lock

    client = load_client_from_config(load_feishu_config())
    rows = client.search_records(WORKER_INSURANCE_TABLE, page_size=500)
    logger.info("工人保险清单总行数：%d", len(rows))

    plan, skipped = build_plan(rows)
    if args.limit:
        plan = plan[:args.limit]

    total_drop = sum(len(p["drop"]) for p in plan)
    logger.info("重复组：%d 组，待删 %d 行；跳过 %d 组", len(plan), total_drop, len(skipped))

    for p in plan:
        print("【%s】" % p["key"])
        print(_dump_line("保留", p["keep"], p["keep_fields"]))
        if p["fill"]:
            print("   回填 %s" % json.dumps(p["fill"], ensure_ascii=False))
        for d in p["drop"]:
            print(_dump_line("删除", d["record_id"], d["fields"]))

    for s in skipped:
        print("⚠ 跳过【%s】%s  keep=%s drop=%s"
              % (s["key"], s["reason"], s["keep"], ",".join(s["drop"])))

    if not args.apply:
        print("\n[dry-run] 未写入任何数据。确认后加 --apply 执行。")
        return 0
    if not plan:
        print("\n无变更。")
        return 0

    # 备份（含被删行完整字段，便于回滚）
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    bp = os.path.join(PROJECT_ROOT, "_backup_merge_dup_%s.json" % ts)
    with open(bp, "w", encoding="utf-8") as f:
        json.dump({"at": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "table": WORKER_INSURANCE_TABLE,
                   "plan": [{"key": p["key"], "keep": p["keep"],
                             "fill": p["fill"], "drop": p["drop"]} for p in plan],
                   "skipped": skipped}, f, ensure_ascii=False, indent=2)
    logger.info("已备份 → %s", bp)

    drop_ids: List[str] = [d["record_id"] for p in plan for d in p["drop"]]
    fills = [{"record_id": p["keep"], "fields": p["fill"]}
             for p in plan if p["fill"]]
    deleted = 0
    with cross_process_lock(WORKER_WRITE_LOCK, timeout=600) as acquired:
        if not acquired:
            logger.error("未获取到「工人保险清单」写锁，终止（避免与监听争抢）")
            return 2

        # 1) 先回填保留行缺失的人员属性（删之前补，避免信息丢失）
        if fills:
            try:
                client.batch_update(fills, table_id=WORKER_INSURANCE_TABLE)
                logger.info("✅ 已回填 %d 行的人员属性", len(fills))
            except Exception as e:
                logger.exception("回填失败，为避免丢信息，本次不执行删除：%s", e)
                return 3

        # 2) 再删除旧期行
        for i in range(0, len(drop_ids), 200):
            chunk = drop_ids[i:i + 200]
            try:
                deleted += client.batch_delete(chunk, table_id=WORKER_INSURANCE_TABLE)
            except Exception as e:
                logger.exception("删除失败（第 %d 批）：%s", i // 200 + 1, e)
                return 3

    logger.info("✅ 已删除 %d 行", deleted)

    # 回读校验
    fresh = client.search_records(WORKER_INSURANCE_TABLE, page_size=500)
    keys = defaultdict(int)
    for r in fresh:
        k = _group_key(r.get("fields") or {})
        if k:
            keys[k] += 1
    still = {k: v for k, v in keys.items() if v > 1}
    logger.info("回读：总行数 %d，仍有多行的键 %d 个", len(fresh), len(still))
    for k, v in list(still.items())[:20]:
        print("   仍有 %d 行：%s" % (v, k))
    return 0


if __name__ == "__main__":
    sys.exit(main())
