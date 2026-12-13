// 界面语言 → 壳自己的两个消费者：Chromium 的 `--lang` 与托盘/右键菜单。
//
// 为什么不放在 `main.cjs` 里：那份文件顶层 `require("electron")`，纯 Node
//   跑不起来；而这两个函数的值是"码映射"，出错时只会表现为"界面某一处还是
//   中文"，没有异常可抓。挪到这里，`tests/test_shell_language.py` 能用普通
//   node 逐条跑真值（不是读源码 grep）。
//
// 三条判据：
//   1. 认不出的标签回空串，不回中文 —— 调用方据此"保持现状"。
//      回中文会让一个写错的设置把界面钉死在源码语言上。
//   2. `zh-Hant` / `zh-HK` 一族归繁中，与 `main.cjs::interfaceLanguageOf`
//      和 `splash.html::normLang()` 同一套（三处只认这五个码）。
//   3. Chromium 的标签是 BCP-47（`zh-CN` / `en-US`），不是我们的短码。

const SIMPLIFIED = "zh";
const TRADITIONAL = "zh-tw";
const ENGLISH = "en";
const FRENCH = "fr";
const RUSSIAN = "ru";

/** 语言标签 → 壳认的那一门；认不出 → 空串（不许猜成中文）。 */
function normalizeLanguage(tag) {
  const t = String(tag || "").toLowerCase().replace(/_/g, "-");
  if (!t) return "";
  if (/^zh-(tw|hk|mo|hant)/.test(t)) return TRADITIONAL;
  if (t.startsWith("zh")) return SIMPLIFIED;
  if (t.startsWith("en")) return ENGLISH;
  if (t.startsWith("fr")) return FRENCH;
  if (t.startsWith("ru")) return RUSSIAN;
  return "";
}

/** 壳那一门 → Chromium 的 `--lang` 标签；认不出 → 空串（= 不动它）。 */
function chromiumLanguageOf(code) {
  switch (normalizeLanguage(code)) {
    case SIMPLIFIED: return "zh-CN";
    case TRADITIONAL: return "zh-TW";
    case ENGLISH: return "en-US";
    case FRENCH: return "fr";
    case RUSSIAN: return "ru";
    default: return "";
  }
}

module.exports = { normalizeLanguage, chromiumLanguageOf };
