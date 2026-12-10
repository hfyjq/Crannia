// 「上次选目录的位置」—— 只给目录选择器用。
//
// 存 localStorage，不进后端设置：它是这台机器上的界面习惯，不是账号数据；
//   换一台机器重新开始，坏了也只是"下次从系统默认位置打开"。
//   （主题 / 安全提示也是同一条：GUI 自己的偏好住在自己的 localStorage。）
//
// 读写都要包 try：隐私模式下 localStorage 会抛（同 `takeover-model.js`）。
//   读不到 / 坏值一律回空串 —— 调用方据此回落到系统默认位置，不猜一个目录。

export const LAST_DIR_KEY = "crannia:last_pick_dir";

export function loadLastDir() {
  try {
    return String(localStorage.getItem(LAST_DIR_KEY) || "");
  } catch {
    return "";
  }
}

export function saveLastDir(dir) {
  const s = String(dir == null ? "" : dir).trim();
  if (!s) return;                      // 空串 = 取消，不覆盖上次的位置
  try {
    localStorage.setItem(LAST_DIR_KEY, s);
  } catch {
    /* 存不了就下次回到默认位置；这不是故障，不该挡用户选目录 */
  }
}
