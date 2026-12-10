# -*- coding: utf-8 -*-
"""Windows 后端 —— 薄适配器，转发到 `core/computer/win32.py`。

这里不实现任何能力，只做三件事：
1. 让 `win32.py` 的函数满足 `backend.py` 的协议；
2. 把 Windows 专属的概念（UIPI 完整性级别）翻译成跨平台的"能不能注入"；
3. 补 `report()` —— 权限面的统一读法。

`win32.py` 本身一行不改。
"""

from __future__ import annotations

from typing import Any

from .. import win32

__all__ = ["Window", "Permission"]


class Window:
    """窗口面。句柄类型是 `int`（HWND）。"""

    name = "win32"

    def enum_windows(self, *, include_invisible: bool = False,
                     include_cloaked: bool = False,
                     include_tool_windows: bool = False) -> list[Any]:
        return win32.enum_windows(include_invisible=include_invisible,
                                  include_cloaked=include_cloaked,
                                  include_tool_windows=include_tool_windows)

    def window_info(self, handle: Any) -> Any:
        return win32.window_info(int(handle))

    def window_health(self, handle: Any) -> dict:
        return win32.window_health(int(handle))

    def outer_rect(self, handle: Any) -> tuple[int, int, int, int]:
        return win32.outer_rect(int(handle))

    def activate(self, handle: Any) -> tuple[bool, str]:
        return win32.activate(int(handle))

    def is_foreground(self, handle: Any) -> bool:
        return win32.is_foreground(int(handle))

    def foreground(self) -> Any:
        return win32.foreground_hwnd()

    def point_hit(self, handle: Any, x: int, y: int) -> bool | None:
        return win32.point_hit(int(handle), int(x), int(y))

    def menu_items(self, handle: Any) -> list[tuple[int, str, tuple[int, int, int, int]]]:
        return win32.menu_items(int(handle))

    def cursor_pos(self) -> tuple[int, int] | None:
        return win32.cursor_pos()

    def restore_via_tray(self, title: str, exe: str = "") -> bool:
        return win32.restore_via_tray(title, exe)

    def shell_execute(self, target: str) -> tuple[bool, str]:
        return win32.shell_execute(target)


class Permission:
    """权限/健康面。

    `integrity_rid` 是 Windows 专属概念（UIPI：完整性级别低的进程不能往高的
    窗口注入）。这里翻译成跨平台的 `can_inject()`——"我们的完整性级别够不够"。
    """

    name = "win32"

    def lock_state(self):
        """锁屏检测 —— Windows 原生判据是 fail-closed（见 `win32.is_locked`）。

        拿不到 input desktop 时它返回 `True`，所以这里不会出现 `UNKNOWN`：
        Windows 有可靠的判据，读不到本身就意味着「锁着 / 不可交互」。
        """
        from ..backend import LockState
        return LockState.LOCKED if win32.is_locked() else LockState.UNLOCKED

    def our_pids(self) -> set[int]:
        return win32.our_pids()

    def can_inject(self) -> tuple[bool, str]:
        from core import i18n
        ours = win32.current_integrity_rid()
        if ours is None:
            return False, i18n.tr_fmt("读不到本进程的完整性级别（{platform}）",
                                      win32.IS_WINDOWS)
        return True, i18n.tr_fmt("完整性级别 0x{rid}", "%X" % ours)

    def elevated(self, target_pid: int) -> tuple[bool, str]:
        """目标进程是不是比我们权限高（UIPI 会静默挡掉注入）。

        读不到就返回"不高"——宁可让后面真的失败，也不要在这里误拒。
        """
        theirs = win32.integrity_rid(int(target_pid))
        ours = win32.current_integrity_rid()
        if theirs is None or ours is None:
            return False, ""
        if theirs > ours:
            return True, ("目标进程权限更高（0x%X > 0x%X）" % (theirs, ours))
        return False, ""

    def report(self) -> dict:
        """统一的权限报告。其他平台各自实现，但形状一样。"""
        from core import i18n
        items = []
        degraded = []
        try:
            locked = win32.is_locked()
        except Exception as exc:                            # noqa: BLE001
            locked = False
            degraded.append("lock_state")
            items.append({"name": i18n.t("锁屏状态"), "granted": False,
                          "how_to_fix": i18n.tr_fmt("读不到（{err}）",
                                                    type(exc).__name__)})
        else:
            items.append({"name": i18n.t("锁屏状态"), "granted": not locked,
                          "how_to_fix": (i18n.t("屏幕已锁定，注入已暂停")
                                         if locked else "")})
        ok, why = self.can_inject()
        items.append({"name": i18n.t("注入权限（UIPI）"), "granted": ok,
                      "how_to_fix": why})
        if not ok:
            degraded.append("input")
        return {"ok": ok and not locked, "platform": "win32", "backend": self.name,
                "items": items, "degraded": degraded}
