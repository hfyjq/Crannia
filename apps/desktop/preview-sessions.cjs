// 预览会话表 —— 桌面壳里那些"有会话的页面"。
//
// 为什么是纯 Node：窗口、截图、页面脚本都依赖 electron，而这个文件只做
//   簿记与判定（来源校验、上限、回收、控制台游标）。窗口由调用方注入
//   （`createPage`），于是这里能被 node 直接跑、被测试直接打。
//
// 判据（与 `tests/preview_probe.cjs` 逐条对应）：
//   · 上限 3 个会话；第 4 个拒绝，并报出当前有哪些；
//   · 归属是当前对话：别的对话看不见、停不掉；
//   · 空闲 10 分钟回收（判据是最后一次使用的时刻，不是创建时刻）；
//   · 控制台游标只推进到"真给出去的最后一行" —— 被级别过滤掉的行留着重读；
//   · 顶层跳转只放行本页目录 / 本机回环 / data / about / blob，
//     其余拦下并记进控制台（页面写的东西一律不可信，见工具描述）。
"use strict";

const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const crypto = require("node:crypto");
const { pathToFileURL } = require("node:url");

/** 同时存在的预览会话上限。 */
const MAX_SESSIONS = 3;
/** 空闲多久回收。 */
const IDLE_MS = 10 * 60 * 1000;
/** 每个会话保留的控制台行数。 */
const MAX_CONSOLE = 500;
/** 单条控制台正文的字符上限。 */
const CONSOLE_CHARS = 2000;
/** 内联 HTML 的上限。 */
const MAX_HTML = 1024 * 1024;
/** 本地文件的上限。 */
const MAX_FILE = 4 * 1024 * 1024;
/** 快照里最多列多少个可交互元素。 */
const MAX_SNAPSHOT_ELEMENTS = 120;
/** 快照里正文的字符上限。 */
const SNAPSHOT_TEXT_CHARS = 6000;
/** 用户关掉的会话留多少个"已关闭"记号（给后面的动作一句实话）。 */
const CLOSED_TOMBSTONES = 20;

class PreviewError extends Error {
  constructor(message) {
    super(message);
    this.name = "PreviewError";
  }
}

const _CONSOLE_LEVELS = new Set(["error", "warning", "info", "debug"]);

//: 页面脚本：收集可交互元素与正文。编号 `eN` 由 Python 那一侧拼
//: （本文件只回原始结构，界面措辞不在这边）。
const SNAPSHOT_JS = `(() => {
  const sel = 'a[href],button,input,select,textarea,[role=button],[role=link],'
    + '[role=checkbox],[role=radio],[role=tab],[role=menuitem],'
    + '[contenteditable=""],[contenteditable="true"],[tabindex]:not([tabindex="-1"])';
  const out = [];
  document.querySelectorAll(sel).forEach((el) => {
    if (out.length >= ${MAX_SNAPSHOT_ELEMENTS}) return;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return;
    const raw = el.innerText || el.value
      || el.getAttribute('aria-label') || el.getAttribute('placeholder')
      || el.getAttribute('title') || el.name || '';
    out.push({
      tag: el.tagName.toLowerCase(),
      type: (el.getAttribute('type') || '').toLowerCase(),
      id: String(el.id || '').slice(0, 60),
      name: String(el.getAttribute('name') || '').slice(0, 60),
      label: String(raw).replace(/\\s+/g, ' ').trim().slice(0, 80),
      value: (typeof el.value === 'string') ? el.value.slice(0, 80) : '',
      rect: [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)],
    });
  });
  return {
    title: String(document.title || ''),
    url: String(location.href || ''),
    viewport: {
      width: window.innerWidth || 0,
      height: window.innerHeight || 0,
      scrollY: Math.round(window.scrollY || 0),
      scrollHeight: document.documentElement ? document.documentElement.scrollHeight : 0,
    },
    text: String(document.body ? document.body.innerText : '').slice(0, ${SNAPSHOT_TEXT_CHARS}),
    elements: out,
  };
})()`;

function _clampInt(value, lo, hi, dflt) {
  const n = Number(value);
  if (!Number.isFinite(n)) return dflt;
  return Math.min(hi, Math.max(lo, Math.round(n)));
}

function _isLoopbackHost(host) {
  const h = String(host || "").toLowerCase();
  return h === "127.0.0.1" || h === "localhost" || h === "::1" || h === "[::1]";
}

function _checkLoopbackUrl(raw) {
  let u;
  try {
    u = new URL(raw);
  } catch {
    throw new PreviewError(`不是合法的网址：${String(raw).slice(0, 200)}`);
  }
  if (u.protocol !== "http:" && u.protocol !== "https:") {
    throw new PreviewError("预览只接受 http 网址（本机回环），不接 data: / file: 这类写法。");
  }
  if (!_isLoopbackHost(u.hostname)) {
    throw new PreviewError(
      `只接受本机地址（127.0.0.1 / localhost），收到的是 ${u.hostname}。`);
  }
  return u.href;
}

function _checkLocalFile(raw) {
  const p = path.resolve(String(raw).replace(/^file:\/\//i, ""));
  let st = null;
  try { st = fs.statSync(p); } catch { st = null; }
  if (!st || !st.isFile()) throw new PreviewError(`文件不存在：${p}`);
  if (st.size > MAX_FILE) throw new PreviewError(`文件超过 4 MiB：${p}`);
  if (!/\.(html?|xhtml|svg)$/i.test(p)) {
    throw new PreviewError(`只接受 .html / .htm / .xhtml / .svg 文件：${p}`);
  }
  return p;
}

function _hostLabel(url) {
  try {
    const u = new URL(url);
    if (u.protocol === "file:") {
      const name = decodeURIComponent(u.pathname || "");
      return path.basename(name) || "本地页面";
    }
    return u.host || u.protocol;
  } catch {
    return "页面";
  }
}

/**
 * 顶层跳转的判据。`file:` 只放行本页所在的目录（同目录下的相对跳转是
 * 正常做法；跳到别处 = 拿截图去读不相干的本地文件）。
 */
function navigationAllowed(raw, filePrefix = "") {
  const s = String(raw || "");
  if (/^(data:|about:|blob:)/i.test(s)) return true;
  if (/^file:/i.test(s)) {
    if (!filePrefix) return false;
    return s.toLowerCase().startsWith(String(filePrefix).toLowerCase());
  }
  try {
    const u = new URL(s);
    if (u.protocol !== "http:" && u.protocol !== "https:") return false;
    return _isLoopbackHost(u.hostname);
  } catch {
    return false;
  }
}

function _loadErrorText(err, kind) {
  const code = String((err && (err.code || err.errno)) || "");
  const msg = String((err && err.message) || err || "");
  const all = code + " " + msg;
  if (/ERR_CONNECTION_REFUSED|ECONNREFUSED/i.test(all)) {
    return "连接被拒：这个地址上的本地服务没有起来。先把服务起好，再 start 一次。";
  }
  if (/ERR_NAME_NOT_RESOLVED|ENOTFOUND/i.test(all)) {
    return "域名解析失败：预览只接受 127.0.0.1 / localhost。";
  }
  if (/ERR_FILE_NOT_FOUND|ENOENT/i.test(all)) {
    return "文件不存在：页面加载时找不到这个文件。";
  }
  if (/ERR_ABORTED/i.test(all) && kind === "url") {
    return "加载被中断：页面在加载过程中自己跳走了。";
  }
  if (/TIMEOUT|超时/i.test(all)) {
    return "加载超时（20 秒）：页面可能卡在某个大资源上。";
  }
  return `加载失败：${msg.slice(0, 300)}`;
}

function createPreviewSessions({
  createPage,
  now = Date.now,
  logger = console,
  tempDir = os.tmpdir(),
} = {}) {
  if (typeof createPage !== "function") {
    throw new Error("preview sessions: createPage() required");
  }

  /** id -> session */
  const sessions = new Map();
  /** id -> { at } —— 被用户关掉 / 崩掉的，后面那句要说实话 */
  const closed = new Map();
  let seq = 0;

  function _rememberClosed(id) {
    closed.set(id, { at: now() });
    if (closed.size > CLOSED_TOMBSTONES) {
      const first = closed.keys().next().value;
      closed.delete(first);
    }
  }

  function _pushConsole(s, entry) {
    const level = _CONSOLE_LEVELS.has(String(entry && entry.level))
      ? String(entry.level) : "info";
    const text = String((entry && entry.text) || "").slice(0, CONSOLE_CHARS);
    s.consoleSeq += 1;
    s.console.push({ seq: s.consoleSeq, level, text, at: now() });
    if (s.console.length > MAX_CONSOLE) s.console.shift();
  }

  function _dropTemp(s) {
    if (!s.tempFile) return;
    try { fs.unlinkSync(s.tempFile); } catch { /* 临时目录会回收 */ }
    s.tempFile = "";
  }

  function _destroy(s, reason = "stop") {
    s.stopped = true;
    sessions.delete(s.id);
    try { s.page.destroy(); } catch { /* 已经没了 */ }
    _dropTemp(s);
    try { logger.log?.(`[preview] ${s.id} ${reason}`); } catch { /* 日志不影响 */ }
  }

  function _onClosed(s) {
    if (s.stopped) return;
    s.stopped = true;
    sessions.delete(s.id);
    _dropTemp(s);
    _rememberClosed(s.id);
    try { logger.log?.(`[preview] ${s.id} closed by user`); } catch { /* 同上 */ }
  }

  function _onGone(s, details) {
    s.dead = true;
    const why = String((details && details.reason) || "unknown");
    _pushConsole(s, {
      level: "error",
      text: `[框架] 渲染进程没了（${why}）。这个会话不能再用了：stop 之后重新 start。`,
    });
  }

  function _sweep() {
    const cutoff = now();
    for (const s of [...sessions.values()]) {
      if (cutoff - s.lastUsed > IDLE_MS) _destroy(s, "idle");
    }
  }

  function _source(spec) {
    const url = typeof spec.url === "string" ? spec.url.trim() : "";
    const filePath = typeof spec.path === "string" ? spec.path.trim() : "";
    const html = typeof spec.html === "string" ? spec.html : "";
    const given = [url, filePath, html].filter(Boolean).length;
    if (given === 0) {
      throw new PreviewError("start 需要 url / path / html 三者之一（本地文件或本机地址）。");
    }
    if (given > 1) {
      throw new PreviewError("url / path / html 只能给一个。");
    }
    if (url) {
      const href = _checkLoopbackUrl(url);
      return { kind: "url", url: href, tempFile: "", filePrefix: "" };
    }
    if (filePath) {
      const p = _checkLocalFile(filePath);
      const dirUrl = pathToFileURL(path.dirname(p)).href.replace(/\/?$/, "/");
      return { kind: "path", url: pathToFileURL(p).href, tempFile: "", filePrefix: dirUrl };
    }
    if (html.length > MAX_HTML) {
      throw new PreviewError("内联 html 超过 1 MiB，先落成文件再 start（path）。");
    }
    const name = `crannia-preview-${crypto.randomBytes(6).toString("hex")}.html`;
    const p = path.join(tempDir, name);
    fs.writeFileSync(p, html, "utf8");
    const dirUrl = pathToFileURL(tempDir).href.replace(/\/?$/, "/");
    return { kind: "html", url: pathToFileURL(p).href, tempFile: p, filePrefix: dirUrl };
  }

  function _wire(s) {
    try {
      s.page.onConsole((entry) => _pushConsole(s, entry));
    } catch { /* 驱动没有这条路：控制台就是空的 */ }
    try {
      s.page.onBlockedNavigation((url) => {
        _pushConsole(s, {
          level: "warning",
          text: `[框架] 已拦截顶层跳转：${String(url).slice(0, 300)}`,
        });
      });
    } catch { /* 同上 */ }
    try {
      s.page.onGone((details) => _onGone(s, details));
    } catch { /* 同上 */ }
    try {
      s.page.onClosed(() => _onClosed(s));
    } catch { /* 同上 */ }
  }

  function _need(owner, id, allowDead = false) {
    const key = String(id || "").trim();
    if (!key) {
      throw new PreviewError("要给 session（start 返回的那个 id）。先用 list 看看有哪些。");
    }
    const s = sessions.get(key);
    if (!s) {
      if (closed.has(key)) {
        throw new PreviewError(
          "这个预览窗口已经被关掉了（用户关的或页面崩了）。重新 start 一个。");
      }
      throw new PreviewError(
        `没有这个预览会话：${key}。先用 op="list" 看看当前有哪些。`);
    }
    if (s.owner !== owner) {
      throw new PreviewError("这个预览会话属于另一段对话，当前对话看不到它。");
    }
    //: 崩了之后还要能读缓冲里的控制台、还要能 stop —— 那两件事不碰页面。
    if (s.dead && !allowDead) {
      throw new PreviewError(
        "这个预览会话的渲染进程已经没了。stop 掉它，再重新 start。");
    }
    s.lastUsed = now();
    return s;
  }

  function _public(s) {
    return {
      id: s.id,
      url: s.url,
      width: s.width,
      height: s.height,
      show: s.show,
      dead: !!s.dead,
      idle_ms: Math.max(0, now() - s.lastUsed),
      console_count: s.consoleSeq,
      console_pending: s.console.filter((r) => r.seq > s.consoleCursor).length,
    };
  }

  async function start(owner, spec = {}) {
    if (!owner) {
      throw new PreviewError(
        "拿不到当前会话归属（请求快照里没有会话号），预览没法归档到某一段对话。");
    }
    _sweep();
    if (sessions.size >= MAX_SESSIONS) {
      const cur = [...sessions.values()]
        .map((s) => `${s.id}（${_hostLabel(s.url)}）`).join("；");
      throw new PreviewError(
        `预览会话最多 ${MAX_SESSIONS} 个，先用 op="stop" 关掉不用的。当前：${cur}`);
    }
    const src = _source(spec);
    const width = _clampInt(spec.width, 320, 2560, 1280);
    const height = _clampInt(spec.height, 240, 4000, 800);
    const show = spec.show === true;
    const id = `p${++seq}`;
    const s = {
      id,
      owner: String(owner),
      url: src.url,
      kind: src.kind,
      tempFile: src.tempFile,
      filePrefix: src.filePrefix,
      width,
      height,
      show,
      page: null,
      console: [],
      consoleSeq: 0,
      consoleCursor: 0,
      createdAt: now(),
      lastUsed: now(),
      dead: false,
      stopped: false,
    };
    let page;
    try {
      page = createPage({
        owner: String(owner),
        id,
        width,
        height,
        show,
        partition: `preview-${owner}`,
        title: show ? `预览 · ${_hostLabel(src.url)}` : "",
        filePrefix: src.filePrefix,
      });
    } catch (err) {
      _dropTemp(s);
      throw new PreviewError(`预览窗口建不起来：${(err && err.message) || err}`);
    }
    s.page = page;
    _wire(s);
    try {
      await page.load(src.url, 20000);
    } catch (err) {
      try { page.destroy(); } catch { /* 已没 */ }
      _dropTemp(s);
      throw new PreviewError(_loadErrorText(err, src.kind));
    }
    sessions.set(id, s);
    let pageTitle = "";
    try { pageTitle = String(page.getTitle?.() || ""); } catch { pageTitle = ""; }
    return {
      id,
      url: src.url,
      title: pageTitle || _hostLabel(src.url),
      width,
      height,
      show,
      console_count: s.consoleSeq,
    };
  }

  function stop(owner, id) {
    const s = _need(owner, id, true);
    const out = _public(s);
    _destroy(s);
    return { id: s.id, url: out.url };
  }

  function list(owner) {
    _sweep();
    return [...sessions.values()]
      .filter((s) => s.owner === String(owner))
      .map(_public);
  }

  async function screenshot(owner, id, opts = {}) {
    const s = _need(owner, id);
    const out = await s.page.capture({ full_page: opts.full_page !== false });
    return {
      png: out && out.png,
      width: Number(out && out.width) || s.width,
      height: Number(out && out.height) || s.height,
      console_count: s.consoleSeq,
    };
  }

  async function snapshot(owner, id) {
    const s = _need(owner, id);
    const snap = await s.page.executeJavaScript(SNAPSHOT_JS, true);
    return {
      id: s.id,
      url: s.url,
      title: String((snap && snap.title) || ""),
      viewport: (snap && snap.viewport) || {},
      text: String((snap && snap.text) || ""),
      elements: Array.isArray(snap && snap.elements) ? snap.elements : [],
      console_count: s.consoleSeq,
    };
  }

  async function reload(owner, id) {
    const s = _need(owner, id);
    try {
      await s.page.load(s.url, 20000);
    } catch (err) {
      throw new PreviewError(_loadErrorText(err, s.kind));
    }
    return { id: s.id, url: s.url, console_count: s.consoleSeq };
  }

  function consoleLogs(owner, id, opts = {}) {
    const s = _need(owner, id, true);
    const sinceRaw = Number(opts.since);
    const start = Number.isFinite(sinceRaw) && sinceRaw >= 0
      ? Math.floor(sinceRaw) : s.consoleCursor;
    const cap = _clampInt(opts.limit, 1, 200, 50);
    const want = String(opts.level || "").toLowerCase();
    const rows = [];
    for (const row of s.console) {
      if (row.seq <= start) continue;
      if (want && row.level !== want) continue;
      if (rows.length >= cap) break;
      rows.push(row);
    }
    //: 只给出去才算读过：过滤掉的行留在游标之后，换个 level 还能读到。
    if (rows.length) {
      s.consoleCursor = Math.max(s.consoleCursor, rows[rows.length - 1].seq);
    }
    return {
      id: s.id,
      rows,
      start,
      cursor: s.consoleCursor,
      pending: s.console.filter((r) => r.seq > s.consoleCursor).length,
    };
  }

  function destroyAll() {
    for (const s of [...sessions.values()]) _destroy(s, "shutdown");
    sessions.clear();
  }

  return {
    start,
    stop,
    list,
    screenshot,
    snapshot,
    reload,
    consoleLogs,
    destroyAll,
    // 给调试与测试用：当前进程里活着的会话数（不含已关闭的）。
    get size() { return sessions.size; },
  };
}

module.exports = {
  createPreviewSessions,
  navigationAllowed,
  PreviewError,
  MAX_SESSIONS,
  IDLE_MS,
  MAX_CONSOLE,
};
