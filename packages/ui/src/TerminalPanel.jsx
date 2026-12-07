import React, { useEffect, useRef, useState } from "react";
import { X } from "lucide-react";
import { t } from "./i18n.js";

// 右栏的「终端」—— 占位（`.shell` 的一列），不是盖在对话上的浮层。
//
// 主进程起 shell（`apps/desktop/main.cjs::startTerminal`）——
// 这里只做三件事：订阅输出 / 把用户敲的行写回去 / 卸载时收掉订阅与进程。
// 它和 agent 的工具链无关：命令是用户自己敲的，模型看不到、也够不着
// （不是 `run_command`，不过审批链）。
//
// 口径（如实标）：管道模式，不是真 TTY ——
//   没有 Tab 补全、没有 ANSI 彩色、跑不了全屏交互程序；
//   但 `cd` / 环境变量在同一个进程里是保留的（连续命令不是一次一进程）。
// 要真 TTY 就得引 `node-pty`（原生模块）+ xterm.js，那是另一档取舍。
//
// 输入做成"终端里的一行"（提示符 + 无边框输入），不是底下一个输入框：
// 外观与 PowerShell 一致。当前目录靠一条 marker 命令回传
// （`Write-Output ("__CRANNIA_CWD__" + (Get-Location).Path)`）——
// 管道模式没有真提示符可读，只能自己问一次。

const MAX_CHARS = 200000;
const CWD_MARK = "__CRANNIA_CWD__";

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
  const [text, setText] = useState("");
  const [line, setLine] = useState("");
  const [err, setErr] = useState("");
  const [prompt, setPrompt] = useState("PS>");
  const outRef = useRef(null);
  const inputRef = useRef(null);
  const bufRef = useRef("");
  const shellKindRef = useRef("powershell");

  function promptFor(path) {
    return shellKindRef.current === "powershell" ? `PS ${path}>` : `${path} $`;
  }

  function append(chunk) {
    setText((prev) => {
      const next = prev + chunk;
      return next.length > MAX_CHARS ? next.slice(next.length - MAX_CHARS) : next;
    });
  }

  useEffect(() => {
    const bridge = typeof window !== "undefined" ? window.crannia : null;
    if (!bridge || typeof bridge.terminalStart !== "function") {
      setErr(t("终端只在桌面版里可用。"));
      return undefined;
    }
    let alive = true;
    let off = null;
    bridge.terminalStart().then((r) => {
      if (!alive) return;
      if (!r || !r.ok) {
        setErr(t("终端启动失败") + (r && r.error ? "：" + r.error : ""));
        return;
      }
      // 非 PowerShell（Linux 的 bash）用另一个提示符 —— 别假装是 PS。
      if (r.shell && !/powershell/i.test(r.shell)) shellKindRef.current = "other";
      if (r.cwd) setPrompt(promptFor(r.cwd));
      off = bridge.onTerminalData((chunk) => {
        // 按行处理：marker 行不显示、只更新提示符；其余原样进正文。
        // 半行先攒着（下一次 data 到了再接上）—— 管道模式下输出都是整行。
        bufRef.current += chunk;
        const parts = bufRef.current.split("\n");
        bufRef.current = parts.pop() || "";
        let out = "";
        let nextPrompt = null;
        for (const raw of parts) {
          const one = raw.replace(/\r$/, "");
          if (one.startsWith(CWD_MARK)) {
            nextPrompt = promptFor(one.slice(CWD_MARK.length));
            continue;
          }
          out += one + "\n";
        }
        if (nextPrompt) setPrompt(nextPrompt);
        if (out) append(out);
      });
      if (inputRef.current) inputRef.current.focus();
    }).catch((e) => {
      if (alive) setErr(String((e && e.message) || e));
    });
    return () => {
      alive = false;
      try { if (off) off(); } catch { /* 已经卸了 */ }
      try { bridge.terminalStop(); } catch { /* 旧壳 */ }
    };
  }, []);

  // 输出贴底 —— 但用户主动往上翻看历史时不抢（差 < 40px 才算贴底）。
  const stickRef = useRef(true);
  function onScroll() {
    const el = outRef.current;
    if (!el) return;
    stickRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 40;
  }
  useEffect(() => {
    const el = outRef.current;
    if (el && stickRef.current) el.scrollTop = el.scrollHeight;
  }, [text]);

  function cwdCommand() {
    return shellKindRef.current === "powershell"
      ? `Write-Output ("${CWD_MARK}" + (Get-Location).Path)\n`
      : `echo "${CWD_MARK}$PWD"\n`;
  }

  function onKeyDown(e) {
    if (e.key !== "Enter") return;
    e.preventDefault();
    const cmd = line;
    setLine("");
    // 管道模式没有回显：输入我们自己画进正文（否则用户看不出敲了什么）。
    append(prompt + " " + cmd + "\n");
    try {
      window.crannia.terminalWrite(cmd + "\n");
      // 问一次当前目录，供下一条提示符用（marker 行在显示侧被吃掉）。
      window.crannia.terminalWrite(cwdCommand());
    } catch (err2) {
      setErr(String((err2 && err2.message) || err2));
    }
  }

  return (
    <div className="terminal" onClick={() => {
      if (inputRef.current) inputRef.current.focus();
    }}>
      {err ? <p className="terminal-err">{err}</p> : null}
      <div className="terminal-out" ref={outRef} onScroll={onScroll}>
        <pre className="terminal-text">{text}</pre>
        <div className="terminal-line">
          <span className="terminal-prompt">{prompt}</span>
          <input ref={inputRef} className="terminal-input" value={line}
                 onChange={(e) => setLine(e.target.value)} onKeyDown={onKeyDown}
                 spellCheck={false} autoComplete="off"
                 aria-label={t("终端输入")} />
        </div>
      </div>
    </div>
  );
}
