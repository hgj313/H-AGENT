# -*- coding: utf-8 -*-
"""一次性补写「已到起期」但滞留在暂存队列的人员（离线补写工具）

背景（2026-12-12）
-----------------
保单人员入库有「起期闸门」：起期在未来的人先暂存到 policy_roster_pending.json，
到期由 policy_analysis.watcher 常驻进程每 30s 轮询补写。若 watcher 恰好未运行
（如 12-11 助手被停用、watchdog 退出），到期人员就会一直滞留、无人补写。

本工具在 watcher 缺位时做**一次性离线补写**，逻辑与 watcher._flush_due_rosters 一致：
  1. 读暂存队列，用 roster_gate.due_keys() 检出到期条目（today=今天）
  2. 逐条用 writer.write_persons(persons, info, gate=False) 写入飞书「工人保险清单」
     （gate=False：队列本身已判过期，不能再判一次否则会被重新暂存）
  3. 仅写入成功的条目才从队列移除，并落盘；失败条目保留，下轮可重试

⚠️ 安全
  - 默认 dry-run，只打印将要写什么，不碰飞书、不碰队列
  - --apply 才真正写入；写入前会把队列备份到 data/snapshots/
  - 写锁/批量失败（created=-1）视为失败，条目留在队列

用法::
    H-AGENT\\.venv\\Scripts\\python.exe tools/flush_due_roster.py            # 预演
    H-AGENT\\.venv\\Scripts\\python.exe tools/flush_due_roster.py --apply    # 执行
    H-AGENT\\.venv\\Scripts\\python.exe tools/flush_due_roster.py --apply --date 2026-12-12
"""

import argparse
import os
import shutil
import sys
from datetime import date, datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)


def _parse_day(s):
    return datetime.strptime(s, "%Y-%m-%d").date()


def main():
    ap = argparse.ArgumentParser(description="离线补写到期的暂存保单人员")
    ap.add_argument("--apply", action="store_true", help="真正写入（默认仅预演）")
    ap.add_argument("--date", default="", help="判定基准日 YYYY-MM-DD，默认今天")
    ap.add_argument("--policy", default="", help="只补写指定保单号（含主/批单号匹配）")
    args = ap.parse_args()

    from policy_analysis import roster_gate
    from policy_analysis.config import load_feishu_config
    from policy_analysis.writer import PolicyWriter
    from insurance_agent.infrastructure.feishu_bitable_client import load_client_from_config

    today = _parse_day(args.date) if args.date else date.today()
    pending = roster_gate.load_pending()
    if not pending:
        print("暂存队列为空，无需补写。")
        return

    due = roster_gate.due_keys(pending, today=today)
    if args.policy:
        due = [k for k in due
               if args.policy in str(
                   (pending.get(k) or {}).get("policy_number", ""))
               or args.policy in str(
                   (pending.get(k) or {}).get("batch_policy_number", ""))]

    print("基准日: %s | 暂存 %d 条 | 到期 %d 条 | 模式: %s" %
          (today, len(pending), len(due), "写入(APPLY)" if args.apply else "预演(DRY-RUN)"))
    print("=" * 78)
    if not due:
        print("无到期条目。")
        return

    total_persons = 0
    for k in due:
        e = pending.get(k) or {}
        persons = e.get("persons") or []
        total_persons += len(persons)
        pn = e.get("policy_number") or e.get("batch_policy_number") or "-"
        print("  起期=%-12s %2d人  保单=%s  key=%s" %
              (e.get("start_date", "-"), len(persons), pn, k[:44]))
        for p in persons:
            print("      - %s %s  %s~%s" %
                  (p.get("name", ""), p.get("id_number", ""),
                   p.get("start_date", ""), p.get("end_date", "")))
    print("=" * 78)
    print("合计到期 %d 条 / %d 人。" % (len(due), total_persons))

    if not args.apply:
        print("\n[DRY-RUN] 未写入飞书、未改动暂存队列。确认无误后加 --apply 执行。")
        return

    # 备份队列 → 构造 client → 逐条写入 → 成功才移出
    snap_dir = os.path.join(ROOT, "data", "snapshots")
    os.makedirs(snap_dir, exist_ok=True)
    bak = os.path.join(
        snap_dir, "policy_roster_pending.%s.bak.json" %
        datetime.now().strftime("%Y%m%d_%H%M%S"))
    shutil.copy2(roster_gate.PENDING_PATH, bak)
    print("已备份暂存队列 → %s" % bak)

    client = load_client_from_config(load_feishu_config())
    writer = PolicyWriter(client)

    ok_keys, failed_keys = [], []
    for k in due:
        e = pending.get(k) or {}
        persons = e.get("persons") or []
        info = e.get("policy_info") or {}
        if not persons:
            print("[跳过] %s 无人员数据" % k[:44])
            continue
        try:
            stat = writer.write_persons(persons, info, gate=False)
        except Exception as ex:
            print("[失败] %s 异常: %s" % (k[:44], ex))
            failed_keys.append(k)
            continue
        if stat.get("error") or stat.get("created") == -1 or stat.get("updated") == -1:
            print("[失败] %s: %s" % (k[:44], stat))
            failed_keys.append(k)
            continue
        print("[成功] %s 保单=%s → 新增%d 更新%d" %
              (k[:44], info.get("main_policy_number", "-"),
               stat.get("created", 0), stat.get("updated", 0)))
        ok_keys.append(k)

    if ok_keys:
        for k in ok_keys:
            pending.pop(k, None)
        roster_gate.save_pending(pending)
        print("已从暂存队列移除 %d 条成功补写条目。" % len(ok_keys))

    print("\n完成：成功 %d 条，失败 %d 条（失败条目保留在队列）。" %
          (len(ok_keys), len(failed_keys)))


if __name__ == "__main__":
    main()
