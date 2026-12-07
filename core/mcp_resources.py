"""MCP 资源读取（框架级工具）。

列出一台或多台外部服务器上的资源，按 URI 读回内容。只读：
不调用服务器上的工具，也不改任何状态。

返回内容按第三方资料处置，与外部 MCP 工具的输出同一条口径；
调用侧按工具名决定是否包裹。
"""

from __future__ import annotations

__all__ = ["TOOL_NAME", "SCHEMA", "mcp_resource"]

TOOL_NAME = "mcp_resource"

#: 单条文本内容的字符上限。工具结果本身还有一层截断，这里先裁并说清。
_TEXT_CAP = 20000
_MIN_CAP = 1000
_MAX_CAP = 100000


def _clip(text: str, cap: int) -> tuple[str, bool]:
    s = str(text or "")
    if len(s) <= cap:
        return s, False
    return s[:cap] + "\n…（已截断：只保留前 %d 字符）" % cap, True


def _cap_of(value) -> int:
    try:
        n = int(value or _TEXT_CAP)
    except (TypeError, ValueError):
        return _TEXT_CAP
    return max(_MIN_CAP, min(n, _MAX_CAP))


def _manager():
    from mcpx.manager import get_manager
    return get_manager()


def mcp_resource(op: str = "", server: str = "", uri: str = "",
                 max_chars: int = 0) -> dict:
    """列资源或读资源。

    `op=list` 列出已连接服务器上的资源；`op=read` 按 `uri` 读回内容。
    `server` 不给时跨服务器汇总或逐个试。
    """
    o = str(op or "").strip().lower()
    mgr = _manager()

    if o == "list":
        got = mgr.list_resources(str(server or ""))
        if not got.get("success"):
            return {"success": False, "error": got.get("error", "列资源失败。")}
        rows = got.get("resources", [])
        out = {"success": True, "count": len(rows), "resources": rows}
        if got.get("errors"):
            out["errors"] = got["errors"]
        return out

    if o == "read":
        if not str(uri or "").strip():
            return {"success": False, "error": "read 要 uri（资源地址）。"}
        got = mgr.read_resource(str(uri), str(server or ""))
        if not got.get("success"):
            out = {"success": False, "error": got.get("error", "读资源失败。")}
            if got.get("errors"):
                out["errors"] = got["errors"]
            return out
        cap = _cap_of(max_chars)
        contents = []
        for item in got.get("contents", []):
            row = dict(item)
            if row.get("type") == "text":
                row["text"], row["truncated"] = _clip(row.get("text", ""), cap)
            contents.append(row)
        return {"success": True, "server": got.get("server", ""),
                "uri": got.get("uri", uri), "contents": contents}

    return {"success": False,
            "error": "op 只认 list / read（收到 %r）" % op}


SCHEMA: dict = {
    "description": (
        "读外部 MCP 服务器提供的资源（只读）。`list` 列出已连接服务器上的"
        "资源（可给 server 只看一台）；`read` 按 uri 读回内容（可给 server "
        "限定来源，不给则逐个试）。读不到或服务器没有这项能力时会说清原因。"),
    "inputSchema": {
        "type": "object",
        "properties": {
            "op": {"type": "string", "enum": ["list", "read"],
                   "description": "要做的动作"},
            "server": {"type": "string",
                       "description": "外部 MCP 服务器名（可省略）"},
            "uri": {"type": "string",
                    "description": "read：资源的 uri"},
            "max_chars": {"type": "integer",
                          "description": "read：单条文本保留多少字符"
                                         "（默认 20000，1000 到 100000）"},
        },
        "required": ["op"],
    },
}
