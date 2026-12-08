// 通知音量的纯函数 —— 零依赖，node 逐条断言。
//
// 真值存在服务端（`data/settings.json` 的 `notify_volume`，0–100 的整数），
// 设置页那格改完由 `POST /api/settings` 落盘。这里只做两件事：
// 把任意输入收成合法音量，以及提供"读不到时"的兜底值。
//
// 兜底值与 `core/notify_volume.py::DEFAULT` 同值 —— 它只在
// GET 还没回来 / 失败时用一次；真值永远以服务端为准。

export const NOTIFY_VOLUME_MIN = 0;
export const NOTIFY_VOLUME_MAX = 100;
export const NOTIFY_VOLUME_DEFAULT = 60;

/** 任意输入 → 0–100 的整数；不是数 / 空值 → null（调用方保留原值）。 */
export function normalizeVolume(value) {
  if (value === null || value === undefined || value === "") return null;
  //: 布尔要单独挡 —— `Number(true)` 是 1，看起来像一个合法音量。
  if (typeof value === "boolean") return null;
  const n = Number(value);
  if (!Number.isFinite(n)) return null;
  return Math.min(NOTIFY_VOLUME_MAX, Math.max(NOTIFY_VOLUME_MIN, Math.round(n)));
}
