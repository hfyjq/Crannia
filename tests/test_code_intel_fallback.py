"""没有语言服务器时的语法兜底。

只承诺两件事：列本文件大纲、按名字扫工作区；其余操作明确说做不到。

ASCII-only 输出。
"""

from __future__ import annotations

import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent
for p in (str(_ROOT), str(_HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)

from _sandbox import sandbox                       # noqa: E402


def _write(rel: str, text: str) -> None:
    path = Path(rel)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


_PY = """\
class Alpha:
    def method(self):
        pass

def beta():
    pass
"""

_JS = """\
export class Widget {
}
export async function buildThing() {
}
"""

_GO = """\
package main
func RunServer() {
}
"""


def test_python_outline():
    with sandbox():
        from core import code_intel_fallback as FB
        _write("workspace/a.py", _PY)
        rows = FB.outline(Path("workspace/a.py"))
        names = [r["name"] for r in rows]
        assert "Alpha" in names and "Alpha.method" in names and "beta" in names
        assert rows[0]["line"] == 1
    print("  [ok] Python 用 ast 列类 / 方法 / 函数")


def test_other_languages_outline():
    with sandbox():
        from core import code_intel_fallback as FB
        _write("workspace/b.js", _JS)
        _write("workspace/c.go", _GO)
        js = [r["name"] for r in FB.outline(Path("workspace/b.js"))]
        go = [r["name"] for r in FB.outline(Path("workspace/c.go"))]
        assert "Widget" in js and "buildThing" in js
        assert "RunServer" in go
    print("  [ok] JS / Go 按关键字识别")


def test_workspace_scan_and_query():
    with sandbox():
        from core import code_intel_fallback as FB
        _write("workspace/p/a.py", _PY)
        _write("workspace/p/b.js", _JS)
        _write("workspace/node_modules/x.js", "function hidden() {}\n")
        rows = FB.workspace(Path("workspace"), "alpha")
        assert rows and all("alpha" in r["name"].lower() for r in rows)
        all_rows = FB.workspace(Path("workspace"), "")
        assert not any("hidden" in r["name"] for r in all_rows)
    print("  [ok] 工作区扫描按名字过滤，跳过 node_modules")


def test_run_operation_uses_fallback():
    with sandbox():
        from core import code_intel as CI
        _write("workspace/a.py", _PY)
        old = CI.load_servers
        CI.load_servers = lambda root=None: []
        try:
            text = CI.run_operation("symbols", file_path="workspace/a.py")
            assert "语法兜底" in text and "Alpha" in text
            text = CI.run_operation("workspace_symbols", query="beta")
            assert "beta" in text
            text = CI.run_operation("definition", file_path="workspace/a.py")
            assert "需要真正的语言服务器" in text
        finally:
            CI.load_servers = old
    print("  [ok] 无服务器时 symbols / workspace_symbols 可用，其余明确拒绝")


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    passed = failed = 0
    for t in tests:
        try:
            t()
            passed += 1
        except Exception as e:  # noqa: BLE001
            failed += 1
            print("  FAIL  %s: %s" % (t.__name__, e))
    print("\n%d tests: %d passed, %d failed" % (passed + failed, passed, failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
