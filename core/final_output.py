"""会话级结构化最终输出。

这一轮若声明了 `output_schema`，模型必须调 `final_output(data=...)`
把结果交上来。框架校验：不合格就把错误回给模型重试；合格就收下，
循环据此决定这一轮能不能结束。

状态按会话存：`/clear` 换会话键，旧状态自然够不着。收下或放弃时清掉。
"""

from __future__ import annotations

import json
import threading

__all__ = ["TOOL_NAME", "SCHEMA", "set_expected", "expected", "submit",
           "check", "take", "clear", "final_output"]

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
        if err:
            return {"success": False,
                    "error": ("final_output 不合格：%s\n请修正后重新调用；"
                              "不要在普通回复里补。" % err)}
        row["result"] = data
        row["done"] = True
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
