# -*- coding: utf-8 -*-
"""X11 输入 —— XTest 扩展，不需要 uinput / root。

Wayland 必须写 `/dev/uinput`（还要 udev 规则和 root），X11 用 `XTestFake*` 就够了：
X server 自己把合成事件派给焦点窗口。零权限。

## 字符集边界（如实说）

X11 的键盘事件只认 keycode，而 keycode 绑在当前的键盘映射上。
- ASCII 可打印字符：直接查 keysym → keycode，需要 Shift 的自动加 Shift
- 中文 / emoji / 其它 Unicode：要临时改键盘映射（`change_keyboard_mapping`），
  这一版没做 —— 遇到就抛错，说清"X11 下非 ASCII 需要 keymap 重映射，暂不支持"，
  不假装打进去了

## 与 Windows 的差异

- `backend` 参数（sendinput / legacy）是 Windows 的概念，X11 下忽略
- 没有 IME 那一套（`ime_*` / `caps_lock_*` / `english_layout_*`）——
  那些函数在 X11 下如实返回"不适用"，不编一个假结果
"""

from __future__ import annotations

import time

__all__ = ["click", "scroll", "drag", "move_to", "button_down", "button_up",
           "injecting",
           "press_key", "held_keys", "release_keys", "type_text", "set_clipboard",
           "parse_combo_ok"]

#: X11 修饰键名 → keysym 名。调用方的 `combo` 用 Windows 叫法（ctrl/shift/alt），
#: 这里翻译成 X11 的 keysym。
_MOD_MAP = {
    "ctrl": "Control_L", "control": "Control_L", "ctrl_l": "Control_L",
    "ctrl_r": "Control_R", "shift": "Shift_L", "shift_l": "Shift_L",
    "shift_r": "Shift_R", "alt": "Alt_L", "alt_l": "Alt_L", "alt_r": "Alt_R",
    "win": "Super_L", "super": "Super_L", "cmd": "Super_L", "meta": "Super_L",
}

#: 常见别名 → keysym 名。没列到的先按原名试，再按单字符试。
_KEY_ALIAS = {
    "enter": "Return", "return": "Return", "esc": "Escape", "escape": "Escape",
    "tab": "Tab", "space": "space", "backspace": "BackSpace",
    "delete": "Delete", "del": "Delete", "insert": "Insert",
    "home": "Home", "end": "End", "pageup": "Prior", "pagedown": "Next",
    "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "f1": "F1", "f2": "F2", "f3": "F3", "f4": "F4", "f5": "F5", "f6": "F6",
    "f7": "F7", "f8": "F8", "f9": "F9", "f10": "F10", "f11": "F11", "f12": "F12",
}

#: 需要 Shift 才打得出的字符 → 它们的"未按 Shift 的键"。
_SHIFTED = {
    "!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7",
    "*": "8", "(": "9", ")": "0", "_": "minus", "+": "equal",
    "{": "bracketleft", "}": "bracketright", "|": "backslash",
    ":": "semicolon", '"': "apostrophe", "<": "comma", ">": "period",
    "?": "slash", "~": "grave",
}


def _display():
    """连 X server。没有 python-xlib 时转成 `InputError`（带 brief），不抛裸 ImportError。

     调用方（tools.py）只 catch `InputError`，裸 ImportError 会掉进兜底分支，
    消息变成"接管动作失败（ImportError: ...）"—— 用户看不出该装什么。
    """
    try:
        from Xlib import display as _xd
    except ImportError as exc:
        from ..input import InputError
        raise InputError("Linux X11 输入需要 python-xlib（pip install python-xlib）—— %s" % exc)
    return _xd.Display()


def _flush(disp):
    disp.sync()


def _button_number(button: str) -> int:
    return {"left": 1, "middle": 2, "right": 3}.get(str(button).lower(), 1)


#: agent 注入的时间窗（毫秒）。急停钩子（`linux_watch`）在窗内的事件不算用户干预。
#:  X11 没有 Windows 的 `LLKHF_INJECTED` —— 这是近似，不是保证（评审 B8）。
_inject_until = 0.0


def _mark_inject(ms: float = 80.0) -> None:
    global _inject_until
    _inject_until = time.monotonic() + ms / 1000.0


def injecting() -> bool:
    """刚才（80 ms 内）是不是我们自己在注入。"""
    return time.monotonic() < _inject_until


def _fake(disp, event_type, **kw):
    """XTest 的 `fake_input(self, event_type, detail=0, time=0, root=0, x=0, y=0)`。

     按钮号与键码都走 `detail=`，不是位置参数 —— 传位置参数会 TypeError。
    """
    from Xlib.ext import xtest
    if event_type in (3, 4, 5, 6) and "root" not in kw and "detail" not in kw:
        # MotionNotify 要 root + x/y 才生效（不同 server 行为不一，给全更稳）
        kw.setdefault("root", disp.screen().root)
    xtest.fake_input(disp, event_type, **kw)
    _mark_inject()


def move_to(x: int, y: int) -> None:
    from Xlib import X
    disp = _display()
    try:
        _fake(disp, X.MotionNotify, x=int(x), y=int(y))
        _flush(disp)
    finally:
        disp.close()


def button_down(button: str = "left") -> None:
    from Xlib import X
    disp = _display()
    try:
        _fake(disp, X.ButtonPress, detail=_button_number(button))
        _flush(disp)
    finally:
        disp.close()


def button_up(button: str = "left") -> None:
    from Xlib import X
    disp = _display()
    try:
        _fake(disp, X.ButtonRelease, detail=_button_number(button))
        _flush(disp)
    finally:
        disp.close()


def click(x: int, y: int, *, button: str = "left", count: int = 1,
          backend: str = "auto") -> str:
    """在物理坐标 (x, y) 点击。返回实际用的后端名（给回执）。

    `backend` 是 Windows 的概念（sendinput / legacy），X11 下忽略 ——
    但照样返回 `"xtest"`，让回执能说清这次走的是哪条路。
    """
    from Xlib import X
    n = max(1, int(count or 1))
    num = _button_number(button)
    disp = _display()
    try:
        _fake(disp, X.MotionNotify, x=int(x), y=int(y))
        _flush(disp)
        for _ in range(n):
            _fake(disp, X.ButtonPress, detail=num)
            _fake(disp, X.ButtonRelease, detail=num)
        _flush(disp)
        return "xtest"
    finally:
        disp.close()


def scroll(x: int, y: int, *, vertical: int = 0, horizontal: int = 0) -> None:
    """滚轮。X11 里滚轮是按钮 4/5（上/下）、6/7（左/右）。"""
    from Xlib import X
    disp = _display()
    try:
        _fake(disp, X.MotionNotify, x=int(x), y=int(y))
        _flush(disp)
        # 正数向下/向右（与 Windows 的约定一致：正的 delta 是"往下"）
        v_btn = 5 if int(vertical) > 0 else 4
        h_btn = 7 if int(horizontal) > 0 else 6
        for _ in range(abs(int(vertical))):
            _fake(disp, X.ButtonPress, detail=v_btn)
            _fake(disp, X.ButtonRelease, detail=v_btn)
        for _ in range(abs(int(horizontal))):
            _fake(disp, X.ButtonPress, detail=h_btn)
            _fake(disp, X.ButtonRelease, detail=h_btn)
        _flush(disp)
    finally:
        disp.close()


def drag(x1: int, y1: int, x2: int, y2: int, *, duration: float = 0.3,
         button: str = "left") -> None:
    import time
    from Xlib import X
    num = _button_number(button)
    disp = _display()
    try:
        _fake(disp, X.MotionNotify, x=int(x1), y=int(y1))
        _flush(disp)
        _fake(disp, X.ButtonPress, detail=num)
        _flush(disp)
        steps = max(2, int(float(duration) * 30))
        for i in range(1, steps + 1):
            nx = int(x1 + (int(x2) - int(x1)) * i / steps)
            ny = int(y1 + (int(y2) - int(y1)) * i / steps)
            _fake(disp, X.MotionNotify, x=nx, y=ny)
            _flush(disp)
            time.sleep(float(duration) / steps)
        _fake(disp, X.ButtonRelease, detail=num)
        _flush(disp)
    finally:
        disp.close()


def _keysym_of(disp, token: str):
    """把一个键名/单字符翻成 keysym。翻不出返回 None。"""
    from Xlib import XK
    low = str(token).strip().lower()
    if low in _MOD_MAP:
        name = _MOD_MAP[low]
    elif low in _KEY_ALIAS:
        name = _KEY_ALIAS[low]
    elif len(token) == 1:
        # 单字符：直接问 keysym 表（`a` → 0x61）
        return XK.string_to_keysym(token) or None
    else:
        name = token
    return XK.string_to_keysym(name) or None


def _keycode_for(disp, token: str) -> tuple[int, bool] | None:
    """返回 `(keycode, 需要 Shift)`；翻不出返回 None。"""
    sym = _keysym_of(disp, token)
    if not sym:
        return None
    need_shift = False
    # 大写字母：先试小写 keysym
    if isinstance(token, str) and len(token) == 1 and token.isupper():
        lower = sym
        sym = _keysym_of(disp, token.lower()) or sym
        need_shift = True if sym != lower else False
    # 需要 Shift 的符号
    if isinstance(token, str) and token in _SHIFTED:
        sym = _keysym_of(disp, _SHIFTED[token]) or sym
        need_shift = True
    code = disp.keysym_to_keycode(sym)
    if not code:
        return None
    return int(code), need_shift


def press_key(combo: str, *, backend: str = "auto") -> list[str]:
    """按组合键。返回归一化后的键名（给审计）。"""
    from Xlib import X
    # 复用 Windows 的解析器（纯字符串逻辑，与平台无关）
    from ..input import parse_combo
    tokens = parse_combo(combo)
    if not tokens:
        from ..input import InputError
        raise InputError("没有按键")
    disp = _display()
    try:
        shift_code = disp.keysym_to_keycode(_keysym_of(disp, "shift") or 0)
        pressed: list[tuple[int, bool]] = []
        need_shift_extra = False
        for t in tokens:
            kc = _keycode_for(disp, t)
            if kc is None:
                from ..input import InputError
                raise InputError(
                    "X11 下打不出这个键：%r（非 ASCII 字符需要 keymap 重映射，暂不支持）" % t)
            code, ns = kc
            need_shift_extra = need_shift_extra or ns
            pressed.append((code, ns))
        # 先按 Shift（如果某个键需要）
        if need_shift_extra and shift_code:
            _fake(disp, X.KeyPress, detail=shift_code)
        for code, _ns in pressed:
            _fake(disp, X.KeyPress, detail=code)
        for code, _ns in reversed(pressed):
            _fake(disp, X.KeyRelease, detail=code)
        if need_shift_extra and shift_code:
            _fake(disp, X.KeyRelease, detail=shift_code)
        _flush(disp)
        return [str(t) for t in tokens]
    finally:
        disp.close()


def held_keys(combo: str, *, settle: float = 0.0) -> None:
    """按住一组键不放（调用方随后自己松）。X11 用 XTest 按下即可。"""
    from Xlib import X
    from ..input import parse_combo
    tokens = parse_combo(combo)
    disp = _display()
    try:
        for t in tokens:
            kc = _keycode_for(disp, t)
            if kc is None:
                from ..input import InputError
                raise InputError("X11 下按不住这个键：%r" % t)
            _fake(disp, X.KeyPress, detail=kc[0])
        _flush(disp)
    finally:
        disp.close()


def release_keys(combo: str) -> None:
    """松开 `held_keys` 按下的那组键（逆序）。"""
    from Xlib import X
    from ..input import parse_combo
    tokens = parse_combo(combo)
    disp = _display()
    try:
        for t in reversed(tokens):
            kc = _keycode_for(disp, t)
            if kc is None:
                continue
            _fake(disp, X.KeyRelease, detail=kc[0])
        _flush(disp)
    finally:
        disp.close()


def set_clipboard(text: str) -> bool:
    """写 X11 剪贴板。有 `xclip` / `xsel` 就用，没有返回 False（不假装成功）。

    为什么不用 python-xlib 自己实现：拥有 CLIPBOARD selection 要常驻一个
    事件循环响应 `SelectionRequest`，进程一退剪贴板就空 —— 那是个守护进程
    的活，不该塞进一次工具调用里。用现成的 `xclip` 更诚实也更简单。
    """
    import shutil
    import subprocess
    s = str(text or "")
    for tool, args in (("xclip", ["-selection", "clipboard"]),
                       ("xsel", ["--clipboard", "--input"])):
        exe = shutil.which(tool)
        if not exe:
            continue
        try:
            p = subprocess.run([exe] + args, input=s.encode("utf-8"),
                               timeout=3, capture_output=True)
            return p.returncode == 0
        except (OSError, subprocess.SubprocessError):
            continue
    return False


def _first_unsupported(text: str) -> str:
    """逐字输入里第一个打不出来的字符；全都能打返回空串。

    纯函数、不碰 X server —— `type_text` 在发第一个事件之前先问它，
    保证「有一段打不出去」时一个字符都不打（修前的现场：先打 ASCII
    前缀、碰到中文再抛，目标里留下半截文本）。
    `\\n` / `\\r` / `\\t` 有专门的处理，不算不支持。
    """
    for ch in str(text or ""):
        if ch in ("\n", "\r", "\t"):
            continue
        if ord(ch) < 0x20 or ord(ch) > 0x7E:
            return ch
    return ""


def type_text(text: str) -> None:
    """把文本打进去。ASCII 可打印字符支持；非 ASCII 先整段拒绝。

    非 ASCII 的正路是 `input_method="paste"`（写剪贴板 + Ctrl+V，
    需要 xclip 或 xsel）—— 这里不猜，直接给路线。
    """
    s = str(text or "")
    if not s:
        return
    bad = _first_unsupported(s)
    if bad:
        from ..input import InputError
        raise InputError(
            "X11 下逐字输入打不出 %r —— 非 ASCII 需要 keymap 重映射（本版未实现）。"
            "改用 input_method=\"paste\"（需要 xclip 或 xsel）。" % bad)
    from Xlib import X
    disp = _display()
    try:
        shift_code = disp.keysym_to_keycode(_keysym_of(disp, "shift") or 0)
        for ch in s:
            if ch in ("\n", "\r", "\t"):
                kc = _keycode_for(disp, "Tab" if ch == "\t" else "Return")
                if kc is None:
                    continue
                _fake(disp, X.KeyPress, detail=kc[0])
                _fake(disp, X.KeyRelease, detail=kc[0])
                continue
            kc = _keycode_for(disp, ch)
            if kc is None:
                from ..input import InputError
                raise InputError(
                    "X11 下打不出 %r —— 非 ASCII 需要 keymap 重映射，暂不支持" % ch)
            code, need_shift = kc
            if need_shift and shift_code:
                _fake(disp, X.KeyPress, detail=shift_code)
            _fake(disp, X.KeyPress, detail=code)
            _fake(disp, X.KeyRelease, detail=code)
            if need_shift and shift_code:
                _fake(disp, X.KeyRelease, detail=shift_code)
        _flush(disp)
    finally:
        disp.close()


def parse_combo_ok(combo: str) -> bool:
    """这个组合键在 X11 下打得出吗（给工具做前置校验用）。"""
    from ..input import parse_combo
    disp = _display()
    try:
        return all(_keycode_for(disp, t) is not None for t in parse_combo(combo))
    finally:
        disp.close()
