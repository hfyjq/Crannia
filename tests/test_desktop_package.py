#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""打包链 —— electron-builder 那份配置的读者。

    .venv/Scripts/python.exe tests/test_desktop_package.py

## 它治什么

打包配置的坏法全在"少了一样东西"上，而那样东西只有在真跑的时候才现形：

  · `extraResources` 的 `to:` 与 `main.cjs` 里查的路径对不上
    -> 包能装能开，后端起不来（而报错是一句 `spawn` 的 cwd 不存在）
  · 白名单漏了一个目录 -> 包里少了 `core/`，起来就 ImportError
  · 白名单写宽了 -> `.env`（明文凭据）/ `data/`（用户的记忆库）/
    `dist/`（539MB 的另一个包）跟着发出去，而没有任何东西会红

## 两条不变量

1. 两条 `extraResources` 的 `to:` 必须与代码里查的路径一致（上面第一条）。
2. 白名单只能是白名单 —— 它里面不许出现会把仓库根整个吞进来的写法
   （`**/*` · `.` · 空串）。这条是防呆：打包配置被"顺手改成排除法"的那一刻，
   这条读者就红，而不用等到有人拿到一个装着 `.env` 的安装包。

## 关于"真打过没有"

这一份不打包（打一次要一两分钟 + 几百 MB）。但它会在产物在的时候
  把真包也验一遍（`[ok] 真产物`那几条）；产物不在就明说跳过了什么
  （不许静默通过）。

ASCII-only 输出（Windows 控制台默认 GBK）。
"""

from __future__ import annotations

import fnmatch
import json
import posixpath
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_HERE))

from _sandbox import prod_diff, prod_snapshot, sandbox            # noqa: E402

_PASS = 0
_FAIL = 0
_FAILED: list[str] = []

_CFG = _ROOT / "apps" / "desktop" / "electron-builder.config.mjs"
_SHELL_DIR = _ROOT / "apps" / "desktop"
_MAIN = _SHELL_DIR / "main.cjs"
_PKG = _ROOT / "package.json"
_UNPACKED = _ROOT / "apps" / "desktop" / "release" / "win-unpacked"


def check(desc: str, ok: bool, note: str = "") -> None:
    global _PASS, _FAIL
    print("  [%s] %s%s" % ("ok" if ok else "!!", desc,
                           ("  -- " + note) if note and not ok else ""))
    if ok:
        _PASS += 1
    else:
        _FAIL += 1
        _FAILED.append(desc)


def _load_config() -> dict:
    """把那份 ESM 配置当 JSON 拿回来（`node --input-type=module`）。"""
    node = shutil.which("node") or "node"
    script = ("import(process.argv[1]).then(m => "
              "console.log(JSON.stringify(m.default)))"
              ".catch(e => { console.error(String(e)); process.exit(1) })")
    r = subprocess.run([node, "--input-type=module", "-e", script, _CFG.as_uri()],
                       capture_output=True, text=True, encoding="utf-8",
                       cwd=str(_ROOT), timeout=120)
    if r.returncode != 0:
        raise SystemExit("配置读不动：%s" % ((r.stderr or r.stdout or "")[-400:]))
    return json.loads(r.stdout.strip().splitlines()[-1])


# ----------------------------------------------------------------------

def test_the_config_is_loadable_and_sane():
    cfg = _load_config()
    check("★ 配置**读得动**（ESM 能被 node import —— 它坏起来是打包那一刻才报）",
          isinstance(cfg, dict) and bool(cfg))
    check("★ `asar` 开着（前端产物要进 asar）", cfg.get("asar") is True)
    check("★ 三个字段都在：appId / productName / artifactName",
          all(cfg.get(k) for k in ("appId", "productName", "artifactName")))
    check("★ 产物目录在 `apps/desktop/release`（.gitignore 里有它）",
          "release" in str(cfg.get("directories", {}).get("output", "")),
          str(cfg.get("directories")))
    check("★ 入口写明了（electron-builder 认 `extraMetadata.main`）",
          cfg.get("extraMetadata", {}).get("main") == "apps/desktop/main.cjs",
          repr(cfg.get("extraMetadata")))


def test_the_install_share_is_trimmed():
    """安装期那两笔"搬了但没用"的东西：一笔已关，一笔真机实测装不上。

    判据不是"配置里写着这两个键"，而是它们各自买的那件事：
      · 语言包只留中英：否则 `locales/` 49 MB 里有 50 多个 `.pak` 没读者；
      · zip 归档：2026-11-15 真机实测解压失败（「Error opening ZIP file」），
        而且安装器在失败前已经把安装目录清空。所以这一条现在是反向的：
        谁把 `useZip: true` 加回来，这条读者当场红。
    """
    cfg = _load_config()
    langs = cfg.get("electronLanguages")
    check("★ `electronLanguages` 只留 zh-CN / en-US（49 MB -> 约 2 MB）",
          isinstance(langs, list) and sorted(langs) == ["en-US", "zh-CN"],
          repr(langs))
    check("★★ NSIS **不**用 zip 归档（真机实测装不上，见配置注释）",
          (cfg.get("nsis") or {}).get("useZip") is not True,
          repr((cfg.get("nsis") or {}).get("useZip")))


def test_the_shipped_config_carries_no_local_preferences():
    """出厂 `config.yaml` 里不许有开发机的选择。

    这个文件会原样进安装包，而且首次启动就被搬到数据根、之后升级永不覆盖
    —— 错一次的代价是永久的（`设计原则` 第 28 条）。

    两条判据：
      · `channel.default` 是中性值：没有 IM 通道，由首启引导问用户；
      · `update` 段不钉清单地址：钉一条就把 `DEFAULT_MANIFEST_URLS` 盖死，
        以后换源改代码不生效。
    """
    import yaml
    path = _ROOT / "config.yaml"
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    channel = cfg.get("channel") or {}
    check("★★ 出厂配置不指定厂商通道（首启引导让用户选）",
          str(channel.get("default") or "") == "cli_channel",
          repr(channel.get("default")))
    update = cfg.get("update") or {}
    pinned = {k: v for k, v in update.items() if "manifest" in str(k)}
    check("★★ 出厂配置不钉清单地址（钉了就把代码里的默认值盖死）",
          not pinned, repr(pinned))


def test_the_two_paths_agree_with_the_shell():
    """不变量 1 —— `to:` 与代码里查的路径必须逐字对上。"""
    cfg = _load_config()
    main = _MAIN.read_text(encoding="utf-8")
    extra = cfg.get("extraResources") or []
    tos = {e.get("to") for e in extra}
    check("★ 恰好三条 `extraResources`（Python 那套 + 自带运行时 + 前端 `app/ui`）",
          tos == {"app", "primary-runtime", "app/ui"}, repr(tos))

    base = [e for e in extra if e.get("to") == "app"][0]
    check("★ ① Python 那套的 `from` 是**仓根**（白名单在后面收窄）",
          str(base.get("from")).rstrip("/\\").endswith(str(_ROOT.name))
          or Path(str(base.get("from"))).resolve() == _ROOT,
          repr(base.get("from")))
    check("★★ 它与 `main.cjs::backendRoot()` 对得上"
          "（打包时那里取 `resourcesPath/app`）",
          'path.join(process.resourcesPath, "app")' in main, "")

    rt = [e for e in extra if e.get("to") == "primary-runtime"][0]
    check("★ ② 自带运行时的 `from` 指向 `prepare_runtime.py` 的产物目录",
          "runtime" in str(rt.get("from")) and "primary-runtime" in str(rt.get("from")),
          repr(rt.get("from")))
    check("★★ 它与 `main.cjs::pythonExe()` 对得上"
          "（那里查 `primary-runtime/python/<python.exe|python>`）",
          '"primary-runtime", "python"' in main, "")


def test_the_whitelist_is_a_whitelist():
    """不变量 2 —— 白名单不许出现"把仓库根整个吞进来"的写法。"""
    cfg = _load_config()
    tree = [e for e in cfg["extraResources"] if e["to"] == "app"][0]["filter"]
    check("★ 它是**一份列清单**（不是空的、也不是排除法那几种）",
          isinstance(tree, list) and len(tree) >= 8, repr(tree)[:200])
    dangerous = [p for p in tree if p.strip() in ("**/*", "**", ".", "", "*")]
    check("★★★ 里面**没有**会把仓库根整个吞进来的写法",
          not dangerous, repr(dangerous))
    for need in ("core/**/*", "bus/**/*", "web/**/*", "channels/**/*",
                 "providers/**/*", "skills/**/*", "config.yaml",
                 "SKILL_SPEC.md"):
        check("   白名单里有 `%s`（少了它 = 包里起不来/缺文档）" % need, need in tree)
    #: 随包的 ripgrep（`core/rg.py` 的执行层）：漏了 = 装出来的包里
    #:   没有二进制，`grep` 当场报错。判据是"用户装一次就齐活，不另装依赖"。
    check("★★ 白名单里有 `vendor/ripgrep/**/*`（随包的 rg 二进制）",
          "vendor/ripgrep/**/*" in tree, repr(tree)[:200])
    _rg_bin = _ROOT / "vendor" / "ripgrep" / "win32-x64" / "rg.exe"
    check("★ 那个二进制真的在树里（不在 = 打包会静默少一样东西）",
          _rg_bin.is_file(), str(_rg_bin))
    for _name in ("LICENSE-MIT.txt", "UNLICENSE.txt", "COPYING.txt"):
        check("   许可文本 %s 跟着走（MIT 的署名义务）" % _name,
              (_ROOT / "vendor" / "ripgrep" / _name).is_file())
    check("★ `.pyc` / `__pycache__` 排掉了（本机产物，不该发）",
          any("__pycache__" in p for p in tree) and any(p.endswith("*.pyc") for p in tree))
    #: 那几样危险的东西：不许出现在白名单里（出现在 = 会被发出去）。
    for bad in (".env", "PDwww", "dist/", "node_modules", "tests/", ".venv"):
        hit = [p for p in tree if p.startswith(bad) and not p.startswith("!")]
        check("★★ 白名单里**没有** `%s`（它在仓库根躺着，排除法迟早漏）" % bad,
              not hit, repr(hit))
    #: `data/` 收窄成一条：`data/settings.example.json` 是出厂基准模板，
    #:   不是用户数据（2026-11-21）。TUI 首启播种读它，缺了会报
    #:   「出厂基准读不到」，而 GUI 侧本来就一直缺这一份。
    #:   判据是「data/ 下只许这一个」，不是「不许有 data/」。
    data_hits = [p for p in tree if p.startswith("data/") and not p.startswith("!")]
    check("★★ 白名单里 `data/` 只许有出厂基准那一份",
          data_hits == ["data/settings.example.json"], repr(data_hits))
    check("★ 出厂基准那份真的在仓里",
          (_ROOT / "data" / "settings.example.json").is_file(), "")
    #: 这一条查的是 `files`（进 asar 那份），不是 `extraResources` 的 filter ——
    #:   在 `tree` 里找它会假红。
    files = cfg.get("files") or []
    check("★★ `node_modules` 被**显式排除**（electron-builder 默认会把 "
          "`dependencies` 全收进来 —— 而前端已被 vite 打成一个文件）",
          any(str(f).startswith("!node_modules") for f in files), repr(files)[:220])


def test_the_decisions_that_are_deliberately_not_made():
    """三件有意不做的 —— 把它们钉住，免得下一个人补上。"""
    cfg = _load_config()
    nsis = cfg.get("nsis") or {}
    check("★ `nsis` 没有侧栏位图这类深度定制", "installerSidebar" not in nsis, repr(nsis))
    #: `include` 现在有一个，是刻意的窄例外 ——
    #:   只换欢迎页文案（"进度条停住不是卡死"），不碰解压/复制/安装流程。
    #:判据从「不许有 include」改成「只有我们那一页、而且它只定义欢迎页」。
    inc = nsis.get("include")
    check("★ `nsis.include` 只指向我们那一页",
          str(inc).replace("\\", "/").endswith("apps/desktop/installer.nsh"), repr(inc))
    page = Path(str(inc))
    check("★ 那个文件真的存在", page.is_file(), str(inc))
    body = page.read_text(encoding="utf-8", errors="replace") if page.is_file() else ""
    # `customHeader` 是允许的：`LangString`
    #:   只能在 `!insertmacro addLangs` 之后声明，而本文件在 `installer.nsi`
    #:   之前被处理，顶层写 `LangString` 会编译失败；`customHeader` 正好在
    #:   addLangs 之后被调（`installer.nsi:45`）。它不改流程，只声明文案。
    check("★★ 它只定义欢迎页 / 卸载提醒 / 语言声明 / 入口 shim（没有 customInit 这类改流程的宏）",
          all(m in body for m in ("customWelcomePage", "customUnInstall",
                                  "customHeader", "customInstall"))
          and not any(m in body for m in ("customInit", "customUnInstallSection")),
          "")
    #: 2026-11-21：允许 `customInstall`，但只许做一件事 ——
    #:   把入口 shim 拷进已经位于 PATH 上的别名目录。判据是「不写注册表、
    #:   不改安装流程」：出现 `WriteRegStr` / `HKCU` 就红。
    check("★★ 入口 shim 只写 `bin\\crannia.cmd` 的转交器到 WindowsApps，且不写注册表",
          "WindowsApps" in body and "bin\\crannia.cmd" in body
          and "WriteRegStr" not in body and "HKCU" not in body,
          "")
    check("★★ 写的是转交器而不是拷贝（拷过去找不到旁边的运行时）",
          "FileWrite" in body and "Owner:" in body and "call $" in body,
          "")
    check("★★ 卸载先读第一行核对归属，不是见文件就删",
          "FileRead" in body and "Owner:" in body, "")
    check("★★ 卸载只删那一个 shim（不删目录、不动别人的别名）",
          'Delete "$LOCALAPPDATA\\Microsoft\\WindowsApps\\crannia.cmd"' in body, "")
    _welcome = [ln for ln in body.splitlines()
                if "LangString cranniaWelcomeText" in ln]
    _minute_word = "分钟"
    check("★★ 欢迎页文案两种语言都在，且不写死分钟数",
          len(_welcome) >= 2 and all('"' in ln for ln in _welcome)
          and not any(_minute_word in ln for ln in _welcome),
          str(_welcome)[:200])
    # 订正：那条判据钉的是旧事实 ——
    #:   "数据在 `<安装目录>\resources\app\data`、卸载会一起删"。
    #:    之后数据根在 `%APPDATA%\Crannia`，而 `deleteAppDataOnUninstall`
    #:   没开（`uninstaller.nsh` 那三条 `RMDir /r $APPDATA\…` 不执行）
    #:原文案会让用户白白备份、或以为数据没了。
    #:   判据改成三条：说清数据在哪 · 说清卸载不动它 · 给出要自己删的路径。
    check("★★ 卸载提醒说清了「数据在哪、卸载不动它」",
          all(w in body for w in ("卸载", "$APPDATA", "Crannia", "不会")), "")
    check("★★ 而且给了**要自己删的那个路径**（不是只说'不会删'）",
          "$APPDATA\\Crannia" in body, "")
    #:  #6：`deleteAppDataOnUninstall` 永不开。
    #:   开了 = 卸载时连 `%APPDATA%\Crannia`（数据根：对话 / 长期记忆 / 模型凭据）
    #:   一起删 ——  把它挪出安装目录的意义就没了。
    #:   判据是"不是真值"，不是"没写"：写成 `false` 也行，`true` 一律红。
    check("★★ `deleteAppDataOnUninstall` 没开（开了 = 卸载删掉整个数据根）",
          (cfg.get("nsis") or {}).get("deleteAppDataOnUninstall") is not True,
          repr((cfg.get("nsis") or {}).get("deleteAppDataOnUninstall")))
    check("★ 没有 `publish`（我们**不做**自动更新）", not cfg.get("publish"))
    check("★ 没有签名/公证的字段（我们没有证书）",
          "forceCodeSigning" not in cfg.get("win", {})
          and "notarize" not in cfg.get("mac", {}), "")
    check("★ 回滚**不做**（2026-09-29）—— 配置里没有任何回滚/降级开关",
          not any("downgrade" in k.lower() or "rollback" in k.lower() for k in cfg))


def test_the_scripts_and_the_frontend_build():
    pkg = json.loads(_PKG.read_text(encoding="utf-8"))
    check("★ `main` 指到壳（electron-builder 与 `electron .` 都认它）",
          pkg.get("main") == "apps/desktop/main.cjs", repr(pkg.get("main")))
    check("★ `electron-builder` 在 devDependencies 里",
          "electron-builder" in (pkg.get("devDependencies") or {}), "")
    scripts = pkg.get("scripts") or {}
    check("★ `npm run package` **先 build 再打**（产物不在 git 里，不打就发个旧前端）",
          scripts.get("package", "").startswith("npm run build") and
          "electron-builder" in scripts.get("package", ""), repr(scripts.get("package")))
    check("★ 还有一个只出目录的 `package:dir`（验的是同一套 files/extraResources）",
          "--dir" in scripts.get("package:dir", ""), repr(scripts.get("package:dir")))
    check("★ 用了**本机已装好的** electron（不去网上再下一遍）",
          "electronDist" in (_load_config() or {}), "")


#: 壳里"要打开一个文件"的三种写法 —— 一条正则管一种。
#: 必须写死形状，不能只找文件名：`main.cjs` 的注释里就提到过
#:   `renderer-gone.cjs`（讲它为什么在那儿），裸匹配文件名会把它判成引用。
_REQ_RE = re.compile(r'\brequire\(\s*"\./([^"]+)"\s*\)')
_JOIN_RE = re.compile(r'path\.join\(\s*__dirname\s*,\s*"([^"]+)"\s*\)')
#: `crannia-app://shell/…` / `crannia-app://overlay/…` —— 都由
#: `serveWebDocument(request, __dirname)` 从 asar 里取。
_SCHEME_RE = re.compile(r"://(?:shell|overlay)/([A-Za-z0-9._-]+)")
#: 壳自己的页面里相对引的素材（`splash-tree.png` 这一类）。
_HTML_REF_RE = re.compile(r'(?:src|href)="([^"#][^"]*)"')
#: 只扫真的会被壳加载的页面。 `index.html` 是 vite 的开发入口
#: （里面 `/src/main.jsx` 构建后就不存在了），扫它 = 自己打自己。
_HTML_PAGES = ("splash.html", "overlay.html")


def _norm(rel: str) -> str:
    return posixpath.normpath(rel.replace("\\", "/"))


def _shell_refs(src: str, where: str = "apps/desktop/main.cjs") -> list[tuple[str, str]]:
    """从壳的源码里抠出「它要打开哪几个文件」-> `[(相对仓根的路径, 哪种写法)]`。

    映射规则：`__dirname` 是 `apps/desktop`，打包后在 `app.asar/apps/desktop`
只要把 `apps/desktop/` 当基址、`..` 照常往上走，开发时与打包后指向同一个东西。
    """
    base = posixpath.dirname(where)
    out: list[tuple[str, str]] = []
    for m in _REQ_RE.finditer(src):
        out.append((_norm(base + "/" + m.group(1)), "require"))
    for m in _JOIN_RE.finditer(src):
        out.append((_norm(base + "/" + m.group(1)), "path.join(__dirname)"))
    for m in _SCHEME_RE.finditer(src):
        out.append((_norm(base + "/" + m.group(1)), "crannia-app://"))
    return out


def _covered(rel: str, files: list[str]) -> bool:
    """`rel` 有没有被 `files` 白名单覆盖（只认白名单，不吃 `!` 排除项）。"""
    rel = _norm(rel)
    for raw in files:
        f = _norm(str(raw))
        if f.startswith("!"):
            continue
        for suffix in ("/**/*", "/**"):
            if f.endswith(suffix):
                prefix = f[: -len(suffix)].rstrip("/")
                #: `path.join(__dirname, "dist")` 这种目录引用：它自己不在名单里，
                #: 而 `dist/**/*` 已经把它肚子里那几样全列上了，算覆盖。
                if rel == prefix or rel.startswith(prefix + "/"):
                    return True
        if rel == f or fnmatch.fnmatch(rel, f):
            return True
    return False


def _extra_ui_covers(rel: str, cfg: dict) -> bool:
    """`rel` 有没有被 `extraResources` 那条 `to: "app/ui"` 覆盖。

    前端产物不在 asar 里（2026-11-29）：它进 `resources/app/ui`，随代码包走。
    壳读它走 `main.cjs::uiRoot()`，而它的开发树回退仍然是
    `path.join(__dirname, "dist")` —— 所以这条判据必须能认出"那个目录由
    extraResources 负责，不由 `files` 负责"。
    """
    rel = _norm(rel)
    for e in (cfg.get("extraResources") or []):
        if not isinstance(e, dict):
            continue
        if str(e.get("to") or "").replace("\\", "/").rstrip("/") != "app/ui":
            continue
        try:
            frm = Path(str(e.get("from") or "")).resolve().relative_to(_ROOT)
        except (OSError, ValueError):
            continue
        base = _norm(str(frm).replace("\\", "/"))
        if rel == base or rel.startswith(base + "/"):
            return True
    return False


def _asar_files(asar: Path) -> set[str]:
    """纯 Python 读 asar 头（不依赖 `@electron/asar` —— 它只是传递依赖）。

    头部那个 `size` 字段实测比真 JSON 短 5 字节（`v0.11.617` 当场读到
    29488 / 实际 29493），所以多读一截再 `raw_decode`，别照那个数切。
    """
    with asar.open("rb") as fh:
        head = fh.read(8)
        size = struct.unpack("<I", head[4:8])[0]
        fh.seek(0)
        blob = fh.read(size + 65536)
    #: JSON 从 16 开始（0:4 pickle 头 · 4:8 长度 · 8:12 载荷长 · 12:16 串长）。
    hdr, _ = json.JSONDecoder().raw_decode(blob[16:].decode("utf-8", "replace"))
    out: set[str] = set()

    def walk(node: dict, prefix: str = "") -> None:
        for name, child in (node.get("files") or {}).items():
            if "files" in child:
                walk(child, prefix + name + "/")
            else:
                out.add(prefix + name)

    walk(hdr)
    return out


def test_every_file_the_shell_opens_is_packaged():
    """壳要打开的每一个文件都得在 `files` 白名单里。

    ## 它治的是哪一次翻车

    `v0.11.519`加了 `apps/desktop/renderer-gone.cjs`，`main.cjs` 第 17 行
    顶层 `require` 它 —— 没人把它加进 `SHELL_FILES`。于是开发时 `electron .`
    一切正常（读的是源码目录），而装出来的 exe 双击就弹：

        A JavaScript error occurred in the main process
        Error: Cannot find module './renderer-gone.cjs'

判据：开发时读哪儿 / 打包后读哪儿，必须由同一份白名单回答。
    """
    cfg = _load_config()
    files = [str(f) for f in (cfg.get("files") or [])]
    main = _MAIN.read_text(encoding="utf-8")
    refs = _shell_refs(main)

    check("setup: 从 main.cjs 抠出了引用（抠不到 = 后面几条是空的）",
          len(refs) >= 6, repr(refs))
    names = {w for _r, w in refs}
    check("setup: 三种写法都抠到了（require / path.join / 协议 URL）",
          {"require", "path.join(__dirname)", "crannia-app://"} <= names, repr(names))

    #: ① 引用的东西在源码树里真的存在（否则钉的是一个不存在的名字）。
    #:   `apps/desktop/dist` 是**构建产物**，不是源码 —— 干净检出里没有它，
    #:   而这份测试要能公开跑（公开 CI 不 build）。它的存在性由打包那一步管。
    _BUILD_OUTPUTS = ("apps/desktop/dist",)
    missing_src = [r for r, _w in refs
                   if not (_ROOT / r).exists() and r not in _BUILD_OUTPUTS]
    check("★ 引用到的文件在源码树里真的存在", not missing_src, repr(missing_src))

    #: ② 每一个都被白名单（或 `extraResources` 的 `app/ui`）覆盖
    uncovered = ["%s   <- %s" % (r, w) for r, w in refs
                 if not (_covered(r, files) or _extra_ui_covers(r, cfg))]
    check("★★★ 壳要打开的每个文件都在打包白名单里"
          "（漏一个 = 装出来的 exe 打不开；前端那一份走 `extraResources`）",
          not uncovered, "\n      ".join(uncovered))
    check("★★ ★ 前端产物**不在 asar**（在 asar 里 = `shell_sig` 每版都变）",
          not _covered("apps/desktop/dist/index.html", files)
          and _extra_ui_covers("apps/desktop/dist", cfg)
          and _extra_ui_covers("apps/desktop/dist/index.html", cfg),
          "files=%r" % ([f for f in files if "dist" in str(f)],))

    #: ③ 壳自己的页面里相对引的素材，同样要跟着走
    html_bad = []
    for name in _HTML_PAGES:
        page = _SHELL_DIR / name
        if not page.exists():
            html_bad.append("%s 不存在" % name)
            continue
        body = page.read_text(encoding="utf-8", errors="replace")
        for m in _HTML_REF_RE.finditer(body):
            ref = m.group(1)
            if ref.startswith(("http://", "https://", "data:", "#", "//")):
                continue
            rel = _norm("apps/desktop/" + ref.split("?")[0])
            if not _covered(rel, files):
                html_bad.append("%s 引的 %s 没进包" % (name, rel))
    check("★ 壳页面里的相对素材（`splash-tree.png` 这一类）也在白名单里",
          not html_bad, "; ".join(html_bad))

    #: ④ 负对照：合成的坏样本必须当场红（否则这条判据是恒真签名）
    good = 'const a = require("./helper.cjs");'
    check("负对照·好样本被认出", len(_shell_refs(good)) == 1, repr(_shell_refs(good)))
    check("负对照·好样本在名单里就放行",
          _covered("apps/desktop/helper.cjs", files + ["apps/desktop/helper.cjs"]))
    check("★★ 负对照·不在名单里就红"
          "（`renderer-gone.cjs` 那次就是这样漏的）",
          not _covered("apps/desktop/renderer-gone-absent.cjs", files))
    check("负对照·前端不再算 `files` 覆盖（它走 `extraResources`）",
          not _covered("apps/desktop/dist/index.html", files))
    check("负对照·`path.join(__dirname, \"../../crannia.ico\")` 映射到仓根",
          _shell_refs('path.join(__dirname, "../../crannia.ico")')
          == [("crannia.ico", "path.join(__dirname)")],
          repr(_shell_refs('path.join(__dirname, "../../crannia.ico")')))


_PATCHER = _ROOT / "scripts" / "patch-nsis.cjs"
_NSIS_TEMPLATE = (_ROOT / "node_modules" / "app-builder-lib" / "templates"
                  / "nsis" / "include" / "installer.nsh")


def _patcher_constants():
    """从补丁脚本里取 `TARGET` / `MARKER` —— 不在这里抄一份（抄了会漂）。"""
    node = shutil.which("node") or "node"
    code = ("const m=require(process.argv[1]);"
            "console.log(JSON.stringify([m.TARGET,m.MARKER]))")
    r = subprocess.run([node, "-e", code, str(_PATCHER)], capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=60)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout)[-300:])
    return json.loads(r.stdout.strip().splitlines()[-1])


def _run_patcher(args, timeout: int = 60):
    node = shutil.which("node") or "node"
    return subprocess.run([node, str(_PATCHER)] + list(args), capture_output=True,
                          text=True, encoding="utf-8", errors="replace",
                          timeout=timeout)


def test_the_installer_does_not_copy_itself_into_localappdata():
    """安装器不许把自己再复制一份到 `%LOCALAPPDATA%`。

    ## 为什么

    `app-builder-lib@26` 的 NSIS 模板无条件执行
    `copyFile "$EXEPATH" "$LOCALAPPDATA\\${APP_INSTALLER_STORE_FILE}"` ——
    那份拷贝是给 electron-updater 差分更新用的基底。我们没有自动更新
    （配置里写着「签名 / 公证 / 自动更新都不做」），它没有任何读者，
    代价是安装时多读多写约 370 MB，并在 `%LOCALAPPDATA%` 永久留一份。

    上游只在 27.x（alpha）才改成「有 `app-update.yml` 才拷贝」；
      26.15.3 / 26.17.0 都还是无条件，只能构建期打补丁（`scripts/patch-nsis.cjs`）。

    ## 三条判据
    ① 真模板真的被打上了（跑一次补丁，再读回来看）；
    ② `npm run package*` 先打补丁、再 electron-builder（顺序反了等于没打）；
    ③ 补丁自己分得开三种形状：未打，改掉；已打，幂等；找不到靶子，拒。
    """
    target, marker = _patcher_constants()
    check("setup: 从补丁脚本取到了靶子与标记",
          bool(target) and bool(marker), repr((target, marker)))

    r = _run_patcher([])
    check("★ 补丁脚本在真模板上跑得动",
          r.returncode == 0, (r.stderr or r.stdout)[-300:])
    text = _NSIS_TEMPLATE.read_text(encoding="utf-8", errors="replace")
    check("★★★ 真模板里**没有**那行自拷贝（约 370 MB 的纯浪费）",
          target not in text, target)
    check("★ 而且留下了可辨认的标记（幂等靠它）", marker in text)

    pkg = json.loads(_PKG.read_text(encoding="utf-8"))
    scripts = pkg.get("scripts") or {}
    for name in ("package", "package:dir"):
        s = scripts.get(name, "")
        ok = ("patch-nsis.cjs" in s and "electron-builder" in s
              and s.index("patch-nsis.cjs") < s.index("electron-builder"))
        check("★★ `npm run %s` 先打补丁再打包" % name, ok, repr(s))

    tmp = Path(tempfile.mkdtemp(prefix="lv-nsis-"))
    try:
        good = tmp / "good.nsh"
        good.write_text("# head\n" + target + "\n# tail\n", encoding="utf-8")
        r = _run_patcher(["--file", str(good)])
        body = good.read_text(encoding="utf-8")
        check("负对照·未打过的模板被改掉",
              r.returncode == 0 and target not in body and marker in body,
              repr((r.returncode, r.stdout[-120:], body[:80])))

        r2 = _run_patcher(["--file", str(good)])
        check("负对照·幂等：第二次什么都不做",
              r2.returncode == 0 and good.read_text(encoding="utf-8") == body,
              repr(r2.stdout[-120:]))

        bad = tmp / "bad.nsh"
        bad.write_text("# 上游把这一行改掉了\n", encoding="utf-8")
        r3 = _run_patcher(["--file", str(bad)])
        check("★★ 负对照·找不到靶子 -> **拒**（不许静默跳过）",
              r3.returncode != 0, repr((r3.returncode, r3.stderr[-160:])))

        ck = _run_patcher(["--check", "--file", str(good)])
        check("负对照·`--check` 能回答「打过了没有」",
              ck.returncode == 0, repr(ck.stdout[-120:]))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


_RUNNING_TEMPLATE = (_ROOT / "node_modules" / "app-builder-lib" / "templates"
                     / "nsis" / "include" / "allowOnlyOneInstallerInstance.nsh")


def _prefix_constants():
    """从补丁脚本里取「路径前缀」那处补丁的靶子/替换/标记（不在这里抄）。"""
    node = shutil.which("node") or "node"
    code = ("const m=require(process.argv[1]);"
            "console.log(JSON.stringify("
            "[m.PREFIX_TARGET,m.PREFIX_REPLACEMENT,m.PREFIX_MARKER]))")
    r = subprocess.run([node, "-e", code, str(_PATCHER)], capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=60)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout)[-300:])
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_the_running_check_has_a_path_boundary():
    """卸载器判「应用还在跑」必须按路径判，不能按字符串前缀。

    ## 为什么

    `allowOnlyOneInstallerInstance.nsh` 的 `FIND_PROCESS` / `KILL_PROCESS` 用
    `$_.Path.StartsWith('$INSTDIR', ...)` 找"这个安装目录下的进程"。
    `StartsWith` 是字符串比较：`$INSTDIR = C:\\Program` 时它命中
    `C:\\Program Files\\*` 下一切进程，卸载器的「关闭」于是把全机进程杀一遍
    （2026-11-22 真机：同机的 UU 远程被杀、远程断线）。

    ## 判据

    ① 真模板两处都换成了带路径分隔符的写法（查一处、杀一处）；
    ② 只出现一处 / 一处都没有，补丁拒，不许静默跳过；
    ③ 幂等：第二次什么都不做。
    """
    target, replacement, marker = _prefix_constants()
    check("setup: 取到了前缀补丁的三个常量",
          bool(target) and bool(replacement) and bool(marker), "")
    r = _run_patcher([])
    check("★ 补丁在真模板上跑得动", r.returncode == 0, (r.stderr or r.stdout)[-300:])
    text = _RUNNING_TEMPLATE.read_text(encoding="utf-8", errors="replace")
    check("★★★ 真模板里**没有**裸前缀判据（两处都改了）", target not in text, "")
    check("★★ 带路径分隔符的写法恰好出现 2 次（查一处、杀一处）",
          text.count(replacement) == 2, "count=%d" % text.count(replacement))
    check("★ 留下了可辨认的标记", marker in text, "")

    tmp = Path(tempfile.mkdtemp(prefix="lv-nsis-prefix-"))
    try:
        two = tmp / "two.nsh"
        two.write_text("# head\n" + target + "\n" + target + "\n", encoding="utf-8")
        r = _run_patcher(["--only", "prefix", "--file", str(two)])
        body = two.read_text(encoding="utf-8")
        check("负对照·两处都换掉",
              r.returncode == 0 and target not in body
              and body.count(replacement) == 2 and marker in body,
              repr((r.returncode, r.stdout[-120:])))
        r2 = _run_patcher(["--only", "prefix", "--file", str(two)])
        check("负对照·幂等：第二次什么都不做",
              r2.returncode == 0 and two.read_text(encoding="utf-8") == body,
              repr(r2.stdout[-120:]))

        one = tmp / "one.nsh"
        one.write_text("# head\n" + target + "\n", encoding="utf-8")
        r3 = _run_patcher(["--only", "prefix", "--file", str(one)])
        check("★★ 负对照·只出现一次 -> **拒**（应当恰好两处）",
              r3.returncode != 0, repr((r3.returncode, r3.stderr[-160:])))

        ck = _run_patcher(["--check"])
        check("负对照·`--check` 对两处补丁都给得出状态",
              ck.returncode == 0 and ck.stdout.count("已打过补丁") == 2,
              repr(ck.stdout[-200:]))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_the_real_artifact_when_it_exists():
    """产物在就顺带验一遍真的；不在就明说跳过了什么（不静默通过）。"""
    if not _UNPACKED.exists():
        print("  [--] 没找到打包产物 `apps/desktop/release/win-unpacked` ——")
        print("       这几条**跳过了**（真验要跑 `npm run package:dir`，一两分钟）。")
        print("       ★ 这不是通过，是没测到：白名单到底挡没挡住，只有那里能回答。")
        return
    res = _UNPACKED / "resources"
    check("★ 真产物：asar 在", (res / "app.asar").exists())
    check("★ 真产物：**Python 那套源码**在 `resources/app`（asar 之外，解释器读得了）",
          (res / "app" / "core").is_dir() and (res / "app" / "config.yaml").exists())
    py = res / "primary-runtime" / "python" / "python.exe"
    check("★ 真产物：**自带运行时**在，且解释器真的在那儿", py.exists(), str(py))
    for bad in (".env", "dist", "PDwww", "node_modules", ".venv", "tests"):
        check("★★★ 真产物里**没有** `resources/app/%s`" % bad,
              not (res / "app" / bad).exists(), "它**跟着发出去**了！")
    #: `data/` 收窄成一条（与打包白名单同一个判据，见上面 `data_hits` 那条）：
    #:   只许出厂基准那一份 —— 1.1.0 起 `core/settings_baseline.py` 按代码根
    #:   读它，缺了首启播种就失败。此前这里写的是"data 整个不许有"，
    #:   于是产物里那唯一一份该在的文件让它永远红。
    app_data = res / "app" / "data"
    leaked_data = (sorted(str(p.relative_to(app_data)).replace("\\", "/")
                          for p in app_data.rglob("*") if p.is_file())
                   if app_data.exists() else [])
    check("★★★ 真产物里 `resources/app/data` 只许有出厂基准那一份",
          leaked_data in ([], ["settings.example.json"]), repr(leaked_data))
    check("★★★ 真产物根目录里也没有 `.env`", not (_UNPACKED / ".env").exists())

    #: 真 asar 里，壳要打开的文件一个都不能少。
    #:   配置写对了也还不够 —— 产物是旧的同样打不开（`v0.11.519`–`616`
    #:   打出来的那几个包就是这样：配置漏了、产物也跟着漏了，而没有任何东西红）。
    packed = _asar_files(res / "app.asar")
    check("setup: asar 头解得开", len(packed) >= 8, "%d 个条目" % len(packed))
    if (res / "app" / "ui" / "index.html").is_file():
        check("★★ 真产物：前端在 `resources/app/ui`（随代码包整棵换）", True)
        check("★★ 真产物：asar 里**没有** `apps/desktop/dist`"
              "（在 = `shell_sig` 会跟着 UI 每版变）",
              not any(p.startswith("apps/desktop/dist/") for p in packed),
              repr(sorted(p for p in packed if "dist" in p)[:5]))
        refs = _shell_refs(_MAIN.read_text(encoding="utf-8"))
        absent = sorted(r for r, _w in refs
                        if not (_ROOT / r).is_dir() and r not in packed)
        check("★★★ 真产物：`main.cjs` 要打开的每个文件都在 asar 里"
              "（缺一个 = 双击 exe 弹 `Cannot find module`）", not absent,
              repr(absent))
    else:
        #: 旧产物的布局（UI 还在 asar 里）—— 这几条跳过了，不是通过。
        print("  [--] 产物是 `app/ui`/指针那版之前打的（没有 `resources/app/ui`）——")
        print("       前端布局两条 + 壳引用检查**跳过了**（新模块不可能在旧 asar 里）；")
        print("       重打一次后必红的是旧布局。")


# ----------------------------------------------------------------------

def main() -> int:
    print("=" * 62)
    print("Packaging chain (G14) -- electron-builder config")
    print("=" * 62)
    node = shutil.which("node")
    if not node:
        check("node 在 PATH 上", False,
              "node NOT on PATH -- this guard CANNOT run (and must not pass silently)")
        print("\n%d tests: %d passed, %d failed" % (_PASS + _FAIL, _PASS, _FAIL))
        return 1
    print("  [ok] node = %s" % node)
    before = prod_snapshot()
    try:
        with sandbox():
            for fn in (test_the_config_is_loadable_and_sane,
                       test_the_install_share_is_trimmed,
                       test_the_shipped_config_carries_no_local_preferences,
                       test_the_two_paths_agree_with_the_shell,
                       test_the_whitelist_is_a_whitelist,
                       test_the_decisions_that_are_deliberately_not_made,
                       test_the_scripts_and_the_frontend_build,
                       test_every_file_the_shell_opens_is_packaged,
                       test_the_installer_does_not_copy_itself_into_localappdata,
                       test_the_running_check_has_a_path_boundary,
                       test_the_real_artifact_when_it_exists):
                try:
                    fn()
                except Exception as exc:                        # noqa: BLE001
                    check(fn.__name__, False, "%s: %s" % (type(exc).__name__, exc))
    finally:
        leaked = prod_diff(before, prod_snapshot())
        check("★★ 全程**生产 `data/` 一个字节都没动**",
              not leaked, repr(leaked)[:200])
    print("\n" + "=" * 62)
    if _FAILED:
        print("FAILED:")
        for f in _FAILED:
            print("  - %s" % f)
    print("%d tests: %d passed, %d failed" % (_PASS + _FAIL, _PASS, _FAIL))
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
