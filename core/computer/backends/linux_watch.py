# -*- coding: utf-8 -*-
"""Linux 急停钩子 —— X11 用 XRecord 看全局物理输入；Wayland 如实拒绝。

## 它补的是哪一刀（评审 B1）

`session.enable()` 把"急停钩子装得起来"当启用的硬前置（Windows 上靠
`WH_KEYBOARD_LL`）。而修前 `watch.py` 是 Windows 专用：Linux 上光 import 就
失败（`ctypes.wintypes`），于是后端写得再全，接管永远启不来。

## X11：XRecord

`Xlib.ext.record` 让一个客户端旁观整个 X server 的设备事件 —— 零权限、
不需要 root，和 XTest 同一套"X11 没有沙箱"的模型。

注入豁免是时间窗，不是内核标志（如实说）：
Windows 的 `LLKHF_INJECTED` 在 X11 没有对应物 —— XTest 发出来的事件
与真键盘走同一条路。所以 `x11_input._fake()` 每发一个事件打一个 80 ms 的
"注入窗口"（`x11_input.injecting()`），本模块在这个窗口内的事件不算用户干预。
-> 边界：用户恰好在 agent 注入的 80 ms 内按了键，那次会被漏掉。
这是近似，不是保证 —— 真机验证时要盯这一条（B8）。

## Wayland：拒绝

Wayland 应用看不到别的应用的输入（RemoteDesktop portal 的实现也未接）。
"急停装不起来"就不许启用 —— 拒绝的理由必须说清，而不是给一个假的钩子。

## 依赖

XRecord 在 X server 侧几乎总是可用（Xvfb 也带）；Python 侧要 python-xlib
（已在 Linux 运行时锁里）。任一条缺了 -> `start()` 返回 `(False, 原因)`，
不做"看起来装上了"的钩子。
"""

from __future__ import annotations

import threading

__all__ = ["start", "stop", "running", "injecting", "handle_event"]

_lock = threading.Lock()
_thread: threading.Thread | None = None
_stop = threading.Event()
_display = None
_context = None


def _backend_name() -> str:
    from ..backend import backend
    return backend.name


def _disable(reason: str) -> None:
    """与 Windows 侧同一条路：退出接管（不直接改状态，走 session）。"""
    try:
        from .. import session
        session.disable(reason)
    except Exception as exc:                            # noqa: BLE001
        print("[computer] linux stop takeover failed (%s): %s: %s"
              % (reason, type(exc).__name__, exc))


def injecting() -> bool:
    """agent 自己的注入窗口 —— 与 `x11_input._fake()` 共用一个判据。"""
    try:
        from . import x11_input
        return x11_input.injecting()
    except Exception:                                   # noqa: BLE001
        return False


def handle_event(event_type: int) -> None:
    """一个设备事件到了：物理的（不在注入窗口内）就退出接管。

    `2` = KeyPress、`4` = ButtonPress（X 的固定事件码；不用 import X 也能判）。
    """
    if _stop.is_set() or injecting():
        return
    if int(event_type) in (2, 4):
        _stop.set()
        _end_context()
        _disable("检测到你的键盘/鼠标输入")


def _end_context() -> None:
    global _context
    ctx, _context = _context, None
    if ctx is None or _display is None:
        return
    try:
        _display.record_disable_context(ctx)
        _display.flush()
    except Exception as exc:                            # noqa: BLE001
        print("[computer] XRecord failed to close the context: %s: %s" % (type(exc).__name__, exc))


def _record_loop(reply_parser, disp, ctx) -> None:
    """在独立线程里跑 `record_enable_context`（它会一直阻塞）。"""
    def callback(reply):
        try:
            if reply is None:
                return
            data = reply.data
            while data:
                event, data = reply_parser(data, disp)
                handle_event(event.type)
                if _stop.is_set():
                    return
        except Exception as exc:                        # noqa: BLE001
            print("[computer] XRecord callback error: %s: %s" % (type(exc).__name__, exc))
    try:
        disp.record_enable_context(ctx, callback)
    except Exception as exc:                            # noqa: BLE001
        print("[computer] XRecord stopped: %s: %s" % (type(exc).__name__, exc))


def start(our_pids: set[int]) -> tuple[bool, str]:
    """装钩子。返回 `(是否装上, 原因)`；装不上就不许启用（session 那边钉着）。"""
    global _thread, _display, _context
    name = _backend_name()
    if name != "x11":
        return False, ("Wayland 下观察不到全局输入（RemoteDesktop 授权未接），"
                       "急停做不了 —— 不启用接管")
    try:
        from Xlib import X
        from Xlib import display as _xd
        from Xlib.ext import record as _record
        from Xlib.protocol import rq as _rq
    except ImportError as exc:
        return False, "没装 python-xlib（pip install python-xlib）—— %s" % exc
    with _lock:
        if _thread is not None and _thread.is_alive():
            return True, ""
        _stop.clear()
        try:
            disp = _xd.Display()
            if not disp.has_extension("RECORD"):
                disp.close()
                return False, "X server 没有 RECORD 扩展 —— 装急停失败"
            ctx = disp.record_create_context(0, [_record.AllClients], [{
                "core_requests": (0, 0), "core_replies": (0, 0),
                "ext_requests": (0, 0, 0, 0), "ext_replies": (0, 0, 0, 0),
                "delivered_events": (0, 0),
                # 2..4 = KeyPress / KeyRelease / ButtonPress —— 物理输入的最小集。
                "device_events": (int(X.KeyPress), int(X.ButtonPress)),
                "errors": (0, 0),
                "client_started": False, "client_died": False,
            }])
        except Exception as exc:                        # noqa: BLE001
            return False, "连不上 X server / XRecord 起不来（%s: %s）" % (
                type(exc).__name__, exc)

        def parse(data, d):
            return _rq.EventField(None).parse_binary_value(data, d.display, None, None)

        _display = disp
        _context = ctx
        _thread = threading.Thread(target=_record_loop,
                                   args=(parse, disp, ctx), daemon=True,
                                   name="crannia-xrecord")
        _thread.start()
    return True, ""


def stop() -> None:
    global _thread
    with _lock:
        _stop.set()
        _end_context()
        t = _thread
        _thread = None
    #: 可能是钩子线程自己在关（急停 → session.disable → watch.stop）——
    #: 自己 join 自己会抛 RuntimeError。
    if t is not None and t.is_alive() and t is not threading.current_thread():
        t.join(timeout=2.0)
    global _display
    d, _display = _display, None
    if d is not None:
        try:
            d.close()
        except Exception:                               # noqa: BLE001
            pass


def running() -> bool:
    t = _thread
    return bool(t is not None and t.is_alive() and not _stop.is_set())
