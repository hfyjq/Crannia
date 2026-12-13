// `packages/ui/src/mcp-config-form.js` 的读者 —— 零依赖、node 直接跑。
//
//   node packages/ui/tests/mcp-config-form.test.mjs
//
// Python 那一侧由 `tests/test_desktop_skills.py` 接进全量 runner。
//
// 判据：编辑保存只改表单里那几格。配置条目里的 `env` / `client_id` /
// `client_secret` / `scopes` / `trusted_output` / `egress` 不在表单上，
// 但它们必须原样跟着回去 —— 否则改一个 URL 就悄悄丢了别的设置。

import assert from "node:assert/strict";
import { buildConfig, formFromConfig, TRANSPORTS } from "../src/mcp-config-form.js";

let pass = 0;
const failed = [];
function check(label, got, want) {
  const a = JSON.stringify(got);
  const b = JSON.stringify(want);
  if (a === b) { pass++; return; }
  failed.push(`${label}: 得到 ${a}，期望 ${b}`);
}

const full = {
  url: "https://example.com/mcp",
  transport: "sse",
  headers: { Authorization: "Bearer ${TOKEN}" },
  env: { API_KEY: "k" },
  oauth: true,
  client_id: "cid",
  client_secret: "cs",
  scopes: "read write",
  trusted_output: true,
  egress: { channel: "mcp", target: "example.com" },
};

// ── 装载 ────────────────────────────────────────────────────────────
const form = formFromConfig(full);
check("地址进表单", form.url, "https://example.com/mcp");
check("OAuth 开关认 oauth", form.oauth, true);
check("请求头转成 JSON 文本", JSON.parse(form.headersText).Authorization, "Bearer ${TOKEN}");
check("传输方式进表单", form.transport, "sse");
check("OAuth 三件进表单", [form.clientId, form.clientSecret, form.scopes],
      ["cid", "cs", "read write"]);
check("空配置给空表单", formFromConfig(null).url, "");

// ── 保存：不认识的字不能丢 ───────────────────────────────────────────
let out = buildConfig(form);
check("没有 error", out.error, undefined);
check("★★ env 原样保留", out.config.env, { API_KEY: "k" });
check("★★ client_id 保留", out.config.client_id, "cid");
check("★★ client_secret 保留", out.config.client_secret, "cs");
check("★★ scopes 保留", out.config.scopes, "read write");
check("★★ trusted_output 保留", out.config.trusted_output, true);
check("★★ egress 保留", out.config.egress, full.egress);
check("★ 传输方式保留 sse", out.config.transport, "sse");
check("★ 请求头保留", out.config.headers, full.headers);
check("★ OAuth 保留", out.config.oauth, true);

// ── 只改 URL：其余一字不动 ───────────────────────────────────────────
out = buildConfig({ ...form, url: "https://changed.example/mcp" });
check("★ 改 URL 后地址是新的", out.config.url, "https://changed.example/mcp");
check("★ 改 URL 不碰 env", out.config.env, { API_KEY: "k" });
check("★ 改 URL 不碰 scopes", out.config.scopes, "read write");

// ── 清掉某一格 = 真的删掉（不是留着旧值）────────────────────────────
out = buildConfig({ ...form, headersText: "" });
check("★ 清空请求头 -> 键被删", "headers" in out.config, false);
out = buildConfig({ ...form, oauth: false });
check("★ 关掉 OAuth -> oauth 键被删", "oauth" in out.config, false);
out = buildConfig({ ...formFromConfig({ ...full, auth: "oauth" }), oauth: false });
check("★ 关掉 OAuth -> auth=oauth 也删", "auth" in out.config, false);
out = buildConfig({ ...form, transport: "" });
check("★ 传输方式选「自动」-> 不写这个键", "transport" in out.config, false);
out = buildConfig({ ...form, clientId: "", scopes: "" });
check("★ 清空 client_id -> 键被删", "client_id" in out.config, false);
check("★ 清空 scopes -> 键被删", "scopes" in out.config, false);

// ── url / command 二选一 ─────────────────────────────────────────────
out = buildConfig({ ...formFromConfig({ command: "npx", args: ["-y", "x"] }),
                    command: "" });
check("★ 清空命令 -> 命令与参数都不留", ["command" in out.config, "args" in out.config],
      [false, false]);
out = buildConfig({ ...form, command: "npx" });
check("★★ 同时有命令与地址 -> 命令优先，地址丢掉", ["command" in out.config, "url" in out.config],
      [true, false]);
out = buildConfig({ ...formFromConfig({ url: "https://x/mcp", env: { A: "1" } }),
                    url: "https://y/mcp" });
check("★ 留地址 -> 不碰 env", out.config.env, { A: "1" });

// ── 坏请求头 ────────────────────────────────────────────────────────
out = buildConfig({ ...form, headersText: "{not json" });
check("★ 坏 JSON -> error", out.error, "headers");
out = buildConfig({ ...form, headersText: '["a"]' });
check("★ 不是对象 -> error", out.error, "headers");
out = buildConfig({ ...form, headersText: '{"X": 1}' });
check("★ 值不是字符串 -> error", out.error, "headers");

// ── 传输方式清单 ────────────────────────────────────────────────────
check("★ 可选的传输方式", TRANSPORTS, ["stdio", "streamable_http", "sse"]);

console.log(`mcp-config-form.js 自检：${pass} 通过 / ${failed.length} 失败`);
for (const f of failed) console.log("  FAIL " + f);
process.exit(failed.length ? 1 : 0);
