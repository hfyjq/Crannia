#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""打包后的终端冒烟 —— 用发出去的那份 node-pty 真起一次 PTY。

    .venv/Scripts/python.exe scripts/check_terminal_package.py
    .venv/Scripts/python.exe scripts/check_terminal_package.py --root <树根>

为什么单独一步：
  源码树里 `tests/terminal_probe.cjs` 验的是"仓库里的 node-pty 能用"；
  发出去的是 `app.asar.unpacked` 里那一份。原生模块、`conpty.dll`、
  `terminal-host.cjs` 三样只要少一样，装的包就是"终端那格起不来"，
  而 `npm run package` 返回 0 不会告诉你。这四种东西各查一遍：

  1. `resources/app.asar.unpacked/node_modules/node-pty` 在；
  2. 本平台的原生件在（Windows: `prebuilds/win32-x64/conpty.node`
     与 `prebuilds/win32-x64/conpty/conpty.dll`；Linux: `build/Release/pty.node`）；
  3. 用 `node` require 这一份（不是仓库里的），spawn 一条命令，
     输出里出现标记串且有 ESC 序列；
  4. `app.asar` 里有 `apps/desktop/terminal-host.cjs`（壳要 fork 的入口）。

ASCII-only 输出（Windows GBK 控制台）。
"""

from __future__ import annotations

import argparse
import json
import platform
import subprocess
import sys
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent


def _unpacked(root: Path) -> Path:
    name = "win-unpacked" if sys.platform == "win32" else "linux-unpacked"
    return root / "apps" / "desktop" / "release" / name


def _native_files(pty_dir: Path) -> list[Path]:
    if sys.platform == "win32":
        arch = "win32-arm64" if platform.machine().lower() in ("arm64", "aarch64") \
            else "win32-x64"
        base = pty_dir / "prebuilds" / arch
        return [base / "conpty.node", base / "conpty" / "conpty.dll"]
    return [pty_dir / "build" / "Release" / "pty.node"]


def _asar_has_terminal_host(asar: Path) -> bool:
    try:
        blob = asar.read_bytes()
        size = int.from_bytes(blob[12:16], "little")
        head = blob[16:16 + size]
        return b"terminal-host.cjs" in head
    except OSError:
        return False


PROBE_JS = r"""
const path = require("node:path");
const pty = require(process.argv[2]);
const isWin = process.platform === "win32";
const file = isWin ? "powershell.exe" : "/bin/sh";
const args = isWin
  ? ["-NoLogo", "-NoProfile", "-Command",
     "if (-not [Console]::IsOutputRedirected) { Write-Output CRANNIA_PKG_PTY_OK }"]
  : ["-c", "[ -t 1 ] && echo CRANNIA_PKG_PTY_OK"];
const opts = {
  name: "xterm-256color", cols: 80, rows: 24, cwd: process.cwd(),
  env: Object.assign({}, process.env, { TERM: "xterm-256color" }),
};
if (isWin) opts.useConptyDll = true;
let out = "";
let done = false;
const finish = (extra) => {
  if (done) return;
  done = true;
  console.log(JSON.stringify(Object.assign({
    ok: out.includes("CRANNIA_PKG_PTY_OK"), ansi: /\u001b\[/.test(out),
  }, extra || {})));
  try { p.kill(); } catch (e) {}
  setTimeout(() => process.exit(0), 200);
};
let p;
try { p = pty.spawn(file, args, opts); }
catch (e) { console.log(JSON.stringify({ ok: false, error: String(e) })); process.exit(1); }
p.onData((d) => { out += d; if (out.includes("CRANNIA_PKG_PTY_OK")) finish(); });
p.onExit(() => finish());
setTimeout(() => finish({ error: "timeout" }), 30000);
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(_ROOT))
    args = ap.parse_args()
    root = Path(args.root).resolve()
    unpacked = _unpacked(root)
    res = unpacked / "resources"
    pty_dir = res / "app.asar.unpacked" / "node_modules" / "node-pty"
    problems: list[str] = []

    if not pty_dir.is_dir():
        problems.append("缺 %s" % pty_dir)
    else:
        for f in _native_files(pty_dir):
            if not f.is_file():
                problems.append("缺原生件 %s" % f)
    if not (res / "app.asar").is_file():
        problems.append("缺 app.asar")
    elif not _asar_has_terminal_host(res / "app.asar"):
        problems.append("app.asar 里没有 apps/desktop/terminal-host.cjs")

    probe_out = ""
    if not problems:
        with tempfile.TemporaryDirectory() as td:
            probe = Path(td) / "pty-probe.cjs"
            probe.write_text(PROBE_JS, encoding="utf-8")
            try:
                r = subprocess.run(
                    ["node", str(probe), str(pty_dir)], cwd=str(root),
                    capture_output=True, timeout=90)
                probe_out = (r.stdout or b"").decode("utf-8", "replace").strip()
                line = probe_out.splitlines()[-1] if probe_out else ""
                data = json.loads(line) if line else {}
                if not data.get("ok"):
                    problems.append("PTY 冒烟失败：%r" % (data or probe_out[-200:]))
                elif sys.platform == "win32" and not data.get("ansi"):
                    problems.append("输出里没有 ESC 序列（不是真 TTY）")
            except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
                problems.append("PTY 冒烟跑不起来：%s" % exc)

    if problems:
        print("[pty] FAIL")
        for p in problems:
            print("  - " + p)
        return 1
    print("[pty] OK：%s" % pty_dir.relative_to(unpacked))
    print("[pty] 原生件齐、terminal-host.cjs 在 asar 里、真起了一次 PTY")
    return 0


if __name__ == "__main__":
    sys.exit(main())
