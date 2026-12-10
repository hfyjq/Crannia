# -*- coding: utf-8 -*-
"""平台抽象层 —— 接管能力的平台无关入口。

## 为什么只抽两个面

输入 / 截图 / 无障碍三个面已经被各自模块天然封装（`input.click()`、
`capture.capture_window()`、`uia.snapshot()`），编排层不碰它们的 ctypes。
真正漏在编排层里的是窗口与权限/健康——`tools.py` / `session.py` /
`guard.py` 直接调 `win32.xxx`。抽这两个面就能让编排层与平台解耦。

## 为什么用薄适配器

`win32.py` 1249 行 ctypes 是 Windows 的实现，本层只做转发。
搬家要动全部 import，风险远大于收益；而抽象层照样真实存在，
未来 Linux/macOS 各写一个后端挂进来即可。

## 平台选择

按 `sys.platform` 选一次并缓存。后端读不到就返回 `_Unsupported`，
它对每个能力都抛 `NotImplementedError` 并说清是哪个平台缺什么——
不做"假装支持"。
"""

from __future__ import annotations

import sys
from enum import Enum
from typing import Any, Protocol, runtime_checkable

__all__ = ["WindowBackend", "PermissionBackend", "backend", "current",
           "reset_for_tests", "BackendError", "Unsupported",
           "ErrorKind", "classify", "advice"]


class BackendError(RuntimeError):
    """后端操作失败（平台已支持但这次没成）。"""


class Unsupported(NotImplementedError):
    """这个平台/后端没有这个能力。

    继承 `NotImplementedError` 而不是自己造一个类：现有调用方用
    `except NotImplementedError` 也能接住，新代码用 `except Unsupported` 更准。
    """


class ErrorKind(str, Enum):
    """错误该让调用方怎么办。

    三平台的原生错误码完全不同（Windows 方括号码 + HRESULT、Linux D-Bus 错误名、
    macOS OSStatus 数字），模型读不懂。这一层把它们翻成同一个问题：
    重试有用吗？

    - `retryable`：换个方式/等一下能成（落点被挡、目标忙）
    - `stale`：观察过期，重新观察再试（快照失效、窗口缩放）
    - `structural`：结构性问题，重试无用，得换路径
    - `permission`：权限不够，要用户处理（锁屏、提权窗口、TCC）
    - `unsupported`：这个平台/后端没这个能力
    """

    RETRYABLE = "retryable"
    STALE = "stale"
    STRUCTURAL = "structural"
    PERMISSION = "permission"
    UNSUPPORTED = "unsupported"


class LockState(str, Enum):
    """桌面锁屏状态的三态。

    二态（`bool`）把「读不到」塌成「没锁」—— 而 Linux 的锁屏检测
    依赖桌面环境（GNOME/KDE 走 D-Bus，其它桌面可能一个都查不到）。
    调用方要能分开处理：

    - `LOCKED`：确定锁着 —— 停注入（别往密码框里打字）。
    - `UNLOCKED`：确定没锁。
    - `UNKNOWN`：探测失败 / 认不出桌面。不是「没锁」 ——
      危险的那半边（注入）按会话确认放行，观察不受影响。
    """

    LOCKED = "locked"
    UNLOCKED = "unlocked"
    UNKNOWN = "unknown"


#: 现有方括号码 → 分类。 码本身不许改（`test_error_codes_are_stable_prefixes`
#: 钉着它们）；这张表只回答"该不该重试"。
_CODE_KINDS: dict[str, ErrorKind] = {
    "[WINDOW_OBSCURED]": ErrorKind.RETRYABLE,      # 先 activate 或重观察就能成
    "[FOREGROUND_REQUIRED]": ErrorKind.RETRYABLE,  # activate 后重试
    "[INPUT]": ErrorKind.RETRYABLE,
    "[STALE_OBSERVATION]": ErrorKind.STALE,        # 重新 get_window_state
    "[WINDOW_CHANGED]": ErrorKind.STALE,           # 坐标对不上，重观察
    "[SESSION_LOCKED]": ErrorKind.PERMISSION,      # 要用户解锁
    "[LOCK_STATE_UNKNOWN]": ErrorKind.PERMISSION,  # 读不到锁屏状态；用户重新启用确认
    "[ELEVATED_TARGET]": ErrorKind.PERMISSION,     # 够不到，换不了路径
}

#: macOS OSStatus → 分类。将来 `backends/darwin.py` 抛原生码时直接查这张表。
#: 依据：macOS 自动化的错误码对照（元素失效 -25202 / 忙 -25204 / 属性不支持 -25205 …）。
_OSSTATUS_KINDS: dict[int, ErrorKind] = {
    -25202: ErrorKind.STALE,        # AX 元素失效：重新从根节点找
    -25204: ErrorKind.RETRYABLE,    # AX 目标忙：退避重试
    -1712: ErrorKind.RETRYABLE,     # AppleEvent 超时（确认幂等后重试）
    -25205: ErrorKind.STRUCTURAL,   # 属性不支持：别重试
    -25206: ErrorKind.STRUCTURAL,   # 动作不支持
    -25208: ErrorKind.STRUCTURAL,   # 未实现
    -25211: ErrorKind.PERMISSION,   # AX API 被禁（权限）
    -1743: ErrorKind.PERMISSION,    # AppleScript 自动化被拒
    -3801: ErrorKind.UNSUPPORTED,   # ScreenCaptureKit 无权限
}

_ADVICE: dict[ErrorKind, str] = {
    ErrorKind.RETRYABLE: "可以换个方式或稍等再试",
    ErrorKind.STALE: "重新 `get_window_state` 拿新观察再试",
    ErrorKind.STRUCTURAL: "**不要重试** —— 换个路径完成目标",
    ErrorKind.PERMISSION: "要用户处理权限（解锁 / 换目标 / 开系统授权）",
    ErrorKind.UNSUPPORTED: "**这个平台做不到** —— 不要重试，改走别的工具",
}


def classify(obj: Any) -> ErrorKind:
    """把异常 / 错误消息 / 原生码翻成 `ErrorKind`。

    认三种输入：异常对象（含 `brief`）、带方括号码的字符串、macOS OSStatus 整数。
    认不出就按 `RETRYABLE` 处理——默认不封死路，让调用方还有一次机会；
    真正的"别试"必须由明确的码或分类说出口。
    """
    if isinstance(obj, Unsupported):
        return ErrorKind.UNSUPPORTED
    if isinstance(obj, int):
        return _OSSTATUS_KINDS.get(obj, ErrorKind.RETRYABLE)
    if isinstance(obj, BaseException):
        text = "%s %s" % (obj, getattr(obj, "brief", "") or "")
    else:
        text = str(obj or "")
    for code, kind in _CODE_KINDS.items():
        if code in text:
            return kind
    return ErrorKind.RETRYABLE


def advice(kind: ErrorKind) -> str:
    """给模型看的一句话：这类错误该怎么办。"""
    return _ADVICE.get(kind, _ADVICE[ErrorKind.RETRYABLE])


@runtime_checkable
class WindowBackend(Protocol):
    """窗口面的能力。编排层只认这个协议，不认 `win32`。"""

    name: str

    def enum_windows(self, *, include_invisible: bool = False,
                     include_cloaked: bool = False,
                     include_tool_windows: bool = False) -> list[Any]: ...
    def window_info(self, handle: Any) -> Any: ...
    def window_health(self, handle: Any) -> dict: ...
    def outer_rect(self, handle: Any) -> tuple[int, int, int, int]: ...
    def activate(self, handle: Any) -> tuple[bool, str]: ...
    def is_foreground(self, handle: Any) -> bool: ...
    def foreground(self) -> Any: ...
    def point_hit(self, handle: Any, x: int, y: int) -> bool | None: ...
    def menu_items(self, handle: Any) -> list[tuple[int, str, tuple[int, int, int, int]]]: ...
    def cursor_pos(self) -> tuple[int, int] | None: ...
    def restore_via_tray(self, title: str, exe: str = "") -> bool: ...
    def shell_execute(self, target: str) -> tuple[bool, str]: ...


@runtime_checkable
class PermissionBackend(Protocol):
    """权限/健康面。三平台的判据完全不同，但问的问题一样：现在能不能用。"""

    name: str

    def lock_state(self) -> LockState: ...
    def our_pids(self) -> set[int]: ...
    def can_inject(self) -> tuple[bool, str]: ...
    def elevated(self, target_pid: int) -> tuple[bool, str]: ...
    def report(self) -> dict: ...


class _UnsupportedWindow:
    name = "unsupported"

    def __init__(self, platform: str):
        self._platform = platform

    def _raise(self, what: str):
        raise Unsupported(
            "当前平台 %s 没有接管后端（%s 未实现）。"
            "接管目前只在 Windows 桌面可用。" % (self._platform, what))

    def enum_windows(self, **kw): self._raise("窗口枚举")
    def window_info(self, h): self._raise("窗口信息")
    def window_health(self, h): self._raise("窗口健康")
    def outer_rect(self, h): self._raise("窗口矩形")
    def activate(self, h): self._raise("窗口激活")
    def is_foreground(self, h): self._raise("前台判断")
    def foreground(self): self._raise("前台窗口")
    def point_hit(self, h, x, y): self._raise("落点命中")
    def menu_items(self, h): self._raise("菜单项")
    def cursor_pos(self): self._raise("光标位置")
    def restore_via_tray(self, title, exe=""): self._raise("托盘恢复")
    def shell_execute(self, target): self._raise("启动程序")


class _UnsupportedPermission:
    name = "unsupported"

    def __init__(self, platform: str):
        self._platform = platform

    def _raise(self, what: str):
        raise Unsupported("当前平台 %s 没有权限后端（%s 未实现）。" % (self._platform, what))

    def lock_state(self): self._raise("锁屏检测")
    def our_pids(self): self._raise("进程树")
    def can_inject(self): self._raise("注入权限")
    def elevated(self, pid): self._raise("目标权限比较")

    def report(self) -> dict:
        # 报告不许抛 —— 它的用途就是回答"现在能不能用"，抛了没人能读。
        return {"ok": False, "platform": self._platform, "backend": "unsupported",
                "items": [{"name": "接管后端", "granted": False,
                           "how_to_fix": "当前平台未实现接管后端"}],
                "degraded": ["window", "permission"]}


class Backend:
    """当前平台的后端组合。"""

    def __init__(self, window: Any, permission: Any):
        self.window = window
        self.permission = permission

    @property
    def name(self) -> str:
        return getattr(self.window, "name", "unknown")

    def __repr__(self) -> str:
        return "<Backend %s>" % self.name


_cached: Backend | None = None


def _build() -> Backend:
    platform = sys.platform
    if platform == "win32":
        try:
            from .backends import win32 as _w
            return Backend(_w.Window(), _w.Permission())
        except Exception as exc:                            # noqa: BLE001
            # 后端加载失败不能拖垮导入它的模块：退到 unsupported，
            # 报错发生在真正调用时（那里有上下文），而不是 import 时。
            print("[backend] Windows backend failed to load (%s: %s) — takeover unavailable"
                  % (type(exc).__name__, exc))
    elif platform == "darwin":
        try:
            from .backends import darwin as _d
            return Backend(_d.Window(), _d.Permission())
        except Exception as exc:                            # noqa: BLE001
            print("[backend] macOS backend failed to load (%s: %s) — takeover unavailable"
                  % (type(exc).__name__, exc))
    elif platform.startswith("linux"):
        #  选择顺序：X11 优先。
        #   理由：X11 能枚举窗口、零权限；Wayland 枚举不了窗口、还要 portal/uinput。
        #   WSLg / 带 XWayland 的桌面两个都有 —— 用 X11 能多干一件事。
        import os
        has_x = bool(os.environ.get("DISPLAY"))
        has_wl = bool(os.environ.get("WAYLAND_DISPLAY"))
        if has_x:
            try:
                from .backends import linux_x11 as _lx
                ok_x, why_x = _lx.available()
                if ok_x:
                    return Backend(_lx.Window(), _lx.Permission())
                print("[backend] X11 unavailable (%s) — trying Wayland" % why_x)
            except Exception as exc:                        # noqa: BLE001
                print("[backend] Linux X11 backend failed to load (%s: %s)"
                      % (type(exc).__name__, exc))
        if has_wl:
            try:
                from .backends import linux_wayland as _lw
                return Backend(_lw.Window(), _lw.Permission())
            except Exception as exc:                        # noqa: BLE001
                print("[backend] Linux Wayland backend failed to load (%s: %s)"
                      % (type(exc).__name__, exc))
        else:
            print("[backend] neither DISPLAY nor WAYLAND_DISPLAY is set — no graphical session")
    return Backend(_UnsupportedWindow(platform), _UnsupportedPermission(platform))


def current() -> Backend:
    """当前平台的后端（首次调用时构建并缓存）。"""
    global _cached
    if _cached is None:
        _cached = _build()
    return _cached


def reset_for_tests() -> None:
    global _cached
    _cached = None


#: 模块级入口 —— 编排层写 `backend.window.xxx()`。
#: 是个惰性代理：属性访问时才解析到 `current()`，所以 import 本模块不会
#: 立刻加载 win32.py，`reset_for_tests()` 之后也不用重新 import。
class _LazyBackend:
    def __getattr__(self, name: str):
        return getattr(current(), name)

    def __repr__(self) -> str:
        return repr(current())


backend = _LazyBackend()
