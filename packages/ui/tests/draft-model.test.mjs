// `packages/ui/src/draft-model.js` 的读者 —— 零依赖、node 直接跑。
//
//   node packages/ui/tests/draft-model.test.mjs
//
// Python 那一侧由 `tests/test_draft_model.py` 接进全量 runner。
//
// 判据：草稿态选的那条模型关掉窗口要还在 —— 现场反馈"换完模型不发消息
//   就退出，回来又变回默认了"。这里钉存储层的三条：读回的形状、
//   清掉的时机、坏存储不许把界面带崩。

import assert from "node:assert/strict";
import { loadDraftModel, saveDraftModel } from "../src/draft-model.js";

let pass = 0;
const failed = [];

function check(label, fn) {
  try {
    fn();
    pass += 1;
  } catch (err) {
    failed.push(`${label}: ${err.message}`);
  }
}

function fakeStore() {
  const map = new Map();
  return {
    map,
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => { map.set(k, String(v)); },
    removeItem: (k) => { map.delete(k); },
  };
}

// ── 读 ────────────────────────────────────────────────────────────
check("没存过 → null", () => {
  assert.equal(loadDraftModel(fakeStore()), null);
});

check("整条往返：三格原样回来", () => {
  const s = fakeStore();
  saveDraftModel({ config_id: "m1234abcd", name: "便宜的", model: "qwen3.8-max" }, s);
  assert.deepEqual(loadDraftModel(s), {
    config_id: "m1234abcd", name: "便宜的", model: "qwen3.8-max",
  });
});

check("坏 JSON → null（不抛）", () => {
  const s = fakeStore();
  s.setItem("lv.draftModel", "{not json");
  assert.equal(loadDraftModel(s), null);
});

check("缺 config_id → null（半截状态不当选择用）", () => {
  const s = fakeStore();
  s.setItem("lv.draftModel", JSON.stringify({ name: "x", model: "y" }));
  assert.equal(loadDraftModel(s), null);
});

check("config_id 空白 → null", () => {
  const s = fakeStore();
  s.setItem("lv.draftModel", JSON.stringify({ config_id: "   " }));
  assert.equal(loadDraftModel(s), null);
});

check("config_id 两侧空白被去掉", () => {
  const s = fakeStore();
  saveDraftModel({ config_id: " m1 ", name: "", model: "" }, s);
  assert.equal(loadDraftModel(s).config_id, "m1");
});

// ── 写 / 清 ───────────────────────────────────────────────────────
check("save(null) 清掉那一条（发送之后 / 跟随默认）", () => {
  const s = fakeStore();
  saveDraftModel({ config_id: "m1", name: "a", model: "b" }, s);
  assert.ok(s.map.has("lv.draftModel"));
  saveDraftModel(null, s);
  assert.equal(s.map.has("lv.draftModel"), false);
  assert.equal(loadDraftModel(s), null);
});

check("清一条本来没有的也不抛，返回 true", () => {
  assert.equal(saveDraftModel(null, fakeStore()), true);
});

// ── 存储坏掉 ──────────────────────────────────────────────────────
check("getItem 抛（隐私模式）→ 读回 null", () => {
  const s = {
    getItem() { throw new Error("denied"); },
    setItem() { throw new Error("denied"); },
    removeItem() { throw new Error("denied"); },
  };
  assert.equal(loadDraftModel(s), null);
});

check("setItem 抛 → 返回 false（界面不该因为存不下就崩）", () => {
  const s = {
    getItem() { return null; },
    setItem() { throw new Error("quota"); },
    removeItem() { throw new Error("denied"); },
  };
  assert.equal(saveDraftModel({ config_id: "m1" }, s), false);
});

check("没有 storage（node / 无全局）→ null / false", () => {
  assert.equal(loadDraftModel(), null);
  assert.equal(saveDraftModel({ config_id: "m1" }), false);
});

console.log(`draft-model.js 自检：${pass} 通过 / ${failed.length} 失败`);
for (const f of failed) console.log("  FAIL " + f);
process.exit(failed.length ? 1 : 0);
