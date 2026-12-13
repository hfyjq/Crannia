const { app, BrowserWindow, Menu, Tray, shell, ipcMain, protocol, dialog, screen, net, nativeTheme, clipboard, Notification, powerSaveBlocker, session, utilityProcess } = require("electron");
const { spawn } = require("node:child_process");
const http = require("node:http");
const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
// 后端子进程的生命周期。不 import electron ——
// 只接收"像 child 的对象"与"能查状态的函数"，因此可以在真实子进程上单独测试。
const life = require("./backend-lifecycle.cjs");
// 本机回环的「渲染截图」端点（纯 Node；渲染那半在本文件里注入）。
const { createRenderServer } = require("./render-server.cjs");
// 预览会话表（纯 Node；窗口那半在本文件里注入）。
const { createPreviewSessions, navigationAllowed } = require("./preview-sessions.cjs");
// 壳自带的静态投递 + 到后端的请求转发。不 import electron ——
// 因此可以用纯 Node 单独运行与测试。
const { serveWebDocument, forwardWebRequest } = require("./web-document.cjs");
// IPC 属主校验。不 import electron —— 只接收鸭子类型的 event / win，
// 因此可以用纯 Node 加假对象单独运行与测试。
const guard = require("./ipc-guard.cjs");
// 「渲染进程没了」时在窗口里出声的文案与判据。不 import electron ——
// 文案与判定逻辑可以由纯 Node 测试直接钉住。
const gone = require("./renderer-gone.cjs");
// 换装脚本的生成与安装目录判据。不 import electron —— 纯函数，node 直接测。
// 现场：路径含空格时 `$Dir` 被截断，装到了盘根，还触发 NSIS 按路径前缀误杀。
const updateApply = require("./update-apply.cjs");
// 版本化 payload 的指针（`resources/current.json`）。不 import electron ——
// 纯 Node，`tests/test_payload_pointer.py` 用真 node 直接跑。
const payloadPointer = require("./payload-pointer.cjs");
// 主窗几何（首次展开按比例算 / 恢复上次尺寸 / 夹进工作区）。
// 不 import electron —— 纯函数，`tests/test_window_geometry.py` 用真 node 直接跑。
const geometry = require("./window-geometry.cjs");
// 界面语言码 → Chromium 的 `--lang` 与托盘/右键菜单那一族。不 import electron
// —— `tests/test_shell_language.py` 用真 node 逐条跑（映射错只会表现为
// "界面某一处还是中文"，没有异常可抓）。
const shellLang = require("./shell-lang.cjs");

//: 图标按平台选格式：Windows 读 `.ico`，Linux/macOS 读 `.png`
//:   （Electron 在非 Windows 上不保证解码 `.ico`；托盘在 Linux 上尤其只认 PNG）。
//:   两张图都在 asar 根（`electron-builder` 的 `SHELL_FILES` 同时白名单了它们）。
const APP_ICON = path.join(__dirname, "../../" +
  (process.platform === "win32" ? "crannia.ico" : "crannia.png"));

//: Windows 上 `new Notification` 的前置：没有 AppUserModelID 时通知要么不显示，
//:   要么显示成 `electron.app.Electron`，点开还可能起第二个实例。
//:   值必须与 `electron-builder.config.mjs` 的 `appId` 逐字相同 ——
//:   读者 `tests/test_desktop_notify.py` 按字面量对账这两处。
app.setAppUserModelId("com.crannia.desktop");

let mainWindow; let tray; let quitting = false; let backend;
//: 小窗的延后计时器（见 `SPLASH_SHOW_DELAY_MS`）。退出/失败时要能取消。
let splashTimer = null;
//: 托盘「重启」的确认框正在问 —— 连点两下不叠两个框（同 `quitAsking` 那条）。
let restartAsking = false;
let backendStopped = false;  // 子进程收过尾了（`will-quit` 只许走一次）
let quitChecked = false;     // "现在退会打断什么"问过了（`before-quit` 只许走一次）
let quitAsking = false;      // 那个确认框正开着（再按一次「退出」= 直接走）
//: 「我们 spawn 的那个后端」答应过 —— 判据是带令牌的 `/api/status` 回 200，
//:   不是 `/ping` 回 200（那个不验令牌，端口上坐着别人时也会答应）。
let backendReady = false;
let splash = null;          // 启动小窗
let splashState = null;     // 已经决定过的状态（见 `tellSplash` 的竞态说明）
//: 主窗可见的两个条件，谁先到谁先记下（见 `revealMainWindow`）。
//:   `mainPainted`  = 主窗画出了第一帧（`ready-to-show`）
//:   `frameworkReady` = 后端那边 `framework_running: true`
let mainPainted = false;
let frameworkReady = false;
let startupFailed = false;  // 已经报过错，别让后面的路径再动小窗
//: 启动令牌由壳自己生成（`/ping` 会把令牌明文回给任何本机进程，
//: 这条路不走）。两条去向：
//:   ① 环境变量 `CRANNIA_LAUNCH_TOKEN` → 后端起服务时就用它（`web/server.py`）；
//:   ② `additionalArguments` → 渲染进程（`preload.cjs` 暴露成 `window.crannia.token`）
//:      → `api.js` 的 `ensureToken()` 直接用它，不再去 `/ping` 取。
let _token = crypto.randomBytes(24).toString("base64url");
//: `render-process-gone` 的「这个框已经说过了」名单 —— 键是 `reason:exitCode`。
//:   同一种故障连续出现时（例如 `launch-failed` / `exitCode 18` 重复两次），
//:   弹两次是噪声，不是信息。
//:   只压对话框；终端那行 `[<tag> gone]` 一个字都不压 —— 它是原始读数，
//:   而「发生了几次」本身就是要看得见的事实。
const _goneNoticed = new Set();
//: 端口与地址可改：启动时若接入的是已有后端（见 `attachExistingBackend`），
//:   这两格要换成端点文件里那个 —— 所以是 `let`，不是 `const`。
let API_PORT = Number(process.env.CRANNIA_API_PORT || 5000);
let API_BASE = `http://127.0.0.1:${API_PORT}`;

// 协议层

//: 壳自己的协议名。只能由小写字母 / 数字 / `+` / `-` / `.` 组成（没有下划线）。
//: 它是唯一的字面量，没有别处推导它；改应用名时要连这一行一起改。
const SCHEME = "crannia-app";

//: 必须在 `app.ready` 之前调、且只能调一次（判据：Electron 的
//:   `registerSchemesAsPrivileged` 只认"ready 之前"这一个时间窗，窗口过了就直接抛）。
//:   所以它在模块顶层，不在任何 `then` 里。
//:
//: 六个权限各管什么：
//:   · `standard` —— 按 RFC 3986 那样解析（像 http）。不开它：相对 URL
//:     （`./assets/index.js`）解析不了 · web storage 全废（localStorage /
//:     sessionStorage / IndexedDB / cookie），要替代 http 就必须开。
//:   · `secure` —— 按 https 待遇（安全上下文）
//:   · `supportFetchAPI` —— 页内 `fetch()` 打不了这个 scheme
//:   · `corsEnabled` —— 不开 CORS
//:   · `stream` —— `<video>`/`<audio>` 默认按缓冲处理；SSE 也吃它
//:   · `codeCache` —— V8 code cache（只在 `standard` 也开时才有效）
protocol.registerSchemesAsPrivileged([{
  scheme: SCHEME,
  privileges: {
    standard: true,
    secure: true,
    supportFetchAPI: true,
    corsEnabled: true,
    stream: true,
    codeCache: true,
  },
}]);

//: 哪些路径算「前端 dist 自己的」，由壳端上来，不转发。
//: 这张清单是壳自己的决定，不是"文件系统里恰好有什么"——
//: 往里多加一条，就等于把某个本该走后端的路径从后端手里抢走
//: （症状：那个接口永远 404，而壳这边一切正常）。
const _APP_OWNED = new Set(["/", "/index.html", "/favicon.svg", "/manifest.webmanifest"]);

function isAppOwnedPath(pathname) {
  return _APP_OWNED.has(pathname) || pathname.startsWith("/assets/");
}

/** 前端产物的根目录。两处必须对得上 `electron-builder.config.mjs`：
 *
 *  安装版 = `resources/app/ui` —— 与 Python 代码同一个 `app` 目录，
 *    所以代码包整棵换 `app` 的时候 UI 跟着换（2026-11-29 起 UI 不再进 asar；
 *    理由：`shell_sig` 拿 asar 算，UI 在 asar 里就每版都让"只改界面"退成全量）。
 *  开发树 = `apps/desktop/dist`（`npm run build` 的输出，`electron .` 读它）。
 *
 *  判据用"文件在不在"，不是 `app.isPackaged` —— 开发时 Electron 的
 *  `process.resourcesPath` 指向它自己的目录，那里当然没有 `app/ui`；
 *  用 `app.isPackaged` 也能分，但"装好的包里真有那份 UI"是更强的判据。
 */
function uiRoot() {
  //: UI 在代码根里（`resources/app/ui` 或 `payload/<版本>/app/ui`）——
  //:   跟着 `backendRoot()` 走，代码包换版本时 UI 自动跟着换。
  try {
    const packed = path.join(backendRoot(), "ui");
    if (fs.existsSync(path.join(packed, "index.html"))) return packed;
  } catch (_) { /* 普通 node 下 `backendRoot()` 可能不可用 —— 退回开发树 */ }
  return path.join(__dirname, "dist");
}

/** 两个 hostname 的分工。
 *
 *     crannia-app://shell/*   → 壳自己的页面（启动小窗）—— 永不经过后端
 *     crannia-app://overlay/* → 接管期间的顶层横幅 —— 同样永不经过后端
 *     crannia-app://app/*     → ① 前端 dist（`/` · `/index.html` · `/assets/*`…）
 *                                ② 其余一切转发给后端
 *     crannia-app://<其他>    → 404
 *
 *  为什么自己注册一个协议，而不是继续用 `file://`：
 *    `file://` 的 origin 是 `null`，而应用的令牌走 `X-Crannia-Token` 头
 *    （后端没有、也不该有 CORS），从 `file://` 打 `http://127.0.0.1:5000`
 *    是一次跨源请求，浏览器按同源策略拦掉。
 *    自定义协议把「页面」与「它的 `fetch` / `EventSource`」放进同一个 origin
 *，无端口、无 CORS、无 cookie 域问题。
 *    同时整类消除 `file://` 下的相对路径问题：那个 scheme 下
 *    `/x` 与 `./x` 都解析得对。
 */
function handleProtocolRequest(request) {
  const url = new URL(request.url);
  if (url.hostname === "shell") return serveWebDocument(request, __dirname);
  // 接管横幅是壳自己的页面（同样的 `__dirname`，同样的"不经后端"）。
  if (url.hostname === "overlay") return serveWebDocument(request, __dirname);
  if (url.hostname === "app") {
    if (isAppOwnedPath(url.pathname)) return serveWebDocument(request, uiRoot());
    // 后端还没起来，503，不是 404。
    //    404 说的是"这个地址不存在"—— 那是一句假话，它会把排查推到
    //    "路径写错了"那个方向；503 说的是"我现在没法伺候你"，而那正是此刻的事实。
    if (!backendReady) return new Response(null, { status: 503 });
    // 必须传 `net.fetch`，不能用全局 `fetch`。
    //    全局 fetch 是 Node 的 undici，`headersTimeout` 写死 300 秒；
    //    而 `/api/chat` / `/api/approval` 是同步阻塞的（agent 跑完才回包）——
    //    一次 384 秒的请求会在第 303.4 秒被掐断，绿横幅消失、`busy` 打回 false，
    //    而 SSE 照常推送。
    //    `net.fetch` 走 Chromium 网络栈，没有那条上限（流式请求体与 SSE 都正常）。
    return forwardWebRequest(request, API_BASE, `${SCHEME}://app`,
                             (input, init) => net.fetch(input, init));
  }
  return new Response(null, { status: 404 });
}

//: 后端子进程的有界诊断缓冲（64KB，留尾部）。
const backendDiag = life.createDiagnostics();

//: 小窗的尺寸不再写死：它跟主窗用同一个来路（`resolveWindowGeometry`），
//: 经查询串 `?w=&h=` 交给页面，页面把 `--win-w` / `--win-h` 设成它。
//: 页面自己仍留 600×600 的默认值 —— 那是给浏览器直接打开预览用的，
//: 壳里永远带参数（读者 `tests/test_splash_layout.py` 量的是"页面听参数"）。
//: 点图标到小窗出现之间的那段（毫秒）—— 托盘先立出来，让"已经启动"先可见；
//: 小窗晚这一步再开（0.5 s 的观感取自同类桌面端，2026-12-10 用户点做的）。
const SPLASH_SHOW_DELAY_MS = 500;
//: 圆角半径（与 CSS 的 `border-radius` 同一个数）。
//:   Windows 上还会按它把窗口本身裁成圆角（`setShape`）——
//:   判据：透明合成在远控/部分显卡驱动下会渲染成白底，那时 CSS 圆角
//:   叠在同色底上"看不见"（2026-11-28 真机反馈）。
const SPLASH_RADIUS = 32;

/** 圆角矩形的窗口区域（`setShape` 只吃 rect 列表，所以按行铺）。
 *
 *  每个像素行一个 rect，四角按圆方程收边；中间一次铺满。
 *  半径夹在短边一半以内 —— 超了会算出负数宽度（症状是窗口整块消失）。
 */
function roundedShapeRects(w, h, r) {
  const rects = [];
  const radius = Math.max(0, Math.min(Math.floor(r), Math.floor(Math.min(w, h) / 2)));
  for (let y = 0; y < radius; y++) {
    const dy = radius - y - 0.5;
    const dx = Math.round(radius - Math.sqrt(Math.max(0, radius * radius - dy * dy)));
    rects.push({ x: dx, y, width: w - 2 * dx, height: 1 });
  }
  rects.push({ x: 0, y: radius, width: w, height: h - 2 * radius });
  for (let y = 0; y < radius; y++) {
    const dy = radius - y - 0.5;
    const dx = Math.round(radius - Math.sqrt(Math.max(0, radius * radius - dy * dy)));
    rects.push({ x: dx, y: h - 1 - y, width: w - 2 * dx, height: 1 });
  }
  return rects;
}

if (!app.requestSingleInstanceLock()) app.quit();
else {
  //: 主窗在框架就绪之前只是一扇藏着的窗口（见 `revealMainWindow`）——
  //:   这时候把它 `show()` 出来会露出半初始化的界面。没就绪就让小窗继续顶着。
  app.on("second-instance", () => {
    if (!frameworkReady) return;
    revealMainWindow();
    if (mainWindow) mainWindow.focus();
  });
  app.whenReady().then(async () => {
    // 收掉 Electron 的默认应用菜单（File / Edit / View / Window）。
    //   它只有英文、且不在 `t()` 体系里 —— 中文 / 法文界面下会突兀地留一条
    //     英文菜单（真机现场）。这种形态的桌面应用本来也不该有这条菜单。
    //   macOS 例外：没有应用菜单连 Cmd+C/V 都受影响，那里保留默认。
    if (process.platform !== "darwin") Menu.setApplicationMenu(null);
    // 第一件事就把协议接上：下面 `openSplash()` 里那个 `loadURL` 立刻就要用它，
    //    晚一行就是"小窗打不开"，而那时终端里只有一句 `ERR_UNKNOWN_URL_SCHEME`。
    protocol.handle(SCHEME, handleProtocolRequest);
    // 在开小窗之前把用户上次选的主题装回去 —— 小窗比主窗先开，
    //    它是靠 `prefers-color-scheme` 判深浅的，而那个值由 `themeSource` 定。
    try {
      nativeTheme.themeSource = loadThemeMode();
    } catch (err) {
      console.warn(`[theme] 读取上次的主题失败：${err && err.message ? err.message : err}`);
    }
    // 小窗延后 0.5 秒出现（同类桌面端的观感）：总时长不变，小窗少占一段。
    //    托盘不抢跑 —— 它仍在框架就绪之后（`createTray()` 原位），
    //    这 0.5 秒里屏幕上什么都没有，只有系统的"正在启动"。
    //    守卫：这 0.5 秒里主窗可能已经进门（热启动 / 接上已有后端）——
    //      那时绝不能再补开一扇小窗，否则会在真界面上面盖一下。
    splashTimer = setTimeout(() => {
      splashTimer = null;
      if (quitting) return;
      if (mainWindow && !mainWindow.isDestroyed() && mainWindow.isVisible()) return;
      openSplash();
    }, SPLASH_SHOW_DELAY_MS);
    // 再等后端 —— 顺序是这一句的全部意义。
    //    若先 `await startBackend()` 再 `createWindow()`，从点图标到后端起来
    //    这段时间屏幕上什么都没有（窗口压根没建），用户看到的只是"干等"。
    //: 上一次下好的更新：先处理、后起后端（那些文件正被后端占着）。
    //:   只在安装版里做 —— 开发树没有安装目录，装安装包没有意义。
    //:   优先级：代码包（几 MB，换目录）> 全量安装包。
    if (app.isPackaged) {
      recoverInterruptedSwap();
      const cp = codePackMarker();
      if (cp) {
        _codePackApplied = applyCodePack(cp);
      } else {
        const pend = pendingUpdate();
        //: 只有"确实要把自己退掉去装"才中断启动；判据不安全 / 次数到顶时
        //:   它返回 false，我们照常起后端（用户还能手动装）。
        if (pend && applyPendingUpdate(pend)) return;
      }
    }
    //: 渲染端点必须在 `startBackend()` 之前起来 —— 它的地址与令牌要随 env
    //:   进后端进程（`render_html` 工具那条通道）。起不来不影响启动：
    //:   工具会如实说"只在桌面版可用"。
    await startRenderServer();
    try {
      //: 一个数据根只许一个后端：先看端点文件，活着就接上，不 spawn。
      //:   TUI 先起、GUI 后开是正常形态（两套安装共享数据与服务）；版本不一致时这里抛错。
      if (!(await attachExistingBackend())) {
        await startBackend();
      }
      //: 主窗在这里就建起来（`show:false`，用户还看不见）。
      //:   后端 HTTP 已经认了令牌，页面能加载了，所以渲染进程加载 React 的那几百毫秒
      //:   与后端初始化框架并行掉。窗口一直藏着，进门的判据仍是
      //:   `framework_running`（见 `revealMainWindow`）—— 这里买的只是"到时候
      //:   第一帧已经画好"，不是"提前把半初始化的界面给人看"。
      createWindow();
      await startFramework();
      //: 代码包换上去之后要等"后端真的起来了"才算成功 —— 失败那一支回滚。
      if (_codePackApplied) { finalizeCodePack(_codePackApplied); _codePackApplied = null; }
    } catch (err) {
      //: 刚换上的代码包起不来就反向 rename 回滚，再试一次。
      //:   回滚不了才走 `recoverOrExplain`（它负责把原因报在小窗里）。
      if (_codePackApplied && rollbackCodePack(_codePackApplied)) {
        _codePackApplied = null;
        try {
          await startBackend();
          await startFramework();
        } catch (retryErr) {
          // 回滚之后那一次也起不来 -> 走同一套分层报错。
          if (!(await recoverOrExplain(retryErr))) { discardMainWindow(); return; }
        }
      } else if (!(await recoverOrExplain(err))) { discardMainWindow(); return; }
    }
    //: 救回来那条路可能压根没走到上面那次 `createWindow()`（它排在后端起来之后，
    //:   而后端那次可能当场抛了），这里补一次，函数本身幂等。
    createWindow();
    //: 后端全部就绪 = 让用户进门。不等小窗的动画/台词：它们放没放完是观感，
    //:   不是用户能不能开始干活的判据。主窗若还在画第一帧，`mainPainted` 到达时
    //:   由 `revealMainWindow` 把门打开。
    frameworkReady = true;
    revealMainWindow();
    //: 托盘依旧是"框架就绪之后"才出 —— 与启动顺序无关，是用户 2026-12-10 定的：
    //:   它代表"已经可以用了"，不是"进程起来了"。
    createTray();
    //: 同一个理由（主窗可能已经建好、但框架还没就绪）：走 `revealMainWindow`。
    app.on("activate", () => revealMainWindow());
  });
}

// 启动小窗

/** 把渲染进程的话接到终端。
 *
 *  白屏最难查的地方就是它什么都不说（React 一崩就整棵树卸载）。
 *  这三条把三类死法都接到 stdout：
 *    · `console-message`     —— 页面里的报错、`console.error` 全走这里
 *    · `preload-error`       —— preload 自己炸了
 *    · `render-process-gone` —— 整个渲染进程没了（比页面崩更狠的一档）
 *  `console-message` 的签名在 Electron 新旧版本之间变过（新的是 details 对象）
 *，两种都接，别假定一种。
 *  小窗同样要接这三条：小窗一旦出故障（动画停止、状态文字不再推进），
 *    那是只有渲染进程才知道的事；漏接就一个字都到不了终端，只能靠猜。
 *    仪表漏装的那一格，正是出事的那一格。
 */
/** 渲染进程没了的时候，在窗口里说人话。
 *
 *  为什么用原生对话框，而不是往页面里灌一段最小 HTML ——
 *  这一条是关键取舍：`launch-failed` 的判据就是「渲染进程压根没启动起来」
 *  （见 `renderer-gone.cjs` 抬头），也就是说页面没有可渲染的地方，那正是它没起来的原因。
 *  往 `webContents` 里 `loadURL` 一段 HTML 是在赌"这一次能起来"；赌输了它会
 *  再发一次 `render-process-gone`，「报错」变成「无限报错」，而那比白屏更难查。
 *  `dialog` 由浏览器进程画，不经过渲染进程，它恰恰是这一档还能用的那件工具。
 *
 *  去重按 `reason:exitCode`（进程级，不是每个窗口一份）—— 逐字相同的两条读数
 *  应当只让用户看到一个框。终端那行不去重（见 `_goneNoticed`）。
 *
 *  @param {object} win      出事的那个 BrowserWindow（可能已经没了）。
 *  @param {unknown} details Electron 给的 `details`（可能是 `undefined`）。
 *  @param {string} tag      日志前缀（`renderer` / `splash`）。
 *  @returns {Promise<unknown>|null} 没弹（窗口没了 / 说过了 / 对话子系统坏了）时 `null`。
 */
function showRendererGoneNotice(win, details, tag) {
  const d = (details && typeof details === "object") ? details : {};
  // 窗口已经没了，只留终端那行：框没有意义，而且此刻 `setTitle` 会抛。
  if (!win || win.isDestroyed()) return null;
  const key = String(d.reason) + ":" + String(d.exitCode);
  if (_goneNoticed.has(key)) return null;
  _goneNoticed.add(key);

  // 窗口标题也是「界面在说话」的一部分：默认的 `Electron` 标题
  //   —— 一个白框配一个不说明任何事的标题，等于界面在说谎。
  //   只许吞掉自己的异常：这一段跑在一条已经出事的路上。
  let notice;
  try {
    notice = gone.noticeText(d, shellLanguage || readInterfaceLanguage());
    win.setTitle(notice.title);
  } catch (err) {
    console.error(`[${tag} gone] 准备那句话时出错：${err && err.message ? err.message : err}`);
    return null;
  }

  try {
    // 刻意不挂父窗口（`dialog.showMessageBox(win, opts)` 那个重载）：
    //   主窗此刻很可能还没 `show()` —— 它的 `ready-to-show` 永远不会来了
    //   （渲染进程没起来），而挂在一个隐藏窗口上的模态框会跟着一起看不见
    //   所以那就是「加了报错、用户还是看不到」，正是要避免的形状。
    return dialog.showMessageBox({
      type: "error", buttons: [dialogText().ok], defaultId: 0,
      title: notice.title, message: notice.message, detail: notice.detail,
    });
  } catch (err) {
    // 对话子系统本身坏了（无显示环境…），照旧出声：上面终端那行就是全部读数。
    console.error(`[${tag} gone] 弹框失败（${err && err.message ? err.message : err}）`
      + " —— 终端里那行就是全部读数");
    return null;
  }
}

/** 渲染进程崩溃后的自动恢复页。
 *
 *  ## 为什么不是"在原页面上加个遮罩"
 *
 *  `render-process-gone` 意味着渲染进程已经死了 —— 页面没了，画不出任何东西。
 *  所以先 `loadURL` 一张内联恢复页（它会重建渲染进程），3 秒后再 `loadURL`
 *  回原来那个地址。倒计时写在恢复页自己的 JS 里，因为跑它的已经是新进程。
 *
 *  ## 为什么 `launch-failed` 不走这条路
 *
 *  `launch-failed` = 渲染进程压根没启动（官方逐字 *"Process never
 *  successfully launched"*）。环境不让它起来，重载一次结果一样 ——
 *  在它上面赌只是把白屏延长 3 秒。那一类仍旧走 `showRendererGoneNotice`。
 */
function _recoverPageHtml(reasonText, seconds) {
  const esc = (s) => String(s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;")
    .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  return "<!doctype html><meta charset=\"utf-8\"><title>"
    + esc(tr("正在恢复", "Recovering"))
    + "</title><style>"
    + "html,body{height:100%;margin:0;background:#1f1f23;color:#e8e8ea;"
    + "font:14px/1.6 -apple-system,'Segoe UI','Microsoft YaHei',sans-serif;"
    + "display:flex;align-items:center;justify-content:center}"
    + ".box{max-width:560px;text-align:center;padding:24px}"
    + "h1{font-size:16px;font-weight:600;margin:0 0 4px}"
    + "#cd{font-size:30px;font-variant-numeric:tabular-nums;margin:18px 0;color:#f0c040}"
    + "pre{text-align:left;white-space:pre-wrap;word-break:break-all;background:#2a2a30;"
    + "border-radius:6px;padding:10px;font-size:12px;color:#b9b9c0;max-height:180px;overflow:auto}"
    + "</style><div class=\"box\">"
    + "<h1>" + esc(tr("#01 渲染组件异常，需要重新启动。",
                      "#01 Renderer component failed; a restart is needed.")) + "</h1>"
    + "<h1>" + esc(tr("我们正在尝试解决，请稍后",
                      "We are trying to fix it, please wait")) + "</h1>"
    + "<div id=\"cd\">" + seconds + "</div>"
    + "<pre>" + esc(reasonText) + "</pre></div>"
    + "<script>let n=" + seconds + ";var el=document.getElementById('cd');"
    + "var t=setInterval(function(){n=Math.max(0,n-1);el.textContent=n;"
    + "if(!n){clearInterval(t);}},1000);</script>";
}

/** 崩了先自恢复一次，第二次才叫人。
 *
 *  上限是判据不是洁癖：可复现的崩溃（某个页面一渲染就崩）如果每次都自动
 *  reload，用户看到的是窗口一直闪，比白屏还难查。所以第一次自动，
 *  第二次退回 `showRendererGoneNotice`（那里有 `_goneNoticed` 去重）。
 *
 *  @returns 恢复页能不能装上 —— 装不上时调用方仍只管终端那行。
 */
function recoverRenderer(win, details, tag, lastGoodUrl, used) {
  if (!win || win.isDestroyed()) return false;
  const d = (details && typeof details === "object") ? details : {};
  if (d.reason === "launch-failed") return false;   // 见上面那段：重载没用
  if (used.n >= 1) return false;                    // 已经自动过一次
  const back = String(lastGoodUrl || "");
  if (!back) return false;                          // 不知道回哪，别赌

  used.n += 1;
  const reasonText = "reason=" + String(d.reason) + "  exitCode=" + String(d.exitCode);
  try {
    win.loadURL("data:text/html;charset=utf-8," + encodeURIComponent(_recoverPageHtml(reasonText, 3)));
  } catch (err) {
    console.error(`[${tag} gone] 恢复页装不上：${err && err.message ? err.message : err}`);
    return false;
  }
  setTimeout(() => {
    try { if (!win.isDestroyed()) win.loadURL(back); } catch (err) {
      console.error(`[${tag} gone] 回不到原地址：${err && err.message ? err.message : err}`);
    }
  }, 3000);
  return true;
}

function bridgeRenderer(win, tag) {
  //: 这个窗口上一次真的加载成功的地址。崩溃后要靠它回去 ——
  //:   `render-process-gone` 那一刻 `getURL()` 可能已经拿不到了。
  //:   恢复页自己也是 `data:`，不能让它把这格覆盖掉。
  let lastGoodUrl = "";
  const recoverUsed = { n: 0 };

  win.webContents.on("console-message", (...args) => {
    const d = args.find((a) => a && typeof a === "object" && "message" in a);
    const msg = d ? d.message : args[2];
    if (msg) console.log(`[${tag}] ${msg}`);
  });
  win.webContents.on("preload-error", (_e, file, err) => {
    console.error(`[${tag} preload] ${file}\n${err && err.stack ? err.stack : err}`);
  });
  // 记"上一次真的加载成功"的地址 —— 崩溃那一刻 `getURL()` 可能已经拿不到。
  //   恢复页自己是 `data:`，不许它把这格覆盖掉。
  win.webContents.on("did-finish-load", () => {
    try {
      const u = win.webContents.getURL();
      if (u && !u.startsWith("data:")) lastGoodUrl = u;
    } catch (err) {
      // 记不住就记不住：恢复时那条路会自己退回"别赌"。
    }
  });
  win.webContents.on("render-process-gone", (_e, details) => {
    // `launch-failed` 这一类的读数：`{"reason":"launch-failed","exitCode":18}`
    //   —— 现象是白屏。
    //   读这行时的判据：`launch-failed` = 渲染进程压根没启动起来
    //   （官方文档逐字 *"Process never successfully launched"*，而且此时
    //   `exitCode` 不是进程退出码、是平台侧的"启动失败"码）。
    //   所以页面、JS、任何前端代码都还没轮到被执行，它不是页面 bug，
    //     去改 `App.jsx` / `dist/` 是白费功夫。
    //   已观察到的疑凶是内核级反作弊驱动（只有一个样本，尚未排除替代解释）；
    //   排查顺序：先查近期运行过的反作弊游戏，再查 Windows 更新与核心隔离 / VBS，
    //   最后换时间点重试。
    //
    // 顺序承重：先落终端、再弹框。反过来的话，弹框自己抛异常时
    //   终端里一行读数都不会有，又回到"白屏 + 什么都不说"。
    console.error(`[${tag} gone] ${JSON.stringify(details)}`);
    // 先试着自恢复（只对可重试的那一类）；赌不了才弹框。
    // 顺序承重：终端那行在 `recoverRenderer` 之前 —— 它自己抛异常时
    //   至少还有一行读数（同白屏那条判据：白屏也要有声）。
    if (!recoverRenderer(win, details, tag, lastGoodUrl, recoverUsed)) {
      // 白屏也要在窗口里出声：只留终端一行时，用户看到的仍是一片白。
      showRendererGoneNotice(win, details, tag);
    }
  });
}

// 启动小窗的随机句

/** 后端那一套源码（`core/` `bus/` `web/` …）的根目录。
 *
 *  打包之后 `__dirname` 在 asar 里面
 *    `path.resolve(__dirname, "../..")` 算出来是个不存在的路径，
 *    而 `spawn(..., { cwd:不存在 })` 会当场抛（不是"起不来"，是抛）。
 *，打包时取 `process.resourcesPath/app` —— `electron-builder.config.mjs` 的
 *    `extraResources` 把 Python 那套放在那儿，asar 之外
 *    （解释器读不了 asar：它不是一个真目录）。
 *  两处必须对上：这一行与那份配置里的 `{ from: ROOT, to:"app" }`。
 *    `tests/test_desktop_package.py` 钉着它们。
 */
function backendRoot() {
  if (!app.isPackaged) return path.resolve(__dirname, "../..");
  //: 指针优先（`resources/current.json` -> `payload/<版本>/app`）；
  //:   还没有指针（老安装，或者迁移在下面失败）就退回 `resources/app`。
  return payloadPointer.appRoot(process.resourcesPath)
    || path.join(process.resourcesPath, "app");
}

//: 老布局（`resources/app`）迁成 `payload/<版本>/app` —— 只做一次。
//:   必须发生在任何 `backendRoot()` 使用者之前（下面 `QUOTES_FILE` 就是用它拼的）。
//:   迁移只是一次 `rename`（同一文件系统内瞬间完成），失败就继续用老布局。
if (app.isPackaged) {
  try {
    payloadPointer.migrateLegacy(process.resourcesPath, app.getVersion());
  } catch (e) {
    console.warn("[payload] 迁移失败（继续用老布局）："
      + (e && e.message ? e.message : e));
  }
}

/** 数据根 —— 与 `core/paths.py::data_root()` 同一套判据。
 *
 *  安装版是 `%APPDATA%\\Crannia`（后端 `prepare()` 会 chdir 过去），开发树是仓根。
 *  壳读 `settings.json` / 待安装标记都在这里：`backendRoot()` 是代码根，
 *    安装版里那份 `data/settings.json` 是打包时带进来的模板，不是用户改过的那份
 *    （读错的症状：小窗语言永远跟着模板走）。
 */
function dataRoot() {
  // 后端 `core/paths.py` 认这个覆盖；壳读同一份数据根，判据必须跟着它走。
  const override = String(process.env.CRANNIA_DATA_DIR || "").trim();
  if (override) return override;
  if (!app.isPackaged) return backendRoot();
  if (process.platform === "win32") {
    return path.join(app.getPath("appData"), "Crannia");
  }
  if (process.platform === "darwin") {
    //: macOS：Electron 的 appData 就是 ~/Library/Application Support，
    //:   与 `core/paths.py` 的 `.../Application Support/Crannia` 同一条。
    return path.join(app.getPath("appData"), "Crannia");
  }
  //: Linux：后端用 `$XDG_DATA_HOME/crannia`（默认 ~/.local/share/crannia），
  //:   而 Electron 的 appData 是 ~/.config —— 直接拼会读到另一个目录，
  //:   症状是设置页/更新标记跟后端各看各的，且什么都不红。
  const xdg = String(process.env.XDG_DATA_HOME || "").trim();
  const base = xdg || path.join(app.getPath("home"), ".local", "share");
  return path.join(base, "crannia");
}

// 已有后端：端点文件（一个数据根只许一个后端）
//
// 写这份文件的是后端（`core/endpoint.py`），壳只读：活着就接上，
// 死了才 spawn。两套安装（桌面壳 / TUI）共用数据根，谁是后端由它回答。

function endpointFile() {
  return path.join(dataRoot(), "data", "runtime", "endpoint.json");
}

/** 读端点文件；读不到 / 字段不像样一律 null。 */
function readEndpoint() {
  try {
    const d = JSON.parse(fs.readFileSync(endpointFile(), "utf8"));
    const port = Number(d.port), pid = Number(d.pid);
    const token = String(d.token || "");
    if (!(port > 0 && port < 65536) || !token || !(pid > 0)) return null;
    return { port, token, pid, version: String(d.version || "") };
  } catch { return null; }
}

/** 问一下端点上的 `/api/status`；连不上 / 令牌不对返回 null。 */
function probeEndpoint(ep) {
  return new Promise((resolve) => {
    const req = http.get(`http://127.0.0.1:${ep.port}/api/status`, {
      timeout: 1500,
      headers: { "X-Crannia-Token": ep.token },
    }, (res) => {
      let body = "";
      res.setEncoding("utf8");
      res.on("data", (c) => { body += c; });
      res.on("end", () => {
        if (res.statusCode !== 200) return resolve(null);
        try { resolve(JSON.parse(body)); } catch { resolve(null); }
      });
    });
    req.on("timeout", () => { req.destroy(); resolve(null); });
    req.on("error", () => resolve(null));
  });
}

/** 接上已有后端就返回 true；没有就返回 false（调用方照常 spawn）。
 *
 *  版本必须一致：两套安装各自更新，"能连上"不代表"能一起用"。
 *  不一致时抛错，不退回 spawn —— 同一个数据根上再起一个后端正是要防的事。
 */
async function attachExistingBackend() {
  const ep = readEndpoint();
  if (!ep) return false;
  const status = await probeEndpoint(ep);
  if (!status) return false;
  const expected = app.getVersion();
  const got = String(status.version || "");
  if (!got || got !== expected) {
    throw new Error(
      `版本不一致：桌面端是 ${expected}，正在运行的后端是 ${got || "未知"}。`
      + "两套安装必须同一个号 —— 先升级其中一个再启动。");
  }
  API_PORT = ep.port;
  API_BASE = `http://127.0.0.1:${API_PORT}`;
  _token = ep.token;
  //: `probeEndpoint` 已经用这个令牌拿到 200 了。这里不置位的话，
  //:   页面里所有转发都会在 `if (!backendReady)` 那一支答 503 ——
  //:   外壳资源照常（dist 由壳端上来），只有 API 与 `/static/*` 静默失败
  //:   （现场：logo 裂图、状态值一片空白）。GUI 与 TUI 共存时必然走到这条路。
  backendReady = true;
  console.log(`[backend] 接入已有后端：127.0.0.1:${API_PORT}（pid=${ep.pid}，${got}）`);
  return true;
}

/** 版本号只比数字段（`1.0.0` 与 `1.0.1`）。读不出的段按 0 ——
 *  它只用来回答"这一份比我现在新吗"，读不到就不装（fail-closed 那一侧）。 */
function versionParts(v) {
  return String(v || "").replace(/^v/i, "").split(/[-+]/)[0]
    .split(".").map((x) => parseInt(x, 10) || 0);
}

function versionIsNewer(a, b) {
  const A = versionParts(a), B = versionParts(b);
  for (let i = 0; i < Math.max(A.length, B.length); i += 1) {
    const x = A[i] || 0, y = B[i] || 0;
    if (x !== y) return x > y;
  }
  return false;
}

// ---------------------------------------------------------------- 代码包（两级更新）

/** 本次启动刚换上去的代码包（失败要回滚）—— `null` = 没换过。 */
let _codePackApplied = null;

function updateLogFile() {
  return path.join(dataRoot(), "data", "updates", "update.log");
}

function applyStateFile() {
  return path.join(dataRoot(), "data", "updates", "apply_state.json");
}

/** 追加一行更新日志（与后端写的是同一份 —— 设置页「更新日志」读它）。 */
function logUpdate(line) {
  try {
    fs.appendFileSync(updateLogFile(),
      `${new Date().toISOString()} shell: ${line}\n`, "utf8");
  } catch (e) { /* 写不了日志不拦更新 */ }
}

/** 下好的代码包（后端写的 `pending_codepack.json`）。
 *
 *  格式 2：`payload_dir` = `<resources>/payload/<版本>`（版本化 payload + 指针）；
 *  格式 1：`new_dir` / `app_dir` / `backup_dir` 那一套（老客户端留下的标记）。
 *  两种都要求：标记读得出 · 树里有 `core/version.py` · 版本比当前 payload 新。
 *  比的是 payload 版本而不是壳的 `app.getVersion()` —— 同一个壳上可以连续打
 *  代码包（1.2.0 壳 + 1.2.1/1.2.2 payload），拿壳版本比会把第二个包判死。
 */
function codePackMarker() {
  const file = path.join(dataRoot(), "data", "updates", "pending_codepack.json");
  try {
    const raw = JSON.parse(fs.readFileSync(file, "utf8"));
    if (!raw || raw.kind !== "codepack") return null;
    const version = String(raw.version || "").trim();
    if (!version) return null;
    const current = payloadPointer.currentVersion(process.resourcesPath)
      || app.getVersion();
    if (!versionIsNewer(version, current)) return null;

    if (Number(raw.format || 0) >= 2) {
      const payloadDir = String(raw.payload_dir || "").trim();
      if (!payloadDir) return null;
      const abs = path.resolve(payloadDir);
      const base = path.join(process.resourcesPath, "payload") + path.sep;
      if (!abs.toLowerCase().startsWith(base.toLowerCase())) {
        logUpdate("code pack marker rejected: payload_dir is not under resources/payload");
        return null;
      }
      if (!fs.existsSync(path.join(abs, "app", "core", "version.py"))) return null;
      return { format: 2, marker: file, version, payloadDir: abs };
    }

    // 格式 1：三个目录都必须是 `<安装目录>\resources` 的直接子目录 ——
    //   它们随后会被 `rmSync(recursive)` / `renameSync` 动到，判据必须比
    //   "字符串可信"更硬（同族：那次把应用装进盘根的事故）。
    const newDir = String(raw.new_dir || "").trim();
    const appDir = String(raw.app_dir || "").trim();
    const backupDir = String(raw.backup_dir || "").trim();
    if (!newDir || !appDir || !backupDir) return null;
    for (const [name, val] of [["new_dir", newDir], ["app_dir", appDir],
                               ["backup_dir", backupDir]]) {
      if (!isDirectChildOfResources(val)) {
        logUpdate(`code pack marker rejected: ${name} is not under resources`);
        return null;
      }
    }
    if (!fs.existsSync(path.join(newDir, "core", "version.py"))) return null;
    return { format: 1, marker: file, version, newDir, appDir, backupDir };
  } catch (e) {
    return null;
  }
}

/** `p` 是不是 `<安装目录>\resources` 的直接子目录（大小写不敏感）。 */
function isDirectChildOfResources(p) {
  try {
    const resources = path.resolve(path.dirname(process.execPath), "resources");
    const parent = path.resolve(path.dirname(String(p)));
    return parent.toLowerCase() === resources.toLowerCase();
  } catch (e) {
    return false;
  }
}

/** 落地代码包。
 *
 *  格式 2：改 `current.json` 指针（版本化 payload，推荐路径）。
 *  格式 1：`app` -> `app.old`，`app.new` -> `app`（老标记的兼容路径）。
 *
 *  必须发生在任何 Python 进程启动之前（运行中的进程持有 .pyc/句柄，
 *    原地覆盖会失败，这正是 NSIS 要"退出再装"的原因）。
 *  失败时尽力把 `app` 挪回来，并记日志；返回 `null` = 没换。
 */
function applyCodePack(cp) {
  if (cp.format === 2) {
    const cur = payloadPointer.readPointer(process.resourcesPath);
    //: 先把"这一版还没确认"落盘，再改指针。
    //:   改指针是原子的，但确认发生在后端起完之后；两步之间被强杀的话，
    //:   内存里的标记就没了。状态写不出来就不换 —— 宁可这次不更新。
    try {
      fs.mkdirSync(path.dirname(applyStateFile()), { recursive: true });
      fs.writeFileSync(applyStateFile(), JSON.stringify({
        format: 2,
        version: cp.version,
        previous: cur ? cur.version : null,
        at: Date.now(),
      }), "utf8");
    } catch (e) {
      logUpdate(`code pack state write failed: ${e && e.message ? e.message : e}`);
      return null;
    }
    try {
      payloadPointer.switchTo(process.resourcesPath, cp.version,
                              cur ? cur.version : null);
      try { fs.unlinkSync(cp.marker); } catch (e) { /* 清不掉也别拦住启动 */ }
      logUpdate(`code pack v${cp.version} pointer switched (previous: ${cur ? cur.version : "none"})`);
      return { ...cp, swapped: true, previousVersion: cur ? cur.version : null };
    } catch (e) {
      try { fs.unlinkSync(applyStateFile()); } catch (_) { /* 没换成，状态也别留 */ }
      logUpdate(`code pack pointer switch failed: ${e && e.message ? e.message : e}`);
      return null;
    }
  }
  try {
    if (fs.existsSync(cp.backupDir)) {
      fs.rmSync(cp.backupDir, { recursive: true, force: true });
    }
    fs.renameSync(cp.appDir, cp.backupDir);
    try {
      fs.renameSync(cp.newDir, cp.appDir);
    } catch (e) {
      // 第二步失败：把旧树挪回去，别留一个没有 app 的安装目录。
      try { fs.renameSync(cp.backupDir, cp.appDir); } catch (_) { /* 见下一条日志 */ }
      throw e;
    }
    fs.writeFileSync(applyStateFile(), JSON.stringify({
      version: cp.version, app_dir: cp.appDir, backup_dir: cp.backupDir,
      new_dir: cp.newDir, at: Date.now(),
    }), "utf8");
    try { fs.unlinkSync(cp.marker); } catch (e) { /* 清不掉也别拦住启动 */ }
    logUpdate(`code pack v${cp.version} swapped in (backup: ${cp.backupDir})`);
    return { ...cp, swapped: true };
  } catch (e) {
    logUpdate(`code pack swap failed: ${e && e.message ? e.message : e}`);
    try {
      if (!fs.existsSync(cp.appDir) && fs.existsSync(cp.backupDir)) {
        fs.renameSync(cp.backupDir, cp.appDir);
      }
    } catch (_) { /* 已经尽力了 */ }
    return null;
  }
}

/** 后端真的起来了 -> 删备份、清状态。"成功"的判据是启动这一步过了。 */
function finalizeCodePack(applied) {
  if (applied.format === 2) {
    //: 只留"当前 + 上一个"；更老的版本和残留的 `tmp-*` 一起清掉。
    const removed = payloadPointer.prunePayloads(
      process.resourcesPath,
      [applied.version, applied.previousVersion].filter(Boolean));
    if (removed.length) logUpdate(`payload pruned: ${removed.join(", ")}`);
    try { fs.unlinkSync(applyStateFile()); } catch (e) { /* 同上 */ }
    logUpdate(`code pack v${applied.version} started ok`);
    return;
  }
  try { fs.rmSync(applied.backupDir, { recursive: true, force: true }); } catch (e) { /* 下次启动再清 */ }
  try { fs.unlinkSync(applyStateFile()); } catch (e) { /* 同上 */ }
  logUpdate(`code pack v${applied.version} started ok`);
}

/** 新树起不来 -> 反向 rename 回滚（坏树留着供人工看，不删）。 */
function rollbackCodePack(applied) {
  if (applied.format === 2) {
    try {
      const back = payloadPointer.rollback(process.resourcesPath);
      if (!back) return false;
      //: 回滚成功 = 这次更新已经了结，别把「未确认」状态留给下次启动
      //:   （下次会按 clear 分支清掉，但晚一步不如当场清）。
      try { fs.unlinkSync(applyStateFile()); } catch (e) { /* 下次再清 */ }
      logUpdate(`code pack v${applied.version} rolled back -> ${back.version}`);
      return true;
    } catch (e) {
      logUpdate(`code pack rollback failed: ${e && e.message ? e.message : e}`);
      return false;
    }
  }
  try {
    if (!fs.existsSync(applied.backupDir)) return false;
    const failedDir = applied.appDir + ".failed";
    try { fs.rmSync(failedDir, { recursive: true, force: true }); } catch (e) { /* ignore */ }
    fs.renameSync(applied.appDir, failedDir);
    fs.renameSync(applied.backupDir, applied.appDir);
    try { fs.unlinkSync(applyStateFile()); } catch (e) { /* ignore */ }
    logUpdate(`code pack v${applied.version} rolled back (failed tree kept at ${failedDir})`);
    return true;
  } catch (e) {
    logUpdate(`code pack rollback failed: ${e && e.message ? e.message : e}`);
    return false;
  }
}

/** 上一次换目录做到一半崩了 -> 把现场收拾回"能启动"的形状。 */
function recoverInterruptedSwap() {
  let st = null;
  try { st = JSON.parse(fs.readFileSync(applyStateFile(), "utf8")); } catch (e) { return; }
  //: 版本化 payload：状态文件 = 「这一版换了但还没确认」。
  //:   指针还停在那次换上的版本，说明上次死在确认之前 —— 回滚到 previous。
  const action = updateApply.unconfirmedCodePackAction(
    st, payloadPointer.readPointer(process.resourcesPath));
  if (action === "rollback") {
    const back = payloadPointer.rollback(process.resourcesPath);
    logUpdate(back
      ? `unconfirmed code pack v${st.version} rolled back -> ${back.version}`
      : `unconfirmed code pack v${st.version}: rollback failed`);
    try { fs.unlinkSync(applyStateFile()); } catch (e) { /* 下次再清 */ }
    return;
  }
  if (action === "clear") {
    //: 指针已经不在那次换上的版本上了（用户手动换过 / 树没了）——
    //:   这条状态没有意义了，清掉，别让它永远卡在"未确认"。
    logUpdate(`unconfirmed code pack state cleared (v${st.version})`);
    try { fs.unlinkSync(applyStateFile()); } catch (e) { /* 下次再清 */ }
    return;
  }
  const appDir = String((st && st.app_dir) || "");
  const backup = String((st && st.backup_dir) || "");
  if (!appDir || !backup) return;
  if (!fs.existsSync(appDir) && fs.existsSync(backup)) {
    try {
      fs.renameSync(backup, appDir);
      logUpdate("interrupted swap: restored app from backup");
    } catch (e) { logUpdate(`interrupted swap recovery failed: ${e && e.message ? e.message : e}`); }
  } else if (fs.existsSync(appDir) && fs.existsSync(backup)) {
    // 上一次其实换成功、只是没来得及清备份 —— 清掉，别让它永远占着盘。
    try { fs.rmSync(backup, { recursive: true, force: true }); } catch (e) { /* ignore */ }
    try { fs.unlinkSync(applyStateFile()); } catch (e) { /* ignore */ }
  }
}

/** 下好、等着这次启动装上的那一份（后端下载完写的 `data/updates/pending.json`）。
 *
 *  为什么由壳读磁盘、而不是问后端：装更新必须在起后端之前
 *  （那些文件正被后端占着），那一刻还没有任何接口可问。
 *  三条都要真的成立才认：文件在、安装包在、版本比当前新。
 *  `attempts` 由壳自己记（写回这份 JSON）：失败要能重试，但不能无限重试。
 */
function pendingUpdate() {
  const file = path.join(dataRoot(), "data", "updates", "pending.json");
  try {
    const raw = JSON.parse(fs.readFileSync(file, "utf8"));
    const version = String(raw.version || "").trim();
    const installer = String(raw.path || "").trim();
    if (!version || !installer || !fs.existsSync(installer)) return null;
    if (!versionIsNewer(version, app.getVersion())) return null;
    return {
      marker: file,
      version,
      installer,
      attempts: Number(raw.attempts) || 0,
    };
  } catch (e) {
    return null;
  }
}

//: 失败重试的上限。到顶就只写日志、不再尝试（标记留着，用户仍可手动装）。
const MAX_UPDATE_ATTEMPTS = 3;

/** 记一次尝试（写回 marker）。写不进去不拦更新。 */
function bumpUpdateAttempts(p) {
  try {
    const raw = JSON.parse(fs.readFileSync(p.marker, "utf8"));
    raw.attempts = (Number(raw.attempts) || 0) + 1;
    fs.writeFileSync(p.marker, JSON.stringify(raw), "utf8");
  } catch (e) { /* 写不了也不拦 */ }
}

/** 静默装上那一份，然后把自己重新拉起来。
 *
 *  返回 `true` = 本进程准备退出（调用方据此中断启动）；`false` = 这次不装，
 *  照常起后端（标记留着，下次再试或用户手动装）。
 *
 *  顺序是有意的：脚本先甩出去，再让小窗显示「正在更新」，然后退出本进程 ——
 *  装的时候我们的文件不能还被占着。`/D=` 必须放在参数串最后且不加引号
 *  （NSIS 的规矩，见 `update-apply.cjs`）。
 *
 *  为什么要一个"中转" PowerShell（`relay`）而不是直接 spawn 脚本：
 *    真机实测（2026-11-13）—— 直接 `spawn(powershell -File …)` 然后立刻
 *    `app.exit(0)`，子进程会被一起收掉（脚本一次都没跑起来）。改成
 *    先起一个 PowerShell，让它用 `Start-Process` 把真正的脚本甩出去
 *    （Start-Process 起的进程不挂在我们的进程树上），等它交接完（2 秒）
 *    我们再退。
 */
const UPDATE_HOLD_MS = 1600;

function applyPendingUpdate(p) {
  const dir = path.dirname(process.execPath);
  //: 安装目录判据：里面没有 Crannia.exe / 目录名是同级目录名的前缀
  //:   就不装。这次现场：`$Dir` 被截成 `C:\Program`，装到盘根，还触发了
  //:   NSIS「按路径前缀杀进程」把 `C:\Program Files\*` 下全部进程杀了一遍。
  //:   只写日志 —— 不产出面向用户的文案（容易误解）。
  const check = updateApply.checkInstallDir(dir);
  if (!check.ok) {
    bumpUpdateAttempts(p);
    logUpdate(`skip pending v${p.version}: ${check.reason}`);
    return false;
  }
  if (p.attempts >= MAX_UPDATE_ATTEMPTS) {
    logUpdate(`skip pending v${p.version}: attempts=${p.attempts} `
      + `reached ${MAX_UPDATE_ATTEMPTS}`);
    return false;
  }
  console.log(`[update] 待安装 v${p.version}：${p.installer}`);
  const logFile = updateLogFile();
  logUpdate(`pending v${p.version} -> ${p.installer}`);
  bumpUpdateAttempts(p);

  //: 脚本每次现生成，路径以字面量嵌进去 —— 不再经 `-ArgumentList` 传参。
  const script = updateApply.buildApplyScript({
    installer: p.installer,
    dir,
    exe: updateApply.relaunchExePath(dir),
    fallbackExe: process.execPath,
    logFile,
    markerFile: p.marker,
  });
  const ps = path.join(app.getPath("temp"), "crannia_apply_update.ps1");
  try {
    // BOM：Windows PowerShell 5.1 读不带 BOM 的 UTF-8 会按本地代码页解，
    //   路径里的中文会解坏 —— 那正是"装完打不开"的一种。
    fs.writeFileSync(ps, "\ufeff" + script, "utf8");
    const relay = updateApply.buildRelayCommand(ps);
    spawn("powershell.exe", ["-NoProfile", "-WindowStyle", "Hidden", "-Command", relay],
          { stdio: "ignore", windowsHide: true }).unref();
  } catch (e) {
    console.error(`[update] 起安装脚本失败：${e && e.message ? e.message : e}`);
    logUpdate(`failed to start installer: ${e && e.message ? e.message : e}`);
    return false;
  }
  tellSplash({ updating: true });
  //: 给中转 PowerShell 交接时间（它自己马上退，真正干活的是被甩出去的那个）。
  setTimeout(() => app.exit(0), UPDATE_HOLD_MS + 2000);
  return true;
}

//: 界面语言（`data/settings.json` 的 `interface_language`）。
//: 只用来决定启动小窗那几句状态字用哪种语言。
//: 读不到 / 坏 JSON / 没这个键，按中文（源码语言，也是默认值）。
//:   这里不上抛：小窗早于后端起来，为了一个字号问题拦着启动不值得。
//: 走查询串给小窗（`?lang=…`），不走 IPC —— 它是首屏就要用的值，
//:   而 IPC 是异步的，会先按中文画一帧再改，看起来像"闪了一下"。
const SETTINGS_FILE = path.join(dataRoot(), "data", "settings.json");
/** 系统语言标签（`en-US` / `zh-CN` …）。必须在 `whenReady()` 之后调。
 *
 *  读不到就回空串 —— 让调用方走"什么都没有发生过"那条路，别在这里猜。
 */
function systemLocale() {
  try { return String(app.getLocale() || "").toLowerCase(); } catch (e) { return ""; }
}

/** 用户在设置里明确选过的那一门；没设过 / 坏 JSON → 空串。
 *
 *  与 `readInterfaceLanguage()` 分开：`--lang` 只能在 ready 之前下，
 *  而那一刻 `app.getLocale()` 还不可靠（"跟随系统"由 Chromium 自己处理，
 *  我们不下就是它默认的样子）。
 */
function readSavedInterfaceLanguage() {
  try {
    const raw = JSON.parse(fs.readFileSync(SETTINGS_FILE, "utf8"));
    const saved = String(raw.interface_language || "").toLowerCase();
    return saved && saved !== "system" ? interfaceLanguageOf(saved) : "";
  } catch (e) {
    return "";                        // 没设过 / 文件还没有：都一样
  }
}

function readInterfaceLanguage() {
  const saved = readSavedInterfaceLanguage();
  // 没设过 = 跟随系统。
  //    小窗是第一屏，这一刻后端还没起来，所以这里必须自己判一次。
  if (saved) return saved;
  return interfaceLanguageOf(systemLocale());
}

/** 语言标签 → 小窗真有的那一门（`zh / en / fr / ru / zh-tw`）。
 *
 *  与 `splash.html::normLang()` 是同一条归一化：两边都只认这五个码。
 *  `zh-Hant` / `zh-HK` 归到繁中；认不出的非中文回英文；空 = 源码语言。
 */
function interfaceLanguageOf(tag) {
  const t = String(tag || "").toLowerCase().replace(/_/g, "-");
  if (!t) return "zh";
  if (/^zh-(tw|hk|mo|hant)/.test(t)) return "zh-tw";
  if (t.startsWith("zh")) return "zh";
  if (t.startsWith("fr")) return "fr";
  if (t.startsWith("ru")) return "ru";
  return "en";
}

//: Chromium 自己的界面语言（原生 `<input type=file>` 的按钮文字、系统
//:   选择框的标题与按钮、拼写检查菜单…）默认跟系统 —— 于是"界面是英文、
//:   文件添加的选择框却还是中文"，两处各说各的语言。
//: 用户明确选过界面语言时，把同一门下给它；跟随系统（没设过）时什么都不做。
//: `--lang` 必须在 ready 之前下 —— 下了之后 `app.getLocale()` 就是这一门；
//:   ready 之后再下不生效，且不报错（症状又回到原样）。
try {
  const _chromiumLang = shellLang.chromiumLanguageOf(readSavedInterfaceLanguage());
  if (_chromiumLang) app.commandLine.appendSwitch("lang", _chromiumLang);
} catch (err) {
  console.warn(`[lang] 设置 Chromium 语言失败：${err && err.message ? err.message : err}`);
}

/** 引擎侧那几句文案走哪种语言。
 *
 *  小窗不在 `/api/i18n` 的覆盖范围里 —— 它先于后端起来，读不到翻译接口，
 *  所以静态节点在 `splash.html` 的 JSON 块里翻，而引擎铸的句子
 *  （`#00` / `#03` / `#01` 那几句）只能在这里翻一次。
 *  两处各管一半，都不许再抄对方那一半。
 *
 *  表写成 JSON 文本是为了让测试能逐键核对（不是给人看的配置）。
 *  `%s` 由 `trf()` 填；`tr()` 只换句子、不碰占位符。
 */
const SPLASH_TEXT = JSON.parse(`{
  "正在恢复": {
    "en": "Recovering",
    "fr": "Récupération",
    "ru": "Восстановление",
    "zh-tw": "正在恢復"
  },
  "#00 应用程序异常 —— 存在不可修复的错误，请更换安装包": {
    "en": "#00 Application error — unrecoverable. Please reinstall the app.",
    "fr": "#00 Erreur de l'application — irrécupérable. Veuillez réinstaller l'application.",
    "ru": "#00 Ошибка приложения — неустранимая. Переустановите приложение.",
    "zh-tw": "#00 應用程式異常 —— 存在無法修復的錯誤，請更換安裝包"
  },
  "#03 应用程序异常，我们正在尝试解决，请稍后（%ss）": {
    "en": "#03 Application error — trying to fix it, please wait (%ss)",
    "fr": "#03 Erreur de l'application — nous essayons de résoudre, veuillez patienter (%ss)",
    "ru": "#03 Ошибка приложения — пытаемся исправить, подождите (%ss)",
    "zh-tw": "#03 應用程式異常，我們正在嘗試解決，請稍後（%ss）"
  },
  "#01 渲染组件异常，需要重新启动。": {
    "en": "#01 Renderer component failed; a restart is needed.",
    "fr": "#01 Le composant de rendu a échoué ; un redémarrage est nécessaire.",
    "ru": "#01 Сбой компонента отрисовки; требуется перезапуск.",
    "zh-tw": "#01 渲染元件異常，需要重新啟動。"
  },
  "我们正在尝试解决，请稍后": {
    "en": "We are trying to fix it, please wait",
    "fr": "Nous essayons de résoudre le problème, veuillez patienter",
    "ru": "Мы пытаемся это исправить, подождите",
    "zh-tw": "我們正在嘗試解決，請稍後"
  }
}`);
let splashLang = "";
function tr(zh, en) {
  const lang = splashLang || readInterfaceLanguage();
  if (lang === "zh") return zh;
  const pack = SPLASH_TEXT[zh];
  return (pack && pack[lang]) || en;
}
function trf(zh, en, ...args) {
  let s = tr(zh, en);
  for (const a of args) s = s.replace("%s", String(a));
  return s;
}

function openSplash() {
  //: 与主窗同一个来路（恢复的上次尺寸 / 按比例算）—— 交接那一刻不跳尺寸。
  const geo = resolveWindowGeometry("splash");
  splash = new BrowserWindow({
    width: geo.width, height: geo.height, show: true, frame: false, center: true,
    transparent: true, resizable: false, movable: false, minimizable: false,
    maximizable: false, fullscreenable: false, skipTaskbar: true, alwaysOnTop: true,
    backgroundColor: "#00000000",
    webPreferences: {
      preload: path.join(__dirname, "splash-preload.cjs"),
      nodeIntegration: false, contextIsolation: true, sandbox: true,
      // 必须关掉。Electron 默认 `backgroundThrottling: true`，窗口被判定为
      //    遮挡/非前台时，CSS 动画会被拉长/暂停。小窗上那道每秒一轮的掠影
      //    与珠子（状态行）都挂在 CSS 动画上 —— 同一个原因、两个症状。
      //    为什么"第一次正常、后面不正常"：第一次是用户手动启动的，
      //    小窗一出来就在前台；后面那次常常是刚建出来、还没被系统算作可见。
      //    主窗刻意不关它 —— 主窗收进托盘时就该被节流（省电）。
      backgroundThrottling: false,
    },
  });
  // `?shell=1` 是判据：小窗页面靠它知道"底色要透明、别挂调试条、
  //    别自己跑假的 demo"（见 `splash.html` 顶上那段）。
  // 窗口本身的圆角：Windows 上按区域裁一遍（CSS 那层圆角在"透明合成被
  //   渲染成白底"的环境里看不见）。失败只退化成 CSS 圆角，不影响启动。
  if (process.platform === "win32") {
    try {
      splash.setShape(roundedShapeRects(geo.width, geo.height, SPLASH_RADIUS));
    } catch (err) {
      console.warn(`[splash] 窗口形状裁剪失败（圆角只靠 CSS）：${err && err.message ? err.message : err}`);
    }
  }
  // 小窗也要接仪表 —— 它的故障只有渲染进程知道（见 `bridgeRenderer` 的）。
  bridgeRenderer(splash, "splash");
  // 走壳自己的协议（`crannia-app://shell/*`），不再是 `loadFile` 的
  //    `file://` —— 判据有两个：
  //      ① IPC 属主的第三个要素是"自定义协议 URL" —— 页面在 `file://` 上时，
  //         那半边的判据没有东西可判。
  //      ② 与主窗同一个 scheme，少一种"这个页面在哪一层"的分叉。
  //    `?shell=1` 一个字不变（`splash.html` 靠它知道"底色透明、别挂调试条"）——
  //       `loadURL` 保留查询串，`serveWebDocument` 也只吃 `pathname`。
  //: `lang` 决定那句引文要不要带中文译文（见 `readInterfaceLanguage`）。
  //:   走查询串是首屏同步可读的；`serveWebDocument` 只吃 `pathname`，不影响取文件。
  const lang = readInterfaceLanguage();
  splashLang = lang;                 // 引擎那几句（#00 / #03 / #01）跟着它走
  //: `w` / `h` 是窗口的同一份尺寸 —— 页面的画布必须跟着窗口走，
  //:   否则窗口比画布大一圈（黑块之外多一条透明白，或内容被切）。
  splash.loadURL(`${SCHEME}://shell/splash.html?shell=1`
    + `&w=${geo.width}&h=${geo.height}&lang=${encodeURIComponent(lang)}`);
  // `-3` 是 `ERR_ABORTED` —— 正常的导航取消（同一页再 load 一次），不是故障。
  //    别的码就是"这一页压根没上来"，而那种情况下连 console 都没有
  //    （脚本还没开始跑），必须在这一层接住。
  splash.webContents.on("did-fail-load", (_e, code, desc, url) => {
    if (code === -3) return;
    console.error(`[splash] 页面没加载上：${code} ${desc} ${url}`);
  });
  // 补发那个"可能来得太早"的状态 —— 见 `tellSplash` 的 。
  splash.webContents.on("did-finish-load", () => {
    if (splashState && splash && !splash.isDestroyed()) {
      splash.webContents.send("splash:state", splashState);
    }
  });
  splash.on("closed", () => {
    splash = null;
    // 用户在小窗里点了「退出」（`window.close()`），整个应用跟着退。
    if (!mainWindow && !startupFailed) app.quit();
  });
}

/** 主 → 小窗的唯一通道。`{ok:true}` 就绪 / `{ok:false, reason}` 失败。
 *
 *  失败可能来得比"小窗加载完"还早 —— python 不存在时 `spawn` 立刻
 *  报错，那时页面还没 `did-finish-load`，`send` 丢在一个没人监听的 webContents 上，
 *  而症状是小窗一直转、永远不报错（比"静默消失"更糟：它假装还在努力）。
 *，状态存一份，`did-finish-load` 时补发（见 `openSplash`）。
 */
function tellSplash(state) {
  splashState = state;
  if (!splash || splash.isDestroyed()) return;
  if (splash.webContents.isLoading()) return;        // 加载完会补发
  splash.webContents.send("splash:state", state);
}

function failSplash(err) {
  startupFailed = true;
  const reason = (err && err.message) ? err.message : String(err);
  console.error(`[splash] 启动失败：${reason}`);
  tellSplash({ ok: false, reason });
}

/** `#00` 与 `#03` 的判据。返回 `"00"` 或 `"03"`。
 *
 *  ## 为什么 `00` 的判据必须窄
 *
 *  `00` 那句话是「存在不可修复的错误，请更换安装包」——
 *  判错的代价是让用户白重装一遍，而重装完还是同样的问题，
 *  体验比现在的"报个错"更差。
 *
 *  所以只认两个硬信号：
 *    · `ENOENT` —— 解释器根本不存在（`spawn` 当场抛）
 *    · stderr 里有 `ModuleNotFoundError` / `No module named` —— 包缺了
 *
 *  其余一律当 `03`（先试着救一次）。多试一次的代价是几秒钟，
 *  判错的代价是一次白折腾。
 */
function classifyFailure(err, diag) {
  const msg = String((err && err.message) || "");
  const text = String(diag || "");
  if (/ENOENT/.test(msg)) return "00";
  if (/ModuleNotFoundError|No module named|ImportError/.test(text)) return "00";
  return "03";
}

/** 用一个独立的 python 进程恢复配置。
 *
 *  ## 为什么不能走 HTTP API
 *
 *  要恢复的场景恰恰是"后端没起来"—— 那时 `/api/*` 一个都调不到。
 *  所以这里 spawn 一个一次性 python，只做 `last_good.restore()` 就退。
 *  它不依赖 Flask、不占端口、失败也不影响主进程。
 */
function restoreConfig() {
  return new Promise((resolve) => {
    let out = "";
    let child;
    try {
      child = spawn(pythonExe(), ["-c",
        "import sys,json; sys.path.insert(0,'.');"
        + "from core import last_good;"
        + "print(json.dumps(last_good.restore(), ensure_ascii=False))",
      ], { cwd: root, env: process.env, windowsHide: true });
    } catch (err) {
      return resolve({ ok: false, reason: String(err && err.message) });
    }
    child.stdout.on("data", (c) => { out += c; });
    child.on("error", (err) => resolve({ ok: false, reason: String(err && err.message) }));
    child.on("exit", () => {
      const last = String(out).trim().split("\n").pop() || "";
      try { resolve(JSON.parse(last)); }
      catch { resolve({ ok: false, reason: "恢复进程没有给出可解析的结果" }); }
    });
  });
}

//: `#03` 那句话至少显示这么久（毫秒）。失败常常是秒级的 —— 不设下限时
//:   它一闪而过，用户只看到最后的 `#00`，看起来像"03 从来没出现过"。
const MIN_03_MS = 2500;

/** 给用户看的那句"到底是什么坏了"。
 *
 *  后端"进程退出了（code=1）"这种话等于没说 —— 真正的原因在它的 stderr 里。
 *  所以把诊断尾巴的最后一行一起带上（端口被占时那一行就是
 *  `PermissionError: [WinError 10013] …`，而"code=1"指不到任何地方）。
 *  已经被 message 包含时不重复。
 */
function _failureDetail(err) {
  const msg = String((err && err.message) || err || "").trim();
  let tail = "";
  try {
    const text = String((backendDiag && backendDiag.text && backendDiag.text()) || "");
    const lines = text.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    if (lines.length) tail = lines[lines.length - 1];
  } catch (e) {
    tail = "";
  }
  if (!tail || (msg && msg.indexOf(tail) >= 0)) return msg;
  return msg ? msg + "\n" + tail : tail;
}

/** 启动失败之后：先分类，能救就救一次。`true` = 救活了，可以继续建主窗。
 *
 *  ## 这一层 try/catch 是承重的，不是保险
 *
 *  恢复这条路自己挂掉时，症状不是"报个错"—— 调用方 `whenReady` 的
 *  catch 里 `await recoverOrExplain(err)` 再抛一次，就成了一条没人接的
 *  Promise 拒绝，什么都不显示，小窗永远停在「正在初始化」。
 *
 *  所以它对外承诺"永远不抛"：真出了意外就报 #00，至少让用户看得见。
 */
async function recoverOrExplain(err) {
  try {
    return await _recoverOrExplain(err);
  } catch (e) {
    console.error(`[startup] 恢复流程自身出错：${e && e.stack ? e.stack : e}`);
    try {
      failSplash(new Error("#00 应用程序异常 —— 存在不可修复的错误，请更换安装包"));
    } catch (e2) {
      // 小窗可能已经没了。终端那行已经落过，不能连它也一起丢。
    }
    return false;
  }
}

async function _recoverOrExplain(err) {
  // `backendDiag` 是 `createDiagnostics()` 造的对象（`push` / `text` / `dropped`），
  //   不是数组。写 `.join("")` 会当场抛，而这条支路只在启动失败时才走。
  //   读者 `test_desktop_lifecycle` 按它的真 API 反查。
  const kind = classifyFailure(err, backendDiag.text());
  console.error(`[startup] 失败归类 ${kind} —— ${err && err.message ? err.message : err}`);

  // 文案后面接上真实那句。原先只有一句"请更换安装包"，
  //   而端口被占、后端进程退码这些都会走到这里 —— 那句会把人指到错的方向。
  //   真实原因不替代那句话，只是跟在下面一行（小窗把它当正文显示）。
  const raw = _failureDetail(err);

  if (kind === "00") {
    failSplash(new Error(
      tr("#00 应用程序异常 —— 存在不可修复的错误，请更换安装包",
         "#00 Application error — unrecoverable. Please reinstall the app.")
      + (raw ? "\n" + raw : "")));
    return false;
  }

  // `03`：正计时塞进 `reason` —— 小窗本来就会显示这一串，不必改页面。
  //   每秒一次 IPC 只在"已经出事"的那条路上，正常启动一个字节都不多。
  const t0 = Date.now();
  const showElapsed = () => {
    const secs = Math.round((Date.now() - t0) / 1000);
    return tellSplash({
      ok: false,
      reason: trf(
        "#03 应用程序异常，我们正在尝试解决，请稍后（%ss）",
        "#03 Application error — trying to fix it, please wait (%ss)",
        secs),
    });
  };
  showElapsed();
  const tick = setInterval(showElapsed, 1000);

  try {
    const r = await restoreConfig();
    console.error(`[startup] 配置恢复：${JSON.stringify(r)}`);
    try { await stopBackend(); } catch (e) { /* 它本来就没起来，正常 */ }
    await startBackend();
    await startFramework();
    clearInterval(tick);
    console.error("[startup] 恢复后启动成功");
    return true;
  } catch (err2) {
    // `#03` 必须被人看见一次。
    //   后端进程一退，`startBackend` 就 reject —— 整段恢复可能只有几百毫秒，
    //   那句话一闪而过，用户只记住最后的 `#00`，看起来像 03 根本没出现。
    //   下限只管失败这条支路：救活了就赶紧把主窗给他，不在这里拖。
    const left = MIN_03_MS - (Date.now() - t0);
    if (left > 0) await new Promise((r) => setTimeout(r, left));
    clearInterval(tick);
    console.error(`[startup] 恢复后仍然失败：${err2 && err2.message ? err2.message : err2}`);
    const raw2 = _failureDetail(err2);
    failSplash(new Error(
      tr("#00 应用程序异常 —— 存在不可修复的错误，请更换安装包",
         "#00 Application error — unrecoverable. Please reinstall the app.")
      + (raw2 ? "\n" + raw2 : "")));
    return false;
  }
}

/** IPC 的来客必须验过身份才许办事。
 *
 *  不验来客的 IPC 处理器，任何渲染进程都能喊「退出应用」。
 *
 *  身份由三要素同时成立来判定：同一个 `webContents` 对象（对象同一性，
 *  不是比 URL 字符串）· 它那个 `mainFrame` 对象 · 自定义协议 URL。
 *，判据与"为什么是三个 `===` 而不是一句 `startsWith`"全在
 *  `apps/desktop/ipc-guard.cjs`（那个文件不 import electron，真 node 跑得起来）。
 */
//: `npm run dev` 时渲染进程挂在 vite 上（origin 不是 `crannia-app:`）——
//:   算一次精确 origin，作为 IPC 闸的唯一例外；打包时是空串，不做任何放宽。
const DEV_ORIGIN = (() => {
  const raw = process.env.VITE_DEV_SERVER_URL || "";
  try { return raw ? new URL(raw).origin : ""; } catch { return ""; }
})();

function senderRejection(event, win, hosts) {
  return guard.senderRejection(event, win, hosts, SCHEME, DEV_ORIGIN);
}

/** 拒了要出声，但只出声一次一人 —— 这条闸本该永远不响，响了就是有人在敲门。 */
function rejectForeign(event, win, hosts, tag) {
  const why = senderRejection(event, win, hosts);
  if (why) {
    console.warn(`[ipc] 拒了 ${tag} 的来客：${why}`);
    return true;
  }
  return false;
}

//: 小窗上那两个按钮 —— 渲染进程 → 主进程这一向走 IPC + preload。
//: 与 `tellSplash` 那一向不对称是有意的：那一向只要"能喊话"，
//:    `webContents.send` 就够；这一向是用户的动作，要有个能点的东西
//:    接回主进程（`executeJavaScript` 是单向的，做不了这个）。
//: 四道闸的次序一律是「先问、后动手」 —— `app.quit()` / `app.relaunch()`
//:    就是这里的"副作用"，而拒绝必须发生在它们之前。
ipcMain.on("splash:quit", (event) => {
  if (rejectForeign(event, splash, ["shell"], "splash:quit")) return;
  quitting = true; app.quit();
});
ipcMain.on("splash:retry", (event) => {
  if (rejectForeign(event, splash, ["shell"], "splash:retry")) return;
  // 先收尾、再重启 —— 不要写成裸的 `app.relaunch(); app.exit(0);`：
  //    `app.exit()` 跳过 `will-quit`，后端子进程变成孤儿，
  //    新起的那一份会撞端口（它绑不上 5000，于是新壳也起不来，用户看到的
  //    是"重试按了没反应"，而两次失败的原因完全不同）。
  quitting = true;
  stopBackend()
    .catch((err) => console.error(`[retry] 收尾时出错（照常重启）：${err && err.message ? err.message : err}`))
    .finally(() => { app.relaunch(); app.exit(0); });
});
//: 启动轨迹（见 `splash-preload.cjs` 的 `boot`）—— 只打日志，什么都不改。
ipcMain.on("splash:boot", (event, tag) => {
  if (rejectForeign(event, splash, ["shell"], "splash:boot")) return;
  console.log(`[splash] boot: ${tag}`);
});
// 接管横幅
//
// 接管后屏幕顶层渲染一个横幅「操作接管-esc退出」。
//    它必须同时满足三条 —— 每一条都在这个窗口的选项里：
//      ① 不抢焦点 —— `focusable:false`（等价于 `WS_EX_NOACTIVATE`）：
//         抢走焦点 = 下一条 `SendInput` 打进横幅而不是目标窗口；
//      ② 不被自己的截图拍到 —— `setContentProtection(true)`（Windows 上
//         映射到 `WDA_EXCLUDEFROMCAPTURE`）；
//      ③ 一直可见 —— `alwaysOnTop` 用 `screen-saver` 这一档（盖住普通置顶窗）。
// 它不接收键盘（Esc 由 Python 那边的低级钩子处理 —— 那个才分得清
//    "物理按的"与"agent 注入的"）。这个窗口上的「退出」按钮走 IPC 回后端。
let takeoverOverlay = null;

function setTakeoverOverlay(on) {
  if (!on) {
    if (takeoverOverlay && !takeoverOverlay.isDestroyed()) takeoverOverlay.destroy();
    takeoverOverlay = null;
    return;
  }
  if (takeoverOverlay && !takeoverOverlay.isDestroyed()) return;
  const { workArea } = screen.getPrimaryDisplay();
  //: 贴顶长条：宽度跟屏幕工作区走，左右各多 1px —— 不同 DPI 下可能差一两像素，
  //: 但光晕本来就在屏幕边缘被裁，多一点比露一条缝好。
  //: 高度只比长条本身（38）多一截，留给向下投的光晕。
  const W = workArea.width + 2, H = 74;
  takeoverOverlay = new BrowserWindow({
    width: W, height: H,
    x: workArea.x - 1,
    y: workArea.y,
    //: `backgroundColor` 显式给全透明 —— 不写时某些 DWM/驱动组合会按默认
    //: 白色合成，窗口变成一条白带（真机抓到过）。
    frame: false, transparent: true, backgroundColor: "#00000000",
    resizable: false, movable: false,
    minimizable: false, maximizable: false, fullscreenable: false,
    skipTaskbar: true, focusable: false, hasShadow: false, show: false,
    alwaysOnTop: true,
    webPreferences: {
      preload: path.join(__dirname, "overlay-preload.cjs"),
      nodeIntegration: false, contextIsolation: true, sandbox: true,
    },
  });
  takeoverOverlay.setAlwaysOnTop(true, "screen-saver");
  takeoverOverlay.setContentProtection(true);      // WDA_EXCLUDEFROMCAPTURE
  //: 默认整窗鼠标穿透（透明区域不该挡住下面的点击）；鼠标移到浮窗上时由
  //: 渲染进程发 `takeover:ignore=false` 取消穿透，离开再恢复。
  takeoverOverlay.setIgnoreMouseEvents(true, { forward: true });
  //: 文案语言走查询串（同启动小窗）：overlay 先于任何 IPC 就绪就要画，
  //: 异步取语言会先按中文画一帧。`readInterfaceLanguage` 已经处理了
  //: "没设过 = 跟随系统"。
  takeoverOverlay.loadURL(
    `${SCHEME}://overlay/overlay.html?lang=${encodeURIComponent(readInterfaceLanguage())}`);
  takeoverOverlay.once("ready-to-show", () => {
    if (takeoverOverlay && !takeoverOverlay.isDestroyed()) takeoverOverlay.showInactive();
  });
  takeoverOverlay.on("closed", () => { takeoverOverlay = null; });
}

//: 主题模式要落盘：`lv.theme` 在主窗的 localStorage 里，主进程读不到；
//:   而启动小窗比主窗先开（那时渲染进程还没说话），不落盘的话，
//:   每次启动小窗都只能跟系统走（用户选了浅色、系统是深色，小窗一片黑）。
//:   存在 `userData` 下，不进安装目录（升级不丢，也不碰用户数据根）。
function themeModeFile() {
  return path.join(app.getPath("userData"), "ui-theme.json");
}

function loadThemeMode() {
  try {
    const m = String(JSON.parse(fs.readFileSync(themeModeFile(), "utf8")).mode || "");
    return (m === "light" || m === "dark" || m === "system") ? m : "system";
  } catch {
    return "system";
  }
}

function saveThemeMode(mode) {
  try {
    const dir = path.dirname(themeModeFile());
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(themeModeFile(), JSON.stringify({ mode }), "utf8");
  } catch (err) {
    console.warn(`[theme] 落盘失败：${err && err.message ? err.message : err}`);
  }
}

//: 主题模式（由主窗告诉我们 —— `lv.theme` 在主窗的 localStorage 里，
//:   主进程读不到）。改 `nativeTheme.themeSource` 之后，三处一起跟着走：
//:   主窗的 `prefers-color-scheme`、启动小窗（`shell` origin）、窗口底色。
//:   只收那三个值；别的值当作没收到（不做任何猜测）。
ipcMain.on("theme:mode", (event, mode) => {
  if (rejectForeign(event, mainWindow, ["app"], "theme:mode")) return;
  const m = String(mode || "");
  if (m !== "light" && m !== "dark" && m !== "system") {
    console.warn(`[theme] 不认识的主题模式：${m}`);
    return;
  }
  try {
    nativeTheme.themeSource = m;
    saveThemeMode(m);
    _syncWindowTheme();
  } catch (err) {
    console.warn(`[theme] 设置失败：${err && err.message ? err.message : err}`);
  }
});

ipcMain.on("takeover:overlay", (event, on) => {
  if (rejectForeign(event, mainWindow, ["app"], "takeover:overlay")) return;
  setTakeoverOverlay(!!on);
});

//: 「保持运行」—— 设置页那个开关（值存在服务端，前端读到后同步到这里）。
//:   `prevent-app-suspension` 防的是系统睡眠，不阻止屏幕熄灭 ——
//:   用户要的是"电脑别睡着"，不是"屏幕别黑"。
//:   `id` 留在主进程：前端重复发同一个值不会叠出第二个 blocker。
let keepAwakeId = 0;
ipcMain.on("power:keep-awake", (event, on) => {
  if (rejectForeign(event, mainWindow, ["app"], "power:keep-awake")) return;
  const want = on === true;
  try {
    if (want) {
      if (!keepAwakeId || !powerSaveBlocker.isStarted(keepAwakeId)) {
        keepAwakeId = powerSaveBlocker.start("prevent-app-suspension");
      }
    } else if (keepAwakeId) {
      if (powerSaveBlocker.isStarted(keepAwakeId)) powerSaveBlocker.stop(keepAwakeId);
      keepAwakeId = 0;
    }
    console.log(`[power] keep-awake ${want ? "on" : "off"}`);
  } catch (err) {
    console.warn(`[power] keep-awake failed: ${err && err.message ? err.message : err}`);
  }
});

// ── 右栏「终端」（真 TTY：node-pty + xterm）────────────────────────────
// 用户在面板里自己敲命令的地方 —— 与 agent 的工具/审批链无关：
//   它不经过 `run_command`，模型也看不到它（等同于用户另开一个 PowerShell）。
//
// 真 PTY 由 node-pty 提供，跑在独立 utility process（`terminal-host.cjs`）里：
//   原生模块崩了只坏这一格，主进程还能报错并重新拉起。
//   主进程在这里只做三件事：转发、回放、收尾。
//
// 面板关掉之后 shell 继续跑（这是终端该有的行为），输出进回放缓冲；
// 重开面板先写回最近一段，屏幕不会凭空清空。
const TERM_REPLAY_KEEP = 400000;
const TERM_REPLAY_RETURN = 200000;

let termHost = null;
let termSession = null;
let termStarting = null;
let termAttached = false;
let termSeq = 0;
let termReq = 0;
const termPending = new Map();
let termReplay = { parts: [], len: 0 };

function termReplayReset() {
  termReplay = { parts: [], len: 0 };
}

function termReplayPush(chunk) {
  termReplay.parts.push(chunk);
  termReplay.len += chunk.length;
  while (termReplay.len > TERM_REPLAY_KEEP && termReplay.parts.length > 1) {
    const dropped = termReplay.parts.shift();
    termReplay.len -= dropped.length;
  }
}

function termReplayText() {
  const all = termReplay.parts.join("");
  return all.length > TERM_REPLAY_RETURN
    ? all.slice(all.length - TERM_REPLAY_RETURN) : all;
}

function termSend(channel, payload) {
  try {
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send(channel, payload);
    }
  } catch { /* 窗口没了就算了 —— 数据没有别的去处 */ }
}

function termRejectAll(reason) {
  for (const [, p] of termPending) {
    clearTimeout(p.timer);
    p.reject(new Error(reason));
  }
  termPending.clear();
}

/** 发一条带编号的请求，等宿主那条同号的回答（超时就当它没答）。 */
function termRequest(msg, timeoutMs) {
  return new Promise((resolve, reject) => {
    if (!termHost) { reject(new Error("终端进程还没起来")); return; }
    const req = ++termReq;
    const timer = setTimeout(() => {
      termPending.delete(req);
      reject(new Error("终端进程没有响应"));
    }, timeoutMs || 8000);
    termPending.set(req, { resolve, reject, timer });
    try {
      termHost.postMessage(Object.assign({}, msg, { req }));
    } catch (err) {
      clearTimeout(timer);
      termPending.delete(req);
      reject(err);
    }
  });
}

function onTermHostMessage(msg) {
  if (!msg || typeof msg !== "object") return;
  if (msg.t === "spawned") {
    const p = termPending.get(msg.req);
    if (p) {
      clearTimeout(p.timer);
      termPending.delete(msg.req);
      p.resolve({ pid: msg.pid });
    }
    return;
  }
  if (msg.t === "error") {
    if (msg.req != null) {
      const p = termPending.get(msg.req);
      if (p) {
        clearTimeout(p.timer);
        termPending.delete(msg.req);
        p.reject(new Error(msg.message || "终端启动失败"));
      }
      return;
    }
    if (termSession && msg.sid === termSession.id) {
      termSession = null;
      termAttached = false;
      termSend("terminal:exit", { code: null, error: String(msg.message || "") });
    }
    return;
  }
  if (!termSession || msg.sid !== termSession.id) return;
  if (msg.t === "data") {
    const chunk = String(msg.data == null ? "" : msg.data);
    termReplayPush(chunk);
    if (termAttached) termSend("terminal:data", chunk);
    return;
  }
  if (msg.t === "exit") {
    termSession = null;
    termAttached = false;
    termSend("terminal:exit", {
      code: msg.code == null ? null : msg.code,
      signal: msg.signal || "",
    });
  }
}

/** 拉起（或复用）终端宿主。原生模块加载失败会在这里以 reject 的形状出现。 */
function ensureTermHost() {
  if (termHost) return termHost;
  const mod = path.join(__dirname, "terminal-host.cjs");
  const child = utilityProcess.fork(mod, [], {
    serviceName: "crannia-terminal",
    stdio: "pipe",
  });
  termHost = child;
  child.on("message", onTermHostMessage);
  child.on("exit", (code) => {
    if (termHost === child) termHost = null;
    termRejectAll(`终端进程退出（${code == null ? "?" : code}）`);
    if (termSession) {
      termSession = null;
      termAttached = false;
      termSend("terminal:exit", { code: code == null ? null : code, host: true });
    }
  });
  const relay = (label) => (buf) => {
    try {
      const text = String(buf).trimEnd();
      if (text) console.log(`[term-host/${label}] ${text}`);
    } catch { /* 日志不该影响终端 */ }
  };
  if (child.stdout) child.stdout.on("data", relay("out"));
  if (child.stderr) child.stderr.on("data", relay("err"));
  return child;
}

function terminalShellSpec() {
  let home = "";
  try { home = app.getPath("home"); }
  catch { home = process.env.USERPROFILE || process.env.HOME || process.cwd(); }
  if (process.platform === "win32") {
    // 读用户的 profile（不带 -NoProfile）：别名与函数都是人家自己的环境。
    return { file: "powershell.exe", args: ["-NoLogo"], cwd: home, label: "PowerShell" };
  }
  const sh = process.env.SHELL || "/bin/bash";
  return { file: sh, args: [], cwd: home, label: path.basename(sh) };
}

/** 传给 shell 的环境：壳自己的那些变量对孩子没有意义，剔掉。 */
function terminalEnv() {
  const env = Object.assign({}, process.env);
  delete env.CHROME_CRASHPAD_PIPE_NAME;
  delete env.ELECTRON_RUN_AS_NODE;
  delete env.ELECTRON_NO_ASAR;
  delete env.ELECTRON_NO_ATTACH_CONSOLE;
  env.TERM = "xterm-256color";
  env.COLORTERM = "truecolor";
  env.TERM_PROGRAM = "crannia";
  try { env.TERM_PROGRAM_VERSION = app.getVersion(); } catch { /* 开发态没有 */ }
  return env;
}

function stopTerminal() {
  const sess = termSession;
  termSession = null;
  termAttached = false;
  termReplayReset();
  termRejectAll("终端已关闭");
  if (termHost) {
    try { if (sess) termHost.postMessage({ t: "kill", sid: sess.id }); } catch { /* 已走 */ }
    try { termHost.kill(); } catch { /* 已走 */ }
    termHost = null;
  }
}

/** 本机渲染端点的收尾（它只为本机工具活着）。 */
function stopRenderServer() {
  try { if (previewSessions) previewSessions.destroyAll(); } catch { /* 已没 */ }
  previewSessions = null;
  try { if (renderServer) renderServer.close(); } catch { /* 已关 */ }
  renderServer = null;
}

/** 起一个新会话（调用方已经确认没有活着的那个）。 */
async function termSpawnSession(cols, rows) {
  termSession = null;
  termAttached = false;
  termReplayReset();
  try { ensureTermHost(); }
  catch (err) {
    return { ok: false, error: "终端进程起不来：" + ((err && err.message) || err) };
  }
  const spec = terminalShellSpec();
  const sid = ++termSeq;
  const c = Math.max(2, Math.min(1000, Number(cols) || 80));
  const r = Math.max(2, Math.min(1000, Number(rows) || 24));
  try {
    const { pid } = await termRequest({
      t: "spawn", sid, file: spec.file, args: spec.args,
      cwd: spec.cwd, cols: c, rows: r, env: terminalEnv(),
    });
    termSession = { id: sid, alive: true, pid, shell: spec.label, cwd: spec.cwd };
    termAttached = true;
    console.log(`[term] ${spec.label} 起来了（pid ${pid}）`);
    return { ok: true, reused: false, replay: "", shell: spec.label, cwd: spec.cwd };
  } catch (err) {
    return { ok: false, error: (err && err.message) || String(err) };
  }
}

async function startTerminal(cols, rows) {
  // 同时来两个 start（面板快关快开）就排队：不排队会起出两个 shell，
  // 而只有一个的 sid 进得了 termSession，另一个永远没人收。
  if (termStarting) {
    try { await termStarting; } catch { /* 上一个没起来，下面自己起 */ }
  }
  if (termSession && termSession.alive) {
    termAttached = true;
    return {
      ok: true, reused: true, replay: termReplayText(),
      shell: termSession.shell, cwd: termSession.cwd,
    };
  }
  termStarting = termSpawnSession(cols, rows);
  try {
    return await termStarting;
  } finally {
    termStarting = null;
  }
}

ipcMain.handle("terminal:start", (event, opts) => {
  if (rejectForeign(event, mainWindow, ["app"], "terminal:start")) {
    return { ok: false, error: "forbidden" };
  }
  const o = (opts && typeof opts === "object") ? opts : {};
  return startTerminal(o.cols, o.rows);
});
ipcMain.on("terminal:input", (event, text) => {
  if (rejectForeign(event, mainWindow, ["app"], "terminal:input")) return;
  if (!termSession || !termHost) return;
  try {
    termHost.postMessage({ t: "write", sid: termSession.id,
      data: String(text == null ? "" : text) });
  } catch { /* 宿主已走 */ }
});
ipcMain.on("terminal:resize", (event, opts) => {
  if (rejectForeign(event, mainWindow, ["app"], "terminal:resize")) return;
  if (!termSession || !termHost) return;
  const o = (opts && typeof opts === "object") ? opts : {};
  const cols = Number(o.cols);
  const rows = Number(o.rows);
  if (!Number.isFinite(cols) || !Number.isFinite(rows)) return;
  try {
    termHost.postMessage({ t: "resize", sid: termSession.id,
      cols: Math.floor(cols), rows: Math.floor(rows) });
  } catch { /* 宿主已走 */ }
});
ipcMain.on("terminal:detach", (event) => {
  if (rejectForeign(event, mainWindow, ["app"], "terminal:detach")) return;
  termAttached = false;
});
ipcMain.on("terminal:stop", (event) => {
  if (rejectForeign(event, mainWindow, ["app"], "terminal:stop")) return;
  stopTerminal();
});

//: 横幅上的「退出」按钮 —— 与前端那个按钮走同一个后端端点（不另开一套语义）。
ipcMain.on("takeover:stop", (event) => {
  if (rejectForeign(event, takeoverOverlay, ["overlay"], "takeover:stop")) return;
  api("POST", "/api/computer-use/disable", 3000).catch((err) => {
    console.error(`[takeover] 停止失败：${err && err.message ? err.message : err}`);
  });
});

//: 浮窗的鼠标穿透开关：鼠标在浮窗上就取消穿透（按钮可点），离开则恢复。
//: 全宽长条只是装饰，永远穿透 —— 它盖住整条屏幕顶部，不该挡任何点击。
ipcMain.on("takeover:ignore", (event, ignore) => {
  if (rejectForeign(event, takeoverOverlay, ["overlay"], "takeover:ignore")) return;
  if (!takeoverOverlay || takeoverOverlay.isDestroyed()) return;
  takeoverOverlay.setIgnoreMouseEvents(!!ignore, { forward: true });
});

// 原生目录选择器 —— 工作区、技能安装共用这一条。
//
// 为什么不用后端那套 tkinter：Windows 上它是 Tk 自绘的对话框，不跟系统的
//   DPI 缩放、深浅色与"最近位置"；缩放屏上字是糊的，打开也慢。
//   `dialog.showOpenDialog` 走的是系统自己的 `IFileOpenDialog`，三样都跟系统走。
// 取消与失败都回空串（调用方据此什么都不说）—— 这条路失败时不该把用户挡在
//   流程外；真正的故障进主进程日志。
// `title` / `defaultPath` 只收字符串：标题由渲染侧按当前语言给（主进程没有
//   界面语言上下文），起始目录就是用户现在手里那个值。
async function showPickDirectory(event, opts, tag) {
  if (rejectForeign(event, mainWindow, ["app"], tag)) return "";
  const win = mainWindow && !mainWindow.isDestroyed() ? mainWindow : null;
  const options = { properties: ["openDirectory"] };
  const title = String((opts && opts.title) || "").trim();
  const startAt = String((opts && opts.defaultPath) || "").trim();
  if (title) options.title = title;
  if (startAt) options.defaultPath = startAt;
  try {
    const r = win
      ? await dialog.showOpenDialog(win, options)
      : await dialog.showOpenDialog(options);
    if (r.canceled || !r.filePaths || !r.filePaths.length) return "";
    return r.filePaths[0];
  } catch (err) {
    console.warn(`[dialog] ${tag} 失败：${err && err.message ? err.message : err}`);
    return "";
  }
}

ipcMain.handle("dialog:pick-dir", (event, opts) =>
  showPickDirectory(event, opts, "dialog:pick-dir"));

// 任务完成 / 有待回答时的系统通知（2026-11-26 起）。
//   判据：主窗在前台就不弹 —— 只要在窗口上，在不在活跃对话都无关。
//   文案由渲染进程按 i18n 给（主进程没有界面语言上下文，写死会中英混杂）；
//   缺文案就不弹（宁可没有，也不要弹一条半截的）。
//   同一种 kind 3 秒内只弹一次：同一批审批会连着来好几条 `approval.request`。
const NOTIFY_DEDUPE_MS = 3000;
const notifyRecent = new Map();
const activeNotifications = new Set();

function anyWindowFocused() {
  return BrowserWindow.getAllWindows().some(
    (w) => !w.isDestroyed() && w.isFocused());
}

ipcMain.on("notify:task", (event, payload) => {
  if (rejectForeign(event, mainWindow, ["app"], "notify:task")) return;
  if (!Notification.isSupported()) return;
  if (anyWindowFocused()) return;            // 在窗口上就不弹
  const kind = String((payload && payload.kind) || "");
  const title = String((payload && payload.title) || "").trim();
  const body = String((payload && payload.body) || "").trim();
  if (!title || !body) return;
  const now = Date.now();
  for (const [k, ts] of notifyRecent) {
    if (now - ts > NOTIFY_DEDUPE_MS) notifyRecent.delete(k);
  }
  const last = notifyRecent.get(kind);
  if (last != null && now - last < NOTIFY_DEDUPE_MS) return;
  notifyRecent.set(kind, now);
  let note;
  try {
    note = new Notification({ title, body });
  } catch (err) {
    console.warn(`[notify] 建通知失败：${err && err.message ? err.message : err}`);
    return;
  }
  //: 显式持有 —— 只放在局部变量里的话，JS 对象可能在用户点之前被回收，
  //:   点击监听器随之丢失（系统通知还在，点了没反应）。
  activeNotifications.add(note);
  note.once("click", () => {
    activeNotifications.delete(note);
    if (!mainWindow || mainWindow.isDestroyed()) return;
    try {
      if (mainWindow.isMinimized()) mainWindow.restore();
      mainWindow.show();
      mainWindow.focus();
    } catch (err) {
      console.warn(`[notify] 拉回前台失败：${err && err.message ? err.message : err}`);
    }
  });
  note.once("close", () => activeNotifications.delete(note));
  let shown = false;
  try {
    note.show();
    shown = true;
  } catch (err) {
    activeNotifications.delete(note);
    console.warn(`[notify] 弹通知失败：${err && err.message ? err.message : err}`);
  }
  // 音效交给渲染进程放（它手里有打包好的那份资源）。
  //   判据：通知真的弹出来了才发；主窗没了就不发（没有渲染进程可放）。
  //   放在 show 之后 —— 弹不出来的通知不该响一声。
  if (shown && mainWindow && !mainWindow.isDestroyed()) {
    try {
      mainWindow.webContents.send("notify:sound");
    } catch (err) {
      console.warn(`[notify] 音效信号发送失败：${err && err.message ? err.message : err}`);
    }
  }
});

//: 接管期间一轮结束，把主窗拉回前台。
//: 用户在别的应用里等结果，回复落在我们窗口里而窗口在后台 —— 看不到。
//: 只由渲染进程在 `task.end` 且接管开启时调用；它不是给模型用的能力。
ipcMain.on("window:focus", (event) => {
  if (rejectForeign(event, mainWindow, ["app"], "window:focus")) return;
  if (!mainWindow || mainWindow.isDestroyed()) return;
  try {
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.show();
    mainWindow.moveTop();
    mainWindow.focus();
  } catch (err) {
    console.warn(`[window] 拉回前台失败：${err && err.message ? err.message : err}`);
  }
  // Edge 全屏播视频时，上面那串只让窗口在任务栏
  //   亮黄闪烁 —— Windows 前台锁（`SetForegroundWindow` 返回 FALSE）。
  //   Electron 没有暴露 AttachThreadInput，让后端再拉一次（它手上有 ctypes）。
  //   仍然失败就只出声，不假装成功。
  api("POST", "/api/window/focus", 3000).then((r) => {
    if (!r || !r.json || r.json.ok) return;
    console.warn(`[window] 后端拉回前台没成功：${r.json.error || "未知原因"}`);
  }).catch((err) => {
    console.warn(`[window] 后端拉回前台失败：${err && err.message ? err.message : err}`);
  });
});

// 写剪贴板：渲染进程的 `navigator.clipboard.writeText` 在窗口失焦时可能
//   静默 resolve 而不真写（Chromium 已知行为），`execCommand` 又已废弃。
//   代码块复制走这条主进程路 —— 它不问渲染进程权限、不看焦点，
//   Windows / Linux 都同一条实现。只收一个具名动作 + 一个字符串，
//   且沿用 `rejectForeign`（只认主窗口自己的渲染进程），不给任意调用方开口子。
ipcMain.handle("clipboard:write", (event, text) => {
  if (rejectForeign(event, mainWindow, ["app"], "clipboard:write")) return false;
  const s = typeof text === "string" ? text : "";
  if (!s) return false;                 // 空的不写（不替用户清剪贴板）
  try {
    clipboard.writeText(s);
    return true;
  } catch (err) {
    console.warn(`[clipboard] 主进程写剪贴板失败：${err && err.message ? err.message : err}`);
    return false;
  }
});

// 读剪贴板：同一个理由的另一半。终端的 Ctrl+Shift+V 走这条 ——
//   `navigator.clipboard.readText()` 在自定义协议页上要过权限那一关，
//   而这里只回一个字符串、只给主窗口自己的渲染进程（判据同 write）。
//: 渲染进程问"主窗现在显示着吗" —— 骨架屏在整页重载（换语言 / 刷新）后靠它
//: 判断起点：`shell:reveal` 只在第一次 `show()` 时发，重载后不会再来，
//: 没有这一问骨架会一直盖着（真机现场：一换语言就卡在骨架屏）。只回布尔。
ipcMain.handle("shell:is-revealed", (event) => {
  if (rejectForeign(event, mainWindow, ["app"], "shell:is-revealed")) return false;
  return !!(mainWindow && !mainWindow.isDestroyed() && mainWindow.isVisible());
});

ipcMain.handle("clipboard:read", (event) => {
  if (rejectForeign(event, mainWindow, ["app"], "clipboard:read")) return "";
  try {
    return clipboard.readText();
  } catch (err) {
    console.warn(`[clipboard] 主进程读剪贴板失败：${err && err.message ? err.message : err}`);
    return "";
  }
});

// 后端

/** 用哪个 python 跑后端。
 *
 *  优先项目自己的 `.venv`。PATH 上的 `python` 可能不是这个项目的，
 *  拿它跑 `-m web` 会缺依赖。
 *  这条改动的判据不是"更整洁"，是症状对不上病因：缺依赖时后端起不来，
 *  而表现只是"点了图标没反应"（现在会报在小窗里）。
 *  `CRANNIA_PYTHON` 仍然最优先 —— 那是「自带 Python 运行时」要接的口。
 */
function pythonExe() {
  if (process.env.CRANNIA_PYTHON) return process.env.CRANNIA_PYTHON;
  // 随包分发的那份排在项目 `.venv` 之前。
  //: 两级互不打扰：打包之后没有 `.venv`（源码与运行时都在 resources 里）
  //:   所以只剩随包那一级；开发时 `resourcesPath` 下根本没有这个目录
  //:   所以落到 `.venv` 那一级。产物由 `scripts/prepare_runtime.py` 组装
  //:     （`.gitignore` 里有它，新克隆的仓库里没有这个目录，得先跑那个脚本）。
  const bundled = process.resourcesPath
    ? (() => {
        //: 两种布局（`scripts/prepare_runtime.py::_TARGETS`，一处定义）：
        //:   Windows `python/python.exe` · POSIX `python/bin/python3`。
        //:   判 `process.platform`（装好那台机器的平台），不判包里有什么 ——
        //:     文件名猜错的症状是"装好了但后端起不来"。
        const root = path.join(process.resourcesPath, "primary-runtime", "python");
        return process.platform === "win32"
          ? path.join(root, "python.exe")
          : path.join(root, "bin", "python3");
      })()
    : "";
  if (bundled && fs.existsSync(bundled)) {
    //: 随包运行时是谁家的，`runtime.json.platform` 说了算（组装时按锁写的）。
    //:   开发机上两个 target 共用一个产物目录，后组装的顶掉先组装的 ——
    //:   真发生了这种情况，这里宁可不用它（落到下一级），也不装作没事。
    try {
      const manifestPath = path.join(process.resourcesPath, "primary-runtime",
                                     "runtime.json");
      const plat = String(JSON.parse(fs.readFileSync(manifestPath, "utf8"))
                          .platform || "");
      const want = process.platform === "win32" ? "win32"
                 : process.platform === "darwin" ? "darwin" : "linux";
      if (plat && plat !== want) {
        console.warn(`[backend] 随包运行时是 ${plat} 的，本机是 ${want} —— 不用它`);
        return venvPath();
      }
    } catch {
      //: runtime.json 读不出来不算罪 —— 那是"没随包"的正常形态（开发树）。
    }
    return bundled;
  }
  return venvPath();
}

/** 项目 `.venv` 那一级（开发树）；两个调用口共用（一处定义）。
 *
 *  Windows 的虚拟环境在 `Scripts/`，POSIX 在 `bin/` —— 开发模式在 Linux
 *  上也走这一级（打包产物走随包运行时，到不了这里）。
 */
function venvPath() {
  const venv = path.resolve(__dirname, "../../.venv");
  const cands = process.platform === "win32"
    ? [path.join(venv, "Scripts/python.exe")]
    : [path.join(venv, "bin/python3"), path.join(venv, "bin/python")];
  for (const p of cands) {
    if (fs.existsSync(p)) return p;
  }
  return process.platform === "win32" ? "python" : "python3";
}

// ── 渲染截图（HTML 预览）─────────────────────────────────────────────
// 给 Python 侧 `render_html` 工具用：壳里开一个隐藏的 Chromium 窗口把本地
// HTML/CSS 真渲染一遍，截图 + 控制台报错一起回给 agent。
//
// 口径（与工具描述一致）：
//   · 只接受本地文件 / 内联 HTML，不接受任意 URL（`will-navigate` 也拦远程跳转）；
//   · 隐藏窗口 + 独立 partition（不带应用的 cookie / 缓存）；
//   · 一次只渲染一个（串行）—— `webRequest.onErrorOccurred` 是每条 session 一个
//     监听器，并发会互相覆盖。
let renderServer = null;
let renderUrl = "";
let renderToken = "";
let renderChain = Promise.resolve();
let renderFailed = null;
let previewSessions = null;

const RENDER_PARTITION = "render-preview";

function _clampInt(v, lo, hi, dflt) {
  const n = Number(v);
  if (!Number.isFinite(n)) return dflt;
  return Math.min(hi, Math.max(lo, Math.round(n)));
}

function _ensureRenderHooks() {
  try {
    session.fromPartition(RENDER_PARTITION).webRequest.onErrorOccurred((details) => {
      if (renderFailed && renderFailed.length < 30) {
        renderFailed.push({
          url: String((details && details.url) || "").slice(0, 300),
          error: String((details && details.error) || ""),
        });
      }
    });
  } catch (err) {
    console.warn(`[render] session hook failed: ${err && err.message ? err.message : err}`);
  }
}

async function _renderOnce(payload) {
  const width = _clampInt(payload.width, 320, 2560, 1280);
  const height = _clampInt(payload.height, 240, 4000, 800);
  const waitMs = _clampInt(payload.wait_ms, 0, 5000, 300);
  const fullPage = payload.full_page !== false;
  const filePath = typeof payload.path === "string" ? payload.path.trim() : "";
  const html = typeof payload.html === "string" ? payload.html : "";
  if (!filePath && !html) throw new Error("需要 path 或 html");
  if (filePath && html) throw new Error("path 与 html 只能给一个");
  if (filePath) {
    let st = null;
    try { st = fs.statSync(filePath); } catch { st = null; }
    if (!st || !st.isFile()) throw new Error(`文件不存在：${filePath}`);
    if (st.size > 4 * 1024 * 1024) throw new Error("文件超过 4 MiB");
    if (!/\.(html?|xhtml|svg)$/i.test(filePath)) {
      throw new Error("只接受 .html / .htm / .xhtml / .svg");
    }
  }
  if (html.length > 1024 * 1024) throw new Error("html 超过 1 MiB");

  const win = new BrowserWindow({
    show: false, width, height,
    webPreferences: {
      offscreen: true,
      sandbox: true,
      contextIsolation: true,
      nodeIntegration: false,
      backgroundThrottling: false,
      partition: RENDER_PARTITION,
    },
  });
  const consoleErrors = [];
  let timedOut = false;
  const timer = setTimeout(() => {
    timedOut = true;
    try { win.destroy(); } catch { /* 已经没了 */ }
  }, 25000);
  //: Electron 44 把 `console-message` 的载荷放在第一个参数（Event 对象，
  //:   `level` 是字符串 "warning"/"error"）；老版本是第二参数的 details、`level`
  //:   是 0–3 的数字。两种都接 —— 只认一种的话，控制台报错会静默丢光
  //:   （冒烟实测：新版本里第二参数是空对象）。
  const onConsole = (event, details) => {
    const d = (details && details.message != null) ? details : (event || {});
    const raw = d.level;
    const isErr = raw === "error" || raw === 3 || Number(raw) >= 3;
    const isWarn = raw === "warning" || raw === "warn" || raw === 2 || Number(raw) === 2;
    //: Electron 对每个没有 CSP 的本地页面都会打一条自己的安全告警 ——
    //:   那是框架的话，不是页面的话，不该混进"页面控制台报错"里
    //:   （开发版每张预览都会带上它，像是一页都有问题）。
    if (/Electron Security Warning/i.test(String(m.message || ""))) return;
    if (isErr || isWarn) {
      const where = d.sourceId
        ? ` (${String(d.sourceId).slice(-80)}:${d.lineNumber || 0})` : "";
      consoleErrors.push(
        `${isErr ? "error" : "warning"}: ${String(d.message || "").slice(0, 500)}${where}`);
    }
  };
  win.webContents.on("console-message", onConsole);
  win.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  //: 内联 HTML 先落一个临时文件再按 `file://` 载入 —— data: URL 对长度有上限，
  //:   1 MiB 的 HTML 编码完可能撞上限（撞了是空白页，不是报错）。
  //:   这里用 `loadURL(pathToFileURL(...))` 而不是 `loadFile`：路径是动态拼的，
  //:   显式给 URL 才没有 `loadFile` 那套相对 app 根的解析歧义。
  let tempFile = "";
  //: 工具不接受任意 URL —— 页面自己往远程跳也拦下来（本地页 / data / about 放行）。
  win.webContents.on("will-navigate", (e, url) => {
    if (!/^(file:|data:|about:|blob:)/i.test(String(url || ""))) {
      e.preventDefault();
      consoleErrors.push(`navigation blocked: ${String(url || "").slice(0, 300)}`);
    }
  });
  try {
    if (filePath) {
      await win.loadURL(pathToFileURL(filePath).href);
    } else {
      tempFile = path.join(app.getPath("temp"),
        `crannia-render-${crypto.randomBytes(6).toString("hex")}.html`);
      fs.writeFileSync(tempFile, html, "utf8");
      await win.loadURL(pathToFileURL(tempFile).href);
    }
    if (timedOut) throw new Error("渲染超时（25 秒）");
    if (waitMs) await new Promise((r) => setTimeout(r, waitMs));
    let outH = height;
    if (fullPage) {
      let sh = 0;
      try {
        sh = await win.webContents.executeJavaScript(
          "Math.max(document.documentElement ? document.documentElement.scrollHeight : 0,"
          + " document.body ? document.body.scrollHeight : 0)", true);
      } catch { sh = 0; }
      outH = Math.min(4000, Math.max(height, Math.ceil(Number(sh) || height)));
      if (outH !== height) {
        try { win.setContentSize(width, outH); } catch { /* 超出上限就看视口 */ }
        await new Promise((r) => setTimeout(r, 160));
      }
    }
    const image = await win.webContents.capturePage();
    const png = image.toPNG();
    return {
      png, width, height: outH,
      console_errors: consoleErrors.slice(0, 30),
      failed_requests: (renderFailed || []).slice(0, 30),
    };
  } catch (err) {
    if (timedOut) throw new Error("渲染超时（25 秒）");
    throw err;
  } finally {
    clearTimeout(timer);
    try { win.webContents.removeListener("console-message", onConsole); } catch { /* 已销毁 */ }
    try { win.destroy(); } catch { /* 已销毁 */ }
    if (tempFile) {
      try { fs.unlinkSync(tempFile); } catch { /* 删不掉就算了（临时目录会回收） */ }
    }
  }
}

// 预览会话：窗口那一半（会话表在 `preview-sessions.cjs`）。
//
// 判据：
//   · 隐藏时走 offscreen（离屏窗口才有连续帧可以截图）；可见时是普通窗口 ——
//     offscreen 与 show 混用会得到一个不刷新的空窗；
//   · 顶层跳转的判定在 `preview-sessions.cjs::navigationAllowed`，
//     这里只负责在 will-navigate 那一刻问它；
//   · 页面拿不到 Node（sandbox + contextIsolation + 无 nodeIntegration）。

function _previewConsoleLevel(raw) {
  const s = String(raw);
  if (s === "error" || Number(s) >= 3) return "error";
  if (s === "warning" || s === "warn" || Number(s) === 2) return "warning";
  if (s === "info" || Number(s) === 1) return "info";
  return "debug";
}

function _createPreviewPage(spec) {
  const win = new BrowserWindow({
    show: false,
    width: spec.width,
    height: spec.height,
    title: spec.title || "",
    autoHideMenuBar: true,
    webPreferences: {
      offscreen: !spec.show,
      sandbox: true,
      contextIsolation: true,
      nodeIntegration: false,
      backgroundThrottling: false,
      partition: spec.partition,
    },
  });
  const listeners = { console: [], blocked: [], gone: [], closed: [] };
  const fanOut = (kind, arg) => {
    for (const fn of listeners[kind]) {
      try { fn(arg); } catch { /* 一个监听器坏了不影响别的 */ }
    }
  };

  win.webContents.on("console-message", (event, details) => {
    const d = (details && details.message != null) ? details : (event || {});
    const text = String(d.message || "");
    //: Electron 对没有 CSP 的本地页面打的自己的告警不是页面的话。
    if (/Electron Security Warning/i.test(text)) return;
    const where = d.sourceId
      ? ` (${String(d.sourceId).slice(-80)}:${d.lineNumber || 0})` : "";
    fanOut("console", { level: _previewConsoleLevel(d.level), text: text + where });
  });
  win.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  win.webContents.on("will-navigate", (event, url) => {
    if (navigationAllowed(url, spec.filePrefix)) return;
    try { event.preventDefault(); } catch { /* 事件可能已经走完 */ }
    fanOut("blocked", String(url || ""));
  });
  win.webContents.on("render-process-gone", (_event, details) => {
    fanOut("gone", details || {});
  });
  win.on("closed", () => fanOut("closed", null));

  async function load(url, timeoutMs = 20000) {
    let timer = null;
    const timeout = new Promise((_resolve, reject) => {
      timer = setTimeout(() => {
        const err = new Error("预览加载超时");
        err.code = "TIMEOUT";
        reject(err);
      }, Math.max(1000, Number(timeoutMs) || 20000));
    });
    try {
      await Promise.race([win.loadURL(url), timeout]);
    } finally {
      clearTimeout(timer);
    }
    if (spec.show) {
      try { win.show(); } catch { /* 窗口可能已经没了 */ }
    }
  }

  async function capture({ full_page } = {}) {
    let width = spec.width;
    let height = spec.height;
    if (spec.show) {
      try {
        const size = win.getContentSize();
        width = size[0] || width;
        height = size[1] || height;
      } catch { /* 用创建时的尺寸 */ }
    }
    //: 整页截图只有隐藏窗口才改尺寸 —— 可见窗口是用户的窗口，不能替你拉高。
    if (full_page !== false && !spec.show) {
      let scrollHeight = 0;
      try {
        scrollHeight = await win.webContents.executeJavaScript(
          "Math.max(document.documentElement ? document.documentElement.scrollHeight : 0,"
          + " document.body ? document.body.scrollHeight : 0)", true);
      } catch { scrollHeight = 0; }
      const want = Math.min(4000, Math.max(height, Math.ceil(Number(scrollHeight) || height)));
      if (want !== height) {
        height = want;
        try { win.setContentSize(width, height); } catch { /* 超出上限就看视口 */ }
        await new Promise((resolve) => setTimeout(resolve, 160));
      }
    }
    const image = await win.webContents.capturePage();
    return { png: image.toPNG(), width, height };
  }

  return {
    load,
    capture,
    executeJavaScript: (js, userGesture) => win.webContents.executeJavaScript(js, userGesture),
    getTitle: () => {
      try { return win.getTitle(); } catch { return ""; }
    },
    destroy: () => {
      try { win.destroy(); } catch { /* 已经没了 */ }
    },
    isDestroyed: () => {
      try { return win.isDestroyed(); } catch { return true; }
    },
    onConsole: (fn) => listeners.console.push(fn),
    onBlockedNavigation: (fn) => listeners.blocked.push(fn),
    onGone: (fn) => listeners.gone.push(fn),
    onClosed: (fn) => listeners.closed.push(fn),
  };
}

/** `/preview` 的入口：按 op 派发到会话表。 */
function previewRequest(payload) {
  if (!previewSessions) throw new Error("预览端点没有初始化");
  const op = String(payload.op || "").trim().toLowerCase();
  const owner = String(payload.owner || "");
  const session = payload.session;
  if (op === "start") return previewSessions.start(owner, payload);
  if (op === "stop") return previewSessions.stop(owner, session);
  if (op === "list") return { sessions: previewSessions.list(owner), max: 3 };
  if (op === "screenshot") return previewSessions.screenshot(owner, session, payload);
  if (op === "snapshot") return previewSessions.snapshot(owner, session);
  if (op === "reload") return previewSessions.reload(owner, session);
  if (op === "console_logs") return previewSessions.consoleLogs(owner, session, payload);
  throw new Error(`不认识的预览操作：${op || "(空)"}`
    + "（start / stop / list / screenshot / snapshot / reload / console_logs）");
}

/** 串行执行渲染 —— 见上面那条（webRequest 监听器是每条 session 一个）。 */
function renderHtmlSnapshot(payload) {
  const job = renderChain.then(async () => {
    renderFailed = [];
    try {
      return await _renderOnce(payload);
    } finally {
      renderFailed = null;
    }
  });
  renderChain = job.catch(() => {});       // 一次失败不拖死后面的
  return job;
}

async function startRenderServer() {
  try {
    renderToken = crypto.randomBytes(24).toString("hex");
    previewSessions = createPreviewSessions({ createPage: _createPreviewPage });
    renderServer = createRenderServer({
      token: renderToken,
      render: renderHtmlSnapshot,
      preview: previewRequest,
    });
    _ensureRenderHooks();
    const port = await renderServer.listen(0);
    renderUrl = `http://127.0.0.1:${port}/render`;
    console.log(`[render] html snapshot endpoint on 127.0.0.1:${port}`);
  } catch (err) {
    renderServer = null;
    renderUrl = "";
    renderToken = "";
    console.warn(`[render] 渲染端点没起来（render_html 会报"只在桌面版可用"）：`
      + `${err && err.message ? err.message : err}`);
  }
}

function startBackend() {
  return new Promise((resolve, reject) => {
    const python = pythonExe();
    const root = backendRoot();
    backend = spawn(python, ["-m", "web"], {
      cwd: root,
      env: {
        ...process.env,
        CRANNIA_DESKTOP: "1",
        CRANNIA_API_PORT: String(API_PORT),
        //: 后端的 stdout/stderr 走管道，壳按 UTF-8 解码（`String(chunk)`）。
        //:   不设这一行时 Python 按控制台代码页写，两边的编码对不上，
        //:   小窗上那行系统异常就是一串方框。
        PYTHONIOENCODING: "utf-8",
        //: 壳生成的令牌（后端照它比对，不再自己铸一个）。
        CRANNIA_LAUNCH_TOKEN: _token,
        //: 「渲染截图」的本机端点（`render_html` 工具那条通道）。
        //:   没起来就不塞 —— 工具会如实说"只在桌面版可用"。
        ...(renderUrl ? {
          CRANNIA_RENDER_URL: renderUrl,
          CRANNIA_RENDER_TOKEN: renderToken,
        } : {}),
        //: 系统语言：界面语言"没设过"时后端按它选。
        //:   壳是唯一知道 `app.getLocale()` 的那一侧 —— 后端自己猜（`locale` 模块）
        //:   在 Windows 上给的是 `Chinese (Simplified)_China` 这种不是标签的串。
        CRANNIA_SYSTEM_LOCALE: systemLocale(),
      },
      windowsHide: true,
      stdio: ["ignore", "pipe", "pipe"]
    });
    // 诊断信息有界（64KB，留尾部）—— 理由：插件的 stderr 里可能混着凭据。
    //   它不替代 `[python]` 那两行实时回显，只是另存一份尾巴给"退不干净"时用。
    backend.stdout.on("data", (chunk) => { backendDiag.push(chunk); process.stdout.write(`[python] ${chunk}`); });
    backend.stderr.on("data", (chunk) => { backendDiag.push(chunk); process.stderr.write(`[python] ${chunk}`); });
    backend.once("error", reject);
    backend.once("exit", (code) => { if (!quitting && code) reject(new Error(`Crannia backend exited: ${code}`)); });
    waitForBackend(resolve, reject, 0);
  });
}

//: 探测时见过「有人应答、但不认我们的令牌」—— 那个端口上坐着别人。
//:   只影响最后那句错误怎么说，不参与判定。
let backendProbeForeign = false;

function waitForBackend(resolve, reject, attempt) {
  // 判据是「我们 spawn 的那个后端起来了」，不是「5000 上有人应答」。
  //
  // 原来探的是 `/ping`，而它不验令牌：机器上已经开着另一个 Crannia
  //   （安装版 `D:\cai\Crannia` 占着 5000）时，它的 `/ping`
  //   也回 200，于是壳以为自己的子进程好了，而子进程其实因 `WinError 10048`
  //   当场退出了；随后壳拿自己的令牌去问那个陌生后端，一路 403，
  //   一路卡到 60 秒超时 —— 用户看到小窗停在「加载」，真相是端口冲突。
  //   `/api/status` 要令牌，只有我们自己那份会认。
  if (backend && backend.exitCode !== null) {
    return reject(new Error(
      `后端进程退出了（code=${backend.exitCode}）—— 常见原因：端口 ${API_PORT} 已被占用`
      + "（例如已安装的 Crannia 正在运行）"));
  }
  const request = http.get(`${API_BASE}/api/status`, {
    timeout: 500,
    headers: { "X-Crannia-Token": _token },
  }, (response) => {
    let body = "";
    response.setEncoding("utf8");
    response.on("data", (c) => { body += c; });
    response.on("end", () => {
      if (response.statusCode !== 200) {
        // 403 = 应答的不是我们的人（端口被占）；连不上 = 还没起来。
        if (response.statusCode === 403) backendProbeForeign = true;
        return retryBackend(resolve, reject, attempt);
      }
      backendReady = true;                 // 令牌认了，转发有地方可去
      resolve();
    });
  });
  request.on("error", () => retryBackend(resolve, reject, attempt));
  request.on("timeout", () => { request.destroy(); retryBackend(resolve, reject, attempt); });
}

function retryBackend(resolve, reject, attempt) {
  if (attempt >= 120) {
    return reject(new Error(backendProbeForeign
      ? `后端 30 秒内没有就绪 —— 127.0.0.1:${API_PORT} 上应答的不是我们启动的后端`
        + "（令牌被拒）；端口可能被另一个进程占用"
      : "后端 30 秒内没有就绪（python -m web）"));
  }
  setTimeout(() => waitForBackend(resolve, reject, attempt + 1), 250);
}

function api(method, urlPath, timeoutMs = 8000) {
  return new Promise((resolve, reject) => {
    const req = http.request(`${API_BASE}${urlPath}`, {
      method, timeout: timeoutMs,
      headers: { "X-Crannia-Token": _token },
    }, (res) => {
      let body = "";
      res.setEncoding("utf8");
      res.on("data", (c) => { body += c; });
      res.on("end", () => {
        try { resolve({ status: res.statusCode, json: JSON.parse(body || "{}") }); }
        catch { resolve({ status: res.statusCode, json: {} }); }
      });
    });
    req.on("error", reject);
    req.on("timeout", () => { req.destroy(new Error(`${urlPath} 超时`)); });
    req.end();
  });
}

/** 启动 Agent —— 启动 GUI 就要启动对话。
 *
 *  只有 `CRANNIA_DESKTOP=1` 时只是不开浏览器，框架（Agent）还得用户手点
 *  「启动 Agent」，壳起来了但 Agent 没起，而"加载好"到底指哪一步没人说得清。
 *，小窗要等的是这一步：`/api/start` 发出去、`/api/status` 说
 *  `framework_running: true` 才算好。
 *
 *  `/api/start` 不等它返回 —— 它内部是同步跑 `_init_framework`，
 *     起得慢时那个 POST 会挂很久；我们要的是"它开始了、然后我去问状态"。
 *     （`web/server.py::api_start` 自己有 `_FRAMEWORK_STARTING` 去重闸。）
 */
async function startFramework() {
  api("POST", "/api/start").catch(() => {});          // 发起即可，别等
  const deadline = Date.now() + 60000;
  for (;;) {
    if (backend && backend.exitCode !== null && backend.exitCode !== 0) {
      throw new Error(`后端进程退出了（code=${backend.exitCode}）`);
    }
    let r;
    try { r = await api("GET", "/api/status"); } catch { r = null; }
    if (r && r.status === 200) {
      if (r.json && r.json.framework_running) return;
      if (r.json && r.json.init_error) throw new Error(`Agent 初始化失败：${r.json.init_error}`);
    }
    if (Date.now() > deadline) throw new Error("Agent 60 秒内没有就绪");
    await new Promise((r2) => setTimeout(r2, 300));
  }
}

// 后端子进程的生命周期

/** 退出前问一句「现在退会打断什么」。
 *
 *  判据：2 秒 deadline；超时/失败，按"有任务在跑"处理。
 *  这条 fail-safe 的方向是承重的：反过来写（问不出来，当没事）时，
 *  "后端卡死"与"一切正常"会让壳做出同一个动作，而前者恰恰最该问一句。
 */
function inspectQuit() {
  return life.inspectQuit(() => api("GET", "/api/status").then((r) => r.json), 2000);
}

/** 有活在跑时那一个确认框。返回 true = 真的退。
 *
 *  唯一一处 fail-open 在这里写着：问不出人也不行把人关在里面 ——
 *  弹框本身炸了（无显示环境 / 对话框子系统坏了）时照退。
 *  另一条出路是「再按一次退出」—— `askThenQuit` 那边认它（见 `quitAsking`）。
 */
async function confirmQuit(reason) {
  try {
    const dt = dialogText();
    const r = await dialog.showMessageBox({
      type: "warning",
      buttons: [dt.cancel, dt.quitConfirm],
      defaultId: 0,
      cancelId: 0,
      title: dt.quitTitle,
      message: dt.quitMessage,
      detail: reason,
    });
    return r.response === 1;
  } catch (err) {
    console.error(`[quit] 问不了用户（${err && err.message ? err.message : err}）—— 照退`);
    return true;
  }
}

/** `before-quit` 那一关：问一句 → （有活时）问用户 → 才真的退。 */
async function askThenQuit() {
  if (quitAsking) {
    // 第二次按「退出」= 不等回答了 —— 有它，这个确认框就永远关不住人。
    console.log("[quit] 再按一次退出 —— 不再等确认");
  } else {
    quitAsking = true;
    try {
      const verdict = await inspectQuit();
      if (verdict.busy) {
        const go = await confirmQuit(verdict.reason);
        if (!go) {
          console.log(`[quit] 用户取消（${verdict.reason}）`);
          quitting = false;          // 取消 = 回到"关窗只是收进托盘"那一路
          return;
        }
        console.log(`[quit] 用户确认（${verdict.reason}）`);
      }
    } finally {
      quitAsking = false;
    }
  }
  quitChecked = true;
  quitting = true;
  app.quit();
}

/** 三级降级停后端 —— 优雅 shutdown → 10s → SIGTERM → 5s → SIGKILL → 5s → 抛。
 *
 *  第一级的载体：我们这边 Python 子进程没有 `process.send`
 *，第一级是 HTTP `POST /api/shutdown`，那边回一个 `ack: true`，
 *  而不是 IPC（`child.send`）。
 *
 *  `requireGraceful`（更新交接专用）：exitCode 0
 *  但没 ack shutdown 也算不干净 —— 没有这个 ack，"自己退了"与"被人杀了"
 *  看起来一模一样（都是 0）。
 */
async function stopBackend({ requireGraceful = false } = {}) {
  if (backendStopped || !backend) return { stop: { ok: true, level: "no-process" }, request: null };
  backendStopped = true;
  let request = null;
  const result = await life.stopChild(backend, {
    graceful: async () => {
      try {
        const r = await api("POST", "/api/shutdown", 3000);
        request = { ack: !!(r && r.json && r.json.ack) };
      } catch (err) {
        request = { ack: false, error: String((err && err.message) || err) };
        throw err;                       // 送不到就往下走一级（`stopChild` 会记一句）
      }
    },
  });
  if (!result.ok) {
    console.error(`[stop] 三级都走完了后端还没退（等了 ${result.waitedMs}ms）`
      + `\n--- 后端诊断（尾部 64KB，丢了 ${backendDiag.dropped()} 字符）---\n` + backendDiag.text());
  } else if (result.level !== "graceful") {
    console.warn(`[stop] 后端是被 ${result.level} 送走的（优雅那一级没成）`
      + ` —— 丢了 ${backendDiag.dropped()} 字符诊断`);
  }
  if (requireGraceful && !life.isCleanExit(result, request)) {
    throw new Error(`后端退得不干净：${result.level}`
      + (request && request.ack ? "" : "、而且没 ack"));
  }
  return { stop: result, request };
}

/** 系统深浅切换时，把已开窗口的底色一起换掉（页面内容由渲染进程自己跟）。 */
function _syncWindowTheme() {
  const bg = nativeTheme.shouldUseDarkColors ? "#121514" : "#f7f9f6";
  for (const w of BrowserWindow.getAllWindows()) {
    try { w.setBackgroundColor(bg); } catch (e) { /* 窗口可能已销毁 */ }
  }
}

nativeTheme.on("updated", _syncWindowTheme);

/** 主窗可以给用户看了没有：框架全部就绪 + 主窗画出了第一帧。
 *
 *  两个条件各自到达的时刻不确定（框架初始化 2~3 秒，主窗加载几百毫秒），
 *  所以谁先到谁把自己那一格记下，后到的那个把门打开 —— 不放一个"猜的延迟"。
 *  小窗的动画与状态字不参与判定：它们放没放完都不再拖时间。
 */
function revealMainWindow() {
  if (!frameworkReady || !mainPainted) return;
  if (!mainWindow || mainWindow.isDestroyed()) return;
  mainWindow.show();
  //: 骨架屏的计时起点（`BootSkeleton.jsx`）。必须在 `show()` 之后发 ——
  //:   页面在隐藏期就挂好了，先发等于那 0.75 秒在窗口还藏着时走完。
  if (!mainWindow.webContents.isDestroyed()) {
    mainWindow.webContents.send("shell:reveal");
  }
  if (splash && !splash.isDestroyed()) splash.destroy();
  splash = null;
}

/** 启动彻底失败时，把提前建好的主窗收掉。
 *
 *  它一直 `show:false`，留着就是"一扇看不见的窗口"：既没有用，又会让
 *  「没有窗口了就退出」那条路以为还有人在。失败屏在小窗里，主窗不该存在。
 */
function discardMainWindow() {
  if (mainWindow && !mainWindow.isDestroyed()) mainWindow.destroy();
  mainWindow = null;
  mainPainted = false;
}

//: 首次展开占工作区的比例 —— 2026-12-10 用户在自己机器上手拉一次定下来：
//:   1494×906 @ 工作区 1707×1019（150% 缩放），即 0.875 × 0.889。
//:   所有设备的首次展开都按这组比例在各自的工作区上临时算；
//:   改它 = 改"首次展开"的形状；已有存档的机器不受影响（见 `resolveWindowGeometry`）。
const WIN_RATIO_W = 0.875;
const WIN_RATIO_H = 0.889;
//: 最小尺寸。UI 的 body 自己声明了 780×620（`packages/ui/src/styles.css`），
//:   再扣掉原生标题栏 —— 再小就是内容被裁，不是"紧凑"。
const WIN_MIN_W = 980;
const WIN_MIN_H = 680;

/** 上次的窗口尺寸（只有宽高；位置每次由 `center: true` 重新居中）。 */
function windowSizeFile() {
  return path.join(app.getPath("userData"), "window-size.json");
}

function loadWindowSize() {
  try {
    const s = JSON.parse(fs.readFileSync(windowSizeFile(), "utf8"));
    return { width: Number(s && s.width), height: Number(s && s.height) };
  } catch {
    return null;                    // 没存过 / 坏了 —— 都退回比例默认
  }
}

function saveWindowSize(width, height) {
  try {
    fs.mkdirSync(path.dirname(windowSizeFile()), { recursive: true });
    fs.writeFileSync(windowSizeFile(),
      JSON.stringify({ width: Math.round(width), height: Math.round(height) }), "utf8");
  } catch (err) {
    console.warn(`[window] 尺寸落盘失败：${err && err.message ? err.message : err}`);
  }
}

/** 当前该用的窗口几何 —— 恢复上次尺寸，没有就按比例算，都夹进工作区。
 *  启动小窗与主窗共用它，所以两者一出来就是同一个大小（交接不跳尺寸）。
 */
function resolveWindowGeometry(label) {
  const display = screen.getPrimaryDisplay();
  const geo = geometry.resolveWindowGeometry({
    workArea: display.workAreaSize,
    saved: loadWindowSize(),
    ratio: { width: WIN_RATIO_W, height: WIN_RATIO_H },
    min: { width: WIN_MIN_W, height: WIN_MIN_H },
  });
  //: 一行读数：出问题时看得出是"屏幕小"还是"存档坏"。
  console.log(`[${label}] 工作区 ${display.workAreaSize.width}×${display.workAreaSize.height}`
    + `（缩放 ${display.scaleFactor}x）⇒ ${geo.source === "saved" ? "恢复" : "按比例"}`
    + ` ${geo.width}×${geo.height}`);
  return geo;
}

/** 记住主窗的尺寸 —— 停下之后才写（拖动时 resize 是每帧触发的）。
 *  读 `getNormalBounds`：最大化时那才是用户自己定的窗口大小。
 */
function attachWindowSizePersistence(win) {
  let timer = null;
  const persist = () => {
    timer = null;
    if (win.isDestroyed()) return;
    const b = win.getNormalBounds();
    saveWindowSize(b.width, b.height);
  };
  const soon = () => {
    if (timer) clearTimeout(timer);
    timer = setTimeout(persist, 400);
  };
  win.on("resize", soon);
  win.on("maximize", soon);
  win.on("close", () => { if (timer) clearTimeout(timer); });
}

function createWindow() {
  //: 幂等 —— 正常路径在 `startFramework()` 之前建一次，恢复路径可能再调一次。
  if (mainWindow && !mainWindow.isDestroyed()) return;
  mainWindow = new BrowserWindow({
    ...resolveWindowGeometry("window"), center: true, show: false,
    //: 窗口底色跟着系统深浅走 —— 页面自己会在首屏前打 `data-theme`，
    //:   这一格管的是"页面还没画出来的那一瞬"（写死浅色 = 深色用户先闪一下白）。
    backgroundColor: nativeTheme.shouldUseDarkColors ? "#121514" : "#f7f9f6",
    icon: APP_ICON,
    webPreferences: {
      preload: path.join(__dirname, "preload.cjs"),
      //: 令牌经它进渲染进程（`preload.cjs` 读 `process.argv`）。
      //: 不用查询串：那会进历史/日志，而这里只在本进程内传。
      //: 用字符串拼接而不是模板串：模板里的右花括号会把
      //:   `tests/test_desktop_shell.py` 那个非贪婪正则提前截断
      //:   （主窗那三条断言会假红）。
      additionalArguments: ["--crannia-token=" + _token],
      nodeIntegration: false, contextIsolation: true, sandbox: true, webSecurity: true,
      // 允许无手势自动播放。
      //   判据：那个"兼容性警告"弹窗是框架事件触发的，不是用户点出来的
      //   （"手动切自动"那条能播出来，是因为那次点击本身就是一个用户手势）。
      //   没有这一格，`.play()` 会被自动播放策略拦掉 —— 而且是静默的
      //   （rejection 被吞掉），用户看到一屏看着对、就是没声音的警告。
      autoplayPolicy: "no-user-gesture-required",
    }
  });
  // 不许有兜底值 —— 不要写成
  //   `process.env.VITE_DEV_SERVER_URL || "http://127.0.0.1:5173"`，
  //   否则下面那个 `if (devUrl)` 恒真，`else` 那条（`loadFile(dist)`）
  //   是死代码，构建产物从来没被跑过（`npm run desktop` 只会去连
  //   一个没人在听的 5173，窗口一片白）。
  //   所以判据是只有显式给了才走 dev：`npm run dev` 里那个 vite 分支会设它。
  const devUrl = process.env.VITE_DEV_SERVER_URL || "";
  // dev：渲染进程挂在 vite（5173），走它的同源代理转发 /api /ping /static 到后端。
  // 打包：页面来自 `crannia-app://app`，`/api` 一族由 `handleProtocolRequest`
  //      同源转给后端 —— 两条路都是"页面与它的 fetch 同一个 origin"，
  //      所以后端始终不需要 CORS。
  // 不传 `?api=http://127.0.0.1:<port>`（那是页面在 `file://` 下
  //    跨源直连后端用的；现在同源，`baseUrl` 该是空串）。
  //    `apps/desktop/src/main.jsx` 那边的 `get("api") || ""` 一个字不用改 ——
  //    不传就是空串，正是我们要的那一路。
  if (devUrl) mainWindow.loadURL(devUrl);
  else mainWindow.loadURL(`${SCHEME}://app/`);
  // ── 小窗 → 主窗的交接 ──────────────────────────────────────
  //
  // 主窗是后端 HTTP 一起来就建的（见 `whenReady`），所以它画画的时候后端
  //   还在初始化框架。这里只记下"第一帧好了"；真正开门由 `revealMainWindow`
  //   在两个条件都到时做（另一个是 `framework_running`）。
  //   交接点仍是"画好了才显示"——提前关小窗会露出一块白屏。
  // 不再等那句「准备就绪」：用户要的是后端就绪即进门，
  //   动画/台词放没放完不是判据（2026-12-10）。
  mainWindow.once("ready-to-show", () => {
    mainPainted = true;
    revealMainWindow();
  });

  // 用户拉过的那一档尺寸要落盘：下次开就是它（仍然居中）。
  //   注意只挂主窗 —— 小窗的尺寸是跟着主窗算出来的，不是用户的偏好。
  attachWindowSizePersistence(mainWindow);

  // 默认菜单收掉之后，开发期要用的两个快捷键自己接（出货包里不需要）：
  //   F12 开发者工具 · Ctrl/Cmd+R 重载。只在未打包时挂 —— 用户手里不该有
  //   "随手重载" 这种把正在进行的一轮打断的入口。
  if (!app.isPackaged) {
    mainWindow.webContents.on("before-input-event", (event, input) => {
      if (input.type !== "keyDown") return;
      const key = String(input.key || "");
      if (key === "F12") {
        event.preventDefault();
        mainWindow.webContents.toggleDevTools();
      } else if ((input.control || input.meta) && key.toLowerCase() === "r") {
        event.preventDefault();
        mainWindow.webContents.reload();
      }
    });
  }

  bridgeRenderer(mainWindow, "renderer");
  // 右键复制 / 粘贴（只看主窗 —— 小窗没有可编辑的东西，
  //   而它那两句随机句也不值得给它配一个菜单）。
  attachContextMenu(mainWindow);

  // ── 布局探针（`CRANNIA_UI_PROBE=1` 才开）──
  //
  // 判据："该滚的滚、不该长的别长" 是一个读数，不是一句断言。
  // `.shell` 高 == 窗口高（没被内容撑大）· `.conversation` 的 `scrollHeight > clientHeight`
  // （内容装不下、正在滚）—— 两条同时成立才算对。
  // 只在开了环境变量时才跑，且只读（不碰任何状态）。
  // ── 截图钩子（`CRANNIA_UI_SHOT=<png 路径>` 才开）──
  //
  // 判据：纯样式改动，眼睛是唯一可靠的验收工具 —— 这个钩子把目视检查变成自动截图。
  // 延迟可用 `CRANNIA_UI_SHOT_DELAY`（毫秒，默认 15s）调 —— 要在那一屏出现之后截。
  // 只读：`capturePage()` 不碰页面状态。
  if (process.env.CRANNIA_UI_SHOT) {
    const delay = Number(process.env.CRANNIA_UI_SHOT_DELAY || 15000);
    setTimeout(async () => {
      try {
        // `CRANNIA_UI_CLICK=<css 选择器>`：截图之前先点一下 ——
        //   判据："点了按钮才崩" 那类 bug，光截静止画面看不见。
        //   只点一次、且只点第一个匹配（照 `querySelector` 的语义）。
        const sel = process.env.CRANNIA_UI_CLICK;
        if (sel) {
          const clicked = await mainWindow.webContents.executeJavaScript(
            `(() => { const el = document.querySelector(${JSON.stringify(sel)}); if (!el) return false; el.click(); return true; })()`
          );
          console.log(`[shot] click ${sel} -> ${clicked}`);
          await new Promise((r) => setTimeout(r, 900));   // 等 React 渲染完再截
        }
        const img = await mainWindow.webContents.capturePage();
        require("node:fs").writeFileSync(process.env.CRANNIA_UI_SHOT, img.toPNG());
        console.log(`[shot] 已保存 ${process.env.CRANNIA_UI_SHOT}`);
      } catch (err) {
        console.error("[shot] 失败:", err);
      }
    }, delay);
  }

  if (process.env.CRANNIA_UI_PROBE === "1") {
    // 还带一条负对照：量完一次之后，当场把修复撤掉再量一次 ——
    //   两次读数若一样，说明"修好了"是碰巧（验证要先能看见它坏，再谈它好）。
    const probe = `(() => {
      const q = (s) => document.querySelector(s);
      const box = (el) => el ? [el.clientWidth, el.clientHeight, el.scrollHeight] : null;
      // 量底部那一格离侧栏底边还有多远。
      //   设置按钮会随对话列表伸缩而移动 —— 这是布局读数，眼睛看不准，量一下才有数。
      //   不能只量 'fr.bottom <= sr.bottom'（「在不在框里」）：
      //   footer 在框里，但下面可能还有一大片空白，会对着明显坏掉的界面报正常。
      //   所以现在报的是差值（像素）：钉在底部时它 ≈ 侧栏的 padding-bottom（13）。
      const side = q('.sidebar'), foot = q('.sidebar footer');
      const sr = side ? side.getBoundingClientRect() : null;
      const fr = foot ? foot.getBoundingClientRect() : null;
      const read = () => JSON.stringify({
        shell: box(q('.shell')), main: box(q('.main')),
        conv: box(q('.conversation')), body: document.body.scrollHeight,
        side: box(side), foot: box(foot),
        //: null = 没量到（选择器不对 / 还没渲染）—— 不是 0（读不到 ≠ 0）。
        footGap: (sr && fr) ? Math.round(sr.bottom - fr.bottom) : null,
      });
      const withFix = read();
      const undo = document.createElement('style');
      undo.textContent = '.shell{grid-template-rows:auto !important}'
        + '.main{min-height:auto !important}';
      document.head.appendChild(undo);
      const withoutFix = read();
      undo.remove();
      return JSON.stringify({
        win: [window.innerWidth, window.innerHeight],
        msgs: document.querySelectorAll('.message').length,
        withFix: JSON.parse(withFix), withoutFix: JSON.parse(withoutFix),
      });
    })()`;
    setInterval(() => {
      mainWindow.webContents.executeJavaScript(probe)
        .then((r) => console.log(`[probe] ${r}`))
        .catch(() => {});
    }, 8000);
  }
  mainWindow.webContents.setWindowOpenHandler(({ url: externalUrl }) => {
    try { const parsed = new URL(externalUrl); if (["http:", "https:"].includes(parsed.protocol)) shell.openExternal(externalUrl); } catch {}
    return { action: "deny" };
  });
  mainWindow.on("close", (event) => { if (!quitting) { event.preventDefault(); mainWindow.hide(); } });
}

/** 提供最基础的复制 / 粘贴右键菜单。
 *
 *  需求：选择某段文字右键支持复制；发送框右键支持粘贴；
 *  发送框选中右键支持剪切和复制。
 *
 *  Electron 里没有默认右键菜单（Chromium 那套被壳关掉了），不加就是"点了没反应"。
 *
 *  为什么这一条落在主进程、而不是像会话列表那样在 React 里画一个
 *  （那套在 `App.jsx` 的 `ctxMenu`）：
 *
 *  ① 写剪贴板在渲染进程里需要权限、结果不确定 —— 确认按钮是否真的工作
 *     要在真实设备上手动点击，写代码的人做不了。，换一条不需要赌的路：Electron 的
 *     `role:"copy" / "cut" / "paste"` 由浏览器进程执行，
 *     它不经过渲染进程、不问 `navigator.clipboard`、没有权限这一步。
 *  ② 走渲染进程那条路还得给 preload 加一个 IPC 口 —— 而 preload 那份
 *     最小白名单（只放 `pathForFile` 一个）是承重的不变量
 *     （`tests/shell_probe.cjs` 逐条钉着），不该为一个右键菜单去动它。
 *
 *  只在"能编辑"或"有选中文字"时弹 —— 这一条也是承重的：
 *  会话列表那套右键菜单是页面自己画的（`App.jsx` 的 `ctxMenu`）；
 *  这里若无条件弹，就会在它上面再盖一层原生菜单（同一个右键两个菜单）。
 *，判据：`params.isEditable || params.selectionText`，两个都不是，直接返回。
 */
//: 页面推过来的生效语言（`/api/i18n` 的 `lang`）。空串 = 还没推过。
//:
//: 为什么壳还要收这一条：托盘菜单是壳画的，页面里的 `t()` 到不了那里；
//:   而改界面语言时页面只是整页重载，壳进程不重启 —— 于是托盘会停在
//:   启动那一刻的语言上，与界面分叉。
//:   页面加载完、以及每次改语言重载后，都会推一次（`loadI18n` 之后）。
//: 与 `readInterfaceLanguage` 同一条轴：推过来的值优先，没推过才读文件。
let shellLanguage = "";

//: 壳这一侧生效的界面语言码（`zh / zh-tw / en / fr / ru`）。
//: 与 `readInterfaceLanguage` 同一条轴：页面推过来的值优先，没推过才读文件；
//: 认不出的一律按英文（而不是中文 —— 猜成中文等于替用户选了他的语言）。
function shellMenuLanguage() {
  return shellLang.normalizeLanguage(shellLanguage || readInterfaceLanguage()) || "en";
}

//: 原生菜单（右键 / 托盘）的文案。它们由壳绘制，不经过页面的 `/api/i18n`，
//: 所以语言判据要在这里再取一次 —— 与 `readInterfaceLanguage` 同一个来源。
function menuText() {
  switch (shellMenuLanguage()) {
    case "zh":
      return { cut: "剪切", copy: "复制", paste: "粘贴", selectAll: "全选",
               search: "在浏览器内搜索",
               open: "打开 Crannia", newChat: "新建对话",
               restart: "重启 Crannia", quit: "退出" };
    case "zh-tw":
      return { cut: "剪下", copy: "複製", paste: "貼上", selectAll: "全選",
               search: "在瀏覽器內搜尋",
               open: "開啟 Crannia", newChat: "新對話",
               restart: "重新啟動 Crannia", quit: "結束" };
    case "fr":
      return { cut: "Couper", copy: "Copier", paste: "Coller",
               selectAll: "Tout sélectionner",
               search: "Rechercher dans le navigateur",
               open: "Ouvrir Crannia", newChat: "Nouveau chat",
               restart: "Redémarrer Crannia", quit: "Quitter" };
    case "ru":
      return { cut: "Вырезать", copy: "Копировать", paste: "Вставить",
               selectAll: "Выбрать все",
               search: "Искать в браузере",
               open: "Открыть Crannia", newChat: "Новый чат",
               restart: "Перезапустить Crannia", quit: "Выйти" };
    default:
      return { cut: "Cut", copy: "Copy", paste: "Paste", selectAll: "Select All",
               search: "Search in browser",
               open: "Open Crannia", newChat: "New conversation",
               restart: "Restart Crannia", quit: "Quit" };
  }
}

//: 壳自己弹的系统对话框的文案（退出确认 / 重启确认 / 报错兜底）。
//: 与 `menuText()` 同一条轴：它们都是壳绘制、不经过页面的 `/api/i18n`。
function dialogText() {
  switch (shellMenuLanguage()) {
    case "zh":
      return { ok: "知道了",
               cancel: "取消",
               quitTitle: "有任务正在跑",
               quitMessage: "现在退出会打断它。",
               quitConfirm: "仍然退出",
               restartTitle: "重启 Crannia",
               restartMessage: "当前 Crannia 有未完成的任务，仍然重启？",
               restartConfirm: "仍然重启" };
    case "zh-tw":
      return { ok: "知道了",
               cancel: "取消",
               quitTitle: "有任務正在執行",
               quitMessage: "現在結束會中斷它。",
               quitConfirm: "仍要結束",
               restartTitle: "重新啟動 Crannia",
               restartMessage: "Crannia 有未完成的任務，仍要重新啟動嗎？",
               restartConfirm: "仍要重新啟動" };
    case "fr":
      return { ok: "OK",
               cancel: "Annuler",
               quitTitle: "Une tâche est en cours",
               quitMessage: "Quitter maintenant l'interrompra.",
               quitConfirm: "Quitter quand même",
               restartTitle: "Redémarrer Crannia",
               restartMessage: "Crannia a des tâches inachevées. Redémarrer quand même ?",
               restartConfirm: "Redémarrer quand même" };
    case "ru":
      return { ok: "ОК",
               cancel: "Отмена",
               quitTitle: "Задача выполняется",
               quitMessage: "Если выйти сейчас, она прервётся.",
               quitConfirm: "Всё равно выйти",
               restartTitle: "Перезапустить Crannia",
               restartMessage: "В Crannia есть незавершённые задачи. Всё равно перезапустить?",
               restartConfirm: "Всё равно перезапустить" };
    default:
      return { ok: "OK",
               cancel: "Cancel",
               quitTitle: "A task is running",
               quitMessage: "Quitting now will interrupt it.",
               quitConfirm: "Quit anyway",
               restartTitle: "Restart Crannia",
               restartMessage: "Crannia has unfinished tasks. Restart anyway?",
               restartConfirm: "Restart anyway" };
  }
}

function attachContextMenu(win) {
  win.webContents.on("context-menu", (_e, params) => {
    const p = params || {};
    const sel = String(p.selectionText || "").trim();
    if (!p.isEditable && !sel) return;                 // 见上面那条：让页面自己的菜单活着

    //: `editFlags` 是 Electron 按这一刻的编辑状态算出来的（能不能剪/能不能粘）。
    //: 缺字段时按"能"处理（`!== false`）—— 宁可让用户点了没反应，
    //: 也不要因为壳的某个版本没给这一格而明明能粘却灰着。
    const f = p.editFlags || {};
    const m = menuText();
    const tpl = p.isEditable
      ? [
        { role: "cut", label: m.cut, enabled: f.canCut !== false },
        { role: "copy", label: m.copy, enabled: f.canCopy !== false },
        { role: "paste", label: m.paste, enabled: f.canPaste !== false },
        { type: "separator" },
        { role: "selectAll", label: m.selectAll },
      ]
      // 非编辑区：只有"复制"这一条（对应"选择某段文字右键支持复制"）。
      : [{ role: "copy", label: m.copy }];
    // 选中了文字就多一条「在浏览器内搜索」—— 编辑区与非编辑区都给。
    //   选中的原文进默认浏览器；引擎固定 Bing（不随地区漂）。
    if (sel) {
      tpl.push({ type: "separator" });
      tpl.push({
        label: m.search,
        click: () => {
          try {
            shell.openExternal("https://www.bing.com/search?q="
                               + encodeURIComponent(sel));
          } catch (err) {
            console.error(`[menu] 打开浏览器失败：${err && err.message ? err.message : err}`);
          }
        },
      });
    }
    Menu.buildFromTemplate(tpl).popup({ window: win });
  });
}

//: 页面把生效的界面语言推过来（`loadI18n` 之后，以及每次改语言
//: 整页重载之后）。托盘菜单由壳绘制，页面里的 `t()` 到不了那里；
//: 而改语言只重载页面、壳进程不重启 —— 不收这一条，托盘会一直停在
//: 启动那一刻的语言上，与界面分叉。
//: 认不出的值直接忽略：归一化回空串就"保持现状"，不许猜成中文。
ipcMain.on("shell:language", (event, lang) => {
  if (rejectForeign(event, mainWindow, ["app"], "shell:language")) return;
  const code = shellLang.normalizeLanguage(lang);
  if (!code || code === shellLanguage) return;
  shellLanguage = code;
  applyTrayMenu();
});

/** 有活在跑时那一个「仍然重启？」确认框。返回 true = 真的重启。
 *
 *  文案固定；判据与退出那条同一个 `inspectQuit()` ——
 *  问不出来 / 读不到一律按"有任务"处理（fail-safe 的方向不能反）。
 *  与 `confirmQuit` 分开写：两句话说的是两件事（"退出会打断" vs
 *  "重启会中断并重来"），合成一个模板会让其中一边在说谎。
 */
async function confirmRestart(reason) {
  try {
    const dt = dialogText();
    const r = await dialog.showMessageBox({
      type: "warning",
      buttons: [dt.cancel, dt.restartConfirm],
      defaultId: 0,
      cancelId: 0,
      title: dt.restartTitle,
      message: dt.restartMessage,
      detail: reason,
    });
    return r.response === 1;
  } catch (err) {
    // 与退出那条同一条出路的另一半：问不了人也不能把人关在里面。
    console.error(`[restart] 问不了用户（${err && err.message ? err.message : err}）—— 照常重启`);
    return true;
  }
}

/** 托盘「重启」的入口：先问有没有活，有就确认，没有就直接走。 */
async function restartFromTray() {
  if (restartAsking) return;          // 连点两下不叠两个框
  restartAsking = true;
  //: flag 必须一直占到对话框关掉为止 —— 在上面 `inspectQuit` 之后就松手，
  //:   用户在框里犹豫时再点一次托盘会叠出第二个框（两个都点"仍然重启"就重启两次）。
  try {
    let verdict;
    try {
      verdict = await inspectQuit();
    } catch (err) {
      // `inspectQuit` 自己已经按 busy 兜底；这里只是防御它被改坏。
      verdict = { busy: true, reason: `问不出来（${err && err.message ? err.message : err}）` };
    }
    if (verdict && verdict.busy) {
      const go = await confirmRestart(verdict.reason);
      if (!go) {
        console.log(`[restart] 用户取消（${verdict.reason}）`);
        return;
      }
      console.log(`[restart] 用户确认（${verdict.reason}）`);
    }
    restartApp();
  } finally {
    restartAsking = false;
  }
}

/** 彻底重启（托盘那一项）—— 先收掉后端子进程，再 `app.relaunch()`。
 *
 *  `app.exit()` 跳过 `will-quit`，收尾必须自己做，与 `splash:retry`
 *  同一条判据：裸的 `app.relaunch(); app.exit(0)` 会让旧后端成孤儿，
 *  新起的那一份绑不上端口 —— 用户看到的是"重启按了没反应"，
 *  而两次失败的原因完全不同。终端那个 shell 也一起收（`will-quit` 同样不跑）。
 */
function restartApp() {
  quitting = true;
  stopTerminal();
  stopRenderServer();
  stopBackend()
    .then(({ stop }) => {
      console.log(`[restart] 后端已停（${stop.level}，${stop.waitedMs}ms），正在重启`);
    })
    .catch((err) => {
      console.error(`[restart] 收尾时出错（照常重启）：${err && err.message ? err.message : err}`);
    })
    .finally(() => { app.relaunch(); app.exit(0); });
}

/** 托盘「新建对话」：把主窗叫出来，再让页面打回草稿屏。
 *
 *  页面那一侧只认 `shell:new-chat` 一个具名频道（与 `shell:reveal` 同一条
 *  最小白名单）。窗口可能还在加载（壳先建窗、页面后到）—— 等
 *  `did-finish-load` 再发，否则那条消息会丢，用户看到的是"点了没反应"。
 *  真正的 `/clear` 由页面推迟到下一句发出时（与左栏「新建任务」同一条判据），
 *  这里只负责"打回草稿屏"。
 */
function newChatFromTray() {
  const win = mainWindow;
  if (!win) return;
  try { win.show(); } catch { /* 窗口已经没了：下面的 send 也会抛，各自接住 */ }
  try { win.focus(); } catch { /* 同上 */ }
  const send = () => {
    try { win.webContents.send("shell:new-chat"); }
    catch (err) {
      console.error(`[tray] 新建对话信号发不出去：${err && err.message ? err.message : err}`);
    }
  };
  try {
    if (win.webContents.isLoading()) win.webContents.once("did-finish-load", send);
    else send();
  } catch {
    send();                            // 读不到状态就照发一次（别静默）
  }
}

function trayMenuTemplate() {
  const mt = menuText();
  return [
    { label: mt.open, click: () => mainWindow?.show() },
    { label: mt.newChat, click: () => { newChatFromTray(); } },
    { type: "separator" },
    //: 「彻底重启」：壳 + 后端一起重来（不同于设置页那个"重启框架"，
    //:   那个只重启后端的那一套，壳本身不动）。会中断正在进行的一轮；
    //:   有活在跑时先弹一句"仍然重启？"（`restartFromTray`）。
    { label: mt.restart, click: () => { restartFromTray(); } },
    { label: mt.quit, click: () => { quitting = true; app.quit(); } },
  ];
}

/** 按当前语言重画托盘菜单；托盘不存在 / 已销毁时安静跳过。 */
function applyTrayMenu() {
  if (!tray || (typeof tray.isDestroyed === "function" && tray.isDestroyed())) return;
  try {
    tray.setContextMenu(Menu.buildFromTemplate(trayMenuTemplate()));
  } catch (err) {
    console.warn(`[tray] 重画菜单失败：${err && err.message ? err.message : err}`);
  }
}

function createTray() {
  //: 托盘不是启动的必要条件：Linux 桌面（尤其 WSLg / 精简会话）可能没有
  //: StatusNotifier 宿主，`new Tray` 会抛。抛了就说一句，主窗照常起。
  try {
    tray = new Tray(APP_ICON); tray.setToolTip("Crannia");
    applyTrayMenu();
    tray.on("click", () => mainWindow?.show());
  } catch (err) {
    console.warn("[tray] 托盘不可用（本桌面没有托盘宿主）：" + (err && err.message ? err.message : err));
  }
}
// ── 退出的两关 ──────────────────────────────────────────────────────
//
//   `before-quit`：问一句「现在退会打断什么」—— 有活在跑就问用户。
//   `will-quit`  ：收尾 —— 三级降级把后端子进程停掉，然后才真的走。
//
// 两关都 `preventDefault()` 一次再自己重入（各有一个 flag）——
//    这是 Electron 里做异步收尾的标准形状：同步那一关不许 await。
// 收尾失败（三级都走完它还赖着）也要让人退得出去 —— 只是出声：
//    卡在一个退不掉的窗口里，比"退出时丢了一份诊断"坏得多。
app.on("before-quit", (event) => {
  if (quitChecked) return;
  event.preventDefault();
  askThenQuit();
});
app.on("will-quit", (event) => {
  // 延后开小窗的计时器也要收掉 —— 退出途中别再冒出一扇窗口。
  //   （不带花括号：结构层读者按 `[^}]*stopBackend()` 找这一关的收尾，
  //    在这一行前面插一个 `}` 会让它当场红。）
  if (splashTimer) clearTimeout(splashTimer);
  splashTimer = null;
  // 终端那个 shell 也要收掉 —— 它是主进程起的子进程，主进程走了它不该成孤儿。
  stopTerminal();
  // 渲染端点也一起关（它只为本机工具活着）。
  stopRenderServer();
  if (backendStopped) return;
  event.preventDefault();
  stopBackend()
    .then(({ stop }) => {
      console.log(`[stop] 后端已停（${stop.level}，${stop.waitedMs}ms）`);
      app.exit(0);
    })
    .catch((err) => {
      console.error(`[stop] 收尾时出错：${err && err.message ? err.message : err}`);
      app.exit(1);
    });
});
