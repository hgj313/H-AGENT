# -*- coding: utf-8 -*-
"""提权终止 Session 0 的指定进程（watchdog 会自动用新代码重启子进程）

本机 `ConsentPromptBehaviorAdmin=0` → 管理员账户提权**不弹 UAC**，静默提升到 High。
提权后拥有 SeDebugPrivilege，可直接终止 SYSTEM 身份的进程。

用法：python _elevated_kill.py <PID>
输出：_elevated_kill_result.json
"""
import ctypes
import json
import os
import sys
import time
from ctypes import wintypes

REPO = r"C:\insurance-automation"
LOG = os.path.join(REPO, "_elevated_kill.log")
RESULT = os.path.join(REPO, "_elevated_kill_result.json")
PY_EXE = os.path.join(REPO, "H-AGENT", ".venv", "Scripts", "python.exe")

TARGET_PID = 0
if len(sys.argv) > 1:
    try:
        TARGET_PID = int(sys.argv[1])
    except ValueError:
        pass

shell32 = ctypes.WinDLL("shell32", use_last_error=True)
shell32.ShellExecuteW.restype = wintypes.HINSTANCE
shell32.ShellExecuteW.argtypes = [
    wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR,
    wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_int,
]

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

PROCESS_TERMINATE = 0x0001
PROCESS_QUERY_LIMITED = 0x1000


def is_elevated():
    """IsUserAnAdmin 对未提升的管理员令牌返回 False（Administrators SID 为 Deny-only）"""
    try:
        return bool(shell32.IsUserAnAdmin())
    except Exception:
        return False


def log(msg):
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def kill_pid(pid: int):
    h = kernel32.OpenProcess(PROCESS_TERMINATE | PROCESS_QUERY_LIMITED, False, pid)
    if not h:
        return False, "OpenProcess 失败 err=%d" % ctypes.get_last_error()
    try:
        ok = kernel32.TerminateProcess(h, 1)
        return bool(ok), "" if ok else "TerminateProcess 失败 err=%d" % ctypes.get_last_error()
    finally:
        kernel32.CloseHandle(h)


def main():
    if not TARGET_PID:
        log("用法错误：需要 PID")
        return 2

    if not is_elevated():
        log("当前非提升令牌，发起静默提权（不弹 UAC）...")
        ret = shell32.ShellExecuteW(
            None, "runas", PY_EXE, '"%s" %d' % (os.path.abspath(__file__), TARGET_PID),
            None, 0)
        log("ShellExecuteW(runas) ret=%d" % ret)
        if ret <= 32:
            log("提权失败：请手动以管理员身份运行本脚本")
            with open(RESULT, "w", encoding="utf-8") as f:
                json.dump({"error": "elevate failed", "ret": ret}, f)
        return 0

    log("=" * 50)
    log("提权执行器启动（已提升），目标 PID=%d" % TARGET_PID)
    ok, err = kill_pid(TARGET_PID)
    log("终止结果: ok=%s %s" % (ok, err))
    time.sleep(1)
    with open(RESULT, "w", encoding="utf-8") as f:
        json.dump({"pid": TARGET_PID, "killed": ok, "error": err,
                   "at": time.strftime("%Y-%m-%d %H:%M:%S")}, f,
                  ensure_ascii=False, indent=2)
    log("提权执行器结束")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
