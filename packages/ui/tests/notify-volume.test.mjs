// `packages/ui/src/notify-volume.js` 的读者 —— 零依赖、node 直接跑。
//
//   node packages/ui/tests/notify-volume.test.mjs

import assert from "node:assert/strict";
import { NOTIFY_VOLUME_DEFAULT, NOTIFY_VOLUME_MAX, NOTIFY_VOLUME_MIN,
  normalizeVolume } from "../src/notify-volume.js";

let pass = 0;
const failed = [];
function check(label, ok, note = "") {
  if (ok) { pass++; return; }
  failed.push(`${label}${note ? " -- " + note : ""}`);
}

check("默认值在区间内",
      NOTIFY_VOLUME_MIN <= NOTIFY_VOLUME_DEFAULT
      && NOTIFY_VOLUME_DEFAULT <= NOTIFY_VOLUME_MAX,
      String(NOTIFY_VOLUME_DEFAULT));
check("整数原样", normalizeVolume(30) === 30);
check("0 是合法值（静音）", normalizeVolume(0) === 0);
check("100 是合法值", normalizeVolume(100) === 100);
check("越过上限夹到 100", normalizeVolume(101) === 100, String(normalizeVolume(101)));
check("负数夹到 0", normalizeVolume(-5) === 0, String(normalizeVolume(-5)));
check("小数四舍五入", normalizeVolume(33.6) === 34, String(normalizeVolume(33.6)));
check("数字字符串收（输入框给的是字符串）", normalizeVolume("40") === 40);
check("布尔不收（Number(true) 会被当成 1）", normalizeVolume(true) === null);
check("乱值 -> null", normalizeVolume("abc") === null);
check("空值 -> null", normalizeVolume(null) === null
      && normalizeVolume(undefined) === null && normalizeVolume("") === null);

assert.ok(pass >= 11);
console.log(`${pass} passed` + (failed.length ? `, ${failed.length} failed` : ""));
if (failed.length) {
  for (const f of failed) console.log("  FAIL " + f);
  process.exit(1);
}
