"""一轮步骤流的显示记录 —— 只给界面看，不进模型上下文。

问题的形状：步骤流现在只活在前端。事件流（`tool.start` / `tool.end` /
`say`）在前端拼成活动块，而落库的只有模型消息。于是重开旧对话时，
步骤流整段消失，模型中途说的话反而以一条条「回复」气泡回来 ——
实时视图与历史视图对同一轮给出两个形状。

这份记录补的是「随历史持久化」那一条路（判据见 `core/events.py` 里
`files.changed` 那段：durable 不等于界面上会回来）。它挂在那一轮的用户
消息行上，与 `artifacts` 同一套：只给界面看，上 wire 之前剥掉。

记录的分段规则与前端同一套（`App.jsx` 的 `flushSpeech`）：

    tool.start 起一步 · tool.end 收一步
    say        把当前一段收口（没有步骤的空段直接丢掉），
               这句话摆到段外；下一段从下一个工具开始

所以这里的产物与前端 `foldTurnActivity` 产出的段落同形 —— 渲染器不用
改，一个 `ActivityGroup` 两种来源都能画。
"""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, List

from core.events import EVT_SAY, EVT_TOOL_END, EVT_TOOL_START

#: 步骤标题（短句）与参数那一行的上限。
#: 参数全文可能是一条长脚本，整条进库会让一份记录大出两个量级；
#: 界面上它本来就是单行省略号 + 悬停看全文。
_TEXT_CAP = 200
_SUB_CAP = 600

#: 模型中途说的话的上限。与 `task.end.response` 同量级 ——
#: 一屏可见的正文，不是一整份文档（长文档走产物，不走这里）。
_SPEECH_CAP = 4000


def _now_ms() -> int:
    """墙钟毫秒 —— 与前端 `Date.now()` 同量纲，重开时直接用。"""
    return int(time.time() * 1000)


class TurnActivity:
    """把一轮的事件流记成界面要的分段结构。

    用法：把事件出口包一层（`wrap`），循环收尾取 `payload()`。
    记录失败只打一行 —— 它是显示用的，任何异常都不许弄挂一轮。
    """

    def __init__(self, started_at: int | None = None) -> None:
        self._segments: List[Dict[str, Any]] = []
        self._cur: Dict[str, Any] | None = None
        self._seq = 0
        self._started = int(started_at) if started_at else _now_ms()

    # -- 对外 ---------------------------------------------------------

    def wrap(self, emit: Callable[..., None] | None) -> Callable[..., None] | None:
        """包一层事件出口：先记、再发。

        `emit` 为 None 时原样返回 None（没有事件总线 = 没有直播，
        也就没有要存的东西）。
        """
        if emit is None:
            return None

        def _recording_emit(type_: str, **data: Any) -> None:
            try:
                self.feed(type_, data)
            except Exception as exc:  # noqa: BLE001
                print("[activity] record failed (display only, turn unaffected): "
                      "%s: %s" % (type(exc).__name__, exc))
            emit(type_, **data)

        return _recording_emit

    def feed(self, type_: str, data: Dict[str, Any] | None = None) -> None:
        d = data or {}
        if type_ == EVT_TOOL_START:
            self._on_tool_start(d)
        elif type_ == EVT_TOOL_END:
            self._on_tool_end(d)
        elif type_ == EVT_SAY:
            self._on_say(d)

    def payload(self, cancelled: bool = False) -> Dict[str, Any] | None:
        """收口并给出这一轮的记录；没有任何步骤行时返回 None。

        返回 None 不是错误：纯问答的一轮没有步骤流，历史上也不该凭空
        长出一个空框。
        """
        self._close_cur()
        segs = [s for s in self._segments
                if s.get("kind") != "activity" or (s.get("lines") or [])]
        if not any(s.get("kind") == "activity" for s in segs):
            return None
        ended = _now_ms()
        out: Dict[str, Any] = {
            "v": 1,
            "startedAt": self._started,
            "endedAt": ended,
            "segments": segs,
        }
        if cancelled:
            out["cancelled"] = True
        return out

    # -- 事件 ---------------------------------------------------------

    def _on_tool_start(self, d: Dict[str, Any]) -> None:
        if self._cur is None:
            self._cur = {
                "kind": "activity",
                "id": self._next_id("a"),
                "startedAt": _now_ms(),
                "lines": [],
            }
            self._segments.append(self._cur)
        sub_full = str(d.get("sub_hint") or "")
        self._cur["lines"].append({
            "id": str(d.get("call_id") or self._next_id("c")),
            "kind": "step",
            "text": str(d.get("activity") or d.get("name") or "调用工具")[:_TEXT_CAP],
            "name": str(d.get("name") or ""),
            "category": str(d.get("category") or ""),
            "sub": (sub_full or str(d.get("arg_hint") or ""))[:_SUB_CAP],
            "subFull": sub_full[:_SUB_CAP],
            "ok": None,
            "ms": None,
        })

    def _on_tool_end(self, d: Dict[str, Any]) -> None:
        call_id = str(d.get("call_id") or "")
        if not call_id:
            return
        for seg in reversed(self._segments):
            if seg.get("kind") != "activity":
                continue
            for line in reversed(seg.get("lines") or []):
                if line.get("id") == call_id:
                    line["ok"] = d.get("ok") is not False
                    line["ms"] = d.get("duration_ms")
                    return

    def _on_say(self, d: Dict[str, Any]) -> None:
        text = str(d.get("text") or "").strip()
        if not text:
            return
        self._close_cur()
        seg = {
            "kind": "speech",
            "id": self._next_id("s"),
            "text": text[:_SPEECH_CAP],
            "ts": _now_ms() / 1000.0,
        }
        #: 被截断的段要留个记号：重开历史时，前端据此不再把这一轮的原消息
        #:   藏掉（摘要不完整时，原始消息是唯一保得住全文的那份）。
        if len(text) > _SPEECH_CAP:
            seg["truncated"] = True
        self._segments.append(seg)

    # -- 内部 ---------------------------------------------------------

    def _close_cur(self) -> None:
        """收口当前这一段：有步骤就盖结束时间，空的直接丢掉。"""
        if self._cur is None:
            return
        if self._cur.get("lines"):
            self._cur.setdefault("endedAt", _now_ms())
        else:
            self._segments.pop()
        self._cur = None

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return "%s%d" % (prefix, self._seq)
