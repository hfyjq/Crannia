// `packages/ui/src/step-summary.js` 的读者 —— 零依赖、node 直接跑。
//
//   node packages/ui/tests/step-summary.test.mjs
//
// 判据：一段步骤流的摘要只由"出现过哪些类别"决定，顺序固定；
// 没有三类之一时给空串（头部落回「已完成」，不编一句话）。

import assert from "node:assert/strict";
import { setPack } from "../src/i18n.js";
import { summarizeSteps } from "../src/step-summary.js";

let pass = 0;
const failed = [];
function check(label, ok, note = "") {
  if (ok) { pass++; return; }
  failed.push(`${label}${note ? " -- " + note : ""}`);
}

const step = (category) => ({ kind: "step", category });

check("empty -> empty", summarizeSteps([]) === "");
check("null -> empty", summarizeSteps(null) === "");
check("command only", summarizeSteps([step("command")]) === "运行了命令");
check("file only", summarizeSteps([step("file")]) === "修改了文件");
check("web only", summarizeSteps([step("web")]) === "联网查询了信息");
check("command + file",
      summarizeSteps([step("command"), step("file")]) === "运行了命令并修改了文件");
check("file + web",
      summarizeSteps([step("file"), step("web")]) === "修改了文件并联网查询了信息");
check("command + web",
      summarizeSteps([step("web"), step("command")]) === "运行了命令并联网查询了信息");
check("all three",
      summarizeSteps([step("web"), step("file"), step("command")])
      === "运行了命令、修改了文件并联网查询了信息");
check("duplicates collapse",
      summarizeSteps([step("command"), step("command"), step("file")])
      === "运行了命令并修改了文件");
check("unknown category ignored",
      summarizeSteps([step("other"), step("command")]) === "运行了命令");
check("read-only / no category -> empty",
      summarizeSteps([{ kind: "step", category: "" }, { kind: "step" }]) === "");
check("non-step lines ignored",
      summarizeSteps([{ kind: "speech", category: "command" }]) === "");

//: 英文包下拼出来的是英文（同一个函数，不另写一份）。
setPack("en", {
  "运行了命令": "ran commands",
  "修改了文件": "edited files",
  "联网查询了信息": "searched the web",
  "、": ", ",
  "并": " and ",
});
check("en: two categories",
      summarizeSteps([step("command"), step("file")])
      === "Ran commands and edited files");
check("en: three categories",
      summarizeSteps([step("command"), step("file"), step("web")])
      === "Ran commands, edited files and searched the web");
setPack("zh", {});

if (failed.length) {
  for (const f of failed) console.error("  [FAIL] " + f);
  console.error(`${pass} passed, ${failed.length} failed`);
  process.exit(1);
}
console.log(`${pass} passed, 0 failed  (step-summary)`);
