"""外部 MCP 服务器的通知记录。

服务器会发日志、进度与列表变更通知。这里收一个短环形缓冲：
最近的若干条可按服务器查回来，日志进控制台只在 warning 以上出声。

列表变更的处理在连接侧（重新列工具）；本模块只负责记录。
"""

from __future__ import annotations

import threading
import time
from collections import deque

__all__ = ["record", "recent", "logging_callback", "message_handler"]

_MAX_EVENTS = 500
_EVENTS: deque = deque(maxlen=_MAX_EVENTS)
_LOCK = threading.Lock()


def record(server: str, kind: str, **fields) -> None:
    """记一条。永不抛：通知是旁路，不该弄挂连接。"""
    try:
        row = {"server": str(server or ""), "kind": str(kind or ""),
               "ts": time.time()}
        for key, value in fields.items():
            if value is None:
                continue
            text = value if isinstance(value, (int, float, bool)) else str(value)
            if isinstance(text, str) and len(text) > 2000:
                text = text[:2000] + "…"
            row[key] = text
        with _LOCK:
            _EVENTS.append(row)
    except Exception:                                           # noqa: BLE001
        pass


def recent(server: str = "", limit: int = 50) -> list[dict]:
    """最近的若干条（按时间正序）。`server` 为空时跨服务器。"""
    try:
        n = max(1, min(int(limit or 50), _MAX_EVENTS))
    except (TypeError, ValueError):
        n = 50
    want = str(server or "").strip()
    with _LOCK:
        rows = list(_EVENTS)
    if want:
        rows = [r for r in rows if r.get("server") == want]
    return rows[-n:]


def logging_callback(server: str):
    """`logging_callback` 的闭包：记录，warning 以上才打印。"""
    async def _cb(params) -> None:
        level = str(getattr(params, "level", "") or "")
        logger = str(getattr(params, "logger", "") or "")
        data = getattr(params, "data", None)
        record(server, "log", level=level, logger=logger, data=data)
        if level in ("warning", "error", "critical", "alert", "emergency"):
            print("[mcp:%s] %s %s: %s" % (server, level,
                                          logger or "-", data))
    return _cb


def message_handler(server: str, refresh_tools=None):
    """观察所有入站消息，处理列表变更通知。

    `refresh_tools` 是可等待的刷新函数；只在工具列表变更时调用。
    """
    async def _handler(message) -> None:
        root = getattr(message, "root", message)
        name = type(root).__name__
        if name == "ToolListChangedNotification":
            record(server, "tools_changed")
            if refresh_tools is not None:
                try:
                    await refresh_tools()
                except Exception as exc:                        # noqa: BLE001
                    record(server, "refresh_failed",
                           error="%s: %s" % (type(exc).__name__, exc))
                    print("[mcp:%s] 工具列表刷新失败：%s: %s"
                          % (server, type(exc).__name__, exc))
            return
        if name == "ResourceListChangedNotification":
            record(server, "resources_changed")
        elif name == "PromptListChangedNotification":
            record(server, "prompts_changed")
    return _handler
