"""外部 MCP 服务器配置的读写与校验 —— 唯一一处。

两个调用方：连接器面板的 `POST /api/mcp/config`（网页/桌面）与模型的
`mcp_config_set` 工具。校验、字段白名单、原子写只有这一份 —— 抄第二份就会
出现"面板拒了、模型写进去了"这种两个答案都对不上账的形状。

不在这里做的事：不登录、不重连、不装运行时。它只把一条配置落到
`data/mcp_servers.json`。
"""

from __future__ import annotations

import json
from pathlib import Path

__all__ = ["ALLOWED_KEYS", "PATH", "clean", "normalize", "load_file", "save"]

#: 一条服务器配置允许出现的键。其余一律丢掉（不是报错 —— 旧版本可能写了
#: 我们已经不认的键；丢掉它们比让整条保存失败更好）。
ALLOWED_KEYS = ("command", "args", "url", "env", "headers", "oauth",
                "auth", "client_id", "client_secret", "scopes",
                "trusted_output", "transport")

PATH = Path("data/mcp_servers.json")


def clean(raw: dict) -> dict:
    """只留白名单里的键，空值去掉（空串 / 空列表 / 空字典 = 没填）。"""
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    for key in ALLOWED_KEYS:
        value = raw.get(key)
        if value in (None, "", [], {}):
            continue
        out[key] = value
    return out


def normalize(name: str, raw: dict) -> tuple[dict, str]:
    """校验一条配置。返回 `(清理后的配置, 错误话术)`；错误话术为空表示通过。

    话术用中文原文（与面板 `tr()` 的键同形）—— 工具直接给模型，面板再翻一遍。
    """
    name = str(name or "").strip()
    if not name or len(name) > 64 or any(c in name for c in "\r\n\t"):
        return {}, "服务器名不合法"
    cfg = clean(raw)
    if cfg.get("url"):
        if not str(cfg["url"]).startswith(("http://", "https://")):
            return {}, "地址必须以 http:// 或 https:// 开头"
    elif cfg.get("command"):
        pass
    else:
        return {}, "需要启动命令（stdio）或地址（HTTP）"
    if "args" in cfg and not (isinstance(cfg["args"], list)
                              and all(isinstance(a, str) for a in cfg["args"])):
        return {}, "参数必须是字符串列表"
    for key in ("env", "headers"):
        if key in cfg and not (isinstance(cfg[key], dict)
                               and all(isinstance(v, str) for v in cfg[key].values())):
            return {}, "环境变量与请求头必须是字符串字典"
    for key in ("oauth", "trusted_output"):
        if key in cfg and not isinstance(cfg[key], bool):
            return {}, "开关必须是真布尔值"
    if "transport" in cfg:
        t = str(cfg["transport"]).strip().lower()
        if t == "http":
            t = "streamable_http"
        if t not in ("stdio", "sse", "streamable_http"):
            return {}, "传输方式必须是 stdio / sse / streamable_http"
        cfg["transport"] = t
    return cfg, ""


def load_file() -> dict:
    """`data/mcp_servers.json` 的可写视图（读不到 / 坏掉给一个空壳）。"""
    try:
        data = json.loads(PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            if not isinstance(data.get("mcpServers"), dict):
                data["mcpServers"] = {}
            return data
    except (OSError, ValueError):
        pass
    return {"mcpServers": {}}


def save(name: str, cfg: dict) -> None:
    """原子写回一条配置。失败抛 `OSError`（调用方决定怎么说）。"""
    data = load_file()
    data["mcpServers"][name] = cfg
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    tmp.replace(PATH)
