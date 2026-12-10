# -*- coding: utf-8 -*-
"""Linux Wayland 后端 —— 能做的做，做不到的如实拒绝。

## Wayland 与 X11 的根本差异

Wayland 的安全模型：应用默认只能看见自己的窗口。所以：

| 能力 | X11 | Wayland |
|---|---|---|
| 窗口枚举 | ✅ XQueryTree | ❌ 做不到（原生 surface 对别的客户端不可见） |
| 截图 | ✅ XGetImage | 需 portal 授权，或 wlr-screencopy（仅 wlroots） |
| 注入 | ✅ XTest | 需 portal RemoteDesktop（libei），或 `/dev/uinput`（要权限） |

窗口枚举在 Wayland 下永远做不到，这是设计而非缺陷。我们不编一个假列表出来。

## 三条现实路径

1. portal（GNOME/KDE 都有）：`org.freedesktop.portal.Screenshot` 截图、
   `RemoteDesktop` 注入。首次要用户点一次授权，之后桌面记住。
2. `/dev/uinput`：写内核输入事件，应用分不出真假。需要 udev 规则给权限。
3. wlroots 协议（Sway/Hyprland）：`wlr-screencopy` / `virtual-keyboard`。
   GNOME/KDE 不实现这些。

## 本文件的实现状态（诚实标注）

- `available()` / `report()`：完整实现，能力探测可脱离图形会话验证
- 截图 / 注入：未实现（本文件只做 portal / uinput 的可用性探测）。
  所以 `can_inject()` 恒 False —— 宁可启用被拒，也不给一个"装上了但打不出字"的后端
- 窗口枚举：如实拒绝

## WSLg 的实测结论（2026-12-10）

`XDG_SESSION_TYPE` 空、无 `xdg-desktop-portal`（`ServiceUnknown`）、
`/dev/uinput` 是 `root:root 0600` 且用户不在 input 组 —— 三条路全不通。
这不是代码问题，是环境缺件。真 GNOME/KDE 桌面才有 portal。
"""

from __future__ import annotations

import os
import shutil
import subprocess
from typing import Any

__all__ = ["Window", "Permission", "available", "portal_available", "uinput_available"]


def _have(tool: str) -> bool:
    return bool(shutil.which(tool))


def portal_available() -> tuple[bool, str]:
    """`xdg-desktop-portal` 在不在。判据是 D-Bus 服务能不能解析到。"""
    from core import i18n
    if not _have("gdbus"):
        return False, i18n.t("没有 gdbus（装 glib2.0-bin）")
    try:
        out = subprocess.run(
            ["gdbus", "introspect", "--session",
             "--dest", "org.freedesktop.portal.Desktop",
             "--object-path", "/org/freedesktop/portal/desktop"],
            capture_output=True, text=True, timeout=3)
        if out.returncode == 0:
            return True, ""
        err = (out.stderr or "").strip()
        if "ServiceUnknown" in err or "not provided" in err:
            return False, i18n.t(
                "xdg-desktop-portal 未安装，请尝试安装 xdg-desktop-portal 和 "
                "xdg-desktop-portal-gnome（或 -kde）")
        return False, i18n.tr_fmt("portal 探测失败（{err}）", err[:80])
    except Exception as exc:                            # noqa: BLE001
        return False, i18n.tr_fmt("portal 探测异常（{err}: {msg}）",
                                  type(exc).__name__, exc)


def uinput_available() -> tuple[bool, str]:
    """`/dev/uinput` 能不能写。"""
    from core import i18n
    path = "/dev/uinput"
    if not os.path.exists(path):
        return False, i18n.t("没有 /dev/uinput（内核模块 uinput 未加载？）")
    if os.access(path, os.W_OK):
        return True, ""
    try:
        st = os.stat(path)
        return False, i18n.tr_fmt(
            "/dev/uinput 不可写（{mode} {owner}）—— 需要 udev 规则："
            "SUBSYSTEM==\"misc\", KERNEL==\"uinput\", "
            "TAG+=\"uaccess\", MODE=\"0660\"",
            "%o" % (st.st_mode & 0o777), "root:root")
    except Exception as exc:                            # noqa: BLE001
        return False, i18n.tr_fmt("读不到 /dev/uinput 权限（{err}）",
                                  type(exc).__name__)


def available() -> tuple[bool, str]:
    """Wayland 后端能不能用：有 WAYLAND_DISPLAY，且至少有一条路径通。

    只连上 Wayland 不够 —— 没有 portal 也没有 uinput 时，"看"和"动"都做不了，
    这时如实说不可用，而不是给一个连上了却什么都干不了的后端。
    """
    from core import i18n
    if not os.environ.get("WAYLAND_DISPLAY"):
        return False, i18n.t("非 Wayland 会话（没有 WAYLAND_DISPLAY）")
    p_ok, p_why = portal_available()
    u_ok, u_why = uinput_available()
    if p_ok or u_ok:
        return True, ""
    return False, i18n.tr_fmt(
        "Wayland 会话可用但缺少两条路：portal（{portal}）/ uinput（{uinput}）",
        p_why, u_why)


class Window:
    """窗口面（Wayland）—— 大部分如实拒绝。

    Wayland 的顶层窗口列表不是客户端能拿到的东西。这里不编造假数据：
    需要窗口列表就用 X11 会话，或让目标应用跑 XWayland。
    """

    name = "wayland"

    def _unsupported(self, what: str):
        from ..backend import Unsupported
        raise Unsupported(
            "Wayland 下做不到「%s」—— 应用只能看见自己的窗口，这是协议设计。"
            "改用 X11 会话、或让目标跑 XWayland（QT_QPA_PLATFORM=xcb / GDK_BACKEND=x11）" % what)

    def enum_windows(self, **kw):
        self._unsupported("枚举窗口")

    def window_info(self, handle):
        self._unsupported("按 id 查窗口")

    def window_health(self, handle):
        self._unsupported("窗口健康")

    def outer_rect(self, handle):
        self._unsupported("窗口几何")

    def activate(self, handle):
        self._unsupported("激活窗口")

    def is_foreground(self, handle):
        self._unsupported("前台判断")

    def foreground(self):
        self._unsupported("前台窗口")

    def point_hit(self, handle, x, y):
        self._unsupported("落点命中")

    def menu_items(self, handle):
        return []       # Wayland 没有菜单表概念，如实返回空（不是拒绝，是没有）

    def cursor_pos(self):
        """Wayland 下读不到全局光标位置（指针归合成器管）。

        如实返回 None —— 调用方会退到"用相对移动"，而不是拿到一个假坐标。
        """
        return None

    def restore_via_tray(self, title: str, exe: str = "") -> bool:
        return False    # 没有统一托盘协议

    def shell_execute(self, target: str) -> tuple[bool, str]:
        """启动程序。与 Wayland 无关，用 subprocess。"""
        exe = shutil.which(target)
        if not exe:
            return False, "找不到可执行文件：%s" % target
        try:
            subprocess.Popen([exe], start_new_session=True)
            return True, "已启动 %s" % exe
        except OSError as exc:
            return False, "启动失败（%s: %s）" % (type(exc).__name__, exc)


class Permission:
    """权限/健康面（Wayland）—— 这是本后端最有价值的部分：说清缺什么。"""

    name = "wayland"

    def lock_state(self):
        """锁屏检测 —— 三态（与 X11 共用 `_linux_lock`）。

        锁屏时必须停注入：Wayland 的注入是内核级真实事件，锁屏焦点在
        密码框上，误打就会把密码塞进去。读不到时给 `UNKNOWN`，由调用方
        按会话确认处理，不在这里猜。
        """
        from . import _linux_lock
        return _linux_lock.probe()

    def our_pids(self) -> set[int]:
        try:
            import psutil
            me = psutil.Process(os.getpid())
            return {me.pid} | {c.pid for c in me.children(recursive=True)}
        except Exception:                               # noqa: BLE001
            return {os.getpid()}

    def can_inject(self) -> tuple[bool, str]:
        """能不能注入：本版恒 False —— Wayland 的截图 / 注入还没实现。

        修前这里只要 portal 或 uinput 探测通过就返回 True，而注入路径压根不存在
        -> `session.enable()` 会放行一个打不出字/拍不了图的后端（评审 B3）。
        探测结果仍逐条报给用户（`report()`），只是不许拿它当"能用"。
        """
        from core import i18n
        p_ok, p_why = portal_available()
        u_ok, u_why = uinput_available()
        p_txt = i18n.t("可用") if p_ok else i18n.tr_fmt("不可用：{why}", p_why)
        u_txt = i18n.t("可写") if u_ok else i18n.tr_fmt("不可写：{why}", u_why)
        return False, i18n.tr_fmt(
            "Wayland 截图 / 注入尚未实现（portal {portal}；uinput {uinput}）。"
            "X11 会话下可用", p_txt, u_txt)

    def elevated(self, target_pid: int) -> tuple[bool, str]:
        return False, ""    # Wayland 没有 UIPI 那套

    def report(self) -> dict:
        """逐项说清每条路通不通 —— 这是用户唯一能看到"该补什么"的地方。"""
        from core import i18n
        items = []
        degraded: list[str] = []
        wl = os.environ.get("WAYLAND_DISPLAY") or ""
        items.append({"name": i18n.t("Wayland 会话"), "granted": bool(wl),
                      "how_to_fix": "" if wl else i18n.t("非 Wayland 会话")})
        p_ok, p_why = portal_available()
        items.append({"name": "xdg-desktop-portal", "granted": p_ok,
                      "how_to_fix": p_why})
        u_ok, u_why = uinput_available()
        items.append({"name": "/dev/uinput", "granted": u_ok,
                      "how_to_fix": u_why})
        #  截图 / 注入本版没有实现（只有探测）—— 不管环境齐不齐都要标降级。
        #   修前只要 portal/uinput 探测通过就不标，等于告诉用户"能用"（评审 B3）。
        degraded.extend(["capture", "input"])
        items.append({"name": i18n.t("截图（portal）"), "granted": False,
                      "how_to_fix": i18n.t("此功能暂未实现")})
        items.append({"name": i18n.t("输入（uinput / RemoteDesktop）"),
                      "granted": False,
                      "how_to_fix": i18n.t(
                          "此功能暂未实现，尝试在 X11 会话下使用")})
        # 窗口枚举在 Wayland 下永远降级 —— 这是设计，不是缺件。
        degraded.append("window")
        items.append({"name": i18n.t("窗口枚举"), "granted": False,
                      "how_to_fix": i18n.t("Wayland 下不可用")})
        ok = False    # 没有一条"看/动"的路是用得上的。
        return {"ok": ok, "platform": "linux", "backend": self.name,
                "items": items, "degraded": sorted(set(degraded))}
