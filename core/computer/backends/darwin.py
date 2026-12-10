# -*- coding: utf-8 -*-
"""macOS 后端 —— 占位，未实现。

macOS 版本还没上线，这一层只保证抽象层在三平台都能加载。
每个能力都抛 `Unsupported` 并说清缺什么，不做"假装支持"。

将来实现时的落点（调研结论，详见 `Linux接管调研-2026-12-10.md` 同源资料）：
- 屏幕：ScreenCaptureKit（`CGWindowListCreateImage` 已废弃但仍可用）
- 输入：`CGEventPost`（PyObjC `Quartz`）
- 窗口 + 无障碍：同一个 API（AXUIElement / Accessibility，PyObjC `ApplicationServices`）
- 权限：两个独立 TCC —— Accessibility（输入/AX）与 Screen Recording（截图），
  `AXIsProcessTrustedWithOptions` 可主动弹窗；ScreenCaptureKit 无权限返回 -3801
- 坑：adhoc 签名每次 build 的 cdhash 变，TCC 授权会反复失效；
  AX 会"静默返回空"（权限刚勾上 / 跨 Space），不等于没窗口
"""

from __future__ import annotations

from typing import Any

__all__ = ["Window", "Permission"]

_NOT_YET = ("macOS 接管后端尚未实现（当前为占位）。"
            "实现落点：ScreenCaptureKit / CGEventPost / AXUIElement。")


class Window:
    name = "darwin"

    def _raise(self, what: str):
        from ..backend import Unsupported
        raise Unsupported("macOS：%s —— %s" % (what, _NOT_YET))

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


class Permission:
    name = "darwin"

    def lock_state(self):
        from ..backend import Unsupported
        raise Unsupported("macOS：锁屏检测 —— %s" % _NOT_YET)

    def our_pids(self) -> set[int]:
        from ..backend import Unsupported
        raise Unsupported("macOS：进程树 —— %s" % _NOT_YET)

    def can_inject(self) -> tuple[bool, str]:
        from ..backend import Unsupported
        raise Unsupported("macOS：注入权限 —— %s" % _NOT_YET)

    def elevated(self, target_pid: int) -> tuple[bool, str]:
        from ..backend import Unsupported
        raise Unsupported("macOS：目标权限比较 —— %s" % _NOT_YET)

    def report(self) -> dict:
        # 报告不许抛——它的用途就是回答"现在能不能用"。
        return {"ok": False, "platform": "darwin", "backend": "darwin",
                "items": [
                    {"name": "接管后端", "granted": False, "how_to_fix": _NOT_YET},
                    {"name": "Accessibility（TCC）", "granted": False,
                     "how_to_fix": "未实现；将来需在 系统设置 → 隐私与安全性 → 辅助功能 授权"},
                    {"name": "Screen Recording（TCC）", "granted": False,
                     "how_to_fix": "未实现；将来需在 系统设置 → 隐私与安全性 → 屏幕录制 授权"},
                ],
                "degraded": ["window", "permission"]}
