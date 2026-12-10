# -*- coding: utf-8 -*-
"""Linux X11 后端 —— 纯 X11 协议，零权限门槛。

## 为什么 X11 不需要 udev / portal

Wayland 的安全模型是"应用只能看见自己的窗口"，所以注入要 `/dev/uinput`、
截图要 portal 授权。X11 反过来：任何连上 X server 的客户端都能看全局、
发合成事件——这是 X11 的既有模型，不是漏洞。所以这一层：
- 注入用 XTest（`XTestFakeMotionEvent` / `XTestFakeButtonEvent` / `XTestFakeKeyEvent`）
- 截图用 `XGetImage`
- 窗口枚举用 `XQueryTree` + EWMH（`_NET_CLIENT_LIST` / `_NET_ACTIVE_WINDOW`）
不需要 root、不需要 udev 规则、不需要授权弹窗。

## 本轮实现范围

窗口面 + 权限面：完整实现（纯逻辑，可脱离 X server 测协议细节）。
截图 / 输入 / 无障碍：由 `capture.py` / `input.py` / `uia.py` 在入口按
`backend.name == "x11"` 分派到 `x11_capture` / `x11_input` / `x11_a11y`；
`report()` 按真实依赖逐面报（a11y 要系统 gi，截图/输入只要 python-xlib）。

## 未在真机验证

开发机是 Windows，这一层的 X11 协议调用没有在真实 X server 上跑过。
窗口面的解析逻辑（EWMH 属性、几何换算）用假 Display 测了，
但 `Xlib` 的真实返回形状要等 Linux 真机核对。
"""

from __future__ import annotations

from typing import Any

__all__ = ["Window", "Permission", "available"]

#: EWMH 属性名（都是 `_NET_*` 约定）。
_NET_CLIENT_LIST = "_NET_CLIENT_LIST"
_NET_ACTIVE_WINDOW = "_NET_ACTIVE_WINDOW"
_NET_WM_NAME = "_NET_WM_NAME"
_NET_WM_PID = "_NET_WM_PID"
_NET_WM_STATE = "_NET_WM_STATE"
_NET_WM_STATE_HIDDEN = "_NET_WM_STATE_HIDDEN"


def available() -> tuple[bool, str]:
    """X11 能不能用：装了 python-xlib 且 `DISPLAY` 可达。

    返回 `(可用, 原因)`。判据要能解释"为什么不可用"，因为这一条会出现在
    用户的启用提示里 —— 所以原因按当前界面语言翻一次再返回。
    """
    from core import i18n
    try:
        from Xlib import display as _xd
    except ImportError:
        return False, i18n.t("python-xlib 未安装（Linux 上 pip install python-xlib）")
    try:
        d = _xd.Display()
        d.close()
    except Exception as exc:                                # noqa: BLE001
        return False, i18n.tr_fmt(
            "X server 连接失败（DISPLAY={display}，{err}）",
            __import__("os").environ.get("DISPLAY", ""), type(exc).__name__)
    return True, ""


def _atom(disp, name: str):
    return disp.intern_atom(name)


def _prop(disp, win, name: str, default=None):
    """读一个属性；读不到返回 `default`（属性不存在是常态，不是错误）。"""
    try:
        atom = _atom(disp, name)
        p = win.get_full_property(atom, 0)
        return p.value if p else default
    except Exception:                                       # noqa: BLE001
        return default


def _first_int(value) -> int:
    """属性值可能是 int 或 array('I')，统一取第一个。"""
    if value is None:
        return 0
    try:
        return int(value[0]) if hasattr(value, "__getitem__") else int(value)
    except (TypeError, ValueError, IndexError):
        return 0


def _decode_text(value) -> str:
    """`_NET_WM_NAME` 是 UTF8_STRING；`WM_NAME` 可能是 latin-1。"""
    if value is None:
        return ""
    if isinstance(value, bytes):
        for enc in ("utf-8", "latin-1"):
            try:
                return value.decode(enc)
            except UnicodeDecodeError:
                continue
        return ""
    return str(value)


def _to_int(value) -> int:
    """把 atom / 属性值转 int；转不了返回 -1（不抛）。

     atom 在真实 X11 里是 int，但不同 python-xlib 版本 / 假对象可能给字符串。
    这里容错，避免"一个属性形状不对就让整个窗口消失"。
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        return -1


class _WindowInfo:
    """X11 的窗口信息。字段对齐 `win32.WindowInfo`，但 `handle` 是 X11 window id。

     不叫 `hwnd`：那是 Windows 的概念。跨平台代码只认 `handle`，
    否则将来每个后端都要编一个假 hwnd。
    """

    __slots__ = ("handle", "pid", "exe", "exe_path", "title", "class_name",
                 "rect", "visible", "minimized", "cloaked", "started")

    def __init__(self, **kw):
        for name in self.__slots__:
            setattr(self, name, kw.get(name, 0 if name in ("handle", "pid", "started")
                                       else "" if isinstance(kw.get(name), str) else None))
        # 兜底：rect 必须是四元组
        if not isinstance(self.rect, tuple) or len(self.rect) != 4:
            self.rect = (0, 0, 0, 0)

    @property
    def width(self) -> int:
        return max(0, self.rect[2] - self.rect[0])

    @property
    def height(self) -> int:
        return max(0, self.rect[3] - self.rect[1])

    @property
    def label(self) -> str:
        return self.title or self.exe or self.class_name or ("窗口 %s" % self.handle)


class Window:
    """窗口面（X11）。每个方法自己开/关 Display —— 简单、无跨线程状态。"""

    name = "x11"

    def _display(self):
        from Xlib import display as _xd
        return _xd.Display()

    def _root(self, disp):
        return disp.screen().root

    def _client_list(self, disp) -> list:
        """顶层窗口列表。

         先试 EWMH 的 `_NET_CLIENT_LIST`；没有窗口管理器时这个属性不存在
        （WSLg、Xvfb、裸 X 会话都这样），此时退到 `root.query_tree().children`
        —— 那是 X11 原生的顶层窗口枚举，不依赖 WM。

        这条是真机验证发现的：WSLg 下 `_NET_CLIENT_LIST` 是空的，
        只走 EWMH 会"一个窗口都看不到"，而窗口明明在那儿。
        """
        root = self._root(disp)
        raw = _prop(disp, root, _NET_CLIENT_LIST, []) or []
        if raw:
            return [int(w) for w in raw]
        # 没有 EWMH：退原生 query_tree。
        #    children 是 Window 对象，不是 int —— 必须取 `.id`。
        #   直接 `int(w)` 会抛 TypeError，被下面的 except 吞成空列表，
        #   症状是"窗口明明在、枚举却一个都没有"（WSLg 真机踩到的）。
        try:
            tree = root.query_tree()
            out = []
            for w in (tree.children or []):
                wid = getattr(w, "id", None)
                if wid is None:
                    try:
                        wid = int(w)
                    except (TypeError, ValueError):
                        continue
                out.append(int(wid))
            return out
        except Exception:                               # noqa: BLE001
            return []

    def _to_info(self, disp, wid: int) -> _WindowInfo | None:
        """把一个 X11 窗口读成 `WindowInfo`。

         分步容错而不是一个大 try：只有"窗口根本读不到几何"才算失败
        （返回 None）；标题/pid/类名读不到是常态，用默认值。
        一个大 try 会把真实 bug 静默吞成 None —— 模型看到"窗口不存在"，
        却在任何日志里都查不出原因。
        """
        try:
            win = disp.create_resource_object("window", int(wid))
            g = win.get_geometry()
        except Exception as exc:                        # noqa: BLE001
            print("[x11] window %s has no readable geometry (%s: %s) — skipped"
                  % (wid, type(exc).__name__, exc))
            return None
        # 转成根窗口坐标系（`get_geometry` 给的是相对父窗口的）
        try:
            pos = win.translate_coords(self._root(disp), 0, 0)
            x, y = -pos.x, -pos.y
        except Exception:                               # noqa: BLE001
            x = y = 0
        title = _decode_text(_prop(disp, win, _NET_WM_NAME)) \
            or _decode_text(_prop(disp, win, "WM_NAME"))
        pid = _first_int(_prop(disp, win, _NET_WM_PID))
        cls = _prop(disp, win, "WM_CLASS", b"")
        try:
            class_name = _decode_text(cls[1]) if hasattr(cls, "__getitem__") and len(cls) > 1 \
                else _decode_text(cls)
        except Exception:                               # noqa: BLE001
            class_name = ""
        states = _prop(disp, win, _NET_WM_STATE, []) or []
        hidden_atom = _to_int(_atom(disp, _NET_WM_STATE_HIDDEN))
        minimized = hidden_atom >= 0 and any(_to_int(s) == hidden_atom for s in states)
        return _WindowInfo(
            handle=int(wid), pid=pid, exe=(class_name or "").lower(),
            exe_path="", title=title, class_name=class_name,
            rect=(int(x), int(y), int(x + g.width), int(y + g.height)),
            visible=not minimized, minimized=minimized, cloaked=False, started=0)

    def enum_windows(self, *, include_invisible: bool = False,
                     include_cloaked: bool = False,
                     include_tool_windows: bool = False) -> list[Any]:
        disp = self._display()
        try:
            out = []
            for wid in self._client_list(disp):
                info = self._to_info(disp, wid)
                if info is None:
                    continue
                if not include_invisible and not info.visible:
                    continue
                out.append(info)
            return out
        finally:
            disp.close()

    def window_info(self, handle: Any) -> Any:
        disp = self._display()
        try:
            return self._to_info(disp, int(handle))
        finally:
            disp.close()

    def window_health(self, handle: Any) -> dict:
        """X11 没有 UIPI / hung 检测，能给的只有"存在/可见/前台"。"""
        disp = self._display()
        try:
            info = self._to_info(disp, int(handle))
            if info is None:
                return {"exists": False, "visible": False, "enabled": False,
                        "hung": False, "active": False, "focus": False,
                        "point_hit": False}
            active = self.foreground() == int(handle)
            return {"exists": True, "visible": info.visible, "enabled": True,
                    "hung": False, "active": active, "focus": active,
                    "point_hit": None}
        finally:
            disp.close()

    def outer_rect(self, handle: Any) -> tuple[int, int, int, int]:
        info = self.window_info(handle)
        if info is None:
            from ..backend import BackendError
            raise BackendError("窗口 %s 不存在" % handle)
        return info.rect

    def activate(self, handle: Any) -> tuple[bool, str]:
        """用 EWMH `_NET_ACTIVE_WINDOW` 请窗口管理器把窗口带到前台。

        X11 里"能不能到前台"由 WM 决定（有的 WM 会拒绝后台进程的请求），
        所以失败要如实说，不假装成功。
        """
        disp = self._display()
        try:
            root = self._root(disp)
            from Xlib import X
            atom = _atom(disp, _NET_ACTIVE_WINDOW)
            ev = __import__("Xlib.protocol.event", fromlist=["ClientMessage"]).ClientMessage(
                window=disp.create_resource_object("window", int(handle)),
                client_type=atom, data=(32, [1, X.CurrentTime, 0, 0, 0]))
            root.send_event(ev, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
            disp.flush()
            return True, "已请窗口管理器激活"
        except Exception as exc:                        # noqa: BLE001
            return False, "激活失败（%s: %s）" % (type(exc).__name__, exc)
        finally:
            disp.close()

    def is_foreground(self, handle: Any) -> bool:
        return self.foreground() == int(handle)

    def foreground(self) -> Any:
        disp = self._display()
        try:
            raw = _prop(disp, self._root(disp), _NET_ACTIVE_WINDOW, 0)
            return _first_int(raw)
        finally:
            disp.close()

    def point_hit(self, handle: Any, x: int, y: int) -> bool | None:
        """落点属于哪个窗口。X11 能查（`query_pointer` 的 child）。"""
        disp = self._display()
        try:
            root = self._root(disp)
            q = root.query_pointer()
            child = getattr(q, "child", None)
            return int(child) == int(handle) if child else False
        except Exception:                               # noqa: BLE001
            return None
        finally:
            disp.close()

    def menu_items(self, handle: Any) -> list[tuple[int, str, tuple[int, int, int, int]]]:
        """X11 没有"菜单项表"这个概念（GTK/Qt 菜单是自绘的）。

        如实返回空 —— 菜单项要靠 AT-SPI 树拿，那是 a11y 面的事。
        """
        return []

    def cursor_pos(self) -> tuple[int, int] | None:
        disp = self._display()
        try:
            q = self._root(disp).query_pointer()
            return (int(q.root_x), int(q.root_y))
        except Exception:                               # noqa: BLE001
            return None
        finally:
            disp.close()

    def restore_via_tray(self, title: str, exe: str = "") -> bool:
        """X11 没有统一托盘协议（有 `_NET_SYSTEM_TRAY` 但不通用）。

        如实返回 False —— 调用方会退到"请用户手动打开"。
        """
        return False

    def shell_execute(self, target: str) -> tuple[bool, str]:
        """启动程序。用 `subprocess.Popen` 而不是 X11 API（X11 不负责启动进程）。

        不经过 shell，避免把目标串当命令解释。
        """
        import shutil
        import subprocess
        exe = shutil.which(target)
        if not exe:
            return False, "找不到可执行文件：%s" % target
        try:
            subprocess.Popen([exe], start_new_session=True)
            return True, "已启动 %s" % exe
        except OSError as exc:
            return False, "启动失败（%s: %s）" % (type(exc).__name__, exc)


class Permission:
    """权限/健康面（X11）。

    X11 的"权限"比 Wayland 简单得多：连上 X server 就什么都能做。
    真正要防的是"锁屏时别往密码框里打字"和"别跟用户抢键盘"。
    """

    name = "x11"

    def lock_state(self):
        """锁屏检测 —— 三态（见 `_linux_lock`）。

        X11 没有统一 API：先问 freedesktop / GNOME 的 D-Bus 屏保接口，
        再问 logind；都读不到就给 `UNKNOWN`（不是「没锁」）。
        调用方对 `UNKNOWN` 的处理是策略，不是这里的事 —— 这里只保证
        「读不到」不会伪装成「确定没锁」。
        """
        from . import _linux_lock
        return _linux_lock.probe()

    def our_pids(self) -> set[int]:
        """本进程树。用 psutil（已有依赖），跨平台一致。"""
        try:
            import os
            import psutil
            me = psutil.Process(os.getpid())
            return {me.pid} | {c.pid for c in me.children(recursive=True)}
        except Exception:                               # noqa: BLE001
            import os
            return {os.getpid()}

    def can_inject(self) -> tuple[bool, str]:
        """X11 下能不能注入：连得上 X server 就能。"""
        ok, why = available()
        return ok, why or "X11 无注入限制"

    def elevated(self, target_pid: int) -> tuple[bool, str]:
        """X11 没有 UIPI 那种完整性级别隔离 —— 不存在"够不到"。

        如实返回"不高"：X11 下所有客户端平权。
        """
        return False, ""

    def report(self) -> dict:
        """逐面报真实状态 —— 以实现为准，不以"这一轮做了多少"为准。

        修前这里把 capture / input / a11y 一律标"本轮未实现"并列进 degraded，
        而三个模块（`x11_capture` / `x11_input` / `x11_a11y`）已经实现并在
        `capture.py` / `input.py` / `uia.py` 的入口分派过来 —— 用户会被告知
        "不能用"（评审 B2）。
        """
        from core import i18n
        ok, why = available()
        items = [{"name": i18n.t("X11 连接"), "granted": ok, "how_to_fix": why}]
        degraded: list[str] = []
        if not ok:
            # 连不上 X server：五个面都别装能用。
            degraded = ["window", "permission", "capture", "input", "a11y"]
            return {"ok": False, "platform": "linux", "backend": self.name,
                    "items": items, "degraded": degraded}
        # 截图与输入只依赖 python-xlib（`available()` 已验过）；a11y 另外要系统 gi。
        items.append({"name": i18n.t("截图（XGetImage）"), "granted": True,
                      "how_to_fix": ""})
        items.append({
            "name": i18n.t("输入（XTest）"), "granted": True, "how_to_fix": "",
            "note": i18n.t("非 ASCII 需要粘贴：请在安装 xclip 或 xsel"
                           "（或用 input_method=paste）后重试"),
        })
        try:
            from . import x11_a11y
            a_ok, a_why = x11_a11y.available()
        except Exception as exc:                        # noqa: BLE001
            a_ok, a_why = False, i18n.tr_fmt(
                "AT-SPI2 初始化失败（{err}: {msg}）",
                type(exc).__name__, exc)
        items.append({"name": i18n.t("无障碍树（AT-SPI2）"), "granted": a_ok,
                      "how_to_fix": "" if a_ok else a_why})
        if not a_ok:
            degraded.append("a11y")
        # 中文 / emoji 的正路：写剪贴板 + Ctrl+V。两条工具任选其一。
        import shutil
        clip = bool(shutil.which("xclip") or shutil.which("xsel"))
        items.append({
            "name": i18n.t("剪贴板粘贴（xclip/xsel）"), "granted": clip,
            "how_to_fix": "" if clip else i18n.t(
                "请安装 xclip 或 xsel 后尝试粘贴 中文 / emoji"),
        })
        # 急停是启用的一部分；只报"装上了"。
        items.append({
            "name": i18n.t("急停钩子（XRecord）"), "granted": True,
            "how_to_fix": "",
        })
        return {"ok": True, "platform": "linux", "backend": self.name,
                "items": items, "degraded": degraded}
