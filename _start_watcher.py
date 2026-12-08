# -*- coding: utf-8 -*-
"""启动保单分析监听（可在 cmd / 资源管理器中双击调用）

为什么需要它：直接 `start pythonw xxx` 启动后窗口一闪就关，成功失败都看不出来
（2026-12-08 实测：双击后进程 3 秒就没了，用户完全无法判断）。

本脚本做三件事：
1. 已有存活实例 → 直接告知 PID，不再起第二份
2. 没有 → 以 DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB 启动，
   脱离父进程的作业对象（Job），关掉启动它的窗口不会连带杀死监听
3. 等 15 秒复查锁文件 + 日志时间，明确打印 ✅/❌
"""

import os
import subprocess
import sys
import time

REPO = os.path.dirname(os.path.abspath(__file__))
PYW = os.path.join(REPO, "H-AGENT", ".venv", "Scripts", "pythonw.exe")
LOCK = os.path.join(REPO, ".policy_analysis_watchdog.lock")
WATCHER_LOG = os.path.join(REPO, "policy_analysis.log")
WD_LOG = os.path.join(REPO, "policy_analysis_watchdog.log")

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def pid_alive(pid):
    if not pid:
        return False
    try:
        r = subprocess.run(
            ["tasklist", "/FI", "PID eq %d" % pid, "/NH", "/FO", "CSV"],
            capture_output=True, timeout=15,
        )
        return ('"%d"' % pid) in (r.stdout or b"").decode("gb18030", "replace")
    except Exception:
        return False


def read_lock():
    try:
        return int(open(LOCK, encoding="utf-8").read().strip())
    except Exception:
        return 0


def kill_tree(pid):
    """杀掉 pid 及其全部子进程（/T 递归）。同用户进程无需提权。"""
    if not pid:
        return True
    try:
        r = subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)],
                           capture_output=True, timeout=30)
        out = (r.stdout + r.stderr).decode("gb18030", "replace")
        ok = r.returncode == 0 or "没有找到" in out or "not found" in out.lower()
        print("   停止旧进程 %d：%s" % (pid, "成功" if ok else out.strip()[:120]))
        return ok
    except Exception as e:
        print("   停止旧进程 %d 失败：%s" % (pid, e))
        return False


def main():
    restart = "--restart" in sys.argv
    old = read_lock()

    if pid_alive(old) and not restart:
        print("ℹ️  监听已在运行，watchdog PID %d，未重复启动。" % old)
        print("    如需重启，请运行「重启保单分析监听(双击运行).bat」")
        return 0

    killed_pid = 0
    if pid_alive(old) and restart:
        print("重启：先停止旧实例 ...")
        if not kill_tree(old):
            print("⚠️  旧实例杀不掉（可能仍是 SYSTEM 身份）。请右键「以管理员身份运行」本脚本。")
            return 4
        killed_pid = old
        # /T 有时滞后：taskkill 返回后进程仍处于 dying 状态，OpenProcess 还能拿到句柄，
        # 新实例会误判「已有实例存活」而自杀（2026-12-08 实测：锁残留旧 PID，重启后一个都不剩）
        gone = False
        for _ in range(30):          # 最长 18 秒
            time.sleep(0.6)
            if not pid_alive(old):
                gone = True
                break
        if not gone:
            print("❌ 旧实例 %d 仍在运行，放弃重启。" % old)
            return 4
        # 旧进程已彻底消失 → 必须清掉残留锁，否则新实例启动时读到旧 PID 会直接退出
        try:
            if os.path.exists(LOCK):
                os.remove(LOCK)
                print("   已清理残留锁文件。")
        except OSError as e:
            print("   （清理锁文件失败：%s，继续尝试启动）" % e)
        old = 0
        print("   旧实例已停止。")

    if not os.path.exists(PYW):
        print("❌ 找不到解释器：%s" % PYW)
        return 1

    flags_list = [DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB,
                  DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP]
    pid = 0
    for flags in flags_list:
        try:
            p = subprocess.Popen(
                [PYW, "policy_analysis_watchdog.py"],
                cwd=REPO, creationflags=flags, close_fds=True,
            )
            pid = p.pid
            break
        except OSError as e:
            print("   （flags 0x%X 启动失败：%s，换一种方式）" % (flags, e))
    if not pid:
        print("❌ 进程创建失败。请用管理员身份运行：")
        print('   "%s" "%s"' % (PYW, os.path.join(REPO, "policy_analysis_watchdog.py")))
        return 1

    print("启动中，等待自检（最长 15 秒）...")
    t0 = time.time()
    ok = False
    new_pid = 0
    while time.time() - t0 < 15:
        time.sleep(1)
        new_pid = read_lock()
        if new_pid and new_pid != old and new_pid != killed_pid and pid_alive(new_pid):
            ok = True
            break

    if not ok:
        print("❌ 启动后 15 秒内未拿到有效锁（锁 PID=%s）。请看日志：%s" % (new_pid or "空", WD_LOG))
        return 2

    # 再等一轮轮询，确认真的在干活而不是起来就死
    time.sleep(20)
    if not pid_alive(new_pid):
        print("❌ watchdog PID %d 在 20 秒内退出了，请看日志：%s" % (new_pid, WD_LOG))
        return 3

    age = time.time() - os.path.getmtime(WATCHER_LOG) if os.path.exists(WATCHER_LOG) else 9999
    print("✅ 监听已启动并存活")
    print("   watchdog PID : %d" % new_pid)
    print("   轮询日志     : %s（%d 秒前更新）" % (WATCHER_LOG, int(age)))
    print("   间隔 30 秒一轮；新保单上传后会自动处理。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
