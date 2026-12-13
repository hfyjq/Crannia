#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""壳的界面语言接线 —— 源级 + 真 node 跑映射。

## 它防什么

界面语言选英文时，有两处仍跟系统语言走：

1. 托盘菜单。托盘菜单由壳（`main.cjs`）绘制，页面里的 `t()` 到不了
   那里；而改语言只整页重载、壳进程不重启 —— 启动时画的那份菜单就
   一直是启动时的语言。修法：页面在 `loadI18n` 之后把生效语言推给壳
   （`shell:language`），壳按它重画托盘。
2. 文件添加的选择框。原生 `<input type=file>` 的按钮、选择框标题由
   Chromium 按自己的界面语言渲染，而 Chromium 默认跟系统 —— 与页面选的
   语言无关。修法：用户明确选过界面语言时，在 ready 之前
   `appendSwitch("lang", …)` 把同一门下给 Chromium。

## 判据

* 映射是纯函数（`apps/desktop/shell-lang.cjs`），用真 node 逐条跑；
  认不出的标签必须回空串 —— 回中文会让一个写错的设置把界面钉死。
* `--lang` 在 `app.whenReady(` 之前下（ready 之后不生效且不报错）。
* 托盘菜单只在 `applyTrayMenu` 里 `setContextMenu` 一处 —— 启动与
  "语言变了"走同一个模板，不许各画一套（否则托盘与右键菜单会分叉）。
* 页面侧：`setShellLanguage` 的调用必须在 `loadI18n` 之后（用它的返回值）。

输出一律 ASCII（GBK 控制台）。
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_MAIN = _ROOT / "apps" / "desktop" / "main.cjs"
_PRELOAD = _ROOT / "apps" / "desktop" / "preload.cjs"
_LANG = _ROOT / "apps" / "desktop" / "shell-lang.cjs"
_APP = _ROOT / "packages" / "ui" / "src" / "App.jsx"

_PASS = 0
_FAIL = 0
_FAILED: list[str] = []


def check(desc: str, ok: bool, note: str = "") -> None:
    global _PASS, _FAIL
    print("  [%s] %s%s" % ("ok" if ok else "!!", desc,
                          ("  -- " + note) if note and not ok else ""))
    if ok:
        _PASS += 1
    else:
        _FAIL += 1
        _FAILED.append(desc)


def _node_eval(expr: str) -> str:
    """在真 node 里跑一段表达式，返回 stdout（strip 过）。"""
    script = (
        'const m = require(%s);'
        'const out = (%s);'
        'process.stdout.write(JSON.stringify(out));'
        % (json.dumps(str(_LANG)), expr)
    )
    proc = subprocess.run(["node", "-e", script], capture_output=True,
                          text=True, encoding="utf-8", timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr or "node failed")
    return proc.stdout.strip()


def test_mapping_runs_for_real() -> None:
    print("\n-- 1. 语言码映射（真 node）--")
    cases = {
        "zh": "zh", "zh-CN": "zh", "zh_cn": "zh",
        "zh-TW": "zh-tw", "zh-Hant": "zh-tw", "zh-HK": "zh-tw",
        "en": "en", "en-US": "en",
        "fr": "fr", "fr-FR": "fr",
        "ru": "ru", "ru-RU": "ru",
        "ja": "", "": "", "system": "", "bogus": "",
    }
    try:
        got = json.loads(_node_eval(
            "Object.fromEntries(%s.map((k) => [k, m.normalizeLanguage(k)]))"
            % json.dumps(list(cases))))
    except Exception as exc:                       # noqa: BLE001
        check("node can load shell-lang.cjs", False, str(exc))
        return
    check("normalizeLanguage: five codes + unknown -> empty",
          got == cases, "got %r" % (got,))
    check("unknown tags are not silently treated as Chinese",
          got.get("ja") == "" and got.get("bogus") == "")

    chromium = {
        "zh": "zh-CN", "zh-TW": "zh-TW", "en": "en-US",
        "fr": "fr", "ru": "ru", "ja": "", "": "",
    }
    try:
        got2 = json.loads(_node_eval(
            "Object.fromEntries(%s.map((k) => [k, m.chromiumLanguageOf(k)]))"
            % json.dumps(list(chromium))))
    except Exception as exc:                       # noqa: BLE001
        check("chromiumLanguageOf runs", False, str(exc))
        return
    check("chromium --lang tags are BCP-47", got2 == chromium,
          "got %r" % (got2,))


def test_main_wiring() -> None:
    print("\n-- 2. main.cjs 的接线 --")
    src = _MAIN.read_text(encoding="utf-8")
    check("main.cjs requires shell-lang.cjs",
          re.search(r'require\("\./shell-lang\.cjs"\)', src) is not None)
    check("--lang is set from the saved interface language",
          "shellLang.chromiumLanguageOf(readSavedInterfaceLanguage())" in src)
    #: 承重的是"在模块作用域里下"（主脚本同步跑完才会 emit ready），
    #:   不是它在文件里比 `app.whenReady(` 那行早 —— 那行只是注册回调。
    #:   所以判据是它待在一个顶格的 `try {` 里，而不是某个函数体内。
    check("--lang is applied at module scope (inside a top-level try)",
          re.search(r'^try \{\n'
                    r'  const _chromiumLang = shellLang\.chromiumLanguageOf\('
                    r'readSavedInterfaceLanguage\(\)\);\n'
                    r'  if \(_chromiumLang\) app\.commandLine\.appendSwitch\("lang", '
                    r'_chromiumLang\);',
                    src, re.MULTILINE) is not None)
    check("tray menu is built from one template",
          src.count("tray.setContextMenu(") == 1
          and re.search(r"function applyTrayMenu\(\)[\s\S]{0,400}?tray\.setContextMenu\(",
                        src) is not None)
    check("createTray goes through applyTrayMenu (no second copy)",
          re.search(r"function createTray\(\)[\s\S]{0,600}?applyTrayMenu\(\)", src)
          is not None)
    check("menuText prefers the language pushed by the page",
          "shellLanguage || readInterfaceLanguage()" in src)
    check("shell:language is an IPC channel with owner check",
          re.search(r'ipcMain\.on\("shell:language"[\s\S]{0,200}?rejectForeign\(',
                    src) is not None)
    check("unknown pushed values are ignored, not coerced",
          re.search(r'const code = shellLang\.normalizeLanguage\(lang\);'
                    r'[\s\S]{0,120}?if \(!code', src) is not None)


def test_shell_dialogs() -> None:
    print("\n-- 2b. 壳自己弹的对话框 --")
    src = _MAIN.read_text(encoding="utf-8")
    check("quit confirmation gets its text from dialogText()",
          re.search(r"async function confirmQuit[\s\S]{0,700}?dialogText\(\)", src)
          is not None)
    check("restart confirmation gets its text from dialogText()",
          re.search(r"async function confirmRestart[\s\S]{0,700}?dialogText\(\)", src)
          is not None)
    check("error dialog button is localized too",
          "buttons: [dialogText().ok]" in src)
    check("renderer-gone notice receives the language",
          "gone.noticeText(d, shellLanguage || readInterfaceLanguage())" in src)
    check("the English branch keeps its dialog strings",
          "Quit anyway" in src and "Restart anyway" in src and 'ok: "OK"' in src)


#: 语言表是数据，不是断言里的字面量 —— 这里写"每门该有哪些值"，
#: 断言只做变量比较（`_value(block, f) == want`）。
_MENU_LABELS = {
    "zh": {"cut": "剪切", "copy": "复制", "paste": "粘贴", "selectAll": "全选",
           "newChat": "新建对话", "quit": "退出"},
    "zh-tw": {"cut": "剪下", "copy": "複製", "paste": "貼上", "selectAll": "全選",
              "newChat": "新對話", "quit": "結束"},
    "fr": {"cut": "Couper", "copy": "Copier", "paste": "Coller",
           "selectAll": "Tout sélectionner",
           "newChat": "Nouveau chat", "quit": "Quitter"},
    "ru": {"cut": "Вырезать", "copy": "Копировать", "paste": "Вставить",
           "selectAll": "Выбрать все",
           "newChat": "Новый чат", "quit": "Выйти"},
}

_DIALOG_LABELS = {
    "zh": {"ok": "知道了", "quitConfirm": "仍然退出", "restartConfirm": "仍然重启"},
    "zh-tw": {"ok": "知道了", "quitConfirm": "仍要結束", "restartConfirm": "仍要重新啟動"},
    "fr": {"ok": "OK", "quitConfirm": "Quitter quand même",
           "restartConfirm": "Redémarrer quand même"},
    "ru": {"ok": "ОК", "quitConfirm": "Всё равно выйти",
           "restartConfirm": "Всё равно перезапустить"},
}


def _case_blocks(src: str, lang: str) -> list[str]:
    """`case "<lang>":` 到下一个分支之间的片段（菜单在前、弹框在后）。"""
    pat = re.compile(r'case "%s":(.*?)(?=\n    case "|\n    default:)'
                     % re.escape(lang), re.S)
    return pat.findall(src)


def _value(block: str, field: str) -> str:
    m = re.search(r'\b%s:\s*"([^"]*)"' % field, block)
    return m.group(1) if m else ""


def test_shell_languages() -> None:
    print("\n-- 2c. 五种界面语言 --")
    src = _MAIN.read_text(encoding="utf-8")
    check("the shell language is normalized in one place",
          re.search(r"function shellMenuLanguage\(\)[\s\S]{0,300}?"
                    r"shellLang\.normalizeLanguage\(shellLanguage \|\| "
                    r"readInterfaceLanguage\(\)\)", src) is not None)
    check("unknown language falls back to English, not Chinese",
          re.search(r"normalizeLanguage\(shellLanguage \|\| readInterfaceLanguage\(\)\)\s*"
                    r"\|\|\s*\"en\"", src) is not None)
    check("menu and dialog both have four explicit languages + a default",
          src.count('case "zh":') >= 2 and src.count('case "zh-tw":') >= 2
          and src.count('case "fr":') >= 2 and src.count('case "ru":') >= 2
          and src.count("default:") >= 2)
    for lang, want in _MENU_LABELS.items():
        blocks = _case_blocks(src, lang)
        block = blocks[0] if blocks else ""
        for field_name, expected in want.items():
            check("%s menu %s" % (lang, field_name),
                  _value(block, field_name) == expected)
    for lang, want in _DIALOG_LABELS.items():
        blocks = _case_blocks(src, lang)
        block = blocks[1] if len(blocks) > 1 else ""
        for field_name, expected in want.items():
            check("%s dialog %s" % (lang, field_name),
                  _value(block, field_name) == expected)


def test_preload_and_page_wiring() -> None:
    print("\n-- 3. preload / 页面 --")
    pre = _PRELOAD.read_text(encoding="utf-8")
    check("preload exposes setShellLanguage -> shell:language",
          re.search(r'setShellLanguage: \(lang\) => ipcRenderer\.send\("shell:language"',
                    pre) is not None)
    check("preload only sends a string (no raw ipcRenderer)",
          "String(lang || \"\")" in pre)
    app = _APP.read_text(encoding="utf-8")
    call = app.find("setShellLanguage(")
    load = app.find("loadI18n(client)")
    check("page pushes the language after loadI18n",
          call != -1 and load != -1 and call > load,
          "call=%d load=%d" % (call, load))
    check("page push is guarded for the WebUI (no bridge)",
          "typeof window.crannia.setShellLanguage" in app)


def main() -> int:
    test_mapping_runs_for_real()
    test_main_wiring()
    test_shell_dialogs()
    test_shell_languages()
    test_preload_and_page_wiring()

    print("\n" + "=" * 62)
    if _FAILED:
        print("FAILED:")
        for f in _FAILED:
            print("  - %s" % f)
    print("%d tests: %d passed, %d failed" % (_PASS + _FAIL, _PASS, _FAIL))
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
