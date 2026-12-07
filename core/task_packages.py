"""可分享的任务包。

一个任务包是一份 YAML：标题 / 说明 / 提示词 / 参数 / 工具集 / 模型 /
输出 schema / 重试。它不注册工具，也不是定时任务的记录 —— 它是一段
「把这一轮要做的事连同约束一起写下来」的文件，可被 `/task` 调用，
也可让定时任务把 `/task <名字>` 当作那一轮的提示词。

扫描根：`tasks/`、`data/tasks/`。同名以先出现的为准。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

__all__ = ["TaskPackage", "roots", "discover", "find", "render",
           "task_listing"]

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")

_ALLOWED_KEYS = frozenset({
    "name", "title", "description", "prompt", "parameters",
    "tools", "model", "output_schema", "retries",
})
_PARAM_KEYS = frozenset({"description", "default", "required"})


@dataclass(frozen=True)
class TaskPackage:
    name: str
    title: str
    description: str
    prompt: str
    parameters: dict
    tools: Optional[frozenset]
    model: Optional[str]
    output_schema: Optional[dict]
    retries: int
    path: Path

    def defaults(self) -> dict:
        return {k: str(v.get("default")) for k, v in self.parameters.items()
                if v.get("default") is not None}


def roots() -> list[Path]:
    """扫描根，按优先级排列，去重。"""
    out: list[Path] = []
    seen: set = set()
    for path in (Path("tasks"), Path("data") / "tasks"):
        try:
            key = str(path.resolve())
        except OSError:
            key = str(path)
        if key in seen:
            continue
        seen.add(key)
        out.append(path)
    return out


def _normalise_tools(raw) -> Optional[frozenset]:
    if raw is None:
        return None
    if isinstance(raw, str):
        items = [x.strip() for x in raw.split(",")]
    elif isinstance(raw, (list, tuple)):
        items = [str(x).strip() for x in raw]
    else:
        return None
    items = [x for x in items if x]
    return frozenset(items) if items else None


def _parse_parameters(raw) -> tuple[dict, str]:
    if raw is None:
        return {}, ""
    if not isinstance(raw, dict):
        return {}, "parameters 要是对象"
    out: dict = {}
    for key, spec in raw.items():
        name = str(key or "").strip()
        if not _NAME_RE.match(name):
            return {}, "参数名不合法：%r" % key
        if spec is None:
            spec = {}
        if not isinstance(spec, dict):
            return {}, "参数 %s 的说明要是对象" % name
        extra = sorted(set(spec) - _PARAM_KEYS)
        if extra:
            return {}, "参数 %s 有不认识的字段：%s" % (name, ", ".join(extra))
        out[name] = {
            "description": str(spec.get("description") or "").strip(),
            "default": spec.get("default"),
            "required": spec.get("required") is True,
        }
    return out, ""


def _parse(path: Path) -> Optional[TaskPackage]:
    try:
        import yaml
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:                                  # noqa: BLE001
        print("[task] skipping %s: %s: %s" % (path, type(exc).__name__, exc))
        return None
    if not isinstance(data, dict):
        print("[task] skipping %s: not a mapping" % path)
        return None
    extra = sorted(set(data) - _ALLOWED_KEYS)
    if extra:
        print("[task] skipping %s: unknown keys %s" % (path, ", ".join(extra)))
        return None

    name = str(data.get("name") or path.stem).strip()
    if not _NAME_RE.match(name):
        print("[task] skipping %s: invalid name %r" % (path, name))
        return None
    prompt = str(data.get("prompt") or "").strip()
    if not prompt:
        print("[task] skipping %s: prompt is required" % path)
        return None

    params, why = _parse_parameters(data.get("parameters"))
    if why:
        print("[task] skipping %s: %s" % (path, why))
        return None

    schema = data.get("output_schema")
    if schema is not None and not isinstance(schema, dict):
        print("[task] skipping %s: output_schema must be a mapping" % path)
        return None

    retries = data.get("retries", 2)
    if isinstance(retries, bool) or not isinstance(retries, int):
        retries = 2
    retries = max(0, min(retries, 5))

    return TaskPackage(
        name=name,
        title=str(data.get("title") or name).strip(),
        description=str(data.get("description") or "").strip(),
        prompt=prompt,
        parameters=params,
        tools=_normalise_tools(data.get("tools")),
        model=str(data.get("model") or "").strip() or None,
        output_schema=schema,
        retries=retries,
        path=path,
    )


def discover(root_list=None) -> list[TaskPackage]:
    out: list[TaskPackage] = []
    seen: set = set()
    for root in (root_list if root_list is not None else roots()):
        base = Path(root)
        if not base.is_dir():
            continue
        try:
            files = sorted(base.glob("*.yaml")) + sorted(base.glob("*.yml"))
        except OSError:
            continue
        for path in files:
            task = _parse(path)
            if task is None or task.name in seen:
                continue
            seen.add(task.name)
            out.append(task)
    return sorted(out, key=lambda t: t.name)


def find(name: str, root_list=None) -> Optional[TaskPackage]:
    key = str(name or "").strip()
    if not key:
        return None
    for task in discover(root_list):
        if task.name == key:
            return task
    return None


def render(task: TaskPackage, values: dict | None = None) -> tuple[str, str]:
    """把 `{{参数}}` 换成值。返回 `(文本, 错误)`；错误非空时文本为空。"""
    values = {str(k): str(v) for k, v in (values or {}).items()}
    known = set(task.parameters)
    unknown_args = sorted(set(values) - known)
    if unknown_args:
        return "", "不认识的参数：%s（可用：%s）" % (
            ", ".join(unknown_args), ", ".join(sorted(known)) or "无")
    used = set(_PLACEHOLDER_RE.findall(task.prompt))
    undeclared = sorted(used - known)
    if undeclared:
        return "", "提示词里用了没声明的参数：%s" % ", ".join(undeclared)
    merged = task.defaults()
    merged.update(values)
    missing = []
    for name, spec in task.parameters.items():
        if name in merged:
            continue
        if spec.get("required"):
            missing.append(name)
    if missing:
        return "", "缺少必填参数：%s" % ", ".join(missing)

    def _sub(match):
        return merged.get(match.group(1), "")

    return _PLACEHOLDER_RE.sub(_sub, task.prompt), ""


def task_listing(tasks=None) -> str:
    tasks = discover() if tasks is None else tasks
    if not tasks:
        return "还没有任务包。把 YAML 放到 `tasks/` 或 `data/tasks/`。"
    lines = ["可用的任务包："]
    for task in tasks:
        params = sorted(task.parameters)
        tail = ("（参数：" + "、".join(params) + "）") if params else ""
        desc = (" " + task.description) if task.description else ""
        lines.append("- %s%s%s" % (task.name, tail, desc))
    lines.append("用 /task <名字> [参数=值] 运行。")
    return "\n".join(lines)
