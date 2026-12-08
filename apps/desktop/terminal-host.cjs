// 终端宿主 —— 跑在 Electron 的 utility process 里，持有 node-pty。
//
// 为什么单独一个进程：
//   1. node-pty 是原生模块，加载失败或崩溃只该坏掉这一格，不该拖死主进程；
//   2. 主进程只做消息转发，界面照样能拿到错误、重新拉起一个宿主；
//   3. 界面的 PTY 本来就该在独立进程里，不该和渲染进程共用一条命。
//
// 协议（主进程 -> 这里）：
//   { t: "spawn", req, sid, file, args, cwd, cols, rows, env }
//   { t: "write", sid, data }
//   { t: "resize", sid, cols, rows }
//   { t: "kill", sid }
//   { t: "shutdown" }
//
// 这里 -> 主进程：
//   { t: "spawned", req, sid, pid }
//   { t: "error", req?, sid?, message }
//   { t: "data", sid, data }
//   { t: "exit", sid, code, signal }
//
// 输出按 8ms 或 256KB 聚一次批：一个 `dir` 能出几百个小分片，
// 每条都过一次结构化克隆是纯开销；批次边界不影响顺序。

"use strict";

const { spawn: spawnDetached } = require("node:child_process");

let pty = null;
let ptyLoadError = "";
try {
  pty = require("node-pty");
} catch (err) {
  ptyLoadError = (err && err.message) || String(err);
}

const sessions = new Map();
const pending = new Map();
let flushTimer = null;
const BATCH_MS = 8;
const BATCH_MAX = 256 * 1024;

function post(msg) {
  try {
    if (process.parentPort) process.parentPort.postMessage(msg);
  } catch {
    // 主进程已经走了 —— 数据没有去处，别再抛。
  }
}

function flush(sid) {
  if (sid !== undefined) {
    const s = pending.get(sid);
    if (!s) return;
    pending.delete(sid);
    post({ t: "data", sid, data: s });
    return;
  }
  flushTimer = null;
  for (const [id, data] of pending) {
    pending.delete(id);
    post({ t: "data", sid: id, data });
  }
}

function queueData(sid, data) {
  const next = (pending.get(sid) || "") + data;
  if (next.length >= BATCH_MAX) {
    pending.set(sid, next);
    flush(sid);
    return;
  }
  pending.set(sid, next);
  if (!flushTimer) flushTimer = setTimeout(() => flush(), BATCH_MS);
}

function dim(value, fallback) {
  const n = Number(value);
  if (!Number.isFinite(n)) return fallback;
  return Math.max(2, Math.min(1000, Math.floor(n)));
}

function killSession(sess) {
  const pid = sess && sess.pid;
  try { if (sess && sess.pty) sess.pty.kill(); } catch { /* 已经退了 */ }
  // node-pty 的 kill 只收它自己那个进程；用户敲 `python`、`ssh` 起的子孙
  // 不在它名下，Windows 上要按进程树再收一次。
  if (process.platform === "win32" && pid) {
    try {
      spawnDetached("taskkill", ["/PID", String(pid), "/T", "/F"],
        { windowsHide: true, stdio: "ignore" });
    } catch { /* 收不掉就算了，进程寿限仍在 */ }
  }
}

function spawnPty(msg) {
  if (!pty) {
    post({ t: "error", req: msg.req, sid: msg.sid,
      message: "node-pty 没装好：" + (ptyLoadError || "未知原因") });
    return;
  }
  if (sessions.has(msg.sid)) {
    post({ t: "error", req: msg.req, sid: msg.sid, message: "这个终端已经在跑了" });
    return;
  }
  const cols = dim(msg.cols, 80);
  const rows = dim(msg.rows, 24);
  const env = (msg.env && typeof msg.env === "object") ? msg.env : process.env;
  const opts = {
    name: "xterm-256color",
    cols,
    rows,
    cwd: String(msg.cwd || process.env.USERPROFILE || process.env.HOME || process.cwd()),
    env,
  };
  // Windows 上走包内自带的 conpty.dll（node-pty 1.1.0 的 useConptyDll）：
  //   默认那条路在 kill 时要 fork 一个辅助进程去数控制台进程，
  //   而在一个已经有控制台的宿主里附着会失败；走 dll 这条就不需要那一步。
  if (process.platform === "win32") opts.useConptyDll = true;
  let proc;
  try {
    proc = pty.spawn(String(msg.file || ""), Array.isArray(msg.args) ? msg.args : [], opts);
  } catch (err) {
    post({ t: "error", req: msg.req, sid: msg.sid,
      message: (err && err.message) || String(err) });
    return;
  }
  const sess = { sid: msg.sid, pty: proc, pid: proc.pid };
  sessions.set(msg.sid, sess);
  proc.onData((data) => queueData(msg.sid, String(data)));
  proc.onExit((e) => {
    flush(msg.sid);
    sessions.delete(msg.sid);
    post({ t: "exit", sid: msg.sid,
      code: e && typeof e.exitCode === "number" ? e.exitCode : null,
      signal: e && e.signal ? String(e.signal) : "" });
  });
  post({ t: "spawned", req: msg.req, sid: msg.sid, pid: proc.pid });
}

function handle(msg) {
  if (!msg || typeof msg !== "object") return;
  const sid = msg.sid;
  switch (msg.t) {
    case "spawn":
      spawnPty(msg);
      break;
    case "write": {
      const sess = sessions.get(sid);
      if (!sess) return;
      try { sess.pty.write(String(msg.data == null ? "" : msg.data)); } catch { /* 已退 */ }
      break;
    }
    case "resize": {
      const sess = sessions.get(sid);
      if (!sess) return;
      try { sess.pty.resize(dim(msg.cols, 80), dim(msg.rows, 24)); } catch { /* 已退 */ }
      break;
    }
    case "kill": {
      const sess = sessions.get(sid);
      if (!sess) return;
      sessions.delete(sid);
      killSession(sess);
      break;
    }
    case "shutdown":
      for (const sess of sessions.values()) killSession(sess);
      sessions.clear();
      setTimeout(() => process.exit(0), 60);
      break;
    default:
      break;
  }
}

if (process.parentPort) {
  process.parentPort.on("message", (event) => handle(event && event.data));
  process.parentPort.on("close", () => {
    for (const sess of sessions.values()) killSession(sess);
    process.exit(0);
  });
}

module.exports = { handle, sessions };
