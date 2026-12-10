# -*- coding: utf-8 -*-
"""X11 无障碍树 —— AT-SPI2（与 Wayland 共用同一套）。

## 依赖门槛（硬）

AT-SPI2 的 Python 绑定是 PyGObject 的 typelib，不是 pip 包：
```
sudo apt install python3-gi gir1.2-atspi-2.0 at-spi2-core
```
`pip install PyGObject` 救不了——它要系统的 GObject introspection 数据。
没装就抛 `Unsupported` 并给出这条命令，不假装能读。

## 为什么值得做

截图 + 坐标点击在窗口一动、DPI 一变就失效；AT-SPI 给的是语义节点
（role / name / 坐标），点"保存"按钮不用自己算像素。

## 已知的树质量问题（平台事实，不是 bug）

- Qt / Chromium / Electron 的树常常是空的或只有根节点——它们不向 AT-SPI
  报告完整结构。这类应用只能退回截图 + 坐标。
- 树可能读着读着失效（应用重绘后旧节点作废）——所以 `path` 而不是节点
  引用，动作时重新解析（与 Windows 的 `path` 判据同一条）。
"""

from __future__ import annotations

__all__ = ["available", "snapshot", "invoke", "focus"]


def available() -> tuple[bool, str]:
    """AT-SPI2 能不能用。判据要能解释"为什么不可用"（按界面语言返回）。"""
    from core import i18n
    try:
        import gi
    except ImportError:
        return False, i18n.t(
            "需要 PyGObject：sudo apt install python3-gi "
            "gir1.2-atspi-2.0 at-spi2-core")
    try:
        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi
        Atspi.init()
    except Exception as exc:                            # noqa: BLE001
        return False, i18n.tr_fmt("AT-SPI2 初始化失败（{err}: {msg}）",
                                  type(exc).__name__, exc)
    return True, ""


def _atspi():
    """拿 Atspi 模块；不可用抛 Unsupported。"""
    ok, why = available()
    if not ok:
        from ..backend import Unsupported
        raise Unsupported("Linux 无障碍树不可用：%s" % why)
    import gi
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi
    return Atspi


def _find_app(Atspi, pid: int):
    """按 pid 找 AT-SPI 里的 application 节点。

    AT-SPI 的 application 对应一个进程，`get_process_id()` 就是 pid。
    找不到返回 None（应用没开无障碍，或已经退了）。
    """
    try:
        desktop = Atspi.get_desktop(0)
    except Exception:                                   # noqa: BLE001
        return None
    try:
        for i in range(desktop.get_child_count()):
            app = desktop.get_child_at_index(i)
            if app is None:
                continue
            try:
                if int(app.get_process_id()) == int(pid):
                    return app
            except Exception:                           # noqa: BLE001
                continue
    except Exception:                                   # noqa: BLE001
        return None
    return None


def _pid_of_window(hwnd: int) -> int:
    """窗口的 `_NET_WM_PID`。读不到返回 0。"""
    try:
        from Xlib import display as _xd
        d = _xd.Display()
        try:
            win = d.create_resource_object("window", int(hwnd))
            atom = d.intern_atom("_NET_WM_PID")
            p = win.get_full_property(atom, 0)
            return int(p.value[0]) if p and p.value else 0
        finally:
            d.close()
    except Exception:                                   # noqa: BLE001
        return 0


def _states_of(node) -> set[str]:
    try:
        return {str(s).upper() for s in (node.get_state_set().get_states() or [])}
    except Exception:                                   # noqa: BLE001
        return set()


def _text_of(node) -> str:
    """尽量读出节点的值/文本（Text 接口或 Value 接口）。"""
    try:
        if node.get_text_iface() is not None:
            return str(node.get_text(0, -1) or "")
    except Exception:                                   # noqa: BLE001
        pass
    try:
        return str(node.get_value_as_string() or "")
    except Exception:                                   # noqa: BLE001
        return ""


def snapshot(hwnd: int, *, max_elements: int = 250, max_depth: int = 12,
             include_offscreen: bool = False):
    """把窗口的 AT-SPI 树读成 `Snapshot`（与 Windows 同一结构）。

    `path` 是"从 app 根往下第几个孩子"，动作时重新解析 —— 节点引用会失效，
    路径不会（跟 Windows 那条判据同一条）。
    """
    from ..uia import Snapshot, UIElement
    Atspi = _atspi()
    pid = _pid_of_window(int(hwnd))
    if not pid:
        return Snapshot(hwnd=int(hwnd), elements=[], truncated=False,
                        focused_index=None, took_ms=0)
    app = _find_app(Atspi, pid)
    if app is None:
        # 应用没开无障碍（Qt/Chromium 常见）—— 返回空树，不编造节点。
        return Snapshot(hwnd=int(hwnd), elements=[], truncated=False,
                        focused_index=None, took_ms=0)

    import time
    t0 = time.monotonic()
    elements: list[UIElement] = []
    truncated = False
    focused: int | None = None

    def walk(node, path: tuple[int, ...]):
        nonlocal truncated, focused
        if len(elements) >= max_elements:
            truncated = True
            return
        if len(path) > max_depth:
            truncated = True
            return
        try:
            role = str(node.get_role_name() or "")
            name = str(node.get_name() or "")
            ext = node.get_extents(Atspi.CoordType.SCREEN)
            rect = (int(ext.x), int(ext.y),
                    int(ext.x + ext.width), int(ext.y + ext.height))
            st = _states_of(node)
            idx = len(elements)
            el = UIElement(
                index=idx, path=path, name=name, control_type=role,
                automation_id="", class_name="", rect=rect,
                enabled="ENABLED" in st or "SENSITIVE" in st,
                offscreen="SHOWING" not in st,
                focusable="FOCUSABLE" in st,
                value=_text_of(node), native_hwnd=int(hwnd))
            if "FOCUSED" in st and focused is None:
                focused = idx
            elements.append(el)
            try:
                n = node.get_child_count()
            except Exception:                           # noqa: BLE001
                n = 0
            for i in range(n):
                child = node.get_child_at_index(i)
                if child is not None:
                    walk(child, path + (i,))
        except Exception:                               # noqa: BLE001
            return

    walk(app, ())
    if not include_offscreen:
        elements = [e for e in elements if not e.offscreen]
        for i, e in enumerate(elements):
            e.index = i
    return Snapshot(hwnd=int(hwnd), elements=elements, truncated=truncated,
                    focused_index=focused,
                    took_ms=int((time.monotonic() - t0) * 1000))


def _resolve(hwnd: int, path: tuple[int, ...]):
    """按 path 重新解析节点（节点引用会失效，路径不会）。"""
    Atspi = _atspi()
    pid = _pid_of_window(int(hwnd))
    app = _find_app(Atspi, pid) if pid else None
    if app is None:
        from ..uia import UIAError
        raise UIAError("找不到这个窗口的无障碍树（应用可能没开无障碍）")
    node = app
    for i in path:
        node = node.get_child_at_index(int(i))
        if node is None:
            from ..uia import UIAError
            raise UIAError("树变了：路径 %s 上的节点已经不在了 —— 重新观察" % (path,))
    return node


def invoke(hwnd: int, path: tuple[int, ...]) -> None:
    """对节点执行"点击"动作（AT-SPI 的 Action 接口，不需要坐标）。"""
    node = _resolve(hwnd, path)
    try:
        n = node.get_action_iface().get_n_actions() if node.get_action_iface() else 0
    except Exception:                                   # noqa: BLE001
        n = 0
    if not n:
        from ..uia import UIAError
        raise UIAError("这个节点没有可执行的动作 —— 改用坐标点击")
    try:
        node.get_action_iface().do_action(0)
    except Exception as exc:                            # noqa: BLE001
        from ..uia import UIAError
        raise UIAError("动作执行失败（%s: %s）" % (type(exc).__name__, exc))


def focus(hwnd: int, path: tuple[int, ...]) -> None:
    """把焦点给节点（AT-SPI Component 接口）。GTK4 可能拒绝。"""
    node = _resolve(hwnd, path)
    try:
        ok = node.get_component_iface().grab_focus()
    except Exception as exc:                            # noqa: BLE001
        from ..uia import UIAError
        raise UIAError("焦点请求失败（%s: %s）" % (type(exc).__name__, exc))
    if not ok:
        from ..uia import UIAError
        raise UIAError("节点拒绝获取焦点（GTK4 常见）—— 改用 `focus_window`")
