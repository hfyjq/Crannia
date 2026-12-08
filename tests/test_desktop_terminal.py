"""右栏终端：真 PTY（node-pty）的接线读者。

四组判据，每一组都对着一次会坏的地方：

  1. 宿主协议 —— `terminal-host.cjs` 真起一次 PTY（`node` 跑 `terminal_probe.cjs`）：
     回了 pid、输出回来了、输出里有 ESC 序列（真 TTY 才会带）、没有 error。
  2. 主进程接线 —— utility process + spawn / write / resize / kill / detach；
     Windows 的进程树收尾（taskkill）与 env 清洗（剔掉壳自己的变量）。
  3. 渲染侧 —— xterm + FitAddon、回放缓冲、Ctrl+Shift+C/V、退出行；
     旧的"自己拼提示符 + 一行输入框"必须已经不在。
  4. 打包与许可 —— node-pty 被单独收回 `files`、进 `asarUnpack`、
     `npmRebuild: false`；`THIRD-PARTY.md` 第 10 节点名 node-pty。

ASCII-only output（Windows GBK 控制台）。
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent
sys.path.insert(0, str(_ROOT))

_PASS = 0
_FAIL = 0
_FAILED: list[str] = []


def check(label: str, cond: bool, detail: str = "") -> None:
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print("  [ok]   %s" % label)
    else:
        _FAIL += 1
        _FAILED.append(label)
        print("  [FAIL] %s%s" % (label, ("  -- " + detail) if detail else ""))


def _read(rel: str) -> str:
    return (_ROOT / rel).read_text(encoding="utf-8")


def test_host_protocol() -> None:
    print("\n-- 1. 宿主真起一次 PTY --")
    probe = _HERE / "terminal_probe.cjs"
    check("探针文件在", probe.is_file(), str(probe))
    if not probe.is_file():
        return
    try:
        r = subprocess.run(
            ["node", str(probe)], cwd=str(_ROOT), timeout=120,
            capture_output=True)
    except (OSError, subprocess.TimeoutExpired) as err:
        check("node 跑得起来", False, str(err))
        return
    out = (r.stdout or b"").decode("utf-8", "replace").strip()
    line = out.splitlines()[-1] if out else ""
    try:
        data = json.loads(line)
    except ValueError:
        check("探针输出是一行 JSON", False, repr(out[-400:]) + " stderr=" +
              (r.stderr or b"").decode("utf-8", "replace")[-300:])
        return
    check("探针输出是一行 JSON", True, "")
    check("宿主回了 pid（node-pty 加载成功）", data.get("spawned") is True,
          repr(data))
    check("命令输出原样回来", data.get("has_ok") is True, repr(data))
    #: has_ok 由探针里的 TTY 判据（`[ -t 1 ]` / `IsOutputRedirected`）守着：
    #:   非 TTY 时那段命令根本不输出标记串。ESC 只有 Windows 的 ConPTY 启动时
    #:   会发；Linux 的 sh 一条都不发，不能拿它当跨平台判据。
    check("输出里有 ESC 序列（Windows ConPTY 会带；Linux 不要求）",
          sys.platform != "win32" or data.get("ansi") is True, repr(data))
    check("没有 error", data.get("error") == "", repr(data.get("error")))


def test_main_wiring() -> None:
    print("\n-- 2. 主进程接线 --")
    main = _read("apps/desktop/main.cjs")
    check("用 utilityProcess.fork 起 PTY 宿主",
          "utilityProcess.fork" in main and '"terminal-host.cjs"' in main, "")
    check("宿主文件在白名单那一份可以找到（同一条路径字面量）",
          'path.join(__dirname, "terminal-host.cjs")' in main, "")
    for ch in ("terminal:start", "terminal:input", "terminal:resize",
               "terminal:detach", "terminal:stop"):
        check("有 IPC 频道 %s" % ch, '"%s"' % ch in main, "")
    check("未知来源一律拒绝（每个频道都过 rejectForeign）",
          main.count('rejectForeign(event, mainWindow, ["app"], "terminal:') >= 5,
          str(main.count('rejectForeign(event, mainWindow, ["app"], "terminal:')))
    check("PowerShell 读用户 profile：只有 -NoLogo，没有 -NoProfile",
          'args: ["-NoLogo"]' in main and
          'args: ["-NoLogo"]' in main.split("function terminalShellSpec")[1].split("function ")[0],
          "")
    check("默认目录是用户主目录（app.getPath(\"home\")）",
          'app.getPath("home")' in main, "")
    check("Windows 收进程树（taskkill /T /F）",
          "taskkill" in main or "taskkill" in _read("apps/desktop/terminal-host.cjs"),
          "")
    check("env 里剔掉壳自己的变量（crashpad / ELECTRON_RUN_AS_NODE）",
          "CHROME_CRASHPAD_PIPE_NAME" in main
          and "ELECTRON_RUN_AS_NODE" in main, "")
    check("env 标识自己（TERM / COLORTERM / TERM_PROGRAM）",
          all(k in main for k in ('env.TERM = "xterm-256color"',
                                  'env.COLORTERM = "truecolor"',
                                  'env.TERM_PROGRAM = "crannia"')), "")
    check("有回放缓冲（关面板再开，屏幕不清空）",
          "termReplayText" in main and "TERM_REPLAY_KEEP" in main, "")
    check("面板只是 detach、不杀 shell",
          'termAttached = false' in main and "terminal:detach" in main, "")


def test_host_file() -> None:
    print("\n-- 3. 宿主自己的两条硬判据 --")
    host = _read("apps/desktop/terminal-host.cjs")
    check("Windows 走包内 conpty.dll（useConptyDll）", "useConptyDll" in host, "")
    check("kill 之后按进程树再收一次（taskkill）", "taskkill" in host, "")
    check("sessions 以 sid 为键（一个宿主可持多个 PTY）",
          "sessions" in host and "sid" in host, "")
    check("输出有批处理（8ms / 256KB）",
          "BATCH_MS" in host and "BATCH_MAX" in host, "")


def test_renderer() -> None:
    print("\n-- 4. 渲染侧：xterm --")
    panel = _read("packages/ui/src/TerminalPanel.jsx")
    check("用 @xterm/xterm", 'from "@xterm/xterm"' in panel, "")
    check("用 FitAddon（拖动宽度后列数跟着变）",
          '@xterm/addon-fit' in panel and "FitAddon" in panel, "")
    check("订阅退出事件（壳退出与宿主崩溃写一行）",
          "onTerminalExit" in panel and "终端已退出" in panel, "")
    check("起会话时把 cols/rows 传下去",
          "terminalStart(term.cols, term.rows)" in panel, "")
    check("resize 订阅把 cols/rows 传下去",
          "terminalResize(cols, rows)" in panel, "")
    check("先订阅、再起会话（起会话那一刻的输出不漏）",
          panel.index("onTerminalData") < panel.index("terminalStart("), "")
    check("回放缓冲写回画布", "r.replay" in panel, "")
    check("复制 / 粘贴是 Ctrl+Shift+C / Ctrl+Shift+V",
          "KeyC" in panel and "KeyV" in panel and "shiftKey" in panel, "")
    check("Ctrl+C 在选中时复制、没选中才是中断（复制完清掉选中）",
          '!e.shiftKey && e.code === "KeyC"' in panel
          and "term.clearSelection()" in panel, "")
    check("回放期间不回写 xterm 的自动应答（重开不再冒出 1;2c）",
          "replaying = true" in panel and "if (replaying) return" in panel, "")
    check("主题从 CSS 变量读（浅色 / 深色各一套 ANSI 色）",
          "readTheme" in panel and "ANSI_LIGHT" in panel and "ANSI_DARK" in panel, "")
    check("最低对比度 4.5（浅色底上的 ANSI 白会被压深，输入看得见）",
          "minimumContrastRatio: 4.5" in panel, "")
    check("卸载只 detach、不 terminalStop",
          "terminalDetach" in panel and "terminalStop()" not in panel, "")
    check("旧的一行输入框已经不在（没有 terminal-input）",
          "terminal-input" not in panel, "")
    css = _read("packages/ui/src/styles.css")
    check("xterm 容器占满面板", ".terminal-xterm" in css, "")
    check("旧的终端输入行样式已经移除",
          ".terminal-input" not in css and ".terminal-line" not in css, "")


def test_packaging_and_license() -> None:
    print("\n-- 5. 打包与许可 --")
    cfg = _read("apps/desktop/electron-builder.config.mjs")
    check("node-pty 被单独收回 files 白名单",
          "node_modules/node-pty/**/*" in cfg, "")
    check("其它平台的预编译与 .pdb 被剪掉",
          "darwin-*/**/*" in cfg and "*.pdb" in cfg, "")
    check("原生模块进 asarUnpack",
          re.search(r'asarUnpack:\s*\[[^\]]*node_modules/node-pty', cfg) is not None, "")
    check("不让 electron-builder 重跑 node-gyp（npmRebuild: false）",
          "npmRebuild: false" in cfg, "")
    check("终端宿主在 SHELL_FILES 里",
          "apps/desktop/terminal-host.cjs" in cfg, "")

    third = _read("THIRD-PARTY.md")
    check("第 10 节点名 node-pty 与许可", "**node-pty**" in third and "MIT" in third, "")
    fe = _read("THIRD-PARTY-FRONTEND.md")
    check("前端清单里有 xterm", "`@xterm/xterm`" in fe or "`xterm`" in fe, "")
    check("node-pty 不在前端闭包里（它不进 dist）",
          "### `node-pty`" not in fe, "")


def main() -> int:
    print("=" * 64)
    print("Desktop terminal -- host probe / wiring / renderer / packaging")
    print("=" * 64)
    for fn in (test_host_protocol, test_main_wiring, test_host_file,
               test_renderer, test_packaging_and_license):
        fn()
    print("\n%d tests: %d passed, %d failed" % (_PASS + _FAIL, _PASS, _FAIL))
    if _FAILED:
        print("FAILED:")
        for f in _FAILED:
            print("  - " + f)
    return 0 if _FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
