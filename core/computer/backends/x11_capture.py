# -*- coding: utf-8 -*-
"""X11 截图 —— `XGetImage`，不需要 portal 授权。

Wayland 必须走 `xdg-desktop-portal`（应用看不到别人的窗口），X11 不需要：
连上 X server 就能读任意窗口的像素。所以这一层零授权、零权限。

## 与 Windows 的差异（要如实标）

- cloaked 不存在：那是 Windows 虚拟桌面的概念。X11 只有 `_NET_WM_STATE_HIDDEN`
  （最小化），已在 `WindowInfo.minimized` 里表达。
- 被遮挡的窗口照样能拍：`XGetImage` 读的是窗口自己的内容，不是屏幕。
  这是好事，但别指望它反映"用户此刻看到的样子"——浮层不会出现在图里。
- 不可见窗口拍出来可能是垃圾：X11 对未映射窗口的像素没有保证。
  拍不到就说拍不到，不返回一张全黑的图让模型以为它看见了。
"""

from __future__ import annotations

import io

__all__ = ["capture_window"]


def _result(png: bytes, w: int, h: int, rect, notes=None, overlays=None):
    """构造 `CaptureResult`（延迟 import 避免与 capture.py 循环）。"""
    from ..capture import CaptureResult
    return CaptureResult(png=png, width=int(w), height=int(h), rect=rect,
                         notes=list(notes or []), overlays=list(overlays or []))


def capture_window(hwnd: int, *, allow_screen_fallback: bool = True):
    """按窗口截图。`hwnd` 是 X11 window id（跨平台代码统一叫 handle）。"""
    from ..capture import CaptureError
    try:
        from Xlib import X, display as _xd
    except ImportError as exc:
        raise CaptureError(
            "Linux X11 截图需要 python-xlib（pip install python-xlib）—— %s" % exc)
    from PIL import Image

    disp = _xd.Display()
    try:
        win = disp.create_resource_object("window", int(hwnd))
        try:
            g = win.get_geometry()
        except Exception as exc:                        # noqa: BLE001
            raise CaptureError("窗口已经不在了（%s）" % type(exc).__name__)
        # 转到根坐标（`get_geometry` 给的是相对父窗口）
        try:
            pos = win.translate_coords(disp.screen().root, 0, 0)
            ox, oy = -pos.x, -pos.y
        except Exception:                               # noqa: BLE001
            ox = oy = 0
        w, h = int(g.width), int(g.height)
        if w <= 0 or h <= 0:
            raise CaptureError("窗口尺寸是 0（最小化或还没映射）—— 先 `activate_window`")
        try:
            raw = win.get_image(0, 0, w, h, X.ZPixmap, 0xFFFFFFFF)
        except Exception as exc:                        # noqa: BLE001
            raise CaptureError(
                "拍不到这个窗口（%s: %s）—— 可能已最小化或不可见"
                % (type(exc).__name__, exc))
        data = bytes(raw.data)
        # 24/32 位真彩色是 BGRX；其它 depth 不猜，如实报。
        depth = int(getattr(g, "depth", 24) or 24)
        if depth not in (24, 32):
            raise CaptureError("窗口色深 %d 不支持（只做 24/32 位真彩色）" % depth)
        try:
            img = Image.frombytes("RGB", (w, h), data, "raw", "BGRX")
        except Exception as exc:                        # noqa: BLE001
            raise CaptureError("像素解析失败（%s）—— 色深 %d"
                               % (type(exc).__name__, depth))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        notes = []
        # 全黑检测：整张图的亮度最大值是 0 才算黑。
        #    不能只看前几千字节 —— 窗口边框/左上角常常本来就是黑的，
        #   那样会把一张正常图误判成"没渲染"（WSLg 真机踩到的）。
        try:
            if img.convert("L").getextrema()[1] == 0:
                notes.append("看起来是黑的（窗口可能没渲染 / 未映射）—— "
                             "图照样给，但别以为看见了")
        except Exception:                               # noqa: BLE001
            pass
        return _result(buf.getvalue(), w, h, (ox, oy, ox + w, oy + h), notes=notes)
    finally:
        disp.close()
