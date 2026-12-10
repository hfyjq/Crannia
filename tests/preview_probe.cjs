// `apps/desktop/preview-sessions.cjs` 的行为读者 —— 假窗口注入、真会话表。
// 判据是会话表对外给出的结果（id / 错误话 / 控制台游标），不是源码里有没有某个词。
//
// 跑法：node tests/preview_probe.cjs
// 输出一律 ASCII（GBK 控制台）。
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const { fileURLToPath } = require("node:url");
const {
  createPreviewSessions,
  navigationAllowed,
  MAX_SESSIONS,
  IDLE_MS,
} = require("../apps/desktop/preview-sessions.cjs");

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

function makeFactory() {
  const pages = [];
  const createPage = (spec) => {
    const listeners = { console: [], blocked: [], gone: [], closed: [] };
    const page = {
      spec,
      loads: [],
      destroyed: false,
      loadError: null,
      lastScript: "",
      snapshotValue: { title: "T", url: "file:///x", viewport: {}, text: "body", elements: [] },
      emitConsole: (entry) => { for (const fn of listeners.console) fn(entry); },
      emitBlocked: (url) => { for (const fn of listeners.blocked) fn(url); },
      emitGone: (reason) => { for (const fn of listeners.gone) fn({ reason }); },
      emitClosed: () => { for (const fn of listeners.closed) fn(); },
    };
    page.handle = {
      load: async (url) => {
        page.loads.push(url);
        if (page.loadError) throw page.loadError;
      },
      capture: async () => ({ png: PNG, width: spec.width, height: spec.height }),
      executeJavaScript: async (script) => {
        page.lastScript = script;
        return page.snapshotValue;
      },
      getTitle: () => "Fake Title",
      destroy: () => {
        page.destroyed = true;
        for (const fn of listeners.closed) fn();
      },
      isDestroyed: () => page.destroyed,
      onConsole: (fn) => listeners.console.push(fn),
      onBlockedNavigation: (fn) => listeners.blocked.push(fn),
      onGone: (fn) => listeners.gone.push(fn),
      onClosed: (fn) => listeners.closed.push(fn),
    };
    pages.push(page);
    return page.handle;
  };
  return { createPage, pages };
}

async function expectError(fn, needle) {
  try {
    const out = await fn();
    return { ok: false, msg: "no error, got: " + JSON.stringify(out).slice(0, 120) };
  } catch (err) {
    const msg = String(err && err.message ? err.message : err);
    return { ok: msg.includes(needle), msg };
  }
}

(async () => {
  const clock = { t: 1000000 };
  const fake = makeFactory();
  const sessions = createPreviewSessions({
    createPage: fake.createPage,
    now: () => clock.t,
    logger: { log() {} },
  });

  // 1. 内联 html：落临时文件、加载、stop 时删掉
  const htmlText = "<!doctype html><title>x</title><p>hi</p>";
  const s1 = await sessions.start("alice", { html: htmlText });
  check("start(html) returns p1", s1.id === "p1", JSON.stringify(s1));
  const tmpPath = fileURLToPath(s1.url);
  check("inline html is written to a temp file",
        fs.existsSync(tmpPath) && fs.readFileSync(tmpPath, "utf8") === htmlText, s1.url);
  check("the page was loaded with that file URL",
        fake.pages[0].loads.length === 1 && fake.pages[0].loads[0] === s1.url,
        JSON.stringify(fake.pages[0].loads));
  sessions.stop("alice", "p1");
  check("stop removes the temp file", !fs.existsSync(tmpPath), tmpPath);
  check("the page was destroyed", fake.pages[0].destroyed === true, "");

  // 2. 来源校验
  let r = await expectError(() => sessions.start("alice", {}), "三者之一");
  check("start without a source is rejected", r.ok, r.msg);
  r = await expectError(() => sessions.start("alice",
    { html: "<p>", path: "D:/x.html" }), "只能给一个");
  check("two sources at once are rejected", r.ok, r.msg);
  r = await expectError(() => sessions.start("alice",
    { path: path.join(__dirname, "no-such-file.html") }), "文件不存在");
  check("missing file says so", r.ok, r.msg);
  r = await expectError(() => sessions.start("alice",
    { path: path.join(__dirname, "preview_probe.cjs") }), "只接受");
  check("non-HTML extension is rejected", r.ok, r.msg);
  r = await expectError(() => sessions.start("alice",
    { url: "https://example.com/" }), "只接受本机地址");
  check("remote URL is rejected", r.ok, r.msg);
  r = await expectError(() => sessions.start("alice",
    { url: "ftp://127.0.0.1/x" }), "只接受 http");
  check("non-http scheme is rejected", r.ok, r.msg);

  // 3. 上限与归属
  const a = await sessions.start("alice", { html: "<p>a</p>" });
  const b = await sessions.start("alice", { html: "<p>b</p>" });
  const c = await sessions.start("alice", { html: "<p>c</p>" });
  check("three sessions fit", [a, b, c].every((x) => x.id), "");
  r = await expectError(() => sessions.start("alice", { html: "<p>d</p>" }),
    "最多 " + MAX_SESSIONS);
  check("the fourth is rejected and lists what is open", r.ok && r.msg.includes("p2"), r.msg);
  check("owner B sees nothing", sessions.list("bob").length === 0, "");
  r = await expectError(() => sessions.stop("bob", a.id), "另一段对话");
  check("owner B cannot stop owner A's session", r.ok, r.msg);
  check("owner A still has three", sessions.list("alice").length === 3, "");

  // 4. 空闲回收（判据是最后一次使用）
  clock.t += IDLE_MS + 1;
  check("idle sessions are reclaimed before the next list",
        sessions.list("alice").length === 0, sessions.list("alice").length);
  check("their pages were destroyed",
        fake.pages.slice(-3).every((p) => p.destroyed), "");

  // 5. 控制台：游标只推进到给出去的那一行
  clock.t += 1000;
  const s = await sessions.start("alice", { html: "<p>console</p>" });
  const page = fake.pages[fake.pages.length - 1];
  page.emitConsole({ level: "info", text: "one" });
  page.emitConsole({ level: "error", text: "two" });
  page.emitConsole({ level: "warning", text: "three" });
  let out = sessions.consoleLogs("alice", s.id, { level: "error" });
  check("level filter returns one row", out.rows.length === 1
        && out.rows[0].text === "two", JSON.stringify(out.rows));
  check("cursor stops at the delivered row", out.cursor === 2, out.cursor);
  check("the filtered-out rows are still pending", out.pending === 1, out.pending);
  out = sessions.consoleLogs("alice", s.id, {});
  check("next read gets what was filtered out",
        out.rows.length === 1 && out.rows[0].text === "three", JSON.stringify(out.rows));
  check("then the cursor is at 3", out.cursor === 3, out.cursor);
  out = sessions.consoleLogs("alice", s.id, {});
  check("a third read is empty", out.rows.length === 0 && out.pending === 0, "");
  for (let i = 0; i < 5; i += 1) page.emitConsole({ level: "log", text: "m" + i });
  out = sessions.consoleLogs("alice", s.id, { limit: 2 });
  check("limit caps the batch", out.rows.length === 2, out.rows.length);
  check("the cursor follows the batch, not the buffer",
        out.cursor === 5 && out.pending === 3, { cursor: out.cursor, pending: out.pending });
  check("unknown levels are normalised to debug/info",
        sessions.consoleLogs("alice", s.id, { limit: 200 }).rows.every(
          (row) => ["error", "warning", "info", "debug"].includes(row.level)), "");

  // 6. 截图 / 快照 / 重载
  const shot = await sessions.screenshot("alice", s.id, { full_page: false });
  check("screenshot returns a PNG buffer", Buffer.isBuffer(shot.png) && shot.png.length > 0, "");
  check("screenshot carries the size", shot.width === 1280 && shot.height === 800,
        [shot.width, shot.height]);
  page.snapshotValue = { title: "My Page", url: "file:///x", viewport: { width: 1280 },
    text: "hello", elements: [{ tag: "button", label: "Go" }] };
  const snap = await sessions.snapshot("alice", s.id);
  check("snapshot passes the collector script",
        page.lastScript.includes("querySelectorAll"), page.lastScript.slice(0, 60));
  check("snapshot returns title/text/elements",
        snap.title === "My Page" && snap.elements.length === 1 && snap.text === "hello",
        JSON.stringify(snap).slice(0, 120));
  const before = page.loads.length;
  const rel = await sessions.reload("alice", s.id);
  check("reload loads the same URL again",
        page.loads.length === before + 1 && page.loads[page.loads.length - 1] === s.url,
        JSON.stringify(page.loads));
  check("reload echoes the id", rel.id === s.id, JSON.stringify(rel));

  // 7. 被拦的顶层跳转进控制台
  page.emitBlocked("https://example.com/x");
  const blocked = sessions.consoleLogs("alice", s.id, { limit: 200 });
  check("blocked navigation is recorded as a warning",
        blocked.rows.some((row) => row.level === "warning"
          && row.text.includes("已拦截")), JSON.stringify(blocked.rows.slice(-2)));

  // 8. 用户关窗 / 渲染进程没了
  const s2 = await sessions.start("alice", { html: "<p>close</p>" });
  const page2 = fake.pages[fake.pages.length - 1];
  page2.emitClosed();
  r = await expectError(() => sessions.screenshot("alice", s2.id), "已经被关掉");
  check("acting on a user-closed session says so", r.ok, r.msg);
  const s3 = await sessions.start("alice", { html: "<p>crash</p>" });
  const page3 = fake.pages[fake.pages.length - 1];
  page3.emitGone("crashed");
  r = await expectError(() => sessions.snapshot("alice", s3.id), "渲染进程已经没了");
  check("acting on a crashed session says so", r.ok, r.msg);
  const crashLog = sessions.consoleLogs("alice", s3.id, { level: "error" });
  check("the crash itself is in the console",
        crashLog.rows.some((row) => row.text.includes("渲染进程")), "");
  sessions.stop("alice", s3.id);
  sessions.stop("alice", s.id);

  // 9. 加载失败分类
  clock.t += IDLE_MS + 1;
  const err = new Error("connect refused");
  err.code = "ERR_CONNECTION_REFUSED";
  const refusing = createPreviewSessions({
    createPage: (spec) => {
      const f = makeFactory();
      const h = f.createPage(spec);
      f.pages[f.pages.length - 1].loadError = err;
      return h;
    },
    now: () => clock.t,
    logger: { log() {} },
  });
  r = await expectError(() => refusing.start("alice",
    { url: "http://127.0.0.1:9/" }), "连接被拒");
  check("connection refused is classified", r.ok, r.msg);
  check("a failed start does not leave a session behind",
        refusing.size === 0, refusing.size);

  // 10. 顶层跳转判据
  check("navigation to the same folder is allowed",
        navigationAllowed("file:///D:/work/page2.html", "file:///D:/work/"), "");
  check("navigation outside the folder is blocked",
        navigationAllowed("file:///C:/Windows/win.ini", "file:///D:/work/") === false, "");
  check("file navigation without a prefix is blocked",
        navigationAllowed("file:///D:/work/page2.html", "") === false, "");
  check("loopback http is allowed",
        navigationAllowed("http://127.0.0.1:3000/api", ""), "");
  check("remote http is blocked",
        navigationAllowed("https://example.com/", "") === false, "");
  check("data/about/blob are allowed",
        navigationAllowed("data:text/html,x", "") && navigationAllowed("about:blank", "")
        && navigationAllowed("blob:file:///x", ""), "");

  // 11. 上限之外：destroyAll 清干净
  const d1 = await sessions.start("alice", { html: "<p>d1</p>" });
  check("one more fits after the sweep", !!d1.id, "");
  sessions.destroyAll();
  check("destroyAll empties the table", sessions.size === 0, sessions.size);

  console.log("");
  if (failed.length) {
    console.log("FAILED:");
    for (const f of failed) console.log("  - " + f);
  }
  console.log(`${pass + failed.length} tests: ${pass} passed, ${failed.length} failed`);
  process.exit(failed.length ? 1 : 0);
})().catch((err) => {
  console.error("[probe] crashed: " + (err && err.stack ? err.stack : err));
  process.exit(2);
});
