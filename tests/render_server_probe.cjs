// `apps/desktop/render-server.cjs` 的行为读者 —— 假渲染函数注入、真起 HTTP、
// 真发请求。判据是"网上收到的东西"，不是源码里有没有某个词。
//
// 跑法：node tests/render_server_probe.cjs
// 输出一律 ASCII（GBK 控制台）。
"use strict";

const http = require("node:http");
const { createRenderServer } = require("../apps/desktop/render-server.cjs");

const TOKEN = "probe-token";
// 1x1 透明 PNG（内容不重要，判的是它原样过去、原样回来）。
const PNG = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII=",
  "base64");

let pass = 0;
const failed = [];
function check(label, ok, note = "") {
  if (ok) { pass += 1; console.log("  [ok] " + label); return; }
  failed.push(label + (note ? " -- " + note : ""));
  console.log("  [!!] " + label + (note ? "  -- " + note : ""));
}

function request(port, { method = "POST", path = "/render", token = TOKEN, body = "" } = {}) {
  return new Promise((resolve, reject) => {
    const headers = { "Content-Type": "application/json" };
    if (token) headers["X-Crannia-Token"] = token;
    if (body) headers["Content-Length"] = Buffer.byteLength(body);
    const req = http.request({ host: "127.0.0.1", port, method, path, headers }, (res) => {
      let raw = "";
      res.setEncoding("utf8");
      res.on("data", (c) => { raw += c; });
      res.on("end", () => {
        let json = null;
        try { json = JSON.parse(raw); } catch { /* 非 JSON 就留 null */ }
        resolve({ status: res.statusCode, json, raw });
      });
    });
    req.on("error", reject);
    req.end(body);
  });
}

(async () => {
  let seen = null;
  const render = async (payload) => {
    seen = payload;
    if (payload && payload.path === "BOOM") throw new Error("boom-render");
    return {
      png: PNG, width: 800, height: 600,
      console_errors: ["error: x (a.js:1)"],
      failed_requests: [{ url: "file:///missing.png", error: "ERR_FILE_NOT_FOUND" }],
    };
  };
  const srv = createRenderServer({ token: TOKEN, render, logger: { warn() {} } });
  const port = await srv.listen(0);

  const r1 = await request(port, { method: "GET" });
  check("GET is 404 (only POST /render)", r1.status === 404, String(r1.status));

  const r2 = await request(port, { path: "/other" });
  check("other paths are 404", r2.status === 404, String(r2.status));

  const r3 = await request(port, { token: "" });
  check("missing token is 403", r3.status === 403, String(r3.status));

  const r4 = await request(port, { body: "{not json" });
  check("bad JSON is 400", r4.status === 400, String(r4.status));

  const r5 = await request(port, { body: JSON.stringify({ path: "D:/x.html", width: 640 }) });
  check("valid render is 200 + ok", r5.status === 200 && r5.json && r5.json.ok === true,
        r5.raw.slice(0, 120));
  check("render() received the payload verbatim",
        seen && seen.path === "D:/x.html" && seen.width === 640, JSON.stringify(seen));
  check("the PNG comes back byte-identical",
        r5.json && r5.json.png === PNG.toString("base64"), "png mismatch");
  check("console_errors / failed_requests propagate",
        r5.json && r5.json.console_errors.length === 1
        && r5.json.failed_requests.length === 1, JSON.stringify(r5.json || {}).slice(0, 160));
  check("dimensions propagate",
        r5.json && r5.json.width === 800 && r5.json.height === 600,
        JSON.stringify({ w: r5.json && r5.json.width, h: r5.json && r5.json.height }));

  const r6 = await request(port, { body: JSON.stringify({ path: "BOOM" }) });
  check("render() throwing becomes 500 + the message",
        r6.status === 500 && r6.json && r6.json.ok === false
        && /boom-render/.test(String(r6.json.error || "")), r6.raw.slice(0, 160));

  await srv.close();
  console.log("");
  if (failed.length) {
    console.log("FAILED:");
    for (const f of failed) console.log("  - " + f);
  }
  console.log(`${pass + failed.length} tests: ${pass} passed, ${failed.length} failed`);
  process.exit(failed.length ? 1 : 0);
})().catch((err) => {
  console.error("[probe] crashed: " + (err && err.message ? err.message : err));
  process.exit(2);
});
