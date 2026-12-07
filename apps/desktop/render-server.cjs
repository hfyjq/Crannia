// 本机回环的「渲染截图」端点 —— 给 Python 侧那个 `render_html` 工具用。
//
// 为什么是一个 HTTP 端点，不是 IPC：后端（Python，`-m web`）与壳之间
//   只有一条反向通道是现成的 —— 壳起后端时往 env 里塞这个地址与令牌。
//   反过来给 Python 开一条 Electron IPC 要从零造一套。
//
// 判据（与 `web-document.cjs` 同一套思路）：纯 Node —— 不 require electron，
//   渲染函数由调用方注入。于是这个文件可以被 node 直接跑、被测试直接打，
//   而真正的 `BrowserWindow` 那半留在 `main.cjs`。
//
// 安全面只有三条，但一条都不能省：
//   ① 只绑 127.0.0.1（不对外）；
//   ② 每个请求都要令牌（`X-Crannia-Token`，进程启动时随机）；
//   ③ 只认 `POST /render`，body 有上限。
"use strict";

const http = require("node:http");

/** 请求体上限 —— HTML 字符串 / 路径 JSON，2 MiB 足够（页面正文另有上限）。 */
const MAX_BODY = 2 * 1024 * 1024;

function _json(res, code, obj) {
  try {
    const body = JSON.stringify(obj);
    res.writeHead(code, {
      "Content-Type": "application/json; charset=utf-8",
      "Content-Length": Buffer.byteLength(body),
      "Cache-Control": "no-store",
    });
    res.end(body);
  } catch {
    try { res.destroy(); } catch { /* 已断 */ }
  }
}

/**
 * 建服务（不 listen）。`render(payload)` 返回：
 *   `{ png: Buffer, width, height, console_errors: [], failed_requests: [] }`
 * 抛错 = 一次渲染失败，原样变成一句人话回给工具。
 */
function createRenderServer({ token, render, logger = console } = {}) {
  if (!token || typeof token !== "string") throw new Error("render server: token required");
  if (typeof render !== "function") throw new Error("render server: render() required");

  const server = http.createServer((req, res) => {
    if (req.method !== "POST" || (req.url || "").split("?")[0] !== "/render") {
      _json(res, 404, { ok: false, error: "not found" });
      return;
    }
    if (req.headers["x-crannia-token"] !== token) {
      _json(res, 403, { ok: false, error: "forbidden" });
      return;
    }
    let size = 0;
    const chunks = [];
    let aborted = false;
    req.on("data", (c) => {
      if (aborted) return;
      size += c.length;
      if (size > MAX_BODY) {
        aborted = true;
        _json(res, 413, { ok: false, error: "request too large" });
        try { req.destroy(); } catch { /* 已断 */ }
        return;
      }
      chunks.push(c);
    });
    req.on("end", () => {
      if (aborted) return;
      let payload;
      try {
        payload = JSON.parse(Buffer.concat(chunks).toString("utf8") || "{}");
      } catch {
        _json(res, 400, { ok: false, error: "bad json" });
        return;
      }
      if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
        _json(res, 400, { ok: false, error: "payload must be an object" });
        return;
      }
      Promise.resolve()
        .then(() => render(payload))
        .then((out) => {
          const png = out && out.png;
          if (!Buffer.isBuffer(png) || !png.length) {
            _json(res, 500, { ok: false, error: "render returned no image" });
            return;
          }
          _json(res, 200, {
            ok: true,
            png: png.toString("base64"),
            width: Number(out.width) || 0,
            height: Number(out.height) || 0,
            console_errors: Array.isArray(out.console_errors) ? out.console_errors : [],
            failed_requests: Array.isArray(out.failed_requests) ? out.failed_requests : [],
          });
        })
        .catch((err) => {
          const msg = (err && err.message) || String(err);
          try { logger.warn?.(`[render] failed: ${msg}`); } catch { /* 日志坏了不影响回执 */ }
          _json(res, 500, { ok: false, error: msg });
        });
    });
    req.on("error", () => { /* 客户端断了：不需要回执 */ });
  });

  return {
    /** 绑 127.0.0.1 的随机端口，回端口号。 */
    listen(port = 0) {
      return new Promise((resolve, reject) => {
        const onErr = (err) => reject(err);
        server.once("error", onErr);
        server.listen(port, "127.0.0.1", () => {
          server.removeListener("error", onErr);
          resolve(server.address().port);
        });
      });
    },
    close() {
      return new Promise((resolve) => {
        try { server.close(() => resolve()); }
        catch { resolve(); }
      });
    },
  };
}

module.exports = { createRenderServer, MAX_BODY };
