#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""启动小窗的排版读者 —— 用真 Electron 量 DOM。

## 它防什么

版面是「上面一幅画、地面下方一行字」。三条判据都是像素的事，
源码里 grep 不出来：

* 树与背景都水平居中，而且两边都留得住宽度（不是贴边、也不是撑满）；
* 状态行在画布下方（不会盖住地面），而且水平居中；
* 小窗尺寸两处写法（`splash.html` 的 CSS 变量 / `main.cjs` 的常量）必须相等 ——
  对不上时窗口比画布大一圈或多一条空白，只有真跑一次才看得见。

窗口尺寸、居中、不重叠这三件只有真渲染器量得准。本仓库已有先例
（`test_splash_layout` 以前量引文与状态行的重叠）。

## 为什么还要源级对账

`--win-w` / `--win-h` 与 `SPLASH_W` / `SPLASH_H` 是同两个数的两份写法，
而两边都是字面量。把"它们相等"写成一条纯函数，再用合成的坏样本证明它会红 ——
否则这条断言在两边都漂了以后仍然绿。

`node_modules/electron` 不在，明确跳过，不许静默当通过
（本仓库：一条会自己跳过的护栏 = 没有护栏）。

输出一律 ASCII —— GBK 控制台上打中文会让整个运行崩，
而崩掉的输出看起来像测试失败。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_ELECTRON = _ROOT / "node_modules" / "electron" / "cli.js"
_SPLASH = _ROOT / "apps" / "desktop" / "splash.html"
_MAIN = _ROOT / "apps" / "desktop" / "main.cjs"

_PASS = 0
_FAIL = 0
_FAILED: list[str] = []


def check(desc: str, ok: bool, note: str = "") -> None:
    global _PASS, _FAIL
    print("  [%s] %s%s" % ("ok" if ok else "!!", desc, ("  -- " + note) if note and not ok else ""))
    if ok:
        _PASS += 1
    else:
        _FAIL += 1
        _FAILED.append(desc)


#: 量一遍的脚本。NOTE: keep this ASCII only -- the GBK scanner counts
#: non-ASCII in `#:` lines as well as in code.
_PROBE_JS = r"""
const { app, BrowserWindow, nativeTheme } = require("electron");
const path = require("node:path");
const wait = (ms) => new Promise((r) => setTimeout(r, ms));

nativeTheme.themeSource = "light";
app.disableHardwareAcceleration();
app.whenReady().then(async () => {
  try {
    const win = new BrowserWindow({
      width: 420, height: 272, show: false, frame: false,
      webPreferences: { offscreen: true },
    });
    await win.loadFile(path.resolve("apps/desktop/splash.html"));
    await wait(900);                 // first paint + fallback frame
    const raw = await win.webContents.executeJavaScript(`(() => {
      const r = (el) => { const b = el.getBoundingClientRect();
        return { left: b.left, right: b.right, top: b.top, bottom: b.bottom,
                 width: b.width, height: b.height }; };
      const g = (typeof treeGeom === "function") ? treeGeom() : null;
      const bg = (typeof D !== "undefined" && D && D.background) ? D.background : null;
      const st = document.querySelector(".status-line");
      return JSON.stringify({
        win: r(document.querySelector(".win")),
        art: r(document.querySelector(".art")),
        status: st ? r(st) : null,
        geom: g, bgW: bg ? bg.w : 0,
        hasQuote: !!document.getElementById("q-orig"),
        body: { w: innerWidth, h: innerHeight },
      });
    })()`);
    console.log("JSON " + raw);
  } catch (e) {
    console.error("PROBE-ERR " + (e && e.message));
  }
  app.quit();
});
"""


def _measure() -> dict:
    tmp = _ROOT / "tests" / "_layout_probe.cjs"
    try:
        tmp.write_text(_PROBE_JS, encoding="utf-8")
        _env = {k: v for k, v in os.environ.items() if k != "ELECTRON_RUN_AS_NODE"}
        #: Linux 上 Chromium 的 SUID sandbox 在 CI 里装不起来（runner 非 root
        #: 也没有 setuid helper）-> 探针起不来、整条测试"没测量"。探针只读本地
        #: HTML、不加载外部内容，关掉 sandbox 是测试进程内的事，不影响产品。
        _args = ["node", str(_ELECTRON)]
        if sys.platform.startswith("linux"):
            _args.append("--no-sandbox")
            #: Electron 在 Linux 上仍要一个 X display（即使是离屏窗口）。
            #: GitHub 的 runner 没有 DISPLAY；xvfb-run 是它的标准做法
            #: （runner 自带）。桌面/WSL 有 DISPLAY 时不动。
            if not os.environ.get("DISPLAY"):
                _xvfb = shutil.which("xvfb-run")
                if _xvfb:
                    _args = [_xvfb, "-a"] + _args
        _args.append(str(tmp))
        r = subprocess.run(_args, cwd=str(_ROOT),
                           env=_env, capture_output=True, text=True,
                           encoding="utf-8", timeout=150)
    finally:
        tmp.unlink(missing_ok=True)
    line = next((l for l in (r.stdout or "").splitlines() if l.startswith("JSON ")), "")
    if not line:
        raise RuntimeError("no measurement (rc=%s): %s"
                           % (r.returncode,
                              ((r.stderr or r.stdout or "")[-400:]).replace("\n", " | ")))
    return json.loads(line[5:])


# ----------------------------------------------------------------------
# 源级：两个尺寸必须相等
# ----------------------------------------------------------------------

def _css_size(src: str) -> tuple[int, int]:
    w = re.search(r"--win-w:\s*(\d+)px", src)
    h = re.search(r"--win-h:\s*(\d+)px", src)
    return (int(w.group(1)) if w else -1, int(h.group(1)) if h else -1)


def _main_size(src: str) -> tuple[int, int]:
    m = re.search(r"const\s+SPLASH_W\s*=\s*(\d+),\s*SPLASH_H\s*=\s*(\d+)", src)
    return (int(m.group(1)), int(m.group(2))) if m else (-1, -1)


def _sizes_agree(css_size, main_size) -> bool:
    return css_size[0] > 0 and css_size == main_size


def main() -> int:
    print("=" * 62)
    print("Splash layout: tree centred, status below the ground, sizes agree")
    print("=" * 62)

    splash_src = _SPLASH.read_text(encoding="utf-8")
    main_src = _MAIN.read_text(encoding="utf-8")
    css_size = _css_size(splash_src)
    main_size = _main_size(main_src)

    print("\n-- 0. sizes: CSS %r vs main.cjs %r --" % (css_size, main_size))
    check("CSS has --win-w / --win-h", css_size[0] > 0 and css_size[1] > 0, repr(css_size))
    check("main.cjs has SPLASH_W / SPLASH_H", main_size[0] > 0, repr(main_size))
    check("the two sizes agree", _sizes_agree(css_size, main_size),
          "css=%r main=%r" % (css_size, main_size))
    #: Negative control: a synthetic mismatch must be caught (otherwise the
    #: check above could be true for the wrong reason).
    check("mismatch is caught (negative control)",
          not _sizes_agree(css_size, (css_size[0] + 1, css_size[1])))

    print("\n-- 1. static: dark window colour = the sidebar token, no quote block --")
    check("dark .win background is #1F1F1F",
          re.search(r':root\[data-theme="dark"\] \.win\s*\{\s*background:\s*#1F1F1F',
                    splash_src, re.I) is not None, "")
    check("no quote element left in the page",
          'id="q-orig"' not in splash_src and "FALLBACK_QUOTES" not in splash_src)

    print("\n-- 2. is electron available? --")
    if not _ELECTRON.exists():
        print("  [!] node_modules/electron NOT found -- this check DID NOT RUN (not a pass).")
        print("      Run `npm install` first. The skip is loud, but do not read it as green.")
        return 0
    print("  [ok] found %s" % _ELECTRON.relative_to(_ROOT))

    try:
        data = _measure()
    except Exception as exc:                                  # noqa: BLE001
        check("measurement ran (%s)" % type(exc).__name__, False, str(exc)[:300])
        return 1

    win = data["win"]
    art = data["art"]
    st = data["status"]
    g = data["geom"] or {}
    check("measurement ran", bool(g) and st is not None, "geom/status missing")

    print("\n-- 3. the window really is the size the two sources declare --")
    check("window box is %dx%d" % (css_size[0], css_size[1]),
          abs(win["width"] - css_size[0]) <= 1 and abs(win["height"] - css_size[1]) <= 1,
          repr(win))

    print("\n-- 4. the tree is centred and keeps width on both sides --")
    tree_cx = g.get("ox", -1) + 16 * g.get("px", 0)
    check("tree centre == canvas centre",
          abs(tree_cx - g.get("cw", 0) / 2) <= 0.5,
          "tree_cx=%r cw=%r" % (tree_cx, g.get("cw")))
    left = g.get("ox", 0)
    right = g.get("cw", 0) - (g.get("ox", 0) + 32 * g.get("px", 0))
    check("left/right margins are both >= 40px", left >= 40 and right >= 40,
          "left=%r right=%r" % (left, right))
    check("background also keeps a margin on both sides",
          data["bgW"] > 0 and (g.get("cw", 0) - data["bgW"] * 13) / 2 >= 20,
          "bg margin=%r" % ((g.get("cw", 0) - data["bgW"] * 13) / 2,))

    print("\n-- 5. the status line sits BELOW the ground, centred --")
    ground_abs = art["top"] + g.get("groundY", 0)
    check("status top is below the ground line", st["top"] >= ground_abs - 1,
          "status.top=%r ground=%r" % (st["top"], ground_abs))
    # 量的是整行（珠子 + 文字）。只量文字的话，珠子会让那一行看起来偏左。
    check("the whole status line is horizontally centred",
          abs((st["left"] + st["right"]) / 2 - (win["left"] + win["right"]) / 2) <= 1,
          "status centre=%r win centre=%r"
          % ((st["left"] + st["right"]) / 2, (win["left"] + win["right"]) / 2))
    check("status does not cover the artwork",
          st["top"] >= art["bottom"] - 1,
          "status.top=%r art.bottom=%r" % (st["top"], art["bottom"]))

    print("\n" + "=" * 62)
    if _FAILED:
        print("FAILED:")
        for f in _FAILED:
            print("  - %s" % f)
    print("%d tests: %d passed, %d failed" % (_PASS + _FAIL, _PASS, _FAIL))
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
