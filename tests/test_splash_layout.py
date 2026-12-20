#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""启动小窗的排版读者 —— 用真 Electron 量 DOM。

## 它防什么

版面是「一块黑色方窗，中间一棵树，树下方一行状态字」。这些判据都是
像素的事，源码里 grep 不出来：

* 画布跟着窗口走：壳里经 `?w=&h=` 带进尺寸（主窗与小窗同一个来路），
  页面再把 `--win-w` / `--win-h` 设成它 —— 量法是故意用一个非默认尺寸
  起窗口，看 `.win` 是不是正好那么大。缺了这条，症状是
  "窗口比画布大一圈"：黑块之外多一圈透明，或内容被切；
* 树在窗口里水平居中，两边都留得住宽度（不贴边、也不是撑满）；
* 状态行在树的下方，而且水平居中；
* 版面按 `--win-h` 等比分缩（树、上下留白、状态行高度）—— 写死像素时，
  窗口一变大树就缩成一小团。

掠影那一条（1.75 秒一轮）也在这里量：它是 CSS 动画，源码里的数字和
渲染器算出来的值可能不是一回事。

## 为什么还要源级对账

`main.cjs` 带参数 / 页面读参数，是同一条链的两端，两边都是字面量。
把"两端都在"写成纯函数，再用合成的坏样本证明它会红 —— 否则这条断言
在两端都漂了以后仍然绿。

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

#: 量的时候就故意不用页面的预览默认值（600）—— 这样"画布听参数"才是被测的东西。
_PROBE_W = 740
_PROBE_H = 560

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


#: 量两遍的脚本（深色一遍、浅色一遍 —— 底色与树色跟着 `prefers-color-scheme`
#: 两档）。NOTE: keep this ASCII only -- the GBK scanner counts non-ASCII in
#: `#:` lines as well as in code.
_PROBE_JS = r"""
const { app, BrowserWindow, nativeTheme } = require("electron");
const path = require("node:path");
const wait = (ms) => new Promise((r) => setTimeout(r, ms));

const SNAP = `(() => {
  const r = (el) => { const b = el.getBoundingClientRect();
    return { left: b.left, right: b.right, top: b.top, bottom: b.bottom,
             width: b.width, height: b.height }; };
  const img = document.querySelector(".tree");
  const sheen = document.querySelector(".sheen");
  const st = document.querySelector(".status-line");
  const win = document.querySelector(".win");
  const cs = img ? getComputedStyle(img) : null;
  return JSON.stringify({
    win: r(win),
    stage: r(document.querySelector(".stage")),
    tree: img ? r(img) : null,
    status: st ? r(st) : null,
    naturalW: img ? img.naturalWidth : 0,
    naturalH: img ? img.naturalHeight : 0,
    opacity: cs ? cs.opacity : "",
    treeFilter: cs ? cs.filter : "",
    sheenMs: sheen ? getComputedStyle(sheen).animationDuration : "",
    sheenIter: sheen ? getComputedStyle(sheen).animationIterationCount : "",
    winBg: win ? getComputedStyle(win).backgroundColor : "",
  });
})()`;

app.disableHardwareAcceleration();
app.whenReady().then(async () => {
  try {
    nativeTheme.themeSource = "dark";
    const win = new BrowserWindow({
      width: __W__, height: __H__, show: false, frame: false,
      webPreferences: { offscreen: true },
    });
    // The shell always passes the window size as query params; a probe that
    // skipped them would measure the 600x600 preview default instead.
    await win.loadFile(path.resolve("apps/desktop/splash.html"), {
      query: { w: "__W__", h: "__H__" },
    });
    await wait(900);                 // first paint + image decode
    const dark = await win.webContents.executeJavaScript(SNAP);
    nativeTheme.themeSource = "light";   // re-evaluates prefers-color-scheme
    await wait(600);
    const light = await win.webContents.executeJavaScript(SNAP);
    console.log("JSON " + JSON.stringify({ dark: JSON.parse(dark), light: JSON.parse(light) }));
  } catch (e) {
    console.error("PROBE-ERR " + (e && e.message));
  }
  app.quit();
});
"""


def _measure() -> dict:
    tmp = _ROOT / "tests" / "_layout_probe.cjs"
    try:
        script = (_PROBE_JS.replace("__W__", str(_PROBE_W))
                  .replace("__H__", str(_PROBE_H)))
        tmp.write_text(script, encoding="utf-8")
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
# 源级：尺寸的"带"与"读"两端都得在
# ----------------------------------------------------------------------

def _splash_reads_size_params(src: str) -> bool:
    """页面必须把 `w` / `h` 查询参数接到两个 CSS 变量上。"""
    return (
        re.search(r'\["w",\s*"--win-w"\]', src) is not None
        and re.search(r'\["h",\s*"--win-h"\]', src) is not None
        and 'setProperty(v, n + "px")' in src
    )


def _main_passes_size_params(src: str) -> bool:
    """壳把小窗窗口的同一份尺寸经 `&w=&h=` 交给页面。"""
    return re.search(r'&w=\$\{[^}]+\}&h=\$\{[^}]+\}', src) is not None


def _splash_is_not_topmost(src: str) -> bool:
    """启动小窗不是置顶窗（`alwaysOnTop` 不许出现在 `openSplash` 里）。"""
    i = src.find("function openSplash()")
    j = src.find("function tellSplash(", i)
    if i < 0 or j < 0:
        return False
    body = src[i:j]
    return "alwaysOnTop: true" not in body and "setAlwaysOnTop(true" not in body


def _theme_palette(src: str) -> bool:
    """深浅两档都在：默认 #191919 + 白线树；浅色覆盖 #f7f9f6 + 反相（黑线树）。"""
    i = src.find("@media (prefers-color-scheme: light)")
    if i < 0 or "--splash-bg: #191919" not in src:
        return False
    light_block = src[i:]
    return "--splash-bg: #f7f9f6" in light_block and "invert(1)" in light_block


def _splash_scales_with_window(src: str) -> bool:
    """版面按窗口折：树与状态行用 `--win-h`，舞台居中 —— 不许写死一档像素。"""
    return (
        re.search(r'\.stage\s*\{[^}]*place-items:\s*center', src, re.S) is not None
        and re.search(r'\.tree-wrap\s*\{[^}]*width:\s*min\(92%,\s*calc\(var\(--win-h\)', src, re.S) is not None
        and re.search(r'\.status\s*\{[^}]*height:\s*calc\(var\(--win-h\)', src, re.S) is not None
    )


def main() -> int:
    print("=" * 62)
    print("Splash layout: window-sized canvas, centred tree, status below, 1s sheen")
    print("=" * 62)

    splash_src = _SPLASH.read_text(encoding="utf-8")
    main_src = _MAIN.read_text(encoding="utf-8")

    print("\n-- 0. size plumbing: main passes ?w=&h=, page applies them --")
    check("main.cjs passes w / h to splash.html", _main_passes_size_params(main_src))
    check("splash.html applies w / h to the CSS vars", _splash_reads_size_params(splash_src))
    #: Negative controls: the same checks must go red on a source that lost the line.
    check("missing pass-through is caught (negative control)",
          not _main_passes_size_params(
              'a?shell=1&lang=zh"'))
    check("missing param wiring is caught (negative control)",
          not _splash_reads_size_params(
              splash_src.replace('["w", "--win-w"]', '["x", "--win-x"]')))
    check("standalone preview keeps its 600x600 default",
          re.search(r"--win-w:\s*600px", splash_src) is not None
          and re.search(r"--win-h:\s*600px", splash_src) is not None)
    check("splash window is not always-on-top",
          _splash_is_not_topmost(main_src), "")
    check("topmost splash is caught (negative control)",
          not _splash_is_not_topmost(
              main_src.replace("skipTaskbar: true,", "skipTaskbar: true, alwaysOnTop: true,", 1)))

    print("\n-- 1. static: themed window, tree asset, scaling layout --")
    #: 两档底色与主界面的 `--th-app-bg` 同值：深色 #191919 / 浅色 #f7f9f6；
    #: 树是同一张白线 PNG，浅色下整张反相 -> 黑线。启动窗一路进主窗，颜色不跳。
    check("dark + light palettes are both defined (light inverts the tree)",
          _theme_palette(splash_src), "")
    check("lost light palette is caught (negative control)",
          not _theme_palette(splash_src.replace(
              "@media (prefers-color-scheme: light)", "@media (prefers-color-scheme: dark)")))
    check(".win background follows the theme variable",
          re.search(r"\.win\s*\{[^}]*background:\s*var\(--splash-bg\)",
                    splash_src, re.S) is not None, "")
    check("tree colour/opacity follow the theme variables",
          re.search(r"\.tree\s*\{[^}]*filter:\s*var\(--tree-filter\)",
                    splash_src, re.S) is not None
          and re.search(r"\.tree\s*\{[^}]*opacity:\s*var\(--tree-opacity\)",
                        splash_src, re.S) is not None, "")
    check("tree image is referenced",
          'src="splash-tree.png"' in splash_src, "")
    check("sheen is masked by the same image",
          'mask-image: url("splash-tree.png")' in splash_src, "")
    check("the bead canvas is gone",
          "<canvas" not in splash_src and "CRANNIA_BEADS" not in splash_src, "")
    check("sheen loops every 1.75 s (source)",
          re.search(r"animation:\s*sheen\s+1\.75s\s+linear\s+infinite", splash_src) is not None, "")
    check("layout scales with the window height", _splash_scales_with_window(splash_src))
    check("hardcoded layout sizes are caught (negative control)",
          not _splash_scales_with_window(
              splash_src.replace("var(--win-h)", "600px")))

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

    dark = data["dark"]
    light = data["light"]
    win = dark["win"]
    stage = dark["stage"]
    tree = dark["tree"]
    st = dark["status"]
    check("measurement ran", bool(tree) and st is not None and bool(win),
          "win/tree/status missing")
    if not tree or st is None or not win or stage is None:
        #: 缺东西就不再往下量 —— 否则后面每一条都炸在同一处 None 上，
        #: 报出来是一串 TypeError，而不是"这一屏没量到"。
        print("\n%d tests: %d passed, %d failed" % (_PASS + _FAIL, _PASS, _FAIL))
        return 1

    print("\n-- 3. the canvas follows the window (non-default size) --")
    check("window box is %dx%d" % (_PROBE_W, _PROBE_H),
          abs(win["width"] - _PROBE_W) <= 1 and abs(win["height"] - _PROBE_H) <= 1,
          repr(win))
    check("dark: window background is #191919",
          dark.get("winBg") in ("rgb(25, 25, 25)", "rgba(25, 25, 25, 1)"),
          repr(dark.get("winBg")))
    check("light: window background is #f7f9f6 (the light app colour)",
          light.get("winBg") in ("rgb(247, 249, 246)", "rgba(247, 249, 246, 1)"),
          repr(light.get("winBg")))
    check("light: the tree is inverted (white lines -> black)",
          str(light.get("treeFilter", "")).startswith("invert(1)"),
          repr(light.get("treeFilter")))
    check("dark: the tree is NOT inverted",
          "invert" not in str(dark.get("treeFilter", "")),
          repr(dark.get("treeFilter")))

    print("\n-- 4. the tree is centred, keeps margins, and really decoded --")
    check("the tree image decoded", dark.get("naturalW", 0) > 0,
          "natural=%rx%r" % (dark.get("naturalW"), dark.get("naturalH")))
    tree_cx = (tree["left"] + tree["right"]) / 2
    win_cx = (win["left"] + win["right"]) / 2
    check("tree centre == window centre", abs(tree_cx - win_cx) <= 1,
          "tree_cx=%r win_cx=%r" % (tree_cx, win_cx))
    left = tree["left"] - win["left"]
    right = win["right"] - tree["right"]
    check("left/right margins are both >= 40px", left >= 40 and right >= 40,
          "left=%r right=%r" % (left, right))
    check("tree sits inside the stage", tree["top"] >= stage["top"] - 1
          and tree["bottom"] <= stage["bottom"] + 1,
          "tree=%r stage=%r" % (tree, stage))
    base_opacity = float(dark.get("opacity") or "1")
    check("base tree is dimmed so the sheen can read",
          0 < base_opacity < 1, repr(dark.get("opacity")))

    print("\n-- 4b. the tree is the third-cut size and centred --")
    win_h = win["height"]
    check("tree width == 0.3546 x window height (30% then 5% smaller)",
          abs(tree["width"] - win_h * 0.3546) <= 2,
          "tree.width=%r window.height=%r" % (tree["width"], win_h))
    tree_cy = (tree["top"] + tree["bottom"]) / 2
    stage_cy = (stage["top"] + stage["bottom"]) / 2
    check("tree is vertically centred in the stage", abs(tree_cy - stage_cy) <= 1,
          "tree_cy=%r stage_cy=%r" % (tree_cy, stage_cy))

    print("\n-- 5. the sheen loops every 1.75 s --")
    check("sheen duration is 1.75s", dark.get("sheenMs") == "1.75s",
          repr(dark.get("sheenMs")))
    check("sheen loops forever", dark.get("sheenIter") == "infinite",
          repr(dark.get("sheenIter")))

    print("\n-- 6. the status line sits BELOW the tree, centred --")
    check("status top is below the tree", st["top"] >= tree["bottom"] - 1,
          "status.top=%r tree.bottom=%r" % (st["top"], tree["bottom"]))
    check("the whole status line is horizontally centred",
          abs((st["left"] + st["right"]) / 2 - win_cx) <= 1,
          "status centre=%r win centre=%r"
          % ((st["left"] + st["right"]) / 2, win_cx))
    check("status stays inside the window",
          st["bottom"] <= win["bottom"] + 0.5 and st["top"] >= win["top"] - 0.5,
          "status=%r win=%r" % (st, win))
    check("status does not cover the artwork",
          st["top"] >= tree["bottom"] - 1,
          "status.top=%r tree.bottom=%r" % (st["top"], tree["bottom"]))

    print("\n" + "=" * 62)
    if _FAILED:
        print("FAILED:")
        for f in _FAILED:
            print("  - %s" % f)
    print("%d tests: %d passed, %d failed" % (_PASS + _FAIL, _PASS, _FAIL))
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
