"""组件状态：MCP 服务器与技能现在能不能用、为什么、下一步。

一个事实一个口径：判定只在本模块（`classify_mcp` / `classify_skill` 是纯函数），
接口（`/api/mcp/servers` · `/api/skills`）、`/mcp` 与模型工具 `component_status`
读的都是同一份结论。

两条规矩：

1. 标签不许说谎：每一句状态都对应一个真实判定；能修的错误不说成"不兼容"。
2. 模型必须拿到下一步：非 ok 的状态一律带 `next`（一句具体动作），
   "失败了"不是一个可执行的答复。

状态码是机读的；`detail` 是给人看的原因；`next` 是给用户与模型的动作。
"""

from __future__ import annotations

from core.i18n import t as tr

import json
import os
import re
from urllib.parse import urlsplit
from pathlib import Path

__all__ = [
    "OK", "WARNING", "DISABLED", "BLOCKED", "NEEDS_CONFIG", "NEEDS_AUTH",
    "MISSING_RUNTIME", "FAILING", "UNKNOWN",
    "classify_mcp", "classify_skill", "mcp_entries", "skill_entries",
    "raw_external_servers",
    "summary",
]

OK = "ok"
WARNING = "warning"
DISABLED = "disabled"
BLOCKED = "blocked"
NEEDS_CONFIG = "needs_config"
NEEDS_AUTH = "needs_auth"
MISSING_RUNTIME = "missing_runtime"
FAILING = "failing"
UNKNOWN = "unknown"

#: 非 ok 的状态都必须带一句 next。
_NEEDS_NEXT = (WARNING, DISABLED, BLOCKED, NEEDS_CONFIG, NEEDS_AUTH,
               MISSING_RUNTIME, FAILING, UNKNOWN)

#: 这两个占位符由装载器按插件根替换，不是用户要填的环境变量。
_PLUGIN_ROOT_VARS = frozenset({"CLAUDE_PLUGIN_ROOT", "CRANNIA_PLUGIN_ROOT"})
_PLACEHOLDER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def missing_env_names(*values: object) -> list[str]:
    """从 headers / env 的值里找出本机没设的 `${VAR}`（只报名字，不报值）。"""
    out: list[str] = []
    for value in values:
        if not isinstance(value, str):
            continue
        for hit in _PLACEHOLDER.finditer(value):
            name = hit.group(1)
            if name in _PLUGIN_ROOT_VARS:
                continue
            if not os.environ.get(name):
                out.append(name)
    return sorted(set(out))


def _mcp_entry(name: str, *, builtin: bool, state: str, code: str = "",
               detail: str = "", next_step: str = "", tools: int = 0) -> dict:
    return {"kind": "mcp", "name": name, "builtin": builtin, "state": state,
            "code": code, "detail": detail, "next": next_step,
            "tool_count": int(tools or 0)}


def classify_mcp(*, name: str, builtin: bool = False,
                 connected: bool = False, tool_count: int = 0,
                 disabled: bool = False, blocked: dict | None = None,
                 missing_command: str = "", missing_env: list[str] | tuple = (),
                 needs_auth: bool = False, detail: str = "") -> dict:
    """一台 MCP 服务器的状态。

    顺序承重：停用 > 屏蔽 > 缺配置 > 需要登录 > 缺运行环境 > 连上 > 连不上。
    """
    if disabled:
        return _mcp_entry(
            name, builtin=builtin, state=DISABLED, code="disabled",
            detail=detail or tr("已停用"),
            next_step=tr("请在「技能与连接器」里启用。"))
    if blocked:
        return _mcp_entry(
            name, builtin=builtin, state=BLOCKED,
            code=str(blocked.get("code") or "blocked"),
            detail=str(blocked.get("reason") or blocked.get("detail") or ""),
            next_step=tr("尝试按上述原因修复后重载，或与Agent沟通修复此问题；仍不可用时请保持停用。"),
            tools=tool_count)
    names = list(missing_env or [])
    if names:
        joined = "、".join(names)
        return _mcp_entry(
            name, builtin=builtin, state=NEEDS_CONFIG, code="missing_env",
            detail=tr("环境变量缺失：%s") % joined,
            next_step=tr("需要设置 %s（.env 或系统环境变量），然后重启框架。") % joined,
            tools=tool_count)
    if needs_auth:
        return _mcp_entry(
            name, builtin=builtin, state=NEEDS_AUTH, code="needs_auth",
            detail=detail or tr("未登录，或登录已过期"),
            next_step=tr("请在「技能与连接器」里点击「登录」，按浏览器提示完成授权。"),
            tools=tool_count)
    if missing_command:
        return _mcp_entry(
            name, builtin=builtin, state=MISSING_RUNTIME, code="missing_runtime",
            detail=tr("找不到启动命令：%s") % missing_command,
            next_step=tr("需要优先安装 %s，然后重启框架尝试。") % missing_command,
            tools=tool_count)
    if connected:
        return _mcp_entry(name, builtin=builtin, state=OK,
                          detail=tr("已连接") if tool_count else "",
                          tools=tool_count)
    return _mcp_entry(
        name, builtin=builtin, state=FAILING, code="not_connected",
        detail=detail or tr("启动连接失败"),
        next_step=tr("请在「技能与连接器」里点击「重连」；详细原因请见该服务器的日志。"),
        tools=tool_count)


def classify_skill(*, name: str, state: str = "on", blocked: dict | None = None,
                   missing_config: list[str] | tuple = (),
                   fail_codes: list[str] | tuple = (),
                   warn_codes: list[str] | tuple = (),
                   detail: str = "") -> dict:
    """一个技能的状态。顺序承重：屏蔽 > 停用 > 缺配置 > 体检失败 > 体检告警。"""
    base = {"kind": "skill", "name": name}
    if blocked:
        return {**base, "state": BLOCKED,
                "code": str(blocked.get("code") or "blocked"),
                "detail": str(blocked.get("reason") or blocked.get("detail") or ""),
                "next": tr("尝试按上述原因修复后重载，或与Agent沟通修复此问题；仍不可用时请保持停用。")}
    if state == "off":
        return {**base, "state": DISABLED, "code": "disabled",
                "detail": tr("已停用"),
                "next": tr("请在「技能与连接器」里启用。")}
    missing = [str(c) for c in (missing_config or [])]
    if missing:
        joined = "、".join(missing)
        return {**base, "state": NEEDS_CONFIG, "code": "missing_config",
                "detail": tr("配置缺失：%s") % joined,
                "next": tr("需要前往设置页填写 %s（用 /config 可以查看入口）。") % joined}
    fails = [str(c) for c in (fail_codes or [])]
    if fails:
        return {**base, "state": FAILING, "code": fails[0],
                "detail": detail or (tr("体检失败：") + "、".join(fails)),
                "next": tr("请按体检结果修复 manifest / 处理器，然后尝试重载。")}
    warns = [str(c) for c in (warn_codes or [])]
    if warns:
        return {**base, "state": WARNING, "code": warns[0],
                "detail": detail or (tr("体检告警：") + "、".join(warns)),
                "next": tr("声明缺失，不影响使用。请根据体检信息检查或与Agent沟通以尝试修复此问题")}
    return {**base, "state": OK, "code": "", "detail": "", "next": ""}


# -- 采集（读现状；判定全部走上面两个纯函数） ------------------------------

def _ensure_next(entries: list[dict]) -> list[dict]:
    """非 ok 的条目必须有 next —— 缺了就是判定的错，当场暴露，别等用户问。"""
    for entry in entries:
        if entry.get("state") in _NEEDS_NEXT and not entry.get("next"):
            raise AssertionError("组件 %s 的状态 %s 没有 next"
                                 % (entry.get("name"), entry.get("state")))
    return entries


def raw_external_servers() -> list[dict]:
    """原样读 `data/mcp_servers.json`。

    不复用装载器那份：它会把"缺环境变量"的服务器先剔掉，
    而这里恰恰要看见它们（状态要说"缺哪个变量"）。
    """
    path = Path("data/mcp_servers.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    if not isinstance(servers, dict):
        servers = {}
        if isinstance(data, dict):
            for key, value in data.items():
                if isinstance(value, dict) and ("command" in value or "url" in value):
                    servers[key] = value
    out = []
    for name, cfg in servers.items():
        if not isinstance(cfg, dict):
            continue
        if "command" not in cfg and "url" not in cfg:
            continue
        out.append({"name": str(name), **cfg})
    return out


def _tool_names_of(owner: str) -> list[str]:
    try:
        from bus.registry import get_tool_owner, list_tools
        return sorted(n for n in list_tools() if get_tool_owner(n) == owner)
    except Exception:                                            # noqa: BLE001
        return []


def _stale_blocked(blocked, has_token: bool):
    """连接类旧账在"已经拿到令牌"之后不再代表现状。"""
    if not isinstance(blocked, dict) or not has_token:
        return blocked
    code = str(blocked.get("code") or "")
    if code in ("mcp_connect_failed", "mcp_needs_auth", "mcp_missing_runtime"):
        return None
    return blocked


def _mask_url(url: str) -> str:
    """给模型/界面看的地址：去凭据、去查询串、遮掉像令牌的长片段。

    配置里的 URL 有时把 key 写在路径里（`/sse/<key>`）；原样交出去
    等于把凭据塞进模型上下文与日志。
    """
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return ""
    host = parts.hostname or ""
    if not host:
        return ""
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = host + ((":%d" % port) if port else "")
    segs = []
    for seg in (parts.path or "").split("/"):
        if len(seg) >= 20 and re.search(r"[A-Za-z0-9]", seg):
            segs.append("…")
        else:
            segs.append(seg)
    path = "/".join(segs)
    return "%s://%s%s%s" % (parts.scheme or "https", netloc, path,
                            "?…" if parts.query else "")


def _config_summary(cfg: dict) -> dict:
    """配置的安全摘要：名字类信息 + 结构，不含任何值。"""
    out: dict = {}
    if cfg.get("url"):
        out["transport"] = "http"
        out["url"] = _mask_url(cfg.get("url"))
    else:
        out["transport"] = "stdio"
        command = str(cfg.get("command") or "")
        out["command"] = os.path.basename(command) if command else ""
        args = cfg.get("args")
        out["args_count"] = len(args) if isinstance(args, list) else 0
    headers = cfg.get("headers")
    if isinstance(headers, dict):
        out["header_names"] = sorted(str(k) for k in headers)
    env = cfg.get("env")
    if isinstance(env, dict):
        out["env_names"] = sorted(str(k) for k in env)
    if cfg.get("oauth") or str(cfg.get("auth") or "").lower() == "oauth":
        out["oauth_configured"] = True
    return out


def mcp_entries() -> list[dict]:
    """全部 MCP 服务器（内置 + 外部 + 配置了但没连上的）的状态。"""
    from bus.mcp_disabled import is_disabled
    from bus.quarantine import all_entries as quarantine_entries
    from mcpx.manager import get_manager, missing_runtime
    from mcpx.servers import BUILTIN_SERVERS, owner_of

    blocked_all = quarantine_entries()
    try:
        manager = get_manager()
        connected = set(manager._external_servers)
    except Exception:                                            # noqa: BLE001
        manager = None
        connected = set()

    out: list[dict] = []
    for name in BUILTIN_SERVERS:
        owner = owner_of(name)
        out.append(classify_mcp(
            name=name, builtin=True, connected=True,
            tool_count=len(_tool_names_of(owner)),
            disabled=is_disabled(owner),
            blocked=blocked_all.get(owner)))

    seen = set()
    for cfg in raw_external_servers():
        name = cfg["name"]
        seen.add(name)
        owner = "mcp:" + name
        env_names: list[str] = []
        headers = cfg.get("headers")
        if isinstance(headers, dict):
            env_names += missing_env_names(*headers.values())
        env = cfg.get("env")
        if isinstance(env, dict):
            env_names += missing_env_names(*env.values())
        wants_oauth = (bool(cfg.get("oauth"))
                       or str(cfg.get("auth") or "").lower() == "oauth")
        needs_auth = False
        has_token = False
        if wants_oauth:
            try:
                from core import mcp_oauth
                has_token = mcp_oauth.has_token(name)
                needs_auth = not has_token
            except Exception:                                    # noqa: BLE001
                needs_auth = False
        entry = classify_mcp(
            name=name,
            connected=name in connected,
            tool_count=len(_tool_names_of(owner)),
            disabled=is_disabled(owner),
            # 需要登录时，旧的"连不上"账不许压过它：那笔账多半就是
            #   没有令牌造成的，用户要看到的是「登录」而不是「已屏蔽」。
            # 登录成功之后同理：旧账若是连接类原因，也只是过期噪声。
            blocked=None if needs_auth else _stale_blocked(
                blocked_all.get(owner), has_token),
            missing_command=(missing_runtime(cfg) if str(cfg.get("transport") or "stdio") == "stdio" else ""),
            missing_env=env_names,
            needs_auth=needs_auth,
            detail=str(cfg.get("_detail") or ""))
        entry["oauth"] = wants_oauth
        entry["has_token"] = has_token
        entry["config"] = _config_summary(cfg)
        out.append(entry)
    # 配置里没有、但管理器里连着（插件包带来的）—— 也要看得见。
    if manager is not None:
        for name in sorted(connected - seen):
            owner = "mcp:" + name
            out.append(classify_mcp(
                name=name, connected=True, tool_count=len(_tool_names_of(owner)),
                disabled=is_disabled(owner), blocked=blocked_all.get(owner)))
    return _ensure_next(out)


def _skill_rows() -> list[dict]:
    """技能页那份扫描结果 —— 与 `/api/skills` 同一个口径。"""
    try:
        from web.server import _scan_skills
        return _scan_skills()
    except Exception:                                            # noqa: BLE001
        return []


def skill_entries(rows: list[dict] | None = None) -> list[dict]:
    """全部技能的状态（扫描口径与技能页一致）。

    *rows* 给了就用调用方已经扫好的那一份，避免同一请求扫两遍。

    两类 WARN 不反映可用性，不转成「告警」：

    · 内置技能随框架发布，`unstable_import` 是框架侧的迁移欠账
      （棘轮在 `tests/test_stable_surface.py`），不影响使用；
    · 指令型技能（只有 `SKILL.md`）本来就没有 `manifest.yaml`，
      `manifest_missing` 是格式事实，不是异常。
    """
    from bus.quarantine import all_entries as quarantine_entries
    from core import config_requirements as requirements
    from core import skill_doctor
    from core.skill_sources import is_builtin_skill

    blocked_all = quarantine_entries()
    rows = list(rows) if rows is not None else _skill_rows()
    if not rows:
        # 不在 web 进程里（例如 TUI 自己起的那条路）—— 退回最小扫描。
        rows = [{"name": n, "path": "", "state": "on"}
                for n in requirements.all_skills()]

    out: list[dict] = []
    for row in rows:
        name = str(row.get("name") or "")
        if not name:
            continue
        path = str(row.get("path") or "")
        kind = str(row.get("kind") or "")
        builtin = bool(row.get("builtin")) or is_builtin_skill(name)
        suppressed_warn: set[str] = set()
        if builtin:
            suppressed_warn.add("unstable_import")
        if kind == "prompt":
            suppressed_warn.add("manifest_missing")
        fail_codes: list[str] = []
        warn_codes: list[str] = []
        detail = ""
        load_error = str(row.get("load_error") or "")
        if path:
            try:
                diag = skill_doctor.examine(Path(path))
                findings = [
                    f for f in diag.findings
                    if not (f.severity == skill_doctor.SEV_WARN
                            and f.code in suppressed_warn)
                ]
                fail_codes = [f.code for f in findings
                              if f.severity == skill_doctor.SEV_FAIL]
                warn_codes = [f.code for f in findings
                              if f.severity == skill_doctor.SEV_WARN]
                # 只给码太粗：模型知道"体检告警"，却不知道是哪个 import / 哪个字段。
                #   把前几条人话一并带出去（不带路径以外的任何东西）——
                #   这样它才能说"把 handler.py 里的 X 改成 Y"，而不是让用户去猜。
                messages = [str(f.message).strip() for f in findings
                            if f.severity in (skill_doctor.SEV_FAIL,
                                              skill_doctor.SEV_WARN)]
                detail = "；".join(m for m in messages[:3] if m)[:400]
            except Exception as exc:                             # noqa: BLE001
                load_error = "%s: %s" % (type(exc).__name__, exc)
        if load_error:
            fail_codes = [load_error]
        missing = []
        try:
            missing = requirements.missing_for(name)
        except Exception:                                        # noqa: BLE001
            missing = []
        entry = classify_skill(
            name=name, state=str(row.get("state") or "on"),
            blocked=blocked_all.get("skill:" + name),
            missing_config=missing, fail_codes=fail_codes,
            warn_codes=warn_codes, detail=detail)
        if path:
            # 修的时候要知道改哪个目录；技能页本来就有这一格，模型工具却没有。
            entry["path"] = path
        out.append(entry)
    return _ensure_next(out)


def summary(entries: list[dict]) -> str:
    """一行摘要（给工具回执开头用）：ok 几个、各自不是 ok 的怎么排。"""
    counts: dict[str, int] = {}
    for entry in entries:
        state = str(entry.get("state") or UNKNOWN)
        counts[state] = counts.get(state, 0) + 1
    if not entries:
        return "没有可报告的组件。"
    parts = ["%s %d" % (state, counts[state]) for state in sorted(counts)]
    return "共 %d 个：%s" % (len(entries), "、".join(parts))
