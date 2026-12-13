"""会话级结构化最终输出。

这一轮若声明了 `output_schema`，模型必须调 `final_output(data=...)`
把结果交上来。框架校验：不合格就把错误回给模型重试；合格就收下，
循环据此决定这一轮能不能结束。

状态按会话存：`/clear` 换会话键，旧状态自然够不着。收下或放弃时清掉。
"""

from __future__ import annotations

import copy
import json
import threading

__all__ = ["TOOL_NAME", "SCHEMA", "set_expected", "expected", "submit",
           "check", "take", "clear", "final_output",
           "bind_wire_schema", "wire_plan"]

TOOL_NAME = "final_output"

#: 校验不合格 / 没调用时的续写话术。进历史（带 kind），不进提示词。
FINAL_OUTPUT_NUDGE = (
    "（系统提示：这一轮要求结构化输出，但你还没有提交合格的 `final_output`。"
    "请按要求的 schema 调用 `final_output(data=...)`；不要用普通文字代替。）"
)

FINAL_OUTPUT_MISSING = (
    "这一轮要求结构化输出，但没有拿到合格的 `final_output`。"
    "可以在下一条消息里重试，或检查任务包里的 `output_schema`。"
)

_LOCK = threading.Lock()
#: session_id -> {"schema": dict, "retries": int, "attempts": int,
#:                "result": object | None, "done": bool}
_STATE: dict[str, dict] = {}


def set_expected(session_id: str, schema: dict, retries: int = 2) -> None:
    sid = str(session_id or "")
    if not sid or not isinstance(schema, dict):
        return
    with _LOCK:
        _STATE[sid] = {"schema": schema,
                       "retries": max(0, min(int(retries or 0), 5)),
                       "attempts": 0, "result": None, "done": False}


def expected(session_id: str) -> dict | None:
    with _LOCK:
        row = _STATE.get(str(session_id or ""))
        return dict(row["schema"]) if row else None


def submit(session_id: str, data) -> dict:
    """校验并收下。返回给模型的回执。"""
    from core.workflow import validate_data

    sid = str(session_id or "")
    with _LOCK:
        row = _STATE.get(sid)
        if row is None:
            return {"success": False,
                    "error": "这一轮没有要求结构化输出；不要调用 final_output。"}
        err = validate_data(data, row["schema"])
        row["attempts"] += 1
        if not err:
            row["result"] = data
            row["done"] = True
    if err:
        # 落盘在锁外 —— 记账是磁盘 IO，不该占着所有会话的那把锁。
        from core import tool_call_log as _tc_log
        _tc_log.note("final_output_invalid", tool=TOOL_NAME, detail=err)
        return {"success": False,
                "error": ("final_output 不合格：%s\n请修正后重新调用；"
                          "不要在普通回复里补。" % err)}
    return {"success": True, "message": "已收下结构化输出。"}


def check(session_id: str) -> tuple[str, object]:
    """循环在终局前问一次。

    返回：
      * `("none", None)` 这一轮没要求结构化输出
      * `("ok", data)` 已经交上来了
      * `("nudge", 话术)` 还没交，但还可以再问一次
      * `("missing", 话术)` 已经用完重试次数
    """
    sid = str(session_id or "")
    with _LOCK:
        row = _STATE.get(sid)
        if row is None:
            return "none", None
        if row.get("done"):
            return "ok", row.get("result")
        if row["attempts"] <= row["retries"]:
            row["attempts"] += 1
            return "nudge", FINAL_OUTPUT_NUDGE
        return "missing", FINAL_OUTPUT_MISSING


def take(session_id: str):
    """收下结果并清掉状态。没有结果时返回 None。"""
    sid = str(session_id or "")
    with _LOCK:
        row = _STATE.pop(sid, None)
    if row and row.get("done"):
        return row.get("result")
    return None


def clear(session_id: str) -> None:
    with _LOCK:
        _STATE.pop(str(session_id or ""), None)


# ----------------------------------------------------------------------
# 把「这一轮真正的 output_schema」绑进发给模型的工具定义
# ----------------------------------------------------------------------
#
# 修前：`SCHEMA` 只有泛化的 `{data: object}`，任务 schema 只在提交后
# 校验（`submit`）。模型因此是在"自由发挥"一个大 JSON —— 参数越深越大，
# 写成非法 JSON 的概率越高，而 provider 侧没有生成时约束可用。
#
# 修后（每个请求一次，按会话）：
#   * `data` 的 schema 换成任务 schema（模型看到了真形状）；
#   * 对象节点递归补 `additionalProperties: false`（与 strict 的语义一致）；
#   * schema 本身已经"全属性必填"时才带 `strict: true` —— OpenAI 的
#     strict 要求每一层 object 都如此、且不许有可选字段；我们不改写用户
#     schema 的必填语义（把可选字段强行改成必填会逼模型编值）。
#     不满足就只嵌入 schema、不带 strict：仍有"模型看得见真 schema"的收益。
#   * 支持不支持 strict 由 provider 画像判（`core/model_profiles.py::
#     filter_tool_strict`）—— 不支持的端把字段剥掉再发，避免 400。

#: 嵌入 schema 时剥掉的元字段（与 `bus/registry.py::_wire_schema` 同一条理由）。
_SCHEMA_META = frozenset({"$schema"})


def _prepare_embedded(schema: dict, depth: int = 0) -> dict:
    """深拷贝任务 schema：剥元字段、对象节点递归补 `additionalProperties: false`。"""
    if not isinstance(schema, dict) or depth > 8:
        return copy.deepcopy(schema) if isinstance(schema, (dict, list)) else schema
    out = {k: copy.deepcopy(v) for k, v in schema.items() if k not in _SCHEMA_META}
    props = out.get("properties")
    is_object = isinstance(props, dict) or "object" in _type_names(out)
    if isinstance(props, dict):
        out["properties"] = {
            k: _prepare_embedded(v, depth + 1) if isinstance(v, dict) else v
            for k, v in props.items()
        }
    if is_object:
        out["additionalProperties"] = False
    items = out.get("items")
    if isinstance(items, dict):
        out["items"] = _prepare_embedded(items, depth + 1)
    return out


def _type_names(schema: dict) -> list:
    t = schema.get("type")
    if isinstance(t, list):
        return [str(x) for x in t]
    return [str(t)] if t is not None else []


def _all_properties_required(schema, depth: int = 0) -> bool:
    """每一层 object 的属性都在 `required` 里吗（strict 的硬条件）。"""
    if not isinstance(schema, dict) or depth > 8:
        return False
    props = schema.get("properties")
    if isinstance(props, dict):
        required = schema.get("required") or []
        if not isinstance(required, list):
            return False
        if set(props) - set(required):
            return False
        if schema.get("additionalProperties") is not False:
            return False
    for sub in (props or {}).values() if isinstance(props, dict) else ():
        if isinstance(sub, dict) and not _all_properties_required(sub, depth + 1):
            return False
    items = schema.get("items")
    if isinstance(items, dict) and not _all_properties_required(items, depth + 1):
        return False
    return True


def wire_plan(task_schema: dict) -> tuple[bool, str]:
    """这个任务 schema 能不能开 strict。返回 `(能不能, 原因)`。"""
    if not isinstance(task_schema, dict):
        return False, "schema is not an object"
    embedded = _prepare_embedded(task_schema)
    if _all_properties_required(embedded):
        return True, "every object property is required"
    return False, "optional properties present (strict off; schema still embedded)"


def bind_wire_schema(tool_def: dict, task_schema: dict) -> dict:
    """返回这个会话专用的 `final_output` 工具定义（深拷贝，不动注册表那份）。"""
    out = copy.deepcopy(tool_def)
    fn = out.setdefault("function", {})
    params = fn.setdefault("parameters", {})
    embedded = _prepare_embedded(task_schema)
    params["type"] = "object"
    params["properties"] = {"data": embedded}
    params["required"] = ["data"]
    params["additionalProperties"] = False
    if _all_properties_required(embedded):
        fn["strict"] = True
    else:
        fn.pop("strict", None)
    return out


def _current_sid() -> str:
    try:
        from bus.registry import _current_session_id
        return str(_current_session_id() or "")
    except Exception:                                        # noqa: BLE001
        return ""


def final_output(data=None) -> dict:
    """提交这一轮的结构化最终输出。"""
    sid = _current_sid()
    if not sid:
        return {"success": False, "error": "拿不到会话号，无法提交。"}
    if data is None:
        return {"success": False, "error": "final_output 要 data（结构化结果）。"}
    try:
        json.dumps(data, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        return {"success": False,
                "error": "data 不是可序列化的 JSON：%s" % exc}
    return submit(sid, data)


SCHEMA: dict = {
    "description": (
        "提交这一轮的结构化最终输出。只在任务要求了 `output_schema` 时使用；"
        "必须单独调用，且用普通文字代替不算交付。结果会按 schema 校验，"
        "不合格会退回错误让你修正。"),
    "inputSchema": {
        "type": "object",
        "properties": {
            "data": {"description": "结构化结果（对象或数组，按要求的 schema）"},
        },
        "required": ["data"],
    },
}
