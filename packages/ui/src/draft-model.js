// 草稿态（「新建任务」那一屏）选的模型 —— 退出软件后要还在。
//
// 为什么要落存储：草稿还没有存储 id，落不了会话库；而这个选择是
//   "下一段对话用哪条配置"，用户已经点过了。只放在 React 状态里，
//   关掉窗口就没了 —— 再打开时 chip 回到默认，看起来像"自己变回去了"。
//   存 GUI 自己的 localStorage（与主题 / 侧栏宽度同一族）：纯本机的
//   界面偏好，不进后端、也不改全局默认。
//
// 判据：三格齐全（config_id / name / model）才算一条选择。缺一格按
//   "没选过"处理 —— 半截状态读回来会在 chip 上显示一条不存在的配置名。
//   不校验那条配置还在不在：那要问服务端，而这里是同步启动路径；
//   发送时 `pre_process` 会 preflight，装不上就跟随默认（已有判据）。
//
// 读 / 写都不抛：隐私模式下 localStorage 会抛，抛了就当没有（主题那套同款）。

const KEY = "lv.draftModel";

function _store(storage) {
  if (storage) return storage;
  try {
    return typeof localStorage === "undefined" ? null : localStorage;
  } catch {
    return null;
  }
}

/** 读回草稿态的选择；没有 / 不完整 / 坏了 → `null`。 */
export function loadDraftModel(storage = null) {
  const s = _store(storage);
  if (!s) return null;
  try {
    const raw = s.getItem(KEY);
    if (!raw) return null;
    const v = JSON.parse(raw);
    if (!v || typeof v !== "object") return null;
    const id = String(v.config_id || "").trim();
    if (!id) return null;
    return {
      config_id: id,
      name: String(v.name || ""),
      model: String(v.model || ""),
    };
  } catch {
    return null;
  }
}

/** 存一条选择；`choice` 为空 = 清掉（发送之后 / 切回「跟随默认」）。 */
export function saveDraftModel(choice, storage = null) {
  const s = _store(storage);
  if (!s) return false;
  try {
    const id = choice && String(choice.config_id || "").trim();
    if (!id) {
      s.removeItem(KEY);
      return true;
    }
    s.setItem(KEY, JSON.stringify({
      config_id: id,
      name: String(choice.name || ""),
      model: String(choice.model || ""),
    }));
    return true;
  } catch {
    return false;
  }
}
