"""服务器发起的 elicitation。

外部 MCP 服务器可以在一次调用中间向用户要一小段信息。这里给它一个
可替换的处理器：桌面层注册一个能弹面板的实现即可；没有处理器、
只有 URL 模式、或处理器超时 / 出错时，一律明确拒绝，不挂起。

拒答也是回答：返回 `decline`，服务器会收到一个确定的拒绝，而不是等不到回音。
"""

from __future__ import annotations

import inspect

__all__ = ["set_handler", "clear_handler", "handle", "current_handler"]

_HANDLER = None


def set_handler(handler) -> None:
    """注册处理器。签名 `(server, message, schema) -> dict | None | awaitable`。

    返回 dict 表示接受并把这份内容交回服务器；返回 None 表示拒绝。
    """
    global _HANDLER
    _HANDLER = handler


def clear_handler() -> None:
    global _HANDLER
    _HANDLER = None


def current_handler():
    return _HANDLER


async def handle(server: str, params) -> object:
    """把一条 elicitation 请求交给处理器，缺省拒绝。"""
    from mcp import types
    from mcpx.notifications import record

    mode = str(getattr(params, "mode", "form") or "form")
    message = str(getattr(params, "message", "") or "")
    if mode != "form":
        record(server, "elicitation", action="decline",
               reason="unsupported_mode:%s" % mode)
        return types.ElicitResult(action="decline")

    schema = getattr(params, "requestedSchema", None) or {}
    handler = _HANDLER
    if handler is None:
        record(server, "elicitation", action="decline",
               reason="no_handler", message=message)
        print("[mcp:%s] elicitation 没有可用的回答通道，已明确拒绝。" % server)
        return types.ElicitResult(action="decline")

    try:
        result = handler(server, message, schema)
        if inspect.isawaitable(result):
            result = await result
    except Exception as exc:                                    # noqa: BLE001
        record(server, "elicitation", action="decline",
               reason="handler_failed",
               error="%s: %s" % (type(exc).__name__, exc))
        print("[mcp:%s] elicitation 处理器失败，已拒绝：%s: %s"
              % (server, type(exc).__name__, exc))
        return types.ElicitResult(action="decline")

    if isinstance(result, dict):
        record(server, "elicitation", action="accept",
               fields=",".join(sorted(result)))
        return types.ElicitResult(action="accept", content=result)
    record(server, "elicitation", action="decline", reason="user_declined")
    return types.ElicitResult(action="decline")
