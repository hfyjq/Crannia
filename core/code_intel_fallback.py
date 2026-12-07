"""没有语言服务器时的语法兜底。

只做两件事：列本文件的大纲、按名字扫工作区。`definition` / `references`
这类要跨文件语义的查询没有兜底 —— 它们会明确说做不到，而不是猜一个位置。

Python 用标准库 `ast`；其余语言按常见关键字做行级识别。结果是
「文件里有哪些类 / 函数」，不是类型信息。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

__all__ = ["outline", "workspace", "code_extensions"]

#: 参与工作区扫描的扩展名。
CODE_EXTS = frozenset({
    ".py", ".pyw", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx",
    ".java", ".kt", ".kts", ".scala", ".cs", ".fs", ".go", ".rs",
    ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".m", ".mm",
    ".swift", ".dart", ".rb", ".php", ".lua", ".ex", ".exs",
    ".erl", ".hs", ".ml", ".mli", ".zig", ".sh", ".ps1", ".sql",
})

_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv",
    "venv", "env", "dist", "build", ".next", ".cache", "data", "logs",
})

_TYPE_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:public\s+|private\s+|protected\s+|"
    r"internal\s+|abstract\s+|sealed\s+|final\s+|open\s+|data\s+|partial\s+)*"
    r"(class|interface|struct|enum|trait|protocol|object|module|union|type)"
    r"\s+([A-Za-z_]\w*)")
_FUNC_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:public\s+|private\s+|protected\s+|"
    r"internal\s+|static\s+|async\s+|final\s+|abstract\s+|override\s+|"
    r"suspend\s+|inline\s+|extern\s+|constexpr\s+|virtual\s+)*"
    r"(function|def|func|fn|fun|sub|proc)\s+(?:\([^)]*\)\s*)?"
    r"(?:self\.)?([A-Za-z_]\w*)")
_RUST_FN_RE = re.compile(
    r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)")
_GO_FUNC_RE = re.compile(
    r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)")


def code_extensions() -> frozenset:
    return CODE_EXTS


def _py_outline(text: str) -> list[dict]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    rows: list[dict] = []

    def walk(node, prefix: str = ""):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                name = prefix + child.name
                rows.append({"kind": "class", "name": name,
                             "line": child.lineno})
                walk(child, name + ".")
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                rows.append({"kind": "function", "name": prefix + child.name,
                             "line": child.lineno})
                walk(child, prefix + child.name + ".")
            else:
                walk(child, prefix)

    walk(tree)
    return rows


def outline(path: Path) -> list[dict]:
    """列一个文件里的类 / 函数。读不了或不是代码返回空表。"""
    if path.suffix.lower() not in CODE_EXTS:
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    if path.suffix.lower() in (".py", ".pyw"):
        rows = _py_outline(text)
        if rows:
            return rows
    rows = []
    for idx, line in enumerate(text.splitlines(), 1):
        if len(line) > 400:
            continue
        m = _FUNC_RE.match(line)
        if m:
            rows.append({"kind": "function", "name": m.group(2), "line": idx})
            continue
        m = _RUST_FN_RE.match(line)
        if m:
            rows.append({"kind": "function", "name": m.group(1), "line": idx})
            continue
        m = _GO_FUNC_RE.match(line)
        if m:
            rows.append({"kind": "function", "name": m.group(1), "line": idx})
            continue
        m = _TYPE_RE.match(line)
        if m:
            rows.append({"kind": m.group(1), "name": m.group(2), "line": idx})
    return rows


def _iter_files(root: Path):
    try:
        for path in root.rglob("*"):
            if len(_SKIP_DIRS.intersection(path.parts)):
                continue
            try:
                if path.is_file() and path.suffix.lower() in CODE_EXTS:
                    yield path
            except OSError:
                continue
    except OSError:
        return


def workspace(root: Path, query: str = "", limit: int = 100) -> list[dict]:
    """按名字扫工作区。`query` 为空时只列前 `limit` 条。"""
    want = str(query or "").strip().lower()
    rows: list[dict] = []
    for path in _iter_files(root):
        for item in outline(path):
            if want and want not in item["name"].lower():
                continue
            try:
                rel = path.relative_to(root)
            except ValueError:
                rel = path
            rows.append({"path": str(rel), "line": item["line"],
                         "kind": item["kind"], "name": item["name"]})
            if len(rows) >= limit:
                return rows
    return rows


def format_outline(rows: list[dict]) -> str:
    if not rows:
        return "没有找到符号。"
    lines = ["语法兜底（本机没有语言服务器）："]
    for row in rows:
        lines.append("  %4d  %s %s" % (row["line"], row["kind"], row["name"]))
    return "\n".join(lines)


def format_workspace(rows: list[dict], root: Path) -> str:
    if not rows:
        return "没有找到符号。"
    lines = ["语法兜底（本机没有语言服务器）："]
    for row in rows:
        lines.append("  %s:%d  %s %s" % (row["path"], row["line"],
                                         row["kind"], row["name"]))
    return "\n".join(lines)
