"use strict";
/**
 * 主窗几何 —— 纯逻辑。不 import electron，可以用 node 直接量
 * （读者：`tests/test_window_geometry.py`）。
 *
 * 三条判据（2026-12-10 用户定的形状）：
 *
 *  ① 首次展开按比例算：`工作区 × 比例`。比例由用户在真机上手动拉一次
 *     定下来、记在 `main.cjs` 的常量里；每台机器用自己屏幕的工作区临时乘。
 *     判据不是"某个固定像素档" —— 150% 缩放的 1920×1080（工作区约 1280×672）
 *     上写死 1440×920 会直接出屏，而新装的机器最常就是这个缩放。
 *
 *  ② 记住上次的尺寸：有存档就恢复它。只记宽高、不记位置 ——
 *     每次都由 `center: true` 居中，这是用户要的形状（"展开且居中"）。
 *
 *  ③ 两种都夹进当前工作区：换屏 / 分辨率变小 / 缩放变大之后，
 *     旧尺寸不许把窗口顶出屏幕；屏幕比最小尺寸还小时，最小尺寸跟着收
 *     —— 「窗口比屏幕大」是看得见、点不到、也拖不动的坏形状。
 *
 * `workArea` 是 DIP（Electron 的 `getPrimaryDisplay().workAreaSize`），
 * 系统缩放已经折算在里面，这里不再乘 `scaleFactor`。
 */

/**
 * @param {object} p
 * @param {{width:number,height:number}} p.workArea 当前显示器工作区（DIP）
 * @param {{width:number,height:number}|null} p.saved 上次保存的尺寸（可为 null / 坏值）
 * @param {{width:number,height:number}} p.ratio 首次展开占工作区的比例
 * @param {{width:number,height:number}} p.min 最小尺寸（屏幕更小时跟着收）
 * @returns {{width:number,height:number,minWidth:number,minHeight:number,source:'saved'|'default'}}
 */
function resolveWindowGeometry({ workArea, saved, ratio, min }) {
  const aw = Math.max(1, Math.floor(Number(workArea && workArea.width) || 0));
  const ah = Math.max(1, Math.floor(Number(workArea && workArea.height) || 0));

  //: 屏幕比最小尺寸还小 —— 最小值让位，否则窗口必然出屏。
  const minWidth = Math.min(Math.floor(min.width), aw);
  const minHeight = Math.min(Math.floor(min.height), ah);

  const savedOk = !!(saved
    && Number.isFinite(Number(saved.width)) && Number(saved.width) > 0
    && Number.isFinite(Number(saved.height)) && Number(saved.height) > 0);
  const source = savedOk ? "saved" : "default";
  const baseW = savedOk ? Math.round(Number(saved.width)) : Math.round(aw * ratio.width);
  const baseH = savedOk ? Math.round(Number(saved.height)) : Math.round(ah * ratio.height);

  return {
    width: Math.min(aw, Math.max(minWidth, baseW)),
    height: Math.min(ah, Math.max(minHeight, baseH)),
    minWidth,
    minHeight,
    source,
  };
}

module.exports = { resolveWindowGeometry };
