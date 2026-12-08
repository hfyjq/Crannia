// 终端宿主的真跑探针：假一个 `parentPort`，驱动 `terminal-host.cjs` 起一次 PTY。
//
// 判据是四件事，缺一条都算没接上：
//   spawned  宿主真的回了 pid（node-pty 加载成功）
//   has_ok   那条命令的输出原样回来了（数据通路通）
//   ansi     输出里有 ESC 序列（是真 TTY，不是管道）
//   error    空串（起不来时宿主会在这里说原因）
//
// 输出是一行 JSON，Python 那边按字段断言。平台无关：Windows 用 PowerShell，
// 其余用 /bin/sh —— 与 `main.cjs::terminalShellSpec` 的选择一致。

"use strict";

const path = require("node:path");

const msgs = [];
let onMsg = null;
process.parentPort = {
  on(ev, cb) { if (ev === "message") onMsg = cb; },
  postMessage(m) { msgs.push(m); },
};

require(path.join(__dirname, "..", "apps", "desktop", "terminal-host.cjs"));

const isWin = process.platform === "win32";
const file = isWin ? "powershell.exe" : "/bin/sh";
//: 标记串只在"stdout 真是 TTY"时才输出 —— 这样 has_ok 本身就是判据，
//: 不依赖各家 shell 的启动横幅（Linux 的 sh 一条 ESC 都不发）。
const args = isWin
  ? ["-NoLogo", "-NoProfile", "-Command",
     "if (-not [Console]::IsOutputRedirected) { Write-Output CRANNIA_PTY_OK }"]
  : ["-c", "[ -t 1 ] && echo CRANNIA_PTY_OK"];

onMsg({ data: {
  t: "spawn", req: 1, sid: 1, file, args,
  cwd: process.cwd(), cols: 80, rows: 24,
  env: Object.assign({}, process.env, {
    TERM: "xterm-256color", TERM_PROGRAM: "crannia",
  }),
} });

const done = () => {
  const data = msgs.filter((m) => m.t === "data").map((m) => m.data).join("");
  const spawned = msgs.find((m) => m.t === "spawned");
  const err = msgs.find((m) => m.t === "error");
  console.log(JSON.stringify({
    spawned: !!spawned && Number(spawned.pid) > 0,
    has_ok: data.includes("CRANNIA_PTY_OK"),
    ansi: /\u001b\[/.test(data),
    error: err ? String(err.message || "") : "",
  }));
  onMsg({ data: { t: "kill", sid: 1 } });
  setTimeout(() => process.exit(0), 300);
};

setTimeout(done, 30000);
