// 阶段性摘要 —— 纯函数（node 直接断言）。
//
// 一段步骤流（两个"自言自语"之间的那些工具）里出现过哪些类别，
// 就拼成一句人话：「运行了命令并修改了文件」。
//
// 类别由服务端在 `tool.start.category` 给（`core/activity.py::tool_category`），
// 这里只负责按固定顺序（命令 → 文件 → 联网）拼起来 —— 顺序固定，
// 同一组步骤在任何时候都得到同一句话。
import { t } from "./i18n.js";

const ORDER = ["command", "file", "web"];
const LABELS = {
  command: "运行了命令",
  file: "修改了文件",
  web: "联网查询了信息",
};

/** 一段步骤 → 一句摘要；三类都没出现就给空串（头部会落回「已完成」）。 */
export function summarizeSteps(lines) {
  const seen = new Set();
  for (const l of (Array.isArray(lines) ? lines : [])) {
    if (l && l.kind === "step" && l.category) seen.add(l.category);
  }
  const parts = ORDER.filter((c) => seen.has(c)).map((c) => t(LABELS[c]));
  if (parts.length <= 1) {
    // 英文标签在表里是小写（拼在中段才不别扭），这里把整句首字母抬起来。
    const one = parts[0] || "";
    return one ? one.charAt(0).toUpperCase() + one.slice(1) : "";
  }
  // 两个用「并」；三个用「、」+「并」（中文列表的常见写法；英文各自半边）。
  const out = parts.slice(0, -1).join(t("、")) + t("并") + parts[parts.length - 1];
  return out.charAt(0).toUpperCase() + out.slice(1);
}
