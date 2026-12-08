import React, { useEffect, useRef, useState } from "react";
import { X } from "lucide-react";
import { Terminal } from "@xterm/xterm";
import { FitAddon } from "@xterm/addon-fit";
import "@xterm/xterm/css/xterm.css";
import { t } from "./i18n.js";

// 右栏的「终端」—— 占位（`.shell` 的一列），不是盖在对话上的浮层。
//
// 这里是一块 xterm 画布，接的是主进程 utility process 里 node-pty 开的真 PTY
// （`apps/desktop/terminal-host.cjs`）：Tab 补全、ANSI 彩色、vim / python / ssh
// 都能用。它和 agent 的工具链无关：命令是用户自己敲的，模型看不到、也够不着
// （不是 `run_command`，不过审批链）。
//
// 关掉面板只是"不看了"：shell 继续跑，输出留在主进程的回放缓冲里；
// 重新打开时先写回最近一段，屏幕不会凭空清空。
//
// xterm 的颜色不读 CSS 变量，挂载时从 `:root` 上把当前主题解析成一份
// theme 对象；主题切换靠 MutationObserver 重设，不重建这个组件。

const ANSI_LIGHT = {
  black: "#1f2933", red: "#b3261e", green: "#2e7442", yellow: "#8a6d1a",
  blue: "#1f5f9e", magenta: "#8a3b8f", cyan: "#1f7a77", white: "#c9d6cb",
  brightBlack: "#5a6b60", brightRed: "#d1453b", brightGreen: "#3f8f55",
  brightYellow: "#a8862a", brightBlue: "#3a7bc0", brightMagenta: "#a45aa8",
  brightCyan: "#2f9a96", brightWhite: "#eef2ee",
};

const ANSI_DARK = {
  black: "#3a443c", red: "#e06c75", green: "#7ec98f", yellow: "#e5c07b",
  blue: "#61afef", magenta: "#c678dd", cyan: "#56b6c2", white: "#d6ded8",
  brightBlack: "#5c6a5f", brightRed: "#ff8a92", brightGreen: "#a3e3b0",
  brightYellow: "#f0d6a0", brightBlue: "#8ac7ff", brightMagenta: "#dda0ee",
  brightCyan: "#7fd6e0", brightWhite: "#f2f6f2",
};

/** 当前主题 -> xterm 的 theme 对象。读不到变量时用同一个兜底色。 */
function readTheme() {
  const root = document.documentElement;
  const dark = root.getAttribute("data-theme") === "dark";
  let cs;
  try { cs = getComputedStyle(root); } catch { cs = null; }
  const pick = (name, fallback) => {
    const v = cs ? String(cs.getPropertyValue(name) || "").trim() : "";
    return v || fallback;
  };
  const bg = pick("--c-composer-bg", dark ? "#303030" : "#ffffff");
  const fg = pick("--ink", dark ? "#d6ded8" : "#3b2f2f");
  return {
    background: bg,
    foreground: fg,
    cursor: pick("--c-accent-fg-14", fg),
    cursorAccent: bg,
    selectionBackground: dark ? "rgba(126,201,143,.30)" : "rgba(46,116,66,.22)",
    ...(dark ? ANSI_DARK : ANSI_LIGHT),
  };
}

/** 终端外壳：左边那根可拖动边框 + 顶上一条标题 + 正文。 */
export function TerminalPane({ onClose, onResizeStart, resizing }) {
  return (
    <aside className="terminal-pane">
      <div className={"term-resizer" + (resizing ? " on" : "")}
           title={t("拖动调整终端宽度")} onPointerDown={onResizeStart} />
      <div className="terminal-head">
        <b>{t("终端")}</b>
        <button className="round" onClick={onClose} title={t("关上")}><X size={16} /></button>
      </div>
      <TerminalPanel />
    </aside>
  );
}

export function TerminalPanel() {
  const hostRef = useRef(null);
  const [err, setErr] = useState("");

  useEffect(() => {
    const bridge = typeof window !== "undefined" ? window.crannia : null;
    if (!bridge || typeof bridge.terminalStart !== "function") {
      setErr(t("终端只在桌面版里可用。"));
      return undefined;
    }
    if (typeof bridge.terminalResize !== "function") {
      setErr(t("终端只在桌面版里可用。"));
      return undefined;
    }

    let term = null;
    let fit = null;
    let alive = true;
    let offData = null;
    let offExit = null;
    let inputSub = null;
    let resizeSub = null;
    let ro = null;
    let mo = null;

    const safeFit = () => {
      if (!fit) return;
      try { fit.fit(); } catch { /* 面板还没布局出宽度 */ }
    };

    try {
      term = new Terminal({
        fontFamily: '"Cascadia Mono", Consolas, "Courier New", ui-monospace, monospace',
        fontSize: 13,
        lineHeight: 1.2,
        cursorBlink: true,
        scrollback: 5000,
        //: 浅色底上，程序如果按 ANSI 白（SGR 37）写字（PSReadLine 的输入就是），
        //: 原色几乎看不见。xterm 会按格子背景把前景压到 4.5:1，白字自动变深。
        minimumContrastRatio: 4.5,
        theme: readTheme(),
      });
      fit = new FitAddon();
      term.loadAddon(fit);
      term.open(hostRef.current);
    } catch (e) {
      setErr(t("终端启动失败") + "：" + String((e && e.message) || e));
      return undefined;
    }

    // 先订阅、再起会话：起会话那一刻的输出不会漏。
    offData = bridge.onTerminalData((chunk) => { if (term) term.write(chunk); });
    offExit = typeof bridge.onTerminalExit === "function"
      ? bridge.onTerminalExit((info) => {
        if (!term) return;
        const code = info && info.code;
        term.write(`\r\n\x1b[2m[${t("终端已退出")}` +
          `${code == null ? "" : " " + code}]\x1b[0m\r\n`);
        if (info && info.error) {
          term.write(`\x1b[31m${String(info.error)}\x1b[0m\r\n`);
        }
      })
      : () => {};

    //: 回放期间不把 xterm 的自动应答写回 PTY。回放里带着启动时的终端查询
    //:   （DA1 之类），新画布会把它们再答一遍；那串应答落到 shell 的提示符上
    //:   就会被复述成 `1;2c`。原会话早就答过这些查询了。
    let replaying = false;
    inputSub = term.onData((data) => {
      if (replaying) return;
      try { bridge.terminalWrite(data); } catch { /* 壳已走 */ }
    });
    resizeSub = term.onResize(({ cols, rows }) => {
      try { bridge.terminalResize(cols, rows); } catch { /* 壳已走 */ }
    });

    // 复制 / 粘贴：选中了东西时 Ctrl+C 就是复制（复制完清掉选中），
    // 没选中才是中断 —— REPL 里连按两下第二次一定是 ^C。Ctrl+Shift+C / V
    // 也照旧可用；macOS 上同等位置是 Cmd。
    term.attachCustomKeyEventHandler((e) => {
      if (e.type !== "keydown") return true;
      const mod = e.ctrlKey || e.metaKey;
      if (mod && !e.shiftKey && e.code === "KeyC") {
        const sel = term.getSelection();
        if (!sel) return true;
        try { bridge.copyToClipboard(sel); } catch { /* 剪贴板不可用 */ }
        term.clearSelection();
        return false;
      }
      if (mod && e.shiftKey && e.code === "KeyC") {
        const sel = term.getSelection();
        if (sel) {
          try { bridge.copyToClipboard(sel); } catch { /* 剪贴板不可用 */ }
        }
        return false;
      }
      if (mod && e.shiftKey && e.code === "KeyV") {
        // 走主进程读（渲染进程的 clipboard.readText 在自定义协议页上要过权限）。
        try {
          Promise.resolve(bridge.readClipboard ? bridge.readClipboard() : "")
            .then((txt) => { if (txt) term.paste(txt); })
            .catch(() => { /* 读不到就什么都不粘 */ });
        } catch { /* 旧壳 */ }
        return false;
      }
      return true;
    });

    safeFit();
    const raf = requestAnimationFrame(safeFit);
    if (typeof ResizeObserver === "function") {
      ro = new ResizeObserver(safeFit);
      ro.observe(hostRef.current);
    }
    if (typeof MutationObserver === "function") {
      mo = new MutationObserver(() => {
        if (term) term.options.theme = readTheme();
      });
      mo.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
    }

    (async () => {
      try {
        const r = await bridge.terminalStart(term.cols, term.rows);
        if (!alive || !term) return;
        if (!r || !r.ok) {
          term.write(`\x1b[31m${(r && r.error) || t("终端启动失败")}\x1b[0m\r\n`);
          return;
        }
        // 回放缓冲：重开面板时先把关掉期间的输出补回来。
        //   write 的回调在解析完之后才跑，这期间 onData 一律不回写。
        if (r.replay) {
          replaying = true;
          term.write(r.replay, () => { replaying = false; });
        }
        term.focus();
      } catch (e) {
        if (term) term.write(`\x1b[31m${String((e && e.message) || e)}\x1b[0m\r\n`);
      }
    })();

    return () => {
      alive = false;
      cancelAnimationFrame(raf);
      try { if (ro) ro.disconnect(); } catch { /* 已断 */ }
      try { if (mo) mo.disconnect(); } catch { /* 已断 */ }
      try { if (inputSub) inputSub.dispose(); } catch { /* 已卸 */ }
      try { if (resizeSub) resizeSub.dispose(); } catch { /* 已卸 */ }
      try { if (offData) offData(); } catch { /* 已摘 */ }
      try { if (offExit) offExit(); } catch { /* 已摘 */ }
      // 只是关面板：shell 留着继续跑（回放缓冲在主进程）。别调 terminalStop。
      try { if (bridge.terminalDetach) bridge.terminalDetach(); } catch { /* 旧壳 */ }
      try { if (term) term.dispose(); } catch { /* 已卸 */ }
      term = null;
      fit = null;
    };
  }, []);

  return (
    <div className="terminal">
      {err ? <p className="terminal-err">{err}</p> : null}
      <div className="terminal-xterm" ref={hostRef} />
    </div>
  );
}
