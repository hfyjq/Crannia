// `packages/ui/src/demo.js` 的读者 —— 零依赖、node 直接跑。
//
//   node packages/ui/tests/demo.test.mjs
//
// 演示页（隐私模式 / README 截图）的内容是冻结的：中英两份都要有
// 2 群 + 6 任务（首条当前）+ 一问一答 + 一张图 + 草稿；两份不能是同一份。
// 这里的断言是"页面会不会塞不下 / 会不会露本机路径"的机械判据。

import assert from "node:assert/strict";
import { DEMO, DEMO_ARTIFACT, DEMO_MODEL, DEMO_PINNED } from "../src/demo.js";

let pass = 0;
const failed = [];
function check(label, ok, note = "") {
  if (ok) { pass++; return; }
  failed.push(`${label}${note ? " -- " + note : ""}`);
}

for (const lang of ["zh", "en"]) {
  const d = DEMO[lang];
  check(`${lang}: two group chats`, d.groups.length === 2);
  check(`${lang}: six tasks`, d.threads.length === 6);
  check(`${lang}: exactly one current`,
        d.threads.filter((t) => t.is_current).length === 1);
  check(`${lang}: current is the first row`, d.threads[0].is_current === true);
  check(`${lang}: six distinct timestamps`,
        new Set(d.threads.map((t) => t.last_at)).size === 6);
  check(`${lang}: question + answer`,
        d.messages.length === 2
        && d.messages[0].role === "user" && d.messages[1].role === "assistant");
  check(`${lang}: exactly one artifact`,
        d.messages[1].artifacts.length === 1
        && d.messages[1].artifacts[0] === DEMO_ARTIFACT);
  check(`${lang}: draft present`,
        typeof d.draft === "string" && d.draft.length > 0);
  check(`${lang}: no local paths`,
        !/D:\/|workspace\//.test(JSON.stringify(d)));
  check(`${lang}: reply fits one screen`,
        d.messages[1].content.length <= 600,
        String(d.messages[1].content.length));
  check(`${lang}: tail paragraphs removed`,
        !/(核对|需要的话)/.test(d.messages[1].content));
}

check("zh keeps the user's task titles",
      JSON.stringify(DEMO.zh.threads.map((t) => t.title))
      === JSON.stringify(["鹈鹕骑车", "分析项目bug", "在本机部署模型",
                          "了解客户需求内容", "在工作区查找报表", "学习linux源码"]));
check("zh keeps the real question",
      DEMO.zh.messages[0].content === "使用svg绘制一个在海边骑自行车的鹈鹕");
check("zh keeps the unsent draft", DEMO.zh.draft === "让鹈鹕带上红色围巾");
check("en is a real translation, not a copy",
      DEMO.en.messages[0].content !== DEMO.zh.messages[0].content
      && DEMO.en.draft !== DEMO.zh.draft);
check("model chip is fixed (never the real one)",
      DEMO_MODEL === "deepseek-flash");
check("pinned list is empty",
      DEMO_PINNED.threads.length === 0 && DEMO_PINNED.groups.length === 0);

if (failed.length) {
  for (const f of failed) console.error("  [FAIL] " + f);
  console.error(`${pass} passed, ${failed.length} failed`);
  process.exit(1);
}
console.log(`${pass} passed, 0 failed  (demo)`);
