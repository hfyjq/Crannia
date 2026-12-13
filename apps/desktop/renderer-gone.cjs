/** 渲染进程没了的时候，在窗口里说人话。
 *
 * 为什么单独一个文件：与 `apps/desktop/ipc-guard.cjs` 同样的理由 ——
 *   那个文件不 import electron，真 node 跑得起来，文案与判据可以被
 *   机械读者钉住（`tests/test_renderer_gone.py`），不必为它起一个 Electron。
 *
 * ## 这里为什么必须有话说
 *
 * `render-process-gone` 如果只 `console.error` 到终端（`main.cjs::bridgeRenderer`）
 * —— 用户看到的是一片白，得自己去翻终端才知道出了事。
 * 那违反三条既有判据：启动失败要在小窗里报，不许静默消失；
 * 「没出声」与「没跑」必须分得开；界面在说谎。
 *
 * `reason` 是这句话的骨头 —— `launch-failed` 与 `crashed` 在屏幕上长得
 * 一模一样（都是白屏），但事情完全不同：
 *
 *   · `launch-failed` = 渲染进程压根没启动起来（官方文档逐字
 *     *"Process never successfully launched"*；而且此时 `exitCode`
 *     不是进程退出码，是平台侧的「启动失败」码）
 *，页面 / JS / 任何前端代码都还没轮到被执行，它不是前端 bug，
 *       去改 `App.jsx` / `dist/` 是白费功夫；
 *   · `crashed` / `oom` / `killed` = 起来过又没了。
 *
 *，文案里必须把这条点破，否则用户（和下一个维护者）会朝错的方向查
 *   —— 第一反应可能是「是不是刚改的 `App.jsx`」，而这行读数能把疑心洗掉。
 *   判据：别让下一个人重走那一段。
 */

/** `render-process-gone` 的 `details` → 窗口里那个框的三句话。
 *
 *  喂什么都别炸 —— 这个函数的调用点在一个已经出事的路径上
 *  （渲染进程刚没），它自己抛异常等于把「报错」变成「又一层报错」。
 *
 *  @param {unknown} details  Electron 给的 `details`（可能是 `undefined`）
 *  @param {string} [lang]    界面语言码；省略或认不出时用中文（源码语言）
 *  @returns {{title: string, message: string, detail: string}}
 */
const { normalizeLanguage } = require("./shell-lang.cjs");

//: 五种界面语言的文案。判据随 `shell-lang.cjs` 归一：认不出 / 没给 = 源码语言
//: （中文）。每门三样：标题、正文、排查段；`reason` 负责那行「原因」的
//: 术语与括号形状（中文用全角括号，其余用半角）。
const NOTICE_TEXT = {
  zh: {
    missing: "(没给)",
    failTitle: "界面没能启动起来", goneTitle: "界面没了",
    failMsg: "界面没能启动起来 —— 这一片白不是页面坏了",
    goneMsg: "界面刚刚没了",
    reason: (r, e) => "原因：" + r + "（exitCode " + e + "）",
    fail: [
      "这一类是「渲染进程压根没启动起来」—— 页面、JS、前端代码一个字都还没轮到执行，",
      "所以【不是】App.jsx / 打包产物的问题，改前端是白费功夫。",
    ],
    triageHead: "先照这个顺序看：",
    triage: [
      "  1. 是不是刚玩过带内核级反作弊的游戏（例如《三角洲行动》的 ACE）？",
      "     它是常驻内核驱动，已知会和显卡驱动抢 WDDM 资源、让子进程起不来。",
      "  2. Windows 是否刚更新过，或「核心隔离 / VBS」是不是被打开了。",
      "  3. 换个时间点再起一次。",
    ],
    suspect: "⚠️ 第 1 条目前【只有一个样本、还没排除替代解释】—— 是疑凶，不是结论。",
    raw: "关掉这个框之后，终端里那一行 [renderer gone] {...} 就是原始读数。",
  },
  "zh-tw": {
    missing: "（未提供）",
    failTitle: "介面沒能啟動起來", goneTitle: "介面不見了",
    failMsg: "介面沒能啟動起來 —— 這片白不是頁面壞了",
    goneMsg: "介面剛剛不見了",
    reason: (r, e) => "原因：" + r + "（exitCode " + e + "）",
    fail: [
      "這一類是「渲染程序根本沒啟動起來」—— 頁面、JS、前端程式碼一個字都還沒輪到執行，",
      "所以【不是】App.jsx / 打包產物的問題，改前端是白費功夫。",
    ],
    triageHead: "先照這個順序看：",
    triage: [
      "  1. 是不是剛玩過帶核心層級反作弊的遊戲（例如《三角洲行動》的 ACE）？",
      "     它是常駐核心驅動程式，已知會和顯示卡驅動程式搶 WDDM 資源、讓子程序起不來。",
      "  2. Windows 是否剛更新過，或「核心隔離 / VBS」是不是被開啟了。",
      "  3. 換個時間點再啟動一次。",
    ],
    suspect: "⚠️ 第 1 條目前【只有一個樣本、還沒排除其他解釋】—— 是疑兇，不是結論。",
    raw: "關掉這個框之後，終端裡那一行 [renderer gone] {...} 就是原始讀數。",
  },
  en: {
    missing: "(missing)",
    failTitle: "The interface could not start", goneTitle: "The interface is gone",
    failMsg: "The interface could not start — this blank screen is not a broken page",
    goneMsg: "The interface has just disappeared",
    reason: (r, e) => "Reason: " + r + " (exitCode " + e + ")",
    fail: [
      "This means the renderer process never launched — no page, JS or front-end code has run yet,",
      "so it is NOT an App.jsx / packaged-build problem; changing the front end will not help.",
    ],
    triageHead: "Check these in order:",
    triage: [
      "  1. Have you just run a game with kernel-level anti-cheat (e.g. ACE in Delta Force)?",
      "     It is a persistent kernel driver known to contend with the GPU driver for WDDM resources and keep child processes from starting.",
      "  2. Did Windows update recently, or was Core Isolation / VBS turned on?",
      "  3. Try starting it again later.",
    ],
    suspect: "⚠️ Item 1 currently has only one sample and no alternative explanation ruled out — a suspect, not a conclusion.",
    raw: "After closing this dialog, the [renderer gone] {...} line in the terminal is the raw reading.",
  },
  fr: {
    missing: "(non fourni)",
    failTitle: "L'interface n'a pas pu démarrer", goneTitle: "L'interface a disparu",
    failMsg: "L'interface n'a pas pu démarrer — cet écran blanc n'est pas une page cassée",
    goneMsg: "L'interface vient de disparaître",
    reason: (r, e) => "Raison : " + r + " (exitCode " + e + ")",
    fail: [
      "Cela signifie que le processus de rendu n'a jamais démarré — aucune page, aucun code JS ou front-end n'a encore été exécuté,",
      "ce n'est donc PAS un problème d'App.jsx ni de paquet ; modifier le front-end n'aidera pas.",
    ],
    triageHead: "Vérifiez dans cet ordre :",
    triage: [
      "  1. Avez-vous lancé récemment un jeu avec un anti-triche au niveau du noyau (p. ex. ACE dans Delta Force) ?",
      "     C'est un pilote noyau résident connu pour se disputer les ressources WDDM avec le pilote graphique et empêcher les processus enfants de démarrer.",
      "  2. Windows vient-il de se mettre à jour, ou « Isolation du noyau / VBS » a-t-il été activé ?",
      "  3. Réessayez plus tard.",
    ],
    suspect: "⚠️ Le point 1 ne repose actuellement que sur un seul cas et aucune autre explication n'a été écartée — une piste, pas une conclusion.",
    raw: "Après avoir fermé cette fenêtre, la ligne [renderer gone] {...} du terminal est la lecture brute.",
  },
  ru: {
    missing: "(не указано)",
    failTitle: "Интерфейс не смог запуститься", goneTitle: "Интерфейс пропал",
    failMsg: "Интерфейс не смог запуститься — этот белый экран не означает, что страница сломана",
    goneMsg: "Интерфейс только что пропал",
    reason: (r, e) => "Причина: " + r + " (exitCode " + e + ")",
    fail: [
      "Это значит, что процесс рендеринга так и не запустился — ни страница, ни JS, ни front-end код ещё не выполнялись,",
      "поэтому это НЕ проблема App.jsx или собранного пакета; менять front-end бесполезно.",
    ],
    triageHead: "Проверьте по порядку:",
    triage: [
      "  1. Не запускали ли вы недавно игру с античитом уровня ядра (например, ACE в Delta Force)?",
      "     Это резидентный драйвер ядра, который конкурирует с драйвером GPU за ресурсы WDDM и мешает запуску дочерних процессов.",
      "  2. Не обновлялась ли Windows и не включали ли «Изоляцию ядра / VBS»?",
      "  3. Попробуйте запустить позже.",
    ],
    suspect: "⚠️ Пункт 1 пока опирается на один случай, альтернативные объяснения не исключены — это подозрение, а не вывод.",
    raw: "После закрытия окна строка [renderer gone] {...} в терминале — исходные данные.",
  },
};

function noticeText(details, lang) {
  const d = (details && typeof details === "object") ? details : {};
  const t = NOTICE_TEXT[normalizeLanguage(lang) || "zh"] || NOTICE_TEXT.en;
  const reason = d.reason ? String(d.reason) : t.missing;
  const exitCode = (d.exitCode === undefined || d.exitCode === null)
    ? t.missing : String(d.exitCode);

  // 只有这一档要在界面上把方向掰正（见文件抬头那条判据）。
  const launchFailed = reason === "launch-failed";

  const detailLines = [t.reason(reason, exitCode), ""];
  if (launchFailed) detailLines.push(...t.fail, "");
  detailLines.push(t.triageHead, ...t.triage, "", t.suspect, t.raw);

  return {
    title: launchFailed ? t.failTitle : t.goneTitle,
    message: launchFailed ? t.failMsg : t.goneMsg,
    detail: detailLines.join("\n"),
  };
}

module.exports = { noticeText };
