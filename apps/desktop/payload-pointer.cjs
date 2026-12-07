// 版本化 payload 的指针（`<resources>/current.json`）。
//
// ## 它治什么
//
// 代码包原来靠"改名"落地：`app` -> `app.old`、`app.new` -> `app`。两步 rename
// 之间崩一次就要靠 `apply_state.json` 收拾现场；而且同一时刻只有"当前"和
// "上一个"两个名字可用。2026-11-29 起改成版本化目录 + 指针：
//
//   resources/
//     payload/
//       1.2.1/app/            ← 当前（Python 代码 + ui）
//       1.2.0/app/            ← 上一个（回滚就指回去）
//     current.json            ← {version, app: "payload/1.2.1/app", previous}
//
// 换版本 = 原子地改一行指针；回滚 = 改回去；坏树留着供人工看。装好的老布局
// （`resources/app`）在壳第一次启动时被 `migrateLegacy()` 改名迁进来，只迁一次。
//
// ## 不 import electron
//
// 只吃路径与文件系统 —— `tests/test_payload_pointer.py` 用真 node 直接跑它。
// 与 `update-apply.cjs` 同一条理由：能被单独观察的判据才是判据。

"use strict";

const fs = require("node:fs");
const path = require("node:path");

const POINTER_NAME = "current.json";
const PAYLOAD_DIR = "payload";

/** 指针文件路径。 */
function pointerPath(resources) {
  return path.join(resources, POINTER_NAME);
}

/** `payload/<版本>/app` 这种相对路径 -> 绝对路径；不合法（越界 / 形状不对）给 null。 */
function resolveAppPath(resources, rel) {
  const text = String(rel || "").replace(/\\/g, "/").replace(/^\/+/, "");
  const parts = text.split("/");
  //: 只认 `payload/<版本>/app`，且版本段不许是 `.` / `..` / 空。
  if (parts.length !== 3 || parts[0] !== PAYLOAD_DIR || parts[2] !== "app") return null;
  if (!parts[1] || parts[1] === "." || parts[1] === "..") return null;
  const base = path.resolve(resources, PAYLOAD_DIR) + path.sep;
  const abs = path.resolve(resources, ...parts);
  if (!abs.toLowerCase().startsWith(base.toLowerCase())) return null;
  return abs;
}

/** 读指针。四条都成立才认：读得出 · 版本非空 · 路径在 payload 下 · 真有 `core/version.py`。 */
function readPointer(resources) {
  try {
    const raw = JSON.parse(fs.readFileSync(pointerPath(resources), "utf8"));
    if (!raw || typeof raw !== "object") return null;
    const version = String(raw.version || "").trim();
    const appRoot = resolveAppPath(resources, raw.app);
    if (!version || !appRoot) return null;
    if (!fs.existsSync(path.join(appRoot, "core", "version.py"))) return null;
    const previous = resolveAppPath(resources, raw.previous) || null;
    return {
      version,
      appRoot,
      app: String(raw.app),
      previous: previous ? String(raw.previous) : null,
      previousRoot: previous,
    };
  } catch (e) {
    return null;
  }
}

/** 原子写指针（temp + rename）。`app` 必须是 `payload/<版本>/app`。 */
function writePointer(resources, data) {
  const appRel = String((data && data.app) || "").trim();
  if (!resolveAppPath(resources, appRel)) {
    throw new Error("payload pointer: bad app path " + JSON.stringify(appRel));
  }
  const body = JSON.stringify({
    format: 1,
    version: String((data && data.version) || ""),
    app: appRel,
    previous: data && data.previous ? String(data.previous) : null,
    at: Date.now(),
  }, null, 2);
  const file = pointerPath(resources);
  const tmp = file + ".tmp";
  fs.mkdirSync(resources, { recursive: true });
  fs.writeFileSync(tmp, body, "utf8");
  fs.renameSync(tmp, file);
  return readPointer(resources);
}

/** 当前代码根：指针优先；没有指针但还留着老布局（`resources/app`）就用它；都没有给 null。 */
function appRoot(resources) {
  const p = readPointer(resources);
  if (p) return p.appRoot;
  const legacy = path.join(resources, "app");
  return fs.existsSync(path.join(legacy, "core", "version.py")) ? legacy : null;
}

/** 当前版本：指针里那个；没有指针就用老布局（返回 `null`，调用方回落 `app.getVersion()`）。 */
function currentVersion(resources) {
  const p = readPointer(resources);
  return p ? p.version : null;
}

/** 版本号比较（`1.2.10` > `1.2.9`）—— 只用于"挑一份最新的 payload"的兜底。 */
function _versionParts(v) {
  return String(v || "").replace(/^v/i, "").split(/[-+]/)[0]
    .split(".").map((x) => parseInt(x, 10) || 0);
}

function _compareVersions(a, b) {
  const A = _versionParts(a), B = _versionParts(b);
  for (let i = 0; i < Math.max(A.length, B.length); i += 1) {
    const x = A[i] || 0, y = B[i] || 0;
    if (x !== y) return x - y;
  }
  return 0;
}

/** `payload/<版本>/app` 里那些真的有 `core/version.py` 的树。 */
function _payloadCandidates(resources) {
  const root = path.join(resources, PAYLOAD_DIR);
  let ents = [];
  try { ents = fs.readdirSync(root, { withFileTypes: true }); } catch (e) { return []; }
  const out = [];
  for (const ent of ents) {
    if (!ent.isDirectory()) continue;
    const version = ent.name;
    if (!version || version === "." || version === "..") continue;
    const appAbs = path.join(root, version, "app");
    if (!fs.existsSync(path.join(appAbs, "core", "version.py"))) continue;
    out.push({ version, appRel: PAYLOAD_DIR + "/" + version + "/app" });
  }
  return out;
}

/** 老布局 `resources/app` -> `payload/<版本>/app`，只迁一次。
 *
 *  返回迁好的指针，或 `null`（已有指针 / 没有可迁的树 / 版本为空）。
 *  `rename` 不是复制：同一文件系统内是瞬间的，且不额外占盘。
 *
 *  ## 两步之间崩了怎么办（2026-12-08 审查 P1）
 *
 *  先写指针、后改名。反过来的话（旧实现）：rename 成功、写指针失败/
 *  进程被杀，`resources/app` 已经没了，而指针也没写成 —— `backendRoot()`
 *  回落到 `resources/app`，两头落空，装好的应用起不来。
 *  这个顺序下，改名前指针指向一棵还不存在的树，`readPointer()` 会因为缺
 *  `core/version.py` 判它无效，`appRoot()` 仍回落到老布局 —— 崩在改名之前
 *  等于什么都没发生。
 *
 *  如果已经崩在"改名之后、指针没写成"的现场（没有老布局、没有指针、
 *  但 `payload/` 里躺着一棵好树），这里也负责把它认回来：挑版本最高的那份。
 */
function migrateLegacy(resources, version) {
  if (readPointer(resources)) return null;
  const legacy = path.join(resources, "app");
  const hasLegacy = fs.existsSync(path.join(legacy, "core", "version.py"));
  if (!hasLegacy) {
    const found = _payloadCandidates(resources)
      .sort((a, b) => _compareVersions(a.version, b.version));
    if (!found.length) return null;
    const best = found[found.length - 1];
    return writePointer(resources, {
      version: best.version, app: best.appRel, previous: null,
    });
  }
  const ver = String(version || "").trim();
  if (!ver) return null;
  const dir = path.join(resources, PAYLOAD_DIR, ver);
  fs.mkdirSync(dir, { recursive: true });
  const target = path.join(dir, "app");
  const appRel = PAYLOAD_DIR + "/" + ver + "/app";
  //: 顺序承重：见上面 docstring。
  writePointer(resources, { version: ver, app: appRel, previous: null });
  if (!fs.existsSync(target)) fs.renameSync(legacy, target);
  return readPointer(resources);
}

/** 切到新版本；`previous` 记当前那条（回滚就靠它）。 */
function switchTo(resources, version, previousVersion) {
  const ver = String(version || "").trim();
  const prev = String(previousVersion || "").trim();
  return writePointer(resources, {
    version: ver,
    app: PAYLOAD_DIR + "/" + ver + "/app",
    previous: prev ? PAYLOAD_DIR + "/" + prev + "/app" : null,
  });
}

/** 回滚到 `previous`（指针改回去；坏树留着，不删）。 */
function rollback(resources) {
  const p = readPointer(resources);
  if (!p || !p.previous) return null;
  const prevVer = String(p.previous).split("/")[1];
  return writePointer(resources, {
    version: prevVer, app: p.previous, previous: null,
  });
}

/** 只保留 `keep` 里点名的版本目录；其余（含 `tmp-*`）删掉。 */
function prunePayloads(resources, keep) {
  const wanted = new Set((keep || []).map((x) => String(x || "").trim()).filter(Boolean));
  const root = path.join(resources, PAYLOAD_DIR);
  let removed = [];
  let entries = [];
  try { entries = fs.readdirSync(root, { withFileTypes: true }); } catch (e) { return removed; }
  for (const ent of entries) {
    if (!ent.isDirectory()) continue;
    if (wanted.has(ent.name)) continue;
    try {
      fs.rmSync(path.join(root, ent.name), { recursive: true, force: true });
      removed.push(ent.name);
    } catch (e) { /* 删不掉的留到下次 */ }
  }
  return removed;
}

module.exports = {
  POINTER_NAME,
  pointerPath,
  resolveAppPath,
  readPointer,
  writePointer,
  appRoot,
  currentVersion,
  migrateLegacy,
  switchTo,
  rollback,
  prunePayloads,
};
