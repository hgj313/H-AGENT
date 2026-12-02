# -*- coding: utf-8 -*-
"""工人保险清单 重复行**审计**工具（默认只报告，不删数据）

背景
----
「工人保险清单」里同一个人（同一证件号）出现多行，有两类成因：

1. **历史保单周期遗留** —— 每轮续期新增一行，旧行不删；
2. **并发写表竞态（2026-11-30 实测 83 组）** —— 常驻监听与批量导入两个进程
   各自基于旧快照判定「此人不存在」→ 同时建行。
   根因已由 `policy_analysis.file_lock` 的跨进程写锁修复。

⚠️ **2026-12-02 起，写入语义改为「纯新增，不替换」**
业务上明确要求「允许一个人有多个保险数据」（多保单批次 / 多次增减保 / 不同保单周期），
因此**同一人多行是正常业务形态，不再是脏数据**。

所以本工具的定位从「清理重复行」改为「**审计 + 按需人工确认后清理**」：

- 默认 **dry-run，只打印报告**（同一人多行是预期的）；
- 必须显式加 `--allow-merge` 才允许真正删除；
- 加了 `--allow-merge` 时的语义仍然是「保留起始时间最新的一行，其余合并后删除」，
  **这会破坏「一人多条」的业务形态**，执行前务必先用 dry-run 看清单。

保留策略（`--allow-merge` 时生效）
--------------------------------
1. **按证件号码分组**（证件号为空时退化为按姓名分组）。
   ⚠️ 不能只按「姓名|证件号」：AI 偶发把姓名误填成表头词
   （实测 `51011219850711091X` 有一行姓名写成「居民身份」），
   按复合键分组会漏掉这一组。

2. **保留「起始时间」最新的一行**为主行 —— 起始时间代表当前保单周期，
   最新的那条才是当前有效状态。其余行删除。

3. **合并**：主行缺失的字段用同组其它行补齐（仅限白名单字段，
   且「批单号」只在主保单号相同时才补）。
   → 避免「保留的这条刚好缺批单号/附件」的信息损失。

4. **修正误填姓名**：主行姓名疑似表头词（如「居民身份」）而同组有正常姓名时，
   用正常姓名覆盖。

5. **一致性校验**：若某组原本有「状态=正常」的行，而按规则保留的主行是
   「失效」，则该组不自动删除（标记 `conflict`），人工确认后再处理。

执行前自动备份被删行的完整内容到 `_backup_dedup_workers.json`。

用法::

    # 只看报告（默认，强烈建议先跑这个）
    python -m policy_analysis.dedup_workers

    # ⚠️ 真删（会破坏「一人多条」业务形态，需人工确认清单后使用）
    python -m policy_analysis.dedup_workers --allow-merge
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
    """挑主行：起始时间最新 → 新增时间最新 → 字段最全 → record_id 最大"""
    def sort_key(r):
        f = r.get("fields") or {}
        filled = sum(1 for k in f if _field_nonempty(f, k))
        return (
            _to_ms(f.get("起始时间")),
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


def main():
    ap = argparse.ArgumentParser(
        description="工人保险清单 同一人多行审计（默认只报告；--allow-merge 才真删）")
    ap.add_argument("--allow-merge", action="store_true",
                    help="⚠️ 允许真正合并删除（破坏「一人多条」业务形态，需人工确认清单）")
    args = ap.parse_args()

    from insurance_agent.infrastructure.feishu_bitable_client import load_client_from_config

    client = load_client_from_config(load_feishu_config())
    recs = client.list_records(WORKER_INSURANCE_TABLE, page_size=500)
    print("总记录数: %d" % len(recs))

    by_person = group_records(recs)
    multi = {k: v for k, v in by_person.items() if len(v) > 1}
    print("重复分组: %d 组，涉及 %d 条" % (len(multi), sum(len(v) for v in multi.values())))

    to_delete = []
    patches = []          # [(record_id, {字段: 值})]
    conflicts = []
    kept_summary = []

    for key, items in multi.items():
        keep = pick_keep(items)
        others = [r for r in items if r["record_id"] != keep["record_id"]]
        f_keep = keep.get("fields") or {}

        # 一致性校验：组内有「正常」但主行是「失效」→ 不自动删
        st_keep = str(f_keep.get("状态", "") or "")
        has_normal = any(str((r.get("fields") or {}).get("状态", "") or "") == "正常"
                         for r in items)
        if has_normal and st_keep != "正常":
            conflicts.append({
                "key": key,
                "keep": keep["record_id"],
                "keep_status": st_keep,
                "statuses": [str((r.get("fields") or {}).get("状态", "") or "") for r in items],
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

    print("\n（若执行 --allow-merge）将保留 %d 条，删除 %d 条" % (len(kept_summary), len(to_delete)))
    if conflicts:
        print("⚠️ 状态冲突需人工确认，跳过 %d 组:" % len(conflicts))
        for c in conflicts[:10]:
            print("   %s keep=%s(%s) statuses=%s" % (
                c["key"][1], c["keep"], c["keep_status"], c["statuses"]))

    print("\n--- 姓名修正 / 字段补齐（%d 条）---" % len(patches))
    for rid, patch in patches[:20]:
        print("   %s → %s" % (rid, {k: (v if k != "保险单" else "<附件>")
                                   for k, v in patch.items()}))

    print("\n--- 前 15 条待删除 ---")
    for r in to_delete[:15]:
        f = r["fields"]
        print("   %s  %s %s 状态=%r 起始=%r 保单=%r" % (
            r["record_id"], f.get("姓名"), f.get("证件号码"),
            f.get("状态"), f.get("起始时间"), f.get("保单号")))
    if len(to_delete) > 15:
        print("   ... 其余 %d 条" % (len(to_delete) - 15))

    if not args.allow_merge:
        print("\n[报告模式] 未做任何修改。")
        print("  · 2026-12-02 起写入语义为「纯新增」，同一人多行是**正常业务形态**"
              "（多保单批次 / 多次增减保 / 不同保单周期），默认不需要清理。")
        print("  · 若确认这些多行确属脏数据（如 2026-11-30 并发竞态残留），"
              "再执行：python -m policy_analysis.dedup_workers --allow-merge")
        return
    if conflicts:
        print("\n⚠️ 存在状态冲突组，已中止执行（先人工处理）。")
        return
    if not to_delete and not patches:
        print("无需处理。")
        return

    backup = {
        "table_id": WORKER_INSURANCE_TABLE,
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "deleted": [{"record_id": r["record_id"], "fields": r["fields"]} for r in to_delete],
        "patched": [{"record_id": rid, "fields": p} for rid, p in patches],
    }
    with open(BACKUP_PATH, "w", encoding="utf-8") as f:
        json.dump(backup, f, ensure_ascii=False, indent=2)
    print("\n已备份 %d 条删除 + %d 条修正 → %s"
          % (len(backup["deleted"]), len(backup["patched"]), BACKUP_PATH))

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
    print("\n清理后总记录数: %d，剩余重复分组: %d" % (len(recs2), len(dup2)))


if __name__ == "__main__":
    main()
