import React, { useState } from "react";
import { Folder, FolderOpen, RotateCcw } from "lucide-react";
import { loadLastDir, saveLastDir } from "./last-dir.js";

// 草稿态那一格「选择工作区」。
//
// 判据：
//
//   · 只在草稿态存在 —— 发出去之后那一格整个不显示
//     （用位置的移动表达状态转换，那个控件因此根本不需要有"不可改"的形态）。
//   · 框外 · 居中 —— 它是 `Composer` 的兄弟，不是框内那一行。
//   · 发送后那一格什么都不显示 ——
//     目录在哪由左栏按目录分组承载，这一格只留
//     「内容由AI生成，请核实重要信息」那一句。
//
// 选目录走桌面壳的 `window.crannia.pickFolder` —— 主进程的
//   `dialog.showOpenDialog` 是系统原生对话框（Windows 上 IFileOpenDialog）：
//   跟系统 DPI / 深浅色 / 最近位置，缩放屏上不糊、打开也快。
//   没有壳（浏览器）时明说"只有桌面端支持"，不做假的输入框；
//   取消就什么都不说。
//
// 校验不在这一层：路径能不能用由后端 `session_workspace.check_dir`
//   一处判。这里只负责"选到"与"拿在手里"。

/** 路径太长时只显示叶子那一节（完整路径进 `title`，悬停看得到）。 */
import { t } from "./i18n.js";
function tailName(path) {
  const s = String(path || "").replace(/[\\/]+$/, "");
  const parts = s.split(/[\\/]/).filter(Boolean);
  return parts.length ? parts[parts.length - 1] : s;
}

export function WorkdirPick({ client, value, onPick, notify, disabled }) {
  const [busy, setBusy] = useState(false);

  async function pick() {
    if (busy || disabled) return;
    setBusy(true);
    try {
      const bridge = typeof window !== "undefined" ? window.crannia : null;
      if (!bridge || typeof bridge.pickFolder !== "function") {
        // 浏览器里没有系统对话框可用 —— 明说，不给一个假的路径输入框。
        notify && notify(t("只有桌面端支持选择目录"));
        return;
      }
      const dir = await bridge.pickFolder({
        title: t("选择工作区"),
        // 优先这一段已经选中的那个，其次上次选目录的位置。
        defaultPath: value || loadLastDir(),
      });
      // 取消（空串）什么都不说 —— 与系统对话框自己的行为一致。
      if (dir) {
        const picked = String(dir).replace(/\\/g, "/");
        saveLastDir(picked);
        onPick(picked);
      }
    } catch (e) {
      notify && notify(t("选取失败：") + (e && e.message ? e.message : e));
    } finally {
      setBusy(false);
    }
  }

  const has = !!value;
  return (
    <div className="ws-pick">
      <button
        className={"ws-pick-btn" + (has ? " on" : "")}
        onClick={pick}
        disabled={busy || disabled}
        title={has ? value : t("选取一个目录")}
      >
        {has ? <FolderOpen size={14} /> : <Folder size={14} />}
        {has ? tailName(value) : t("选择工作区")}
      </button>
      {has ? (
        <button className="ws-pick-reset" onClick={() => onPick("")}
                title={t("不选了，这一段回到默认工作区")}>
          <RotateCcw size={12} />{t("用默认")}
        </button>
      ) : null}
    </div>
  );
}
