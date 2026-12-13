// preload 沙箱的**行为读者**（`G15`，2026-10-14；`G6` 补 fail-closed，2026-10-17）——
// 真跑 `preload.cjs`，看它到底暴露了什么、以及**拿不到路径时到底答什么**。
//
// 用法: node tests/shell_probe.cjs apps/desktop/preload.cjs
//
// 为什么不是「读源码 grep」：`contextBridge.exposeInMainWorld(X, {...})` 里那个
//    对象多一个键就是多开一扇门，而 grep 数不出「几个键」、也分不清"注释里提到"与
//    "真暴露了"。这里把 `require('electron')` 换成假的（`Module._load` 注入），
//    把 preload 真跑一遍，捕获 `exposeInMainWorld` 实际收到的东西。
//    判据是跑出来的，不是读出来的（跑过不等于在生产会走的那条路上跑过）。
//
// fail-closed 那一半：光测一种 `webUtils` 不够 ——
//    修前这一档只有"取不到就返回 undefined"一条，而那恰好就是要分开的那两件事
//    塌在一起的地方。所以现在五种假桥各跑一遍（见 `SCENARIOS`），
//    判据逐条对着 `preload.cjs` 抬头那三条（① 桥没装就抛 · ② 桥内抛就照抛 ·
//    ③ 空串给 undefined）。只有 ③ 是"可用但为空"，而它不是 bootstrap 被拒。

const Module = require("module");
const path = require("path");

const target = path.resolve(process.argv[2]);
const targetId = require.resolve(target);

//: 每次换一个假 `webUtils`，把 preload 重新 require 一遍（清缓存）。
//:   `want` 是期望值：`"throw"` / `"undefined"` / 具体路径字符串。
//:   `wantMsg` 只有 `throw` 那几档要 —— 见下面那段。
const SCENARIOS = [
  { id: "empty_string", why: "③ 空串 = 这个文件不是本地文件（官方语义）",
    webUtils: { getPathForFile: () => "" }, want: "undefined" },
  { id: "real_path", why: "正常那一支",
    webUtils: { getPathForFile: () => "C:\\tmp\\a.txt" }, want: "C:\\tmp\\a.txt" },
  { id: "impl_throws", why: "② 桥内抛错 -> 照抛（修前被 catch 吞了）",
    webUtils: { getPathForFile: () => { throw new Error("boom"); } },
    want: "throw", wantMsg: "取路径时出错" },
  { id: "no_function", why: "① webUtils 在、那个函数不在",
    webUtils: {}, want: "throw", wantMsg: "不可用" },
  { id: "no_webUtils", why: "① 整个 webUtils 都不在（Electron < 32 / preload 没跑上）",
    webUtils: undefined, want: "throw", wantMsg: "不可用" },
];

// 为什么 `throw` 那一档还要一个 `wantMsg`（变异当场抓到的）：
//    第一版只判「抛了没有」，于是 ① 与 ② 塌成同一条路——把 ① 那道
//    `if (!BRIDGE_OK) throw` 整段删掉，`no_webUtils` 照样"抛"：`webUtils` 是
//    `undefined`，读属性当场 TypeError，被 ② 那个 catch 接住、重新包成
//    ② 那句话抛出来。两条检查一起绿，而 ① 那道闸已经不在了。
//    所以判据必须是「抛的是哪一句」——①说的是「不可用 / 不存在」，
//    ②说的是「取路径时出错」。这正是本仓库那条：
//    「两个都对」的观测要能分开，否则它证明的是别的东西。

let current = null;
const origLoad = Module._load;
Module._load = function (request) {
  if (request === "electron") {
    return {
      contextBridge: {
        exposeInMainWorld: (name, api) => { current.captured.push({ name, api }); },
      },
      webUtils: current.webUtils,
      // preload 多了 `takeoverOverlay` 这一个具名动作 ——
      //   它用的是 `ipcRenderer.send`，所以假 electron 也得给这一格。
      ipcRenderer: {
        send: (...args) => { current.sent.push(args); },
        // `pickFolder` / `terminalStart` 用的是 `invoke`。
        invoke: (...args) => {
          current.invoked.push(args);
          return Promise.resolve(current.invokeResult);
        },
        // `onTerminalData` 用的是 `on` / `removeListener`（返回取消函数）。
        on: (...args) => { current.listeners.push(args); },
        removeListener: (...args) => {
          current.listeners = current.listeners.filter(
            (a) => !(a[0] === args[0] && a[1] === args[1]));
        },
      },
    };
  }
  return origLoad.apply(this, arguments);
};

let pass = 0;
const failed = [];
function check(label, ok, note = "") {
  if (ok) { pass++; console.log("  [ok] " + label); return; }
  failed.push(label + (note ? " -- " + note : ""));
  console.log("  [!!] " + label + (note ? "  -- " + note : ""));
}

/** 跑一个场景，返回那个被捕获的桥（顺带把"跑不起来"记成失败）。 */
function runScenario(sc) {
  current = { webUtils: sc.webUtils, captured: [], sent: [],
              invoked: [], listeners: [], invokeResult: sc.invokeResult };
  delete require.cache[targetId];              // ★ 必须清：不清就还在用上一场景的桥
  try {
    require(target);
  } catch (e) {
    check("preload.cjs 跑得起来（假 electron 注入后）[" + sc.id + "]", false, String(e.message));
    return null;
  }
  return current.captured[0] || null;
}

// ── 1. 形状：白名单（任何一个场景都一样，取第一个）───────────────────
const first = runScenario(SCENARIOS[0]);
check("★ 恰好暴露了**一个**桥（不多不少）",
      (current.captured || []).length === 1, "captured=" + current.captured.length);
const bridge = first || {};
check("★ 桥的名字是 `crannia`", bridge.name === "crannia", String(bridge.name));

const keys = Object.keys(bridge.api || {});
// 白名单从 1 个长到 6 个。每加一个键都不是"顺手多开一扇门"：
//    · takeoverOverlay：接管横幅必须由渲染进程告诉主进程"现在开没开"。
//      最小白名单的判据是每个键都说得出为什么，不是"永远只有一个"。
//      新增这一格时同时补了下面那条行为检查（它只能发这一个频道）。
//    · token：壳自己生成、经 argv 注入的启动令牌（`/ping` 不再吐它）。
//      它只暴露一个字符串，不是 `process` 句柄。
//    · setThemeMode：主进程读不到渲染进程的 localStorage，而启动小窗在另一个
//      origin，没有这一格，用户手动选的主题到不了它那里。
//      它只发一个具名频道 + 那三个字符串之一。
//    · pickFolder：工作区 / 技能安装共用，点按钮才调，主进程弹系统原生
//      目录选择器（`IFileOpenDialog`）。只 invoke 一个具名频道，
//      只收标题与起始目录两个字符串。
//    · notifyTask：任务完成 / 有待回答时弹系统通知。它只发一个具名频道
//      + 三个字符串；要不要弹由主进程判（窗口聚焦与否只有那边知道）。
//    · onNotifySound：通知音效。只订阅一个具名频道、没有发送方向；
//      响不响由主进程判（通知真的弹出来了才发）。
//    · setKeepAwake：「保持运行」（防系统休眠）。`powerSaveBlocker` 只在主进程，
//      而开关的值存在服务端 —— 渲染进程读到后转给壳。只发一个具名频道 + 一个布尔。
//    · setShellLanguage：页面把生效的界面语言推给壳 —— 托盘 / 右键菜单由壳绘制，
//      页面里的 `t()` 到不了那里；改语言只重载页面、壳进程不重启，
//      不推的话托盘会一直停在启动时的语言上。只发一个具名频道 + 一个字符串。
check("★★ 白名单**恰好二十二个**：`pathForFile` + `takeoverOverlay` + `focusWindow` + `token` + `setThemeMode` + `setShellLanguage` + `pickFolder` + `copyToClipboard` + `readClipboard` + `notifyTask` + `onNotifySound` + `onShellReveal` + `isShellRevealed` + `onNewChat` + `setKeepAwake` + 终端七个（多一个键 = 多开一扇门）",
      keys.length === 22 && keys.includes("pathForFile") && keys.includes("takeoverOverlay")
      && keys.includes("focusWindow") && keys.includes("token")
      && keys.includes("setThemeMode") && keys.includes("pickFolder")
      && keys.includes("copyToClipboard") && keys.includes("readClipboard")
      && keys.includes("notifyTask")
      && keys.includes("onNotifySound") && keys.includes("onShellReveal")
      && keys.includes("isShellRevealed")
      && keys.includes("onNewChat")
      && keys.includes("setKeepAwake")
      && keys.includes("setShellLanguage")
      && keys.includes("terminalStart") && keys.includes("terminalWrite")
      && keys.includes("terminalResize") && keys.includes("terminalDetach")
      && keys.includes("terminalStop") && keys.includes("onTerminalData")
      && keys.includes("onTerminalExit"),
      JSON.stringify(keys));
check("★★ 不给裸句柄：`ipcRenderer` / `fs` / `require` 三样一个都不在",
      !keys.includes("ipcRenderer") && !keys.includes("fs") && !keys.includes("require"),
      JSON.stringify(keys));
check("★ `pathForFile` 是个函数", typeof (bridge.api || {}).pathForFile === "function", "");
check("★ `takeoverOverlay` 是个函数", typeof (bridge.api || {}).takeoverOverlay === "function", "");
if (typeof (bridge.api || {}).takeoverOverlay === "function") {
  bridge.api.takeoverOverlay(true);
  const sent = current.sent || [];
  check("★★ `takeoverOverlay(true)` 只发 `takeover:overlay` 这一个频道、且把布尔原样带过去",
        sent.length === 1 && sent[0][0] === "takeover:overlay" && sent[0][1] === true,
        JSON.stringify(sent));
  // 接管期间一轮结束，主窗拉回前台（只发一个具名频道）。
  bridge.api.focusWindow();
  check("★★ `focusWindow()` 只发 `window:focus` 这一个频道",
        sent.length === 2 && sent[1][0] === "window:focus",
        JSON.stringify(sent));
  // 主题模式：只发一个频道、值原样带过去；认不出的值也不在这里过滤
  //    （拦截在主进程那侧，白名单只保证"只发这一个频道"）。
  if (typeof bridge.api.setThemeMode === "function") {
    bridge.api.setThemeMode("dark");
    check("★★ `setThemeMode('dark')` 只发 `theme:mode` 这一个频道、且把值原样带过去",
          sent.length === 3 && sent[2][0] === "theme:mode" && sent[2][1] === "dark",
          JSON.stringify(sent));
  // 选目录（工作区 / 技能安装共用）：一个具名频道、回一个字符串（空串 = 取消）。
  if (typeof bridge.api.pickFolder === "function") {
    bridge.api.pickFolder({ title: "T", defaultPath: "D:/x" });
    const inv = current.invoked || [];
    check("★★ `pickFolder()` 只 invoke `dialog:pick-dir` 这一个频道",
          inv.length === 1 && inv[0][0] === "dialog:pick-dir",
          JSON.stringify(inv));
    check("★ 标题与起始目录原样带过去，且只收这两个字符串",
          inv.length === 1 && inv[0][1]
          && inv[0][1].title === "T" && inv[0][1].defaultPath === "D:/x",
          JSON.stringify(inv[0] || []));
  } else {
    check("★ `pickFolder` 是个函数", false, "缺失");
  }
  // 任务通知：一个具名频道 + 三个字符串（要不要弹由主进程判）。
  if (typeof bridge.api.notifyTask === "function") {
    bridge.api.notifyTask("done", "Crannia", "当前任务处理完成");
    const sent2 = current.sent || [];
    check("★★ `notifyTask()` 只发 `notify:task` 这一个频道、三个字符串原样带过去",
          sent2.length === 4 && sent2[3][0] === "notify:task"
          && sent2[3][1] && sent2[3][1].kind === "done"
          && sent2[3][1].title === "Crannia"
          && sent2[3][1].body === "当前任务处理完成",
          JSON.stringify(sent2[3] || []));
  } else {
    check("★ `notifyTask` 是个函数", false, "缺失");
  }
  // 通知音效：只订阅一个频道（要不要响由主进程判），取消函数要真能摘掉。
  if (typeof bridge.api.onNotifySound === "function") {
    let rang = 0;
    const offSound = bridge.api.onNotifySound(() => { rang += 1; });
    const ls2 = current.listeners || [];
    check("★★ `onNotifySound()` 只订阅 `notify:sound` 这一个频道",
          ls2.length === 1 && ls2[0][0] === "notify:sound",
          JSON.stringify(ls2.map((a) => a[0])));
    if (ls2.length === 1) ls2[0][1]({});
    check("★ 主进程发来信号就响一次", rang === 1, String(rang));
    if (typeof offSound === "function") offSound();
    check("★★ 取消函数真的把监听器摘掉了",
          (current.listeners || []).length === 0,
          JSON.stringify((current.listeners || []).length));
  } else {
    check("★ `onNotifySound` 是个函数", false, "缺失");
  }
  // 「保持运行」：一个具名频道 + 一个布尔（非 true 一律按关处理）。
  if (typeof bridge.api.setKeepAwake === "function") {
    bridge.api.setKeepAwake(true);
    const sent3 = current.sent || [];
    check("★★ `setKeepAwake(true)` 只发 `power:keep-awake` 这一个频道、且带布尔 `true`",
          sent3.length === 5 && sent3[4][0] === "power:keep-awake" && sent3[4][1] === true,
          JSON.stringify(sent3[4] || []));
  } else {
    check("★ `setKeepAwake` 是个函数", false, "缺失");
  }
  // 终端：四个具名动作 + 两条只读订阅（订阅都返回取消函数）。
  //   起会话与改窗口大小各带两个数：cols / rows 由 xterm 量出来后传下来。
  if (typeof bridge.api.terminalStart === "function") {
    bridge.api.terminalStart(80, 24);
    const inv = current.invoked || [];
    check("★★ `terminalStart(80,24)` 只 invoke `terminal:start` 这一个频道、带 cols/rows",
          inv.length === 2 && inv[1][0] === "terminal:start"
          && !!inv[1][1] && inv[1][1].cols === 80 && inv[1][1].rows === 24,
          JSON.stringify(inv[1] || []));
    bridge.api.terminalWrite("dir\n");
    const sent4 = current.sent || [];
    check("★★ `terminalWrite('dir\\n')` 只发 `terminal:input`、字符串原样带过去",
          sent4.length === 6 && sent4[5][0] === "terminal:input"
          && sent4[5][1] === "dir\n", JSON.stringify(sent4[5] || []));
    bridge.api.terminalResize(120, 30);
    check("★★ `terminalResize(120,30)` 只发 `terminal:resize`、带两个数",
          sent4.length === 7 && sent4[6][0] === "terminal:resize"
          && !!sent4[6][1] && sent4[6][1].cols === 120 && sent4[6][1].rows === 30,
          JSON.stringify(sent4[6] || []));
    bridge.api.terminalDetach();
    check("★★ `terminalDetach()` 只发 `terminal:detach` 这一个频道（关面板不收 shell）",
          sent4.length === 8 && sent4[7][0] === "terminal:detach",
          JSON.stringify(sent4[7] || []));
    bridge.api.terminalStop();
    check("★★ `terminalStop()` 只发 `terminal:stop` 这一个频道",
          sent4.length === 9 && sent4[8][0] === "terminal:stop",
          JSON.stringify(sent4[8] || []));
    let got = null;
    const off = bridge.api.onTerminalData((chunk) => { got = chunk; });
    const ls = current.listeners || [];
    check("★★ `onTerminalData()` 只订阅 `terminal:data` 这一个频道",
          ls.length === 1 && ls[0][0] === "terminal:data",
          JSON.stringify(ls.map((a) => a[0])));
    if (ls.length === 1) ls[0][1]({}, "hello");
    check("★★ 订阅回调拿到的是那个 chunk（原样字符串）", got === "hello", JSON.stringify(got));
    if (typeof off === "function") off();
    check("★★ 取消函数真的把监听器摘掉了（重开面板不会叠两层）",
          (current.listeners || []).length === 0,
          JSON.stringify((current.listeners || []).length));
    let exitInfo = null;
    const offExit = bridge.api.onTerminalExit((info) => { exitInfo = info; });
    const ls2 = current.listeners || [];
    check("★★ `onTerminalExit()` 只订阅 `terminal:exit` 这一个频道",
          ls2.length === 1 && ls2[0][0] === "terminal:exit",
          JSON.stringify(ls2.map((a) => a[0])));
    if (ls2.length === 1) ls2[0][1]({}, { code: 3 });
    check("★★ 退出回调拿到那个对象（壳退出与宿主崩溃分得开）",
          !!exitInfo && exitInfo.code === 3, JSON.stringify(exitInfo));
    if (typeof offExit === "function") offExit();
    check("★★ 退出订阅的取消函数同样摘得干净",
          (current.listeners || []).length === 0,
          JSON.stringify((current.listeners || []).length));
    // 主窗第一次 show 的信号（骨架屏的计时起点）—— 同样只订阅一个具名频道。
    let revealed = 0;
    const offReveal = bridge.api.onShellReveal(() => { revealed += 1; });
    const ls3 = current.listeners || [];
    check("★★ `onShellReveal()` 只订阅 `shell:reveal` 这一个频道",
          ls3.length === 1 && ls3[0][0] === "shell:reveal",
          JSON.stringify(ls3.map((a) => a[0])));
    if (ls3.length === 1) ls3[0][1]({});
    check("★★ 主进程发来信号就响一次", revealed === 1, JSON.stringify(revealed));
    if (typeof offReveal === "function") offReveal();
    check("★★ 取消函数真的把监听器摘掉了",
          (current.listeners || []).length === 0,
          JSON.stringify((current.listeners || []).length));
    //: 整页重载（换语言 / 刷新）后问"窗口显示了吗" —— 只 invoke 一个具名频道。
    const beforeInvoked = (current.invoked || []).length;
    const revealedPromise = bridge.api.isShellRevealed();
    const invokedNow = current.invoked || [];
    check("★★ `isShellRevealed()` 只 invoke `shell:is-revealed` 这一个频道",
          invokedNow.length === beforeInvoked + 1
          && invokedNow[invokedNow.length - 1][0] === "shell:is-revealed",
          JSON.stringify(invokedNow.slice(-1)));
    check("★★ 它回的是 Promise（invoke，不是 send）",
          !!revealedPromise && typeof revealedPromise.then === "function",
          typeof revealedPromise);
  } else {
    check("★ `terminalStart` 是个函数", false, "缺失");
  }
  } else {
    check("★ `setThemeMode` 是个函数", false, "缺失");
  }
}

// 托盘右键「新建对话」—— 只订阅一个具名频道，取消函数要摘干净。
if (typeof bridge.api.onNewChat === "function") {
  let chats = 0;
  const offNew = bridge.api.onNewChat(() => { chats += 1; });
  const lsNew = current.listeners || [];
  check("★★ `onNewChat()` 只订阅 `shell:new-chat` 这一个频道",
        lsNew.length === 1 && lsNew[0][0] === "shell:new-chat",
        JSON.stringify(lsNew.map((a) => a[0])));
  if (lsNew.length === 1) lsNew[0][1]({});
  check("★★ 主进程发来新建对话信号就响一次", chats === 1, JSON.stringify(chats));
  if (typeof offNew === "function") offNew();
  check("★★ 新建对话订阅的取消函数真的把监听器摘掉了",
        (current.listeners || []).length === 0,
        JSON.stringify((current.listeners || []).length));
} else {
  check("★ `onNewChat` 是个函数", false, "缺失");
}

// 2. 行为：五个场景，逐条对
//   这一节是 fail-closed 那一半的全部依据 —— 抛与不抛是判据，不是实现细节。
for (const sc of SCENARIOS) {
  const b = runScenario(sc);
  const fn = b && b.api && b.api.pathForFile;
  if (typeof fn !== "function") {
    check("[" + sc.id + "] 拿得到 pathForFile", false, "not a function");
    continue;
  }
  let got;
  let threw = null;
  try {
    got = fn({ name: "a.txt" });
  } catch (e) {
    threw = e;
  }
  if (sc.want === "throw") {
    check("★ [" + sc.id + "] " + sc.why + " -> **抛错**（fail-closed，不是「可用但为空」）",
          threw !== null,
          "没抛，返回了 " + JSON.stringify(got));
    // 抛出来的话要说得出为什么，而且要能分出是哪一档（见 `SCENARIOS` 上面那段）。
    check("  ★ [" + sc.id + "] 抛的是**这一档**那句（含「" + sc.wantMsg + "」）",
          threw !== null && String(threw.message).includes(sc.wantMsg),
          threw ? String(threw.message) : "没抛");
  } else if (sc.want === "undefined") {
    check("★ [" + sc.id + "] " + sc.why + " -> 返回 `undefined`（**调用方该降级的那一支**）",
          threw === null && got === undefined,
          threw ? ("threw: " + threw.message) : JSON.stringify(got));
  } else {
    check("★ [" + sc.id + "] " + sc.why + " -> 原样给出那条路径",
          threw === null && got === sc.want,
          threw ? ("threw: " + threw.message) : JSON.stringify(got));
  }
}

// 3. 负对照：判据自己也得会红（拿"桥被拒"那一档单独再钉一遍）
//   判据同 `preload.cjs` 抬头：桥没装 与 文件没路径 不许同形。
{
  const sc = { id: "neg_control", webUtils: undefined };
  const b = runScenario(sc);
  const fn = b && b.api && b.api.pathForFile;
  let got;
  let threw = null;
  try { got = fn({}); } catch (e) { threw = e; }
  check("★★ 负对照：桥被拒时**不许**返回 `undefined`（那正是「可用但为空」那个形状）",
        threw !== null, "返回了 " + JSON.stringify(got));
  // 而且必须是 ① 那一句，不是被 ② 的 catch 顺手接住的那种"也算抛"。
  check("★★ 负对照：它抛的是 ① 那句（含「不可用」）—— 不许被 ② 顶替",
        threw !== null && String(threw.message).includes("不可用"),
        threw ? String(threw.message) : "没抛");
}

console.log("%d tests: %d passed, %d failed", pass + failed.length, pass, failed.length);
process.exit(failed.length ? 1 : 0);
