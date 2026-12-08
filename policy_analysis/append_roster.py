# -*- coding: utf-8 -*-
"""按保单追加人员到「工人保险清单」（不动同一人其它保单的历史行）

背景（2026-12-08）
------------------
`writer.write_persons` 的口径是「姓名+证件号命中 → `batch_update` 替换该人
**全部**历史行」。这个口径对「同一人续保到新保单」是对的，但对
「一个人同时存在于多张保单」是**错的** —— 会把旧保单的行覆盖成新保单，
导致旧保单的人员记录凭空消失。

实测（本批）：
    张平修 512301197304096897
      旧行：ASHH07037126FT000M27（主保单，2026-10-28~2026-11-28，失效）
      新单：ASHH07037126FN006582 / BSHH01137126QA18PZMA（2026-07-28~2026-10-28）
    → 用 write_persons 会把旧行覆盖掉。

本工具按「**保单号 + 批单号 + 姓名 + 证件号**」四元组判定：
* 四元组已存在 → 更新那一行
* 不存在 → **新增**一行（保留该人在其它保单的历史行）

用法
----
    # 试跑
    python -m policy_analysis.append_roster --file persons.json

    # 真写
    python -m policy_analysis.append_roster --file persons.json --apply
"""

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from .config import PROJECT_ROOT, WORKER_INSURANCE_TABLE, load_feishu_config  # noqa: E402
from .file_lock import cross_process_lock  # noqa: E402
from .writer import WORKER_WRITE_LOCK, to_date_millis  # noqa: E402

logger = logging.getLogger("append_roster")


def _setup_logging() -> None:
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = logging.FileHandler(os.path.join(PROJECT_ROOT, "append_roster.log"),
                             encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    logger.addHandler(sh)


def _key(policy_no: str, batch_no: str, name: str, id_no: str) -> str:
    """四元组键：保单号 + 批单号 + 姓名 + 证件号"""
    return "%s|%s|%s|%s" % (policy_no or "", batch_no or "",
                            (name or "").strip(), (id_no or "").strip())


def build_fields(p: dict, policy: dict) -> dict:
    """构造飞书人员字段（与 writer._build_person_fields 口径一致）"""
    f = {}
    if p.get("name"):
        f["姓名"] = p["name"]
    if p.get("id_number"):
        f["证件号码"] = p["id_number"]
    if policy.get("policy_number"):
        f["保单号"] = policy["policy_number"]
    if policy.get("batch_policy_number"):
        f["批单号"] = policy["batch_policy_number"]
    f["保单类型"] = policy.get("policy_type") or "主保单"
    if policy.get("start_date"):
        ms = to_date_millis(policy["start_date"])
        if ms:
            f["起始时间"] = ms
    if policy.get("end_date"):
        ms = to_date_millis(policy["end_date"])
        if ms:
            f["起止时间"] = ms
    if p.get("job_title"):
        f["岗位名称"] = p["job_title"]
    if p.get("company"):
        f["所属公司"] = p["company"]
    f["状态"] = "正常"
    return f


def main():
    ap = argparse.ArgumentParser(description="按保单追加人员到工人保险清单")
    ap.add_argument("--file", required=True, help="人员 JSON 文件")
    ap.add_argument("--apply", action="store_true", help="真正写入（默认 dry-run）")
    args = ap.parse_args()

    _setup_logging()

    with open(args.file, "r", encoding="utf-8") as f:
        data = json.load(f)
    policies = data.get("policies") or []
    if not policies:
        print("文件里没有 policies")
        return

    from dotenv import load_dotenv
    load_dotenv(os.path.join(PROJECT_ROOT, "H-AGENT", ".env"))
    from insurance_agent.infrastructure.feishu_bitable_client import load_client_from_config
    from .writer import _batch_with_fallback, text_value

    client = load_client_from_config(load_feishu_config())

    # 拉全表，建四元组索引
    print("拉取「工人保险清单」全表 …")
    rows = client.search_records(
        WORKER_INSURANCE_TABLE,
        field_names=["姓名", "证件号码", "保单号", "批单号"],
        page_size=500)
    existing = {}
    for r in rows:
        f = r.get("fields") or {}
        k = _key(text_value(f.get("保单号")), text_value(f.get("批单号")),
                 text_value(f.get("姓名")), text_value(f.get("证件号码")))
        existing.setdefault(k, []).append(r["record_id"])
    print("现有行 %d 条，四元组键 %d 个" % (len(rows), len(existing)))

    to_create = []
    to_update = []
    for pol in policies:
        pn = pol.get("policy_number", "")
        bn = pol.get("batch_policy_number", "")
        print("\n=== 保单 %s / %s （%d 人）===" % (pn, bn or "-", len(pol.get("persons") or [])))
        for p in pol.get("persons") or []:
            k = _key(pn, bn, p.get("name", ""), p.get("id_number", ""))
            f = build_fields(p, pol)
            if k in existing:
                for rid in existing[k]:
                    to_update.append({"record_id": rid, "fields": f})
                print("  ↻ 更新 %-10s %-20s %s" % (p.get("name", ""),
                                                  p.get("id_number", ""),
                                                  existing[k][0]))
            else:
                to_create.append(f)
                print("  + 新增 %-10s %-20s %s" % (p.get("name", ""),
                                                  p.get("id_number", ""),
                                                  p.get("job_title", "")[:20]))

    print("\n" + "=" * 70)
    print("新增 %d 行，更新 %d 行" % (len(to_create), len(to_update)))

    if not args.apply:
        print("[dry-run] 未加 --apply，未写入任何数据。")
        return

    if not to_create and not to_update:
        print("无变更。")
        return

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    bp = os.path.join(PROJECT_ROOT, "_backup_append_roster_%s.json" % ts)
    with open(bp, "w", encoding="utf-8") as f:
        json.dump({"at": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "create": to_create, "update": to_update},
                  f, ensure_ascii=False, indent=2)
    print("已备份 → %s" % bp)

    with cross_process_lock(WORKER_WRITE_LOCK, timeout=1800) as acquired:
        if not acquired:
            print("❌ 未获取到写锁，终止写入")
            return
        if to_update:
            try:
                _batch_with_fallback(client.batch_update, to_update,
                                     WORKER_INSURANCE_TABLE, "按保单追加人员")
                print("✅ 更新 %d 行" % len(to_update))
            except Exception as e:
                print("❌ 更新失败: %s" % str(e)[:200])
        if to_create:
            try:
                # ⚠️ batch_create 要求 [{"fields": {...}}] 包装，
                #    直接传裸 fields 会报 99992402 field validation failed
                payload = [{"fields": f} for f in to_create]
                _batch_with_fallback(client.batch_create, payload,
                                     WORKER_INSURANCE_TABLE, "按保单追加人员")
                print("✅ 新增 %d 行" % len(to_create))
            except Exception as e:
                print("❌ 新增失败: %s" % str(e)[:200])

    # 回读校验
    fresh = client.search_records(
        WORKER_INSURANCE_TABLE,
        field_names=["姓名", "证件号码", "保单号", "批单号"],
        page_size=500)
    fkeys = set()
    for r in fresh:
        f = r.get("fields") or {}
        fkeys.add(_key(text_value(f.get("保单号")), text_value(f.get("批单号")),
                       text_value(f.get("姓名")), text_value(f.get("证件号码"))))
    bad = 0
    for pol in policies:
        pn = pol.get("policy_number", "")
        bn = pol.get("batch_policy_number", "")
        for p in pol.get("persons") or []:
            k = _key(pn, bn, p.get("name", ""), p.get("id_number", ""))
            if k not in fkeys:
                print("  ❌ 校验不通过: %s %s" % (p.get("name", ""), p.get("id_number", "")))
                bad += 1
    print("\n回读校验：%s（不符 %d 条）" %
          ("全部通过" if bad == 0 else "有不符", bad))
    print("工人表现有行数: %d" % len(fresh))


if __name__ == "__main__":
    main()
