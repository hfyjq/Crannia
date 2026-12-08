// 桌面通知的音效 —— 音量与播放。
//
// 什么时候响：壳真的弹出了系统通知（主窗在前台不弹、也不响）。
//   信号来自主进程的 `notify:sound`，经 `preload.onNotifySound` 到这里。
//
// 音量从设置来（`notify_volume`）：启动时读一次，设置页改完当场更新
// （那一格保存后会顺手播一次，改大改小自己听得到）。

import notifyPing from "./assets/notify-ping.mp3";
import { normalizeVolume, NOTIFY_VOLUME_DEFAULT } from "./notify-volume.js";

let volume = normalizeVolume(NOTIFY_VOLUME_DEFAULT) / 100;
let audio = null;

/** 改音量（0–100）。认不出的值不动 —— 服务端那边本来就会拒掉。 */
export function setNotifyVolume(value) {
  const pct = normalizeVolume(value);
  if (pct == null) return;
  volume = pct / 100;
  if (audio) audio.volume = volume;
}

export function notifyVolumePercent() {
  return Math.round(volume * 100);
}

/** 播一次提示音。0 = 静音（连 `Audio` 都不建）。 */
export function playNotifyPing() {
  if (volume <= 0) return;
  try {
    if (!audio) {
      audio = new Audio(notifyPing);
      audio.volume = volume;
    }
    //: 连着两条通知时不叠着响：回到开头重放同一只。
    audio.currentTime = 0;
    const p = audio.play();
    //: 没声卡 / 系统静音 / 被策略挡：静默。通知本身还在，用户没有少任何东西。
    if (p && typeof p.catch === "function") p.catch(() => {});
  } catch { /* 同上 */ }
}
