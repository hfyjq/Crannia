// MCP 配置编辑器的表单 <-> 配置对象。
//
// 判据：保存只改表单里那几格，其余字段原样带回去。
//   配置条目是用户手写（或别的工具写）的，编辑器不认识 `env` / `client_id` /
//   `trusted_output` 这些格，不等于可以替用户丢掉它们。

export const TRANSPORTS = ["stdio", "streamable_http", "sse"];

function asText(value) {
  return value === null || value === undefined ? "" : String(value);
}

/** 配置对象 -> 表单。`raw` 留着原样，保存时做底。 */
export function formFromConfig(cfg) {
  const raw = cfg && typeof cfg === "object" ? { ...cfg } : {};
  const hdrs = raw.headers;
  return {
    raw,
    url: asText(raw.url),
    command: asText(raw.command),
    argsText: (Array.isArray(raw.args) ? raw.args : []).join("\n"),
    oauth: !!raw.oauth || raw.auth === "oauth",
    headersText: hdrs && typeof hdrs === "object" ? JSON.stringify(hdrs, null, 2) : "",
    transport: asText(raw.transport),
    clientId: asText(raw.client_id),
    clientSecret: asText(raw.client_secret),
    scopes: asText(raw.scopes),
  };
}

function parseHeaders(text) {
  if (!text.trim()) return { value: null };
  let hdrs;
  try {
    hdrs = JSON.parse(text);
  } catch {
    return { error: "shape" };
  }
  if (!hdrs || typeof hdrs !== "object" || Array.isArray(hdrs)) return { error: "shape" };
  for (const value of Object.values(hdrs)) {
    if (typeof value !== "string") return { error: "value" };
  }
  return { value: hdrs };
}

/** 表单 -> 配置对象。返回 `{ config }` 或 `{ error: "headers" }`。 */
export function buildConfig(form) {
  const cfg = { ...((form && form.raw) || {}) };
  const url = asText(form && form.url).trim();
  const command = asText(form && form.command).trim();

  // url / command 二选一，命令优先（与后端装载顺序一致）。
  if (command) {
    cfg.command = command;
    delete cfg.url;
  } else if (url) {
    cfg.url = url;
    delete cfg.command;
  } else {
    delete cfg.command;
    delete cfg.url;
  }

  const args = asText(form && form.argsText)
    .split("\n").map((line) => line.trim()).filter(Boolean);
  // 参数只属于 stdio；没有命令时留着它们只是两条没人读的字符串。
  if (command && args.length) cfg.args = args;
  else delete cfg.args;

  if (form && form.oauth) {
    cfg.oauth = true;
  } else {
    delete cfg.oauth;
    if (cfg.auth === "oauth") delete cfg.auth;
  }

  const parsed = parseHeaders(asText(form && form.headersText));
  if (parsed.error) return { error: "headers" };
  if (parsed.value) cfg.headers = parsed.value;
  else delete cfg.headers;

  // 传输方式：空 = 自动（不写这个键，由后端按 command/url 推）。
  const transport = asText(form && form.transport).trim();
  if (transport) cfg.transport = transport;
  else delete cfg.transport;

  for (const [key, field] of [["client_id", "clientId"],
                              ["client_secret", "clientSecret"],
                              ["scopes", "scopes"]]) {
    const value = asText(form && form[field]).trim();
    if (value) cfg[key] = value;
    else delete cfg[key];
  }
  return { config: cfg };
}
