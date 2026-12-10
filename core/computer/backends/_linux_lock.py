"""Linux 锁屏探测 —— X11 / Wayland 两个后端共用。

## 为什么是三态

锁屏检测在 Linux 上没有统一 API：GNOME / KDE 走 D-Bus，其它桌面可能
一个接口都没有。二态（`bool`）会把『读不到』塌成『没锁』—— 调用方
分不出『确定没锁』和『我查不了』，而这两件事对注入的含义正相反。

## 探测顺序

1. `org.freedesktop.ScreenSaver.GetActive` —— 标准接口，KDE 也实现；
2. `org.gnome.ScreenSaver.GetActive` —— GNOME 的历史接口；
3. `loginctl show-session <id> -p LockedHint --value` —— systemd-logind，
   只要能拿到 `XDG_SESSION_ID` 就多一条路；
4. 全部读不到 -> `UNKNOWN`。

前两条只要真的回答了（true / false）就是权威答案 —— 不再往下问。
只有『接口不存在 / gdbus 没有 / 超时』才落到下一条。
"""

from __future__ import annotations

import os
import subprocess

from ..backend import LockState

__all__ = ["probe"]


def _gdbus_bool(dest: str, path: str, interface: str) -> bool | None:
    """问一个 D-Bus 屏保接口。读不到返回 `None`（不是 False）。"""
    try:
        out = subprocess.run(
            ["gdbus", "call", "--session",
             "--dest", dest,
             "--object-path", path,
             "--method", interface + ".GetActive"],
            capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    text = (out.stdout or "").strip().lower()
    if "true" in text:
        return True
    if "false" in text:
        return False
    return None


def _logind_bool() -> bool | None:
    """systemd-logind 的 `LockedHint`。读不到返回 `None`。"""
    sid = (os.environ.get("XDG_SESSION_ID") or "").strip()
    if not sid:
        return None
    try:
        out = subprocess.run(
            ["loginctl", "show-session", sid, "--property=LockedHint", "--value"],
            capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    value = (out.stdout or "").strip().lower()
    if value in ("yes", "true", "1"):
        return True
    if value in ("no", "false", "0"):
        return False
    return None


#: (bus 名, 对象路径, 接口名)。两条都要试：freedesktop 是跨桌面的标准，
#: GNOME 保留自己的历史接口；KDE 走第一条。
_SOURCES = (
    ("org.freedesktop.ScreenSaver",
     "/org/freedesktop/ScreenSaver", "org.freedesktop.ScreenSaver"),
    ("org.gnome.ScreenSaver",
     "/org/gnome/ScreenSaver", "org.gnome.ScreenSaver"),
)


def probe() -> LockState:
    """当前桌面是否锁着。读不到返回 `UNKNOWN` —— 绝不返回 `UNLOCKED`。"""
    for dest, path, interface in _SOURCES:
        answer = _gdbus_bool(dest, path, interface)
        if answer is not None:
            return LockState.LOCKED if answer else LockState.UNLOCKED
    answer = _logind_bool()
    if answer is not None:
        return LockState.LOCKED if answer else LockState.UNLOCKED
    return LockState.UNKNOWN
