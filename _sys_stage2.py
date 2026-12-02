# -*- coding: utf-8 -*-
"""以 LocalSystem 身份执行的阶段 2：拉起「保单分析监听」守护（Session 0 常驻）。

由临时 Windows 服务（SYSTEM 身份）调用。职责：
  ① 清理已存在的保单分析监听进程（锁文件 PID + **整棵进程树** + 命令行扫描）
  ② 可选：清除监听状态文件里的失败条目（`_reset_failed.flag` 存在时执行）
  ③ 以 DETACHED_PROCESS 拉起 policy_analysis_watchdog.py
  ④ 校验锁文件 / 日志是否生成，写出结果供调用方核对

与 _sys_stage1.py（MQ 直连消费者）完全独立，互不干扰。

⚠️ 为什么必须杀「整棵进程树」
---------------------------
watchdog 被 kill 时，它 spawn 出去的监听子进程**不会**跟着死
（CREATE_NEW_PROCESS_GROUP 的子进程与父进程无强绑定）。
若只杀 watchdog，旧子进程会变成孤儿继续写表，
新 watchdog 再拉一个 → 两个监听同时跑 → 人员重复入库。
所以这里按 ParentProcessId 递归收集所有后代，先杀子再杀父。
"""

import json
import os
import subprocess
import sys
import time

REPO = r"C:\insurance-automation"
RESULT_PATH = os.path.join(REPO, "_sys_stage2_result.json")
LOG_PATH = os.path.join(REPO, "_sys_stage2.log")
LOCK_PATH = os.path.join(REPO, ".policy_analysis_watchdog.lock")
WATCHDOG_LOG = os.path.join(REPO, "policy_analysis_watchdog.log")
WATCHER_LOG = os.path.join(REPO, "policy_analysis.log")
STATE_PATH = os.path.join(REPO, "policy_analysis_processed.json")
RESET_FLAG = os.path.join(REPO, "_reset_failed.flag")

WATCHDOG = "policy_analysis_watchdog.py"
PYTHONW = os.path.join(REPO, "H-AGENT", ".venv", "Scripts", "pythonw.exe")

CREATE_NEW_PROCESS_GROUP = 0x00000200
DETACHED_PROCESS = 0x00000008


def log(msg):
    line = "[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


def decode(raw):
    if not raw:
        return ""
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("gb18030", errors="replace")


def run(cmd, timeout=30):
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
        return r.returncode, decode(r.stdout) + decode(r.stderr)
    except Exception as e:
        return -1, "run failed: %r" % (e,)


def scan_policy_pids():
    """扫描命令行含 policy_analysis 的 python 进程 PID"""
    rc, out = run(
        ["powershell", "-NoProfile", "-Command",
         "Get-CimInstance Win32_Process | Where-Object { "
         "$_.Name -like 'python*' -and $_.CommandLine -like '*policy_analysis*' } "
         "| ForEach-Object { $_.ProcessId }"], timeout=45)
    pids = []
    for tok in out.split():
        if tok.isdigit():
            p = int(tok)
            if p not in pids:
                pids.append(p)
    return pids


def collect_descendants(root_pid):
    """收集 root_pid 的所有后代 PID（按 ParentProcessId 递归）

    ⚠️ 以 SYSTEM 身份运行时可以读到其它会话进程的 CommandLine/ParentProcessId，
       这正是跨会话定位 Session 0 进程的手段。
    """
    if not root_pid:
        return []
    rc, out = run(
        ["powershell", "-NoProfile", "-Command",
         "Get-CimInstance Win32_Process | Select-Object ProcessId, ParentProcessId "
         "| ConvertTo-Json -Compress"], timeout=60)
    if rc != 0 or not out.strip():
        return []
    try:
        data = json.loads(out.strip())
    except Exception as e:
        log("进程树解析失败: %r" % (e,))
        return []
    if isinstance(data, dict):
        data = [data]
    children = {}
    for p in data:
        try:
            pid = int(p.get("ProcessId"))
            ppid = int(p.get("ParentProcessId") or 0)
        except Exception:
            continue
        children.setdefault(ppid, []).append(pid)

    out_pids = []
    stack = [int(root_pid)]
    while stack:
        cur = stack.pop()
        for c in children.get(cur, []):
            if c not in out_pids:
                out_pids.append(c)
                stack.append(c)
    return out_pids


def kill(pid):
    rc, out = run(["taskkill", "/F", "/PID", str(pid)], timeout=30)
    log("taskkill PID %d -> rc=%s %s" % (pid, rc, out.strip()[:120]))
    return rc == 0


def clear_failed_entries(state_path=STATE_PATH):
    """清除状态文件里的失败条目（让它们重新进入待处理队列）

    返回清除条数。用于「代码修复后重跑被放弃的记录」。
    """
    if not os.path.exists(state_path):
        return 0
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            state = json.load(f)
    except Exception as e:
        log("状态文件读取失败: %r" % (e,))
        return 0
    if not isinstance(state, dict):
        return 0
    removed = [k for k, v in state.items()
               if isinstance(v, dict) and v.get("failed")]
    for k in removed:
        state.pop(k, None)
    if removed:
        tmp = state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, state_path)
    log("清除失败条目 %d 条" % len(removed))
    return len(removed)


def main():
    result = {"started_at": time.strftime("%Y-%m-%d %H:%M:%S"), "steps": []}

    # ① 清理旧实例：锁文件 PID + 整棵进程树 + 命令行扫描
    targets = []
    lock_pid = 0
    if os.path.exists(LOCK_PATH):
        try:
            lock_pid = int(open(LOCK_PATH, "r", encoding="utf-8").read().strip())
        except Exception:
            lock_pid = 0
    if lock_pid > 0:
        targets.append(lock_pid)
    # ⚠️ 先收集后代，稍后**先杀子进程再杀父进程**
    descendants = collect_descendants(lock_pid)
    for pid in descendants:
        if pid not in targets:
            targets.append(pid)
    for pid in scan_policy_pids():
        if pid not in targets:
            targets.append(pid)
    try:
        os.remove(LOCK_PATH)
    except Exception:
        pass

    killed = []
    for pid in descendants:          # 先杀子
        if kill(pid):
            killed.append(pid)
    for pid in targets:              # 再杀父/其它
        if pid in descendants:
            continue
        if kill(pid):
            killed.append(pid)
    result["old_pids_found"] = targets
    result["old_descendants"] = descendants
    result["old_killed"] = killed
    result["steps"].append("old instances stopped")
    time.sleep(1.5)

    # ② 可选：清除失败条目（_reset_failed.flag 存在时）
    reset_cleared = 0
    if os.path.exists(RESET_FLAG):
        try:
            os.remove(RESET_FLAG)
        except Exception:
            pass
        reset_cleared = clear_failed_entries()
        result["steps"].append("failed entries cleared: %d" % reset_cleared)
    result["failed_entries_cleared"] = reset_cleared

    # ③ 拉起守护
    started = False
    try:
        subprocess.Popen(
            [PYTHONW, WATCHDOG],
            cwd=REPO,
            creationflags=CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS,
            close_fds=True,
        )
        started = True
        log("保单分析监听守护已启动")
    except Exception as e:
        log("启动保单分析监听失败: %s" % e)
    result["watchdog_started"] = started
    result["steps"].append("watchdog started" if started else "watchdog FAILED")

    # ④ 校验
    time.sleep(8.0)
    result["lock_file_exists"] = os.path.exists(LOCK_PATH)
    result["lock_pid"] = (open(LOCK_PATH, "r", encoding="utf-8").read().strip()
                          if os.path.exists(LOCK_PATH) else "")
    result["watchdog_log_exists"] = os.path.exists(WATCHDOG_LOG)
    result["watcher_log_exists"] = os.path.exists(WATCHER_LOG)
    result["running_pids"] = scan_policy_pids()
    result["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

    try:
        with open(RESULT_PATH, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log("写结果失败: %r" % e)
    log("阶段2完成: %s" % json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
