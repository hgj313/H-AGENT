# -*- coding: utf-8 -*-
"""保险自动化常驻服务（纯 ctypes Windows 服务，不依赖 pywin32）

把两个 watchdog 托管进真正的 Windows 系统服务，解决「游离 pythonw 进程
静默死亡、无人拉起」的问题——这正是 2026-12-11/12 保单监听反复掉线、
到期人员滞留的根因。

三层自愈
--------
1. 业务子进程（watcher / consumer）崩溃 → watchdog 30s 内检测并重启
2. watchdog 进程崩溃/静默死亡      → 本服务主循环 30s 内检测并重启
3. 服务进程本身崩溃                 → SCM 按失败动作 5s/10s/30s 自动重启

设计要点
--------
- 不动 `.assistant_disabled`，不碰 8765 助手 / MQ bridge（用户要求只稳定化保单监听）
- 以 LocalSystem 运行，与用户会话/作业对象隔离（游离 pythonw 会被会话清理静默杀死）
- 启动时清理两个 watchdog 的游离旧实例（按锁 PID + 整棵进程树），避免双实例
- 两个 watchdog 各自有单实例锁；服务只负责「进程不在就重拉」，不干预其内部逻辑

托管对象
--------
- 保单分析监听: policy_analysis_watchdog.py  (MODULE policy_analysis.watcher)
- ERP 直连消费者: erp_feishu_direct_watchdog.py (MODULE erp_feishu_direct.consumer)

用法（需管理员）::
    python insurance_supervisor_service.py install   注册服务(Auto 开机自启)
    python insurance_supervisor_service.py start     启动
    python insurance_supervisor_service.py stop      停止
    python insurance_supervisor_service.py uninstall 卸载
    python insurance_supervisor_service.py status    查看状态
    python insurance_supervisor_service.py svc       由 SCM 调用(勿手动运行)
"""

import ctypes
import os
import subprocess
import sys
import threading
import time
from ctypes import wintypes

import io
try:
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace", line_buffering=True)
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace", line_buffering=True)
except Exception:
    pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PYTHON = os.path.join(BASE_DIR, "H-AGENT", ".venv", "Scripts", "python.exe")

SVC_NAME = "InsuranceSupervisor"
SVC_DISPLAY = "Insurance Automation Supervisor"
SVC_DESC = (
    "Supervises policy-analysis and ERP-direct Feishu watchdogs. "
    "Auto-restarts on crash, starts on boot, runs as LocalSystem."
)

# 被托管的 watchdog 脚本
WATCHDOGS = [
    {
        "name": "policy",
        "script": os.path.join(BASE_DIR, "policy_analysis_watchdog.py"),
        "lock": os.path.join(BASE_DIR, ".policy_analysis_watchdog.lock"),
        "log": os.path.join(BASE_DIR, "policy_analysis_watchdog.log"),
    },
    {
        "name": "direct",
        "script": os.path.join(BASE_DIR, "erp_feishu_direct_watchdog.py"),
        "lock": os.path.join(BASE_DIR, ".erp_feishu_direct_watchdog.lock"),
        "log": os.path.join(BASE_DIR, "erp_feishu_direct_watchdog.log"),
    },
]

# 独立服务日志
SVC_LOG = os.path.join(BASE_DIR, "insurance_supervisor.log")

SVC_LOG_MAX = 2 * 1024 * 1024

CHECK_INTERVAL = 30.0       # 服务主循环检查间隔（秒）
START_GRACE = 20.0          # 启动后宽限期，期间不判进程死亡

# =================== Windows 服务常量 ===================
INVALID_HANDLE_VALUE = 0xFFFFFFFFFFFFFFFF

SC_MANAGER_ALL_ACCESS = 0x000F003F
SERVICE_ALL_ACCESS = 0x000F01FF
SERVICE_QUERY_CONFIG = 0x0001
SERVICE_QUERY_STATUS = 0x0004
SERVICE_START = 0x0010
SERVICE_STOP = 0x0020

SERVICE_WIN32_OWN_PROCESS = 0x00000010
SERVICE_AUTO_START = 0x00000002
SERVICE_DEMAND_START = 0x00000003
SERVICE_ERROR_NORMAL = 0x00000001

SERVICE_STOPPED = 0x00000001
SERVICE_START_PENDING = 0x00000002
SERVICE_STOP_PENDING = 0x00000003
SERVICE_RUNNING = 0x00000004

SERVICE_CONTROL_STOP = 0x00000001
SERVICE_CONTROL_SHUTDOWN = 0x00000005
SERVICE_ACCEPT_STOP = 0x00000001
SERVICE_ACCEPT_SHUTDOWN = 0x00000004

SERVICE_CONFIG_DESCRIPTION = 1
SERVICE_CONFIG_FAILURE_ACTIONS = 2

SC_ACTION_NONE = 0
SC_ACTION_RESTART = 1


class SERVICE_STATUS(ctypes.Structure):
    _fields_ = [
        ("dwServiceType", wintypes.DWORD),
        ("dwCurrentState", wintypes.DWORD),
        ("dwControlsAccepted", wintypes.DWORD),
        ("dwWin32ExitCode", wintypes.DWORD),
        ("dwServiceSpecificExitCode", wintypes.DWORD),
        ("dwCheckPoint", wintypes.DWORD),
        ("dwWaitHint", wintypes.DWORD),
    ]


class SC_ACTION(ctypes.Structure):
    _fields_ = [("Type", wintypes.DWORD), ("Delay", wintypes.DWORD)]


class SERVICE_DESCRIPTION(ctypes.Structure):
    _fields_ = [("lpDescription", wintypes.LPWSTR)]


class SERVICE_FAILURE_ACTIONS(ctypes.Structure):
    _fields_ = [
        ("dwResetPeriod", wintypes.DWORD),
        ("lpRebootMsg", wintypes.LPWSTR),
        ("lpCommand", wintypes.LPWSTR),
        ("cActions", wintypes.DWORD),
        ("lpsaActions", ctypes.POINTER(SC_ACTION)),
    ]


HANDLER_FUNC = ctypes.WINFUNCTYPE(None, wintypes.DWORD)
SERVICE_MAIN_FUNC = ctypes.WINFUNCTYPE(
    None, wintypes.DWORD, ctypes.POINTER(wintypes.LPWSTR)
)


class SERVICE_TABLE_ENTRY(ctypes.Structure):
    _fields_ = [
        ("lpServiceName", wintypes.LPWSTR),
        ("lpServiceProc", SERVICE_MAIN_FUNC),
    ]


advapi32 = ctypes.windll.advapi32
kernel32 = ctypes.windll.kernel32

# 关键：HANDLE 是 64 位指针，必须显式声明 restype，否则截断成 32 位 → 句柄损坏
advapi32.OpenSCManagerW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
advapi32.OpenSCManagerW.restype = wintypes.HANDLE
advapi32.CreateServiceW.argtypes = [
    wintypes.HANDLE, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.LPCWSTR,
    wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD), wintypes.LPCWSTR,
    wintypes.LPCWSTR, wintypes.LPCWSTR,
]
advapi32.CreateServiceW.restype = wintypes.HANDLE
advapi32.OpenServiceW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD]
advapi32.OpenServiceW.restype = wintypes.HANDLE
advapi32.StartServiceW.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.LPWSTR)]
advapi32.StartServiceW.restype = wintypes.BOOL
advapi32.ControlService.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(SERVICE_STATUS)]
advapi32.ControlService.restype = wintypes.BOOL
advapi32.QueryServiceStatus.argtypes = [wintypes.HANDLE, ctypes.POINTER(SERVICE_STATUS)]
advapi32.QueryServiceStatus.restype = wintypes.BOOL
advapi32.DeleteService.argtypes = [wintypes.HANDLE]
advapi32.DeleteService.restype = wintypes.BOOL
advapi32.CloseServiceHandle.argtypes = [wintypes.HANDLE]
advapi32.CloseServiceHandle.restype = wintypes.BOOL
advapi32.ChangeServiceConfig2W.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p]
advapi32.ChangeServiceConfig2W.restype = wintypes.BOOL
advapi32.RegisterServiceCtrlHandlerW.argtypes = [wintypes.LPCWSTR, HANDLER_FUNC]
advapi32.RegisterServiceCtrlHandlerW.restype = wintypes.HANDLE
advapi32.SetServiceStatus.argtypes = [wintypes.HANDLE, ctypes.POINTER(SERVICE_STATUS)]
advapi32.SetServiceStatus.restype = wintypes.BOOL
advapi32.StartServiceCtrlDispatcherW.argtypes = [ctypes.POINTER(SERVICE_TABLE_ENTRY)]
advapi32.StartServiceCtrlDispatcherW.restype = wintypes.BOOL


def _get_last_error():
    return ctypes.get_last_error() or kernel32.GetLastError()


def _log(msg):
    try:
        if os.path.exists(SVC_LOG) and os.path.getsize(SVC_LOG) > SVC_LOG_MAX:
            os.replace(SVC_LOG, SVC_LOG + ".1")
        line = "[%s] [SVC] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
        with open(SVC_LOG, "a", encoding="utf-8", errors="ignore") as f:
            f.write(line)
    except Exception:
        pass


def _is_valid_handle(h):
    if h is None:
        return False
    try:
        v = int(h)
    except Exception:
        return False
    return v != 0 and v != INVALID_HANDLE_VALUE


_g_stop_event = threading.Event()
_g_status_handle = None
_g_procs = {}   # name -> Popen


def _report_status(state, controls=0, exit_code=0, wait_hint=0):
    global _g_status_handle
    if not _g_status_handle:
        return
    ss = SERVICE_STATUS()
    ss.dwServiceType = SERVICE_WIN32_OWN_PROCESS
    ss.dwCurrentState = state
    ss.dwControlsAccepted = controls
    ss.dwWin32ExitCode = exit_code
    ss.dwServiceSpecificExitCode = 0
    ss.dwCheckPoint = 0
    ss.dwWaitHint = wait_hint
    advapi32.SetServiceStatus(_g_status_handle, ctypes.byref(ss))


@HANDLER_FUNC
def _ctrl_handler(control):
    global _g_stop_event
    if control in (SERVICE_CONTROL_STOP, SERVICE_CONTROL_SHUTDOWN):
        _log("收到控制码 %d，开始停止..." % control)
        _report_status(SERVICE_STOP_PENDING, exit_code=0, wait_hint=10000)
        _g_stop_event.set()


def _pid_alive(pid):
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


def _read_lock(path):
    try:
        return int(open(path, encoding="utf-8").read().strip())
    except Exception:
        return 0


def _kill_tree(pid):
    if not pid:
        return
    try:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                       capture_output=True, timeout=15)
    except Exception:
        pass


def _cleanup_stray(wd):
    """清理游离的旧 watchdog 实例（锁 PID + 整棵进程树）。

    服务以 LocalSystem 启动，能杀掉此前以其他身份运行的游离 pythonw。
    等待其彻底消失后清掉残留锁，否则新 watchdog 会因单实例锁自杀。
    """
    old = _read_lock(wd["lock"])
    if not old or not _pid_alive(old):
        # 进程不在但锁文件可能残留，清掉
        if old and os.path.exists(wd["lock"]):
            try:
                os.remove(wd["lock"])
                _log("[%s] 清理残留锁 (PID %d 已死)" % (wd["name"], old))
            except Exception:
                pass
        return
    _log("[%s] 清理游离 watchdog PID %d (进程树)" % (wd["name"], old))
    _kill_tree(old)
    for _ in range(20):
        if not _pid_alive(old):
            break
        time.sleep(0.6)
    try:
        if os.path.exists(wd["lock"]):
            os.remove(wd["lock"])
    except Exception:
        pass


def _start_watchdog(wd):
    """启动一个 watchdog 子进程，返回 Popen。"""
    if not os.path.exists(PYTHON):
        _log("找不到解释器: %s" % PYTHON)
        return None
    if not os.path.exists(wd["script"]):
        _log("找不到 watchdog 脚本: %s" % wd["script"])
        return None
    try:
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        log_file = open(wd["log"], "a", encoding="utf-8")
        proc = subprocess.Popen(
            [PYTHON, "-u", wd["script"]],
            cwd=BASE_DIR,
            stdout=log_file,
            stderr=log_file,
            stdin=subprocess.DEVNULL,
            env=env,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
            close_fds=True,
        )
        log_file.close()
        _log("[%s] watchdog 已启动 PID=%d" % (wd["name"], proc.pid))
        return proc
    except Exception as e:
        _log("[%s] watchdog 启动失败: %s" % (wd["name"], e))
        return None


@SERVICE_MAIN_FUNC
def _service_main(argc, argv):
    global _g_status_handle, _g_procs, _g_stop_event
    _g_stop_event = threading.Event()
    _g_procs = {}

    _g_status_handle = advapi32.RegisterServiceCtrlHandlerW(SVC_NAME, _ctrl_handler)
    if not _g_status_handle:
        _log("RegisterServiceCtrlHandlerW 失败,错误 %d" % _get_last_error())
        return

    _report_status(SERVICE_START_PENDING, wait_hint=10000)
    _log("=" * 60)
    _log("保险自动化常驻服务启动 PID=%d" % os.getpid())

    # 启动前先清理游离实例，避免双实例同时写表
    for wd in WATCHDOGS:
        _cleanup_stray(wd)
        _g_procs[wd["name"]] = _start_watchdog(wd)

    _report_status(SERVICE_RUNNING,
                   controls=SERVICE_ACCEPT_STOP | SERVICE_ACCEPT_SHUTDOWN)

    started_at = {}
    for wd in WATCHDOGS:
        started_at[wd["name"]] = time.time()

    # 主循环：watchdog 死了就重拉
    try:
        while not _g_stop_event.is_set():
            _g_stop_event.wait(CHECK_INTERVAL)
            if _g_stop_event.is_set():
                break
            for wd in WATCHDOGS:
                name = wd["name"]
                proc = _g_procs.get(name)
                if proc is None:
                    _log("[%s] 无进程，拉起..." % name)
                    _g_procs[name] = _start_watchdog(wd)
                    started_at[name] = time.time()
                    continue
                rc = proc.poll()
                if rc is not None:
                    _log("[%s] watchdog 退出(code=%s)，3s 后重启..." % (name, rc))
                    time.sleep(3)
                    _g_procs[name] = _start_watchdog(wd)
                    started_at[name] = time.time()
    except Exception as e:
        _log("主循环异常: %s" % e)

    # 收尾：杀掉两个 watchdog 及其子进程
    _log("服务停止，清理 watchdog 进程树...")
    for wd in WATCHDOGS:
        proc = _g_procs.get(wd["name"])
        if proc is not None and proc.poll() is None:
            _kill_tree(proc.pid)
    _report_status(SERVICE_STOPPED, exit_code=0)
    _log("服务已停止。")


# =================== SCM 管理操作 ===================
def _open_scm():
    h = advapi32.OpenSCManagerW(None, None, SC_MANAGER_ALL_ACCESS)
    if not _is_valid_handle(h):
        raise OSError("无法打开服务管理器(错误 %d)，请以管理员身份运行" % _get_last_error())
    return h


def _open_service(scm, name, access):
    h = advapi32.OpenServiceW(scm, name, access)
    if not _is_valid_handle(h):
        if _get_last_error() == 1060:   # ERROR_SERVICE_DOES_NOT_EXIST
            return None
        raise OSError("无法打开服务 %s(错误 %d)" % (name, _get_last_error()))
    return h


def is_installed():
    scm = _open_scm()
    try:
        return _open_service(scm, SVC_NAME, SERVICE_QUERY_CONFIG) is not None
    finally:
        advapi32.CloseServiceHandle(scm)


def install(auto_start=True):
    scm = _open_scm()
    try:
        existing = _open_service(scm, SVC_NAME, SERVICE_ALL_ACCESS)
        if existing is not None:
            print("[INFO] 服务已存在，先清理: %s" % SVC_NAME)
            try:
                ss = SERVICE_STATUS()
                advapi32.ControlService(existing, SERVICE_CONTROL_STOP, ctypes.byref(ss))
                time.sleep(2)
            except Exception:
                pass
            advapi32.DeleteService(existing)
            advapi32.CloseServiceHandle(existing)
            time.sleep(1)

        bin_path = '"%s" "%s" svc' % (sys.executable, os.path.join(BASE_DIR, "insurance_supervisor_service.py"))
        h = advapi32.CreateServiceW(
            scm, SVC_NAME, SVC_DISPLAY, SERVICE_ALL_ACCESS,
            SERVICE_WIN32_OWN_PROCESS,
            SERVICE_AUTO_START if auto_start else SERVICE_DEMAND_START,
            SERVICE_ERROR_NORMAL, bin_path,
            None, None, None, None, None,
        )
        if not _is_valid_handle(h):
            raise OSError("CreateServiceW 失败(错误 %d)" % _get_last_error())
        print("[OK] 服务已注册: %s" % SVC_NAME)

        try:
            desc = SERVICE_DESCRIPTION()
            desc.lpDescription = SVC_DESC
            if advapi32.ChangeServiceConfig2W(h, SERVICE_CONFIG_DESCRIPTION, ctypes.byref(desc)):
                print("[OK] 描述已设置")
        except Exception as e:
            print("[WARN] 描述设置失败: %s" % e)

        try:
            actions = (SC_ACTION * 3)(
                SC_ACTION(SC_ACTION_RESTART, 5000),
                SC_ACTION(SC_ACTION_RESTART, 10000),
                SC_ACTION(SC_ACTION_RESTART, 30000),
            )
            sfa = SERVICE_FAILURE_ACTIONS()
            sfa.dwResetPeriod = 86400
            sfa.lpRebootMsg = None
            sfa.lpCommand = None
            sfa.cActions = 3
            sfa.lpsaActions = ctypes.cast(actions, ctypes.POINTER(SC_ACTION))
            if advapi32.ChangeServiceConfig2W(h, SERVICE_CONFIG_FAILURE_ACTIONS, ctypes.byref(sfa)):
                print("[OK] 失败恢复动作已设置(5s/10s/30s)")
        except Exception as e:
            print("[WARN] 失败恢复动作设置失败: %s" % e)

        advapi32.CloseServiceHandle(h)
        print("     启动类型: %s" % ("自动" if auto_start else "手动"))
        print("     binPath : %s" % bin_path)
    finally:
        advapi32.CloseServiceHandle(scm)


def start():
    scm = _open_scm()
    try:
        h = _open_service(scm, SVC_NAME, SERVICE_START)
        if not h:
            raise OSError("服务未安装: %s" % SVC_NAME)
        if not advapi32.StartServiceW(h, 0, None):
            err = _get_last_error()
            advapi32.CloseServiceHandle(h)
            if err == 1056:
                print("服务已在运行")
                return True
            raise OSError("StartServiceW 失败(错误 %d)" % err)
        advapi32.CloseServiceHandle(h)
        print("[OK] 服务已启动: %s" % SVC_NAME)
        return True
    finally:
        advapi32.CloseServiceHandle(scm)


def stop(timeout_sec=30):
    scm = _open_scm()
    try:
        h = _open_service(scm, SVC_NAME, SERVICE_STOP | SERVICE_QUERY_STATUS)
        if not h:
            print("服务未安装")
            return True
        ss = SERVICE_STATUS()
        advapi32.ControlService(h, SERVICE_CONTROL_STOP, ctypes.byref(ss))
        for _ in range(timeout_sec * 2):
            time.sleep(0.5)
            advapi32.QueryServiceStatus(h, ctypes.byref(ss))
            if ss.dwCurrentState == SERVICE_STOPPED:
                break
        advapi32.CloseServiceHandle(h)
        print("[OK] 服务已停止")
        return True
    finally:
        advapi32.CloseServiceHandle(scm)


def uninstall():
    scm = _open_scm()
    try:
        h = _open_service(scm, SVC_NAME, SERVICE_ALL_ACCESS)
        if not h:
            print("服务未安装")
            return
        ss = SERVICE_STATUS()
        advapi32.ControlService(h, SERVICE_CONTROL_STOP, ctypes.byref(ss))
        time.sleep(2)
        if not advapi32.DeleteService(h):
            err = _get_last_error()
            advapi32.CloseServiceHandle(h)
            raise OSError("DeleteService 失败(错误 %d)" % err)
        advapi32.CloseServiceHandle(h)
        print("[OK] 服务已卸载: %s" % SVC_NAME)
    finally:
        advapi32.CloseServiceHandle(scm)


def status():
    scm = _open_scm()
    try:
        h = _open_service(scm, SVC_NAME, SERVICE_QUERY_STATUS)
        if not h:
            print("服务未安装")
            return
        ss = SERVICE_STATUS()
        advapi32.QueryServiceStatus(h, ctypes.byref(ss))
        names = {
            SERVICE_STOPPED: "STOPPED",
            SERVICE_START_PENDING: "START_PENDING",
            SERVICE_STOP_PENDING: "STOP_PENDING",
            SERVICE_RUNNING: "RUNNING",
        }
        print("服务状态: %s" % names.get(ss.dwCurrentState, "UNKNOWN"))
        advapi32.CloseServiceHandle(h)
    finally:
        advapi32.CloseServiceHandle(scm)


def run_as_service():
    table = (SERVICE_TABLE_ENTRY * 2)()
    table[0].lpServiceName = SVC_NAME
    table[0].lpServiceProc = _service_main
    table[1].lpServiceName = None
    table[1].lpServiceProc = SERVICE_MAIN_FUNC()
    if not advapi32.StartServiceCtrlDispatcherW(table):
        err = _get_last_error()
        if err == 1063:
            print("此命令应由 Windows SCM 调用(不要手动运行 'svc')")
        else:
            print("StartServiceCtrlDispatcher 失败(错误 %d)" % err)
        sys.exit(1)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "help"
    try:
        if cmd == "install":
            install()
        elif cmd == "start":
            start()
        elif cmd == "stop":
            stop()
        elif cmd == "uninstall":
            uninstall()
        elif cmd == "status":
            status()
        elif cmd == "is_installed":
            sys.exit(0 if is_installed() else 1)
        elif cmd == "svc":
            run_as_service()
        else:
            print("用法: python insurance_supervisor_service.py [install|start|stop|uninstall|status|is_installed|svc]")
    except Exception as e:
        print("[X] %s" % e)
        sys.exit(1)
