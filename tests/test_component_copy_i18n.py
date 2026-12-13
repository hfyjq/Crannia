#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""组件状态 / 体检 / MCP 连接的后端文案必须四语齐全。

## 为什么需要它

这些句子是中文写死的（`tr("…")`），不进前端 `t("…")` 的扫描面；
`test_i18n_coverage` 只扫 `packages/ui/src/**`。于是漏一句的结果是：
英文/法文/俄文/繁中界面里那一格回落中文，而没有东西会红。

## 判据

1. 三份后端源文件里每个 `tr("…")` 的中文键，四张表里都能查到；
2. 占位符逐种计数相等（`%s` / `%d` / `%r` / `%(name)s`）——
   少一个 `%s` 就是运行期 `TypeError` 或吞掉一个值；
3. 两条负对照：造一个缺译文的键必须红、造一个占位符对不上的必须红。

用法：
    cd <仓库根>
    .venv/Scripts/python.exe tests/test_component_copy_i18n.py

ASCII-only 输出。
"""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

_FILES = ("core/component_status.py", "mcpx/manager.py", "core/skill_doctor.py")
_LANGS = ("en", "fr", "ru", "zh-TW")
_PH = re.compile(r"%\([A-Za-z_]\w*\)[sdrf]|%[sdrf]|\{[A-Za-z_][\w.]*\}")

_PASS = 0
_FAILED: list[str] = []


def check(label: str, cond: bool, detail: str = "") -> None:
    global _PASS
    if cond:
        _PASS += 1
        print("  [ok]   %s" % label)
    else:
        _FAILED.append(label)
        print("  [FAIL] %s%s" % (label, ("  -- " + detail) if detail else ""))


def _keys() -> set[str]:
    out: set[str] = set()
    for rel in _FILES:
        tree = ast.parse((_ROOT / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name) and node.func.id == "tr"):
                continue
            if node.args and isinstance(node.args[0], ast.Constant) \
                    and isinstance(node.args[0].value, str):
                out.add(node.args[0].value)
    return out


def _pack(lang: str) -> dict:
    return json.loads((_ROOT / "locales" / (lang + ".json")).read_text("utf-8"))


def main() -> int:
    keys = _keys()
    check("扫到后端文案（否则下面空转）", len(keys) >= 40, repr(len(keys)))
    packs = {lang: _pack(lang) for lang in _LANGS}
    for lang in _LANGS:
        miss = sorted(k for k in keys if k not in packs[lang])
        check("%s 包覆盖后端文案" % lang, not miss, repr(miss[:5]))
    bad = []
    for k in keys:
        for lang in _LANGS:
            v = packs[lang].get(k)
            if v is None:
                continue
            if sorted(_PH.findall(k)) != sorted(_PH.findall(v)):
                bad.append((lang, k[:40], sorted(_PH.findall(k)),
                            sorted(_PH.findall(v))))
    check("四语的占位符与原文逐种相等", not bad, repr(bad[:3]))

    # 负对照：缺一条 / 占位符少一个，都必须被抓出来
    fake = {"存在的一句": "Exists"}
    miss = [k for k in ("存在的一句", "没译的一句") if k not in fake]
    check("负对照：漏译文会被抓", miss == ["没译的一句"], repr(miss))
    k = "工具 %r 的 inputSchema 不合法：%s"
    v = "Tool %r has an invalid inputSchema"
    check("负对照：占位符少一个会被抓",
          sorted(_PH.findall(k)) != sorted(_PH.findall(v)), "")

    print("")
    print("%d tests: %d passed, %d failed" % (_PASS + len(_FAILED), _PASS,
                                              len(_FAILED)))
    if _FAILED:
        print("FAILED: " + " | ".join(_FAILED))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
