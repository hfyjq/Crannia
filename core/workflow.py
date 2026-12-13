"""`ultra` 档的工作流编排 —— 声明式 DAG，不执行模型写的代码。

## 它是什么

模型一次工具调用提交一张有依赖关系的步骤图，框架按波次并行跑子 agent，
只回一份汇总。它是 `ultra`（第 6 档）与 `xhigh` 的唯一区别。

同类实现里最接近的做法是"运行由模型编写的、扇出 subagent 的脚本"。
我们只搬形状，不搬执行方式：那需要一层沙箱运行时；
本仓库没有、也不该为此造一层。我们收 JSON DAG。

## 三条判据

1. 子 agent 失败 ≠ 工作流失败：失败是逐条 null，
   该条自己的下游不跑、别的照跑；编排器本身不失败。
默认 `continue`：失败步记 `null` + 原因，依赖它的步跳过，其余照跑。
2. 引擎级故障才整张图停：参数/DAG 非法、超上限、用户取消。
3. 失败不会被当成成功：依赖失败的步骤不会拿空值硬算；报告里逐条写清。

## 重试

常见做法只有传输层重试（子 agent 是在重试之后才返回 null）；任务层没有。这里补一个显式的、有上限的：
每步 `retries` 0–2，默认 1；只重试「没做成」（失败/异常/空产出），
不重试取消与依赖失败；每次尝试都算进 32 的上限。

## 报告

无论成败，工具都正常返回（不是异常、也不终止这一轮）—— 主 agent 拿到报告后
可以自己补做、再派一次子 agent、或再跑一张图，而不是卡在失败上。
"""

from __future__ import annotations

import json
from typing import Any

#: 一张图最多几步 —— 再多多半是模型不会拆（也防止一次调用烧穿账单）。
MAX_STEPS = 12

#: 同波最多并行几条。
MAX_PARALLEL = 35
DEFAULT_PARALLEL = 8

#: 每步最多重试几次（不含第一次）。
MAX_RETRIES = 2
DEFAULT_RETRIES = 1

#: 失败策略：`continue`（默认，失败步记 null、下游跳过、其余照跑）· `abort`（"这张图缺一块就不该交"）。
DEFAULT_ON_FAILURE = "continue"
_ON_FAILURE = frozenset({"continue", "abort"})

#: 每一步回给父的文本上限 —— 12 步 × 完整报告也要收得住。
STEP_OUTPUT_CAP = 4000

#: `output_schema` 只支持这个子集；别的关键字一律拒（不静默忽略）。
#: 判据：先窄后宽 —— 支持面越宽，校验器的行为越难说清。
_SCHEMA_KEYS = frozenset({
    "type", "properties", "required", "enum", "items",
    "additionalProperties", "description", "title", "$schema",
})
_SCHEMA_TYPES = frozenset({
    "object", "array", "string", "integer", "number", "boolean", "null",
})
#: schema 本体的大小上限（序列化后）。
SCHEMA_MAX_CHARS = 4000

TOOL_NAME = "run_workflow"


class WorkflowError(ValueError):
    """这张图不能跑（参数 / 依赖 / 环 / 上限）—— 拒，并带路线。"""


def _as_int(value, default: int, *, low: int, high: int, name: str) -> int:
    """只收真整数（`True` 不是 1），范围外拒。"""
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise WorkflowError("%s 要是 %d–%d 的整数（收到 %r）"
                            % (name, low, high, value))
    if not (low <= value <= high):
        raise WorkflowError("%s 要在 %d–%d 之间（收到 %d）"
                            % (name, low, high, value))
    return value


def _check_schema(schema, sid: str, *, path: str = "schema",
                  depth: int = 0) -> None:
    """校验 `output_schema` 的形状。只收 `_SCHEMA_KEYS` 里的键，别的直接拒。"""
    if depth > 8:
        raise WorkflowError("步骤 %r 的 output_schema 嵌套太深（>8 层）" % sid)
    if not isinstance(schema, dict):
        raise WorkflowError("步骤 %r 的 output_schema 必须是对象（%s）" % (sid, path))
    unknown = sorted(set(schema) - _SCHEMA_KEYS)
    if unknown:
        raise WorkflowError(
            "步骤 %r 的 output_schema 用了不支持的键：%s（支持：%s）"
            % (sid, ", ".join(unknown), ", ".join(sorted(_SCHEMA_KEYS))))
    t = schema.get("type")
    if t is not None:
        names = t if isinstance(t, list) else [t]
        bad = [n for n in names if n not in _SCHEMA_TYPES]
        if bad:
            raise WorkflowError("步骤 %r 的 output_schema type 不认识：%r"
                                % (sid, bad))
    req = schema.get("required")
    if req is not None and (not isinstance(req, list)
                            or any(not isinstance(x, str) for x in req)):
        raise WorkflowError("步骤 %r 的 output_schema.required 要是字符串数组" % sid)
    enum = schema.get("enum")
    if enum is not None and not isinstance(enum, list):
        raise WorkflowError("步骤 %r 的 output_schema.enum 要是数组" % sid)
    ap = schema.get("additionalProperties")
    if ap is not None and not isinstance(ap, bool):
        raise WorkflowError("步骤 %r 的 additionalProperties 只认 true/false" % sid)
    props = schema.get("properties")
    if props is not None:
        if not isinstance(props, dict):
            raise WorkflowError("步骤 %r 的 output_schema.properties 要是对象" % sid)
        for key, sub in props.items():
            _check_schema(sub, sid, path="%s.%s" % (path, key), depth=depth + 1)
    items = schema.get("items")
    if items is not None:
        _check_schema(items, sid, path=path + "[]", depth=depth + 1)


def _type_ok(value, name: str) -> bool:
    if name == "object":
        return isinstance(value, dict)
    if name == "array":
        return isinstance(value, list)
    if name == "string":
        return isinstance(value, str)
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if name == "boolean":
        return isinstance(value, bool)
    if name == "null":
        return value is None
    return False


def validate_data(value, schema, path: str = "value", *,
                  enforce_required: bool = True,
                  enforce_additional: bool = True) -> str:
    """按支持的子集校验一个值。返回错误串（`""` = 通过）。

    两个开关是给工具参数那道闸用的：`required` / `additionalProperties`
    在工具这一侧由 handler 签名判（`_missing_required_args` /
    `_unknown_tool_args` —— 执行侧的事实），manifest 里这两格可能与签名漂移。
    输出 schema（`run_workflow` / `final_output`）保持默认全查。
    """
    if not isinstance(schema, dict):
        return "%s: schema 不是对象" % path
    enum = schema.get("enum")
    if isinstance(enum, list) and not any(value == e for e in enum):
        return "%s: 必须是 %r 之一（收到 %r）" % (path, enum, value)
    t = schema.get("type")
    if t is not None:
        names = t if isinstance(t, list) else [t]
        if not any(_type_ok(value, n) for n in names):
            return "%s: 期望 %s，收到 %s" % (
                path, "/".join(str(n) for n in names), type(value).__name__)
    if isinstance(value, dict):
        req = schema.get("required") or []
        missing = [k for k in req if k not in value] if enforce_required else []
        if missing:
            return "%s 缺少必填字段：%s" % (path, ", ".join(missing))
        props = schema.get("properties") or {}
        if enforce_additional and schema.get("additionalProperties") is False:
            extra = sorted(set(value) - set(props))
            if extra:
                return "%s 有未定义的字段：%s" % (path, ", ".join(extra))
        for key, sub in props.items():
            if key in value:
                err = validate_data(
                    value[key], sub, "%s.%s" % (path, key),
                    enforce_required=enforce_required,
                    enforce_additional=enforce_additional)
                if err:
                    return err
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for i, item in enumerate(value):
            err = validate_data(
                item, schema["items"], "%s[%d]" % (path, i),
                enforce_required=enforce_required,
                enforce_additional=enforce_additional)
            if err:
                return err
    return ""


def parse_step_output(text: str, schema: dict) -> tuple[Any, str]:
    """把子 agent 的文本解析成 JSON 并校验。返回 `(data, error)`。

    容忍 ```json 围栏和前后多余文字 —— 先剥围栏；还不行就取第一个
    `{`/`[` 到最后一个 `}`/`]`。解析出来的值仍然要过 `validate_data`。
    """
    raw = str(text or "").strip()
    if raw.startswith("```"):
        lines = raw.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        raw = "\n".join(lines).strip()
    candidates = [raw]
    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        start = raw.find(open_ch)
        end = raw.rfind(close_ch)
        if start != -1 and end > start:
            candidates.append(raw[start:end + 1])
    data = None
    parsed = False
    last_err = ""
    for cand in candidates:
        try:
            data = json.loads(cand)
            parsed = True
            break
        except ValueError as exc:
            last_err = str(exc)
    if not parsed:
        return None, ("输出不是合法 JSON（%s）。只回一个 JSON 对象，"
                      "不要解释、不要代码围栏。" % (last_err or "空输出"))
    err = validate_data(data, schema)
    if err:
        return None, "JSON 校验失败：%s" % err
    return data, ""


def validate(steps, *, max_parallel=None, on_failure=None) -> dict:
    """校验并规范化一张图；返回 `{steps, max_parallel, on_failure}`。

    纯函数（零 IO、零副作用）—— 读者直接喂自造输入。
    """
    if not isinstance(steps, (list, tuple)):
        raise WorkflowError("steps 必须是数组（收到 %s）" % type(steps).__name__)
    if not steps:
        raise WorkflowError("steps 是空的 —— 至少给一步")
    if len(steps) > MAX_STEPS:
        raise WorkflowError("一张图最多 %d 步（收到 %d）—— 拆成两轮更好"
                            % (MAX_STEPS, len(steps)))

    policy = str(on_failure or DEFAULT_ON_FAILURE)
    if policy not in _ON_FAILURE:
        raise WorkflowError("on_failure 只能是 continue / abort（收到 %r）"
                            % (on_failure,))
    parallel = _as_int(max_parallel, DEFAULT_PARALLEL,
                       low=1, high=MAX_PARALLEL, name="max_parallel")

    norm: list[dict] = []
    seen: set[str] = set()
    for i, raw in enumerate(steps):
        if not isinstance(raw, dict):
            raise WorkflowError("第 %d 步不是对象（收到 %s）"
                                % (i + 1, type(raw).__name__))
        sid = str(raw.get("id") or "").strip()
        if not sid:
            raise WorkflowError("第 %d 步没有 id" % (i + 1))
        if len(sid) > 40:
            raise WorkflowError("步骤 id 太长（>40）：%r" % sid[:40])
        if sid in seen:
            raise WorkflowError("步骤 id 重复：%r" % sid)
        seen.add(sid)
        task = str(raw.get("task") or "").strip()
        if not task:
            raise WorkflowError("步骤 %r 没有 task" % sid)
        deps_raw = raw.get("depends_on") or []
        if not isinstance(deps_raw, (list, tuple)):
            raise WorkflowError("步骤 %r 的 depends_on 必须是数组" % sid)
        deps = []
        for d in deps_raw:
            ds = str(d or "").strip()
            if not ds:
                raise WorkflowError("步骤 %r 的 depends_on 里有空值" % sid)
            if ds == sid:
                raise WorkflowError("步骤 %r 依赖它自己" % sid)
            deps.append(ds)
        retries = _as_int(raw.get("retries"), DEFAULT_RETRIES,
                          low=0, high=MAX_RETRIES, name="retries(%s)" % sid)
        schema = raw.get("output_schema")
        if schema is not None:
            _check_schema(schema, sid)
            try:
                size = len(json.dumps(schema, ensure_ascii=False))
            except (TypeError, ValueError):
                raise WorkflowError("步骤 %r 的 output_schema 不是合法 JSON" % sid)
            if size > SCHEMA_MAX_CHARS:
                raise WorkflowError(
                    "步骤 %r 的 output_schema 太大（%d 字符，上限 %d）"
                    % (sid, size, SCHEMA_MAX_CHARS))
        iso = raw.get("isolate")
        if iso is None:
            iso = False
        elif not isinstance(iso, bool):
            raise WorkflowError("步骤 %r 的 isolate 只认真布尔（收到 %r）"
                                % (sid, iso))
        norm.append({"id": sid, "task": task, "depends_on": deps,
                     "retries": retries, "output_schema": schema,
                     "isolate": iso})

    ids = {s["id"] for s in norm}
    for s in norm:
        for d in s["depends_on"]:
            if d not in ids:
                raise WorkflowError("步骤 %r 依赖了不存在的 %r（现有：%s）"
                                    % (s["id"], d, ", ".join(sorted(ids))))

    plan = {"steps": norm, "max_parallel": parallel, "on_failure": policy,
            "waves": waves(norm)}
    return plan


def waves(steps: list[dict]) -> list[list[str]]:
    """拓扑分层 —— 同层内的步骤互不依赖，可以并行。

    环，`WorkflowError`（带剩下的节点，模型照着改）。
    """
    by_id = {s["id"]: s for s in steps}
    pending = {sid: set(s["depends_on"]) for sid, s in by_id.items()}
    done: set[str] = set()
    out: list[list[str]] = []
    order = [s["id"] for s in steps]          # 保持输入顺序（可复现）
    while pending:
        layer = [sid for sid in order
                 if sid in pending and not (pending[sid] - done)]
        if not layer:
            raise WorkflowError("这张图有环（剩下的：%s）"
                                % ", ".join(sorted(pending)))
        out.append(layer)
        for sid in layer:
            pending.pop(sid, None)
        done.update(layer)
    return out


def build_step_directive(step: dict, dep_outputs: dict, *,
                         attempt: int = 1, previous_error: str = "") -> str:
    """一步的 directive：四段式 + 依赖结果 + 重试说明。

    四段式本体不在本模块重写 —— 它只有一个产者（`subagent.build_directive`）。
    """
    from core import subagent as SA

    text = SA.build_directive(step["task"])
    if dep_outputs:
        blocks = []
        for sid, out in dep_outputs.items():
            data = None
            if isinstance(out, dict):
                body = str(out.get("output") or "").strip()
                data = out.get("data")
            else:
                body = str(out or "").strip()
            if len(body) > STEP_OUTPUT_CAP:
                body = body[:STEP_OUTPUT_CAP] + "\n…（已截断）"
            item = '<step id="%s">\n%s\n</step>' % (sid, body)
            if data is not None:
                item = ('<step id="%s">\n%s\n<data>\n%s\n</data>\n</step>'
                        % (sid, body,
                           _clip(json.dumps(data, ensure_ascii=False),
                                 SCHEMA_MAX_CHARS)))
            blocks.append(item)
        text += ("\n\n以下是**你依赖的那几步**的结果（只读参考，别重复做）：\n"
                 + "\n".join(blocks))
    schema = step.get("output_schema")
    if schema:
        text += ("\n\n这一次**只回一个 JSON 对象**（不要解释、不要代码围栏），"
                 "严格符合下面的 schema：\n<json_schema>\n%s\n</json_schema>"
                 % json.dumps(schema, ensure_ascii=False, indent=1))
    if attempt > 1:
        why = str(previous_error or "").strip()
        if len(why) > 300:
            why = why[:300] + "…"
        text += ("\n\n这是**第 %d 次尝试**；上一次没做成：%s\n"
                 "⇒ 换一个做法再试，**别用同样的路子重来**。" % (attempt, why or "（没给原因）"))
    return text


def _clip(text: str, cap: int = STEP_OUTPUT_CAP) -> str:
    s = str(text or "")
    return s if len(s) <= cap else s[:cap] + "\n…（已截断）"


def format_report(steps: list[dict], *, on_failure: str,
                  cancelled: bool = False, aborted: bool = False) -> str:
    """把逐条结果排成给模型看的 JSON（工具回执，不套额外信封）。"""
    import json

    rows = []
    counts = {"completed": 0, "failed": 0, "skipped": 0, "cancelled": 0}
    for s in steps:
        status = str(s.get("status") or "")
        if status in counts:
            counts[status] += 1
        row = {
            "id": s.get("id"),
            "status": status,
            "attempts": int(s.get("attempts") or 0),
            "output": _clip(s.get("output") or ""),
            "error": _clip(s.get("error") or "", 800),
            "skipped_reason": _clip(s.get("skipped_reason") or "", 300),
        }
        if s.get("data") is not None:
            row["data"] = s["data"]
        if s.get("worktree"):
            row["worktree"] = s["worktree"]
        rows.append(row)
    ok = (counts["failed"] == 0 and counts["skipped"] == 0
          and counts["cancelled"] == 0 and not cancelled and not aborted)
    return json.dumps({
        "success": ok,
        "on_failure": on_failure,
        "cancelled": bool(cancelled),
        "aborted": bool(aborted),
        "counts": counts,
        "steps": rows,
        "note": ("失败/跳过都在这张表里 —— 你可以**自己补做**、"
                 "或者对某一步再派一次子 agent；不要假装它们成功了。"),
    }, ensure_ascii=False)


WORKFLOW_TOOL_SCHEMA: dict = {
    "description": (
        "把一件事拆成**有依赖关系的几步**，交给多个子 agent 并行做，只回一份汇总。"
        "★ 什么时候用（你自己判断，不用等用户点名）：任务有 3 个以上**互不依赖**的部分，"
        "或需要多角度交叉核对/对抗验证时。"
        "★ 别用它做：一两步能完成的事、需要逐步看结果再决定下一步的事 —— "
        "它一次就把整张图跑完，中间你看不到过程。"
        "每步写清要回什么（文件:行号 / 清单 / 结论）；依赖别的步骤就写 depends_on。"
        "★ 需要可靠编排时给那一步一个 output_schema（JSON Schema 子集："
        "type / properties / required / enum / items / additionalProperties）——"
        "子 agent 只回 JSON，框架校验，不合格会带着错误重试；报告里该步多一个 data。"
        "★ 并行改代码时给步骤写 isolate=true：每步一个独立 git worktree + 分支，"
        "互不踩；改动在分支上，父合并后才进主工作区（依赖它的步骤看不到未合并的改动）。"
        "★ 失败不会卡住整张图：失败步记 null、依赖它的跳过、其余照跑，"
        "报告里逐条列出来 —— 你拿到报告后可以自己补做或再派一次。"
        "★ 只在 ultra 档可用。"
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "steps": {
                "type": "array",
                "description": "最多 12 步；每步 {id, task, depends_on?, retries?}",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "这一步的名字（图内唯一）"},
                        "task": {"type": "string", "description": "要它做什么（自足：子只有快照 + 这句话）"},
                        "depends_on": {
                            "type": "array", "items": {"type": "string"},
                            "description": "依赖哪些步骤的 id（它们的结果会附给你的 directive）",
                        },
                        "retries": {
                            "type": "integer",
                            "description": "失败后最多重试几次（0–2，默认 1）",
                        },
                        "output_schema": {
                            "type": "object",
                            "description": (
                                "这一步要回的 JSON 形状（JSON Schema 子集："
                                "type / properties / required / enum / items / "
                                "additionalProperties）。给了它，子 agent 只回 JSON，"
                                "框架校验后把解析结果放进报告的 data。"),
                        },
                        "isolate": {
                            "type": "boolean",
                            "description": (
                                "true = 这一步在独立 git worktree 里跑，改动落在"
                                " `crannia/<slug>` 分支上；父合并后才进主工作区。"
                                "并行改代码时用。工作区不是 git 仓库时会拒这一步。"),
                        },
                    },
                    "required": ["id", "task"],
                },
            },
            "max_parallel": {
                "type": "integer",
                "description": "同波最多并行几条（默认 8，最大 32）",
            },
            "on_failure": {
                "type": "string", "enum": ["continue", "abort"],
                "description": ("continue（默认）= 失败步记 null、依赖它的跳过、其余照跑；"
                                "abort = 缺一块就不该交时用"),
            },
        },
        "required": ["steps"],
    },
}


__all__ = [
    "MAX_STEPS", "MAX_PARALLEL", "DEFAULT_PARALLEL", "MAX_RETRIES",
    "DEFAULT_RETRIES", "DEFAULT_ON_FAILURE", "STEP_OUTPUT_CAP",
    "SCHEMA_MAX_CHARS", "TOOL_NAME",
    "WorkflowError", "validate", "waves", "build_step_directive",
    "validate_data", "parse_step_output",
    "format_report", "WORKFLOW_TOOL_SCHEMA",
]
