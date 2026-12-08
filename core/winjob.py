"""Windows Job Object：把一条命令的整棵进程树绑成一个可一次杀掉的单元。

## 为什么需要

`taskkill /F /T` 只沿 Windows 的 PPID 链走。实测（Git Bash）：
启动的 `bash.exe` 会再起一个 `bash.exe`，而 `sleep.exe` 的
`ParentProcessId` 指向另一个进程（不是那两个 bash 里的任何一个）。
于是 taskkill 报"已终止"，bash 死了，`sleep` 还活着、还攥着 stdout 管道，
`_run` 的读线程一直等到它自己结束 —— 症状就是"按了打断，还要等
10 秒的 sleep 跑完"。

Job Object 按作业成员资格杀（子进程在 CreateProcess 时继承），
与 PPID 链无关。所以命令一创建就加入作业，取消时 `TerminateJobObject`。

## 不设 `KILL_ON_JOB_CLOSE`

那个标志会让"关掉最后一个句柄"变成一次杀作业。而本仓有两条
正常路径需要子进程活着：超时转后台与命令自己起的长驻子进程。
所以只在明确要杀（`kill`）时调 `TerminateJobObject`；
正常结束只 `detach`（关句柄、不杀）。

后台作业（超时转后台之后）拿到的是一个普通 `Popen` —— 那条路上的
`_kill_tree` 没有作业句柄，退回原来的 `taskkill`。这是有意保留的现状，
不是这次要改的语义。

## 失败了怎么办

不是 Windows / 建作业失败 / 加入作业失败时 `attach` 返回 False，
`kill` 返回 False，调用方退回原来的 `taskkill` / `kill()`。
降级要出声（一次一条，不刷屏）。
"""

from __future__ import annotations

import ctypes
import sys
import threading
from ctypes import wintypes

_IS_WIN = sys.platform == "win32"

_LOCK = threading.Lock()
_JOBS: dict[int, int] = {}
_warned = False

#: `JOBOBJECTINFOCLASS`
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9


def _warn_once(msg: str) -> None:
    global _warned
    if _warned:
        return
    _warned = True
    print("[winjob] %s - falling back to taskkill "
          "(interrupt may wait for grandchildren)" % msg)


if _IS_WIN:
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", ctypes.c_uint32),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.c_uint32),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", ctypes.c_uint32),
            ("SchedulingClass", ctypes.c_uint32),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
    _k32.SetInformationJobObject.restype = wintypes.BOOL
    _k32.SetInformationJobObject.argtypes = (
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    _k32.AssignProcessToJobObject.restype = wintypes.BOOL
    _k32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    _k32.TerminateJobObject.restype = wintypes.BOOL
    _k32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    _k32.CloseHandle.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = (wintypes.HANDLE,)


def attach(proc) -> bool:
    """把刚创建的子进程放进一个新作业。失败返回 False（调用方退回 taskkill）。"""
    if not _IS_WIN or proc is None:
        return False
    try:
        proc_handle = int(proc._handle)
    except Exception:                                    # noqa: BLE001
        return False
    job = _k32.CreateJobObjectW(None, None)
    if not job:
        _warn_once("CreateJobObject failed (err=%s)" % ctypes.get_last_error())
        return False
    info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    if not _k32.SetInformationJobObject(
            job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info), ctypes.sizeof(info)):
        _k32.CloseHandle(job)
        _warn_once("SetInformationJobObject failed (err=%s)"
                   % ctypes.get_last_error())
        return False
    if not _k32.AssignProcessToJobObject(job, wintypes.HANDLE(proc_handle)):
        _k32.CloseHandle(job)
        _warn_once("AssignProcessToJobObject failed (err=%s)"
                   % ctypes.get_last_error())
        return False
    with _LOCK:
        _JOBS[int(proc.pid)] = int(job)
    return True


def kill(proc) -> bool:
    """杀掉这一条命令所在的整个作业。没有作业句柄就返回 False。"""
    if not _IS_WIN or proc is None:
        return False
    with _LOCK:
        job = _JOBS.pop(int(getattr(proc, "pid", 0) or 0), None)
    if not job:
        return False
    try:
        return bool(_k32.TerminateJobObject(wintypes.HANDLE(job), 1))
    finally:
        _k32.CloseHandle(wintypes.HANDLE(job))


def detach(proc) -> None:
    """正常结束（或转后台）时松手：关句柄，不杀作业里的进程。"""
    if not _IS_WIN or proc is None:
        return
    with _LOCK:
        job = _JOBS.pop(int(getattr(proc, "pid", 0) or 0), None)
    if job:
        _k32.CloseHandle(wintypes.HANDLE(job))
