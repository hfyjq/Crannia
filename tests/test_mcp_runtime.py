"""「运行环境缺失」不许被说成「不兼容 / 已屏蔽」。

## 它治的病

没装 Node 的机器上，npx 型 MCP 连不上：

    ① `_connect_stdio` 抛 `FileNotFoundError [WinError 2]`
    ② `mcpx/manager.py` 抓住 → 记成 `mcp_connect_failed`
    ③ 界面 `PluginNotice.jsx` 弹「兼容性警告 → 不支持 → 已被 Crannia 屏蔽」
    ④ 而 `noticeText` 只显示名字和路径，不显示 reason

用户被告知「这个插件不兼容」，真相是这台机器少了个程序，装上就好。
两件事的做法完全相反：一个去装东西，一个去找作者（标签在说谎）。

## 四条判据

1. 判定：`missing_runtime()` 只对 stdio 有意义；带路径的写法判文件、裸命令走 PATH。
2. 分类：缺环境用自己的码（`mcp_missing_runtime`），不复用 `mcp_connect_failed`。
3. 文案：`missing_runtime_reason()` 里不许出现「不兼容 / 不支持 / 已屏蔽」，
   而且要说清装什么（`npx` → Node.js）。
4. 修好就没救的死结：连上了要把旧账划掉 —— 账本是持久的、闸只看账本，
   用户装好 Node 再重启时若账还在，服务器连上了、工具却被全摘掉，且不再弹窗。

用法::

    cd <仓库根>
    .venv/Scripts/python.exe tests/test_mcp_runtime.py

ASCII-only 输出。
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

_PROJECT_ROOT = Path(__file__).parent.parent.resolve()
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

import mcpx.manager as MGR                       # noqa: E402


#: 一个最小的 MCP stdio 服务器（真起子进程用，不联网、不读外部文件）。
_FAKE_SERVER = r'''
import anyio
import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

server = Server("fake-stdio")

@server.list_tools()
async def list_tools():
    return [types.Tool(
        name="ping",
        description="test tool",
        inputSchema={"type": "object", "properties": {}},
    )]

async def main():
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())

anyio.run(main)
'''


class _NoFileno:
    """桌面版的 `_LogCapture`：能写、能 flush，就是没有 fileno。"""

    def write(self, s):
        return len(s)

    def flush(self):
        pass

    def isatty(self):
        return False


def test_stdio_connect_survives_a_desktop_log_capture():
    """stderr 被换成没有 fileno 的捕获器时，stdio 连接不许在创建进程阶段就炸。

    现场（2026-12-13 安装版）：连 npx 型 MCP 抛
    `AttributeError: '_LogCapture' object has no attribute 'fileno'`，
    被记成 mcp_connect_failed 并屏蔽。开发树直连探测看不到，
    因为那时 stderr 还是真的，只有 web / 桌面启动路径会换掉它。
    """
    import asyncio
    import os
    import tempfile
    from mcpx.client import connect_stdio_server

    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "fake_mcp_server.py"
        script.write_text(_FAKE_SERVER, encoding="utf-8")

        #: 没有 fileno 时日志落到 `data/runtime/mcp/<名>.log`（相对 cwd）——
        #:   不换目录就会写进仓库自己的 data/，污染检查当场红。
        old_cwd = Path.cwd()
        real_err = sys.stderr
        sys.stderr = _NoFileno()
        try:
            os.chdir(tmp)

            async def run():
                srv = await asyncio.wait_for(
                    connect_stdio_server(
                        "fake", sys.executable, [str(script)]), 60)
                try:
                    return [t.get("name") if isinstance(t, dict) else t
                            for t in srv._tools]
                finally:
                    #: 日志句柄挂在连接上；不收连接，临时目录在 Windows 上删不掉。
                    await srv.aclose()

            names = asyncio.run(run())
        finally:
            sys.stderr = real_err
            os.chdir(old_cwd)

    assert names == ["ping"], names
    print("  [ok] stderr 没有 fileno 时 stdio 仍连得上")


def test_reconnect_reports_what_is_missing():
    """重连按钮不许只回一句"失败"：缺什么就说什么，且不改任何状态。"""
    import core.component_status as CS

    real_load = MGR._load_external_config
    real_raw = CS.raw_external_servers
    MGR._load_external_config = lambda: [
        {"name": "ghost", "transport": "stdio",
         "command": "crannia-no-such-binary-reconnect"}]
    CS.raw_external_servers = lambda: [
        {"name": "ghost", "transport": "stdio",
         "command": "crannia-no-such-binary-reconnect"}]
    try:
        got = MGR.get_manager().reconnect("ghost")
    finally:
        MGR._load_external_config = real_load
        CS.raw_external_servers = real_raw
    assert got.get("ok") is False, got
    assert got.get("missing_runtime") == "crannia-no-such-binary-reconnect", got
    assert "crannia-no-such-binary-reconnect" in got.get("error", ""), got
    print("  [ok] 重连缺运行环境 -> 点名")


def test_reconnect_unknown_server_is_refused():
    got = MGR.get_manager().reconnect("no-such-server-w269")
    assert got.get("ok") is False, got
    assert "no-such-server-w269" in got.get("error", ""), got
    print("  [ok] 重连不存在的服务器 -> 如实说")


def test_http_oauth_settings_reach_the_entry():
    """`oauth` / `client_id` 必须跟着进了内部条目 —— 消费点读的是它。"""
    import json
    import os
    import tempfile
    from pathlib import Path

    old = os.getcwd()
    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(tmp)
        Path("data").mkdir()
        Path("data/mcp_servers.json").write_text(json.dumps({
            "mcpServers": {
                "x": {"url": "https://example.com/mcp", "oauth": True,
                      "client_id": "c1", "scopes": "a b"},
            }
        }), encoding="utf-8")
        try:
            rows = MGR._load_external_config()
        finally:
            os.chdir(old)
    row = next(r for r in rows if r["name"] == "x")
    assert row.get("oauth") is True, row
    assert row.get("client_id") == "c1", row
    assert row.get("scopes") == "a b", row
    print("  [ok] oauth / client_id 跟着进了内部条目")


def test_explicit_sse_transport_is_kept():
    """配置里写 `transport: sse`，内部条目必须还是 sse（缺省才是 streamable_http）。"""
    from mcpx.manager import _entries_from_servers

    def one(cfg):
        rows = _entries_from_servers({"s": cfg})
        assert rows, cfg
        return rows[0]["transport"]

    assert one({"url": "https://example.com/sse", "transport": "sse"}) == "sse"
    assert one({"url": "https://example.com/mcp"}) == "streamable_http"
    assert one({"url": "https://example.com/mcp", "transport": "http"}) == "streamable_http"
    print("  [ok] 显式 sse 保留；缺省与 http 别名都走 streamable_http")


def test_mcp_tools_answer_for_the_model():
    """`mcp_check` / `mcp_logs`：模型拿到的必须是状态与下一步，不是异常的原文。"""
    import os
    import tempfile
    import bus.registry as R
    from mcpx.client import mcp_log_path

    R.register_mcp_tools()
    check = R._registry["tools"]["mcp_check"]
    logs = R._registry["tools"]["mcp_logs"]

    assert check(name="no-such-server-w269")["success"] is False
    assert "no-such-server-w269" in check(name="no-such-server-w269")["error"]

    old = os.getcwd()
    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(tmp)
        try:
            path = mcp_log_path("demo")
            path.parent.mkdir(parents=True)
            path.write_text("line1\nline2\nline3\n", encoding="utf-8")
            got = logs(name="demo", lines=2)
            assert "line3" in got["log"], got
            assert "line1" not in got["log"], got
            missing = logs(name="ghost")
            assert missing["success"] and missing["log"] == "", missing
        finally:
            os.chdir(old)
    print("  [ok] mcp_check / mcp_logs 回执可执行")


# ----------------------------------------------------------------------
# 1. 判定
# ----------------------------------------------------------------------

def test_only_stdio_is_judged():
    """`sse` / `streamable_http` 没有本地可执行文件 —— 不许判成"缺环境"。"""
    assert MGR.missing_runtime({"transport": "sse", "command": "npx"}) == ""
    assert MGR.missing_runtime({"transport": "streamable_http", "url": "http://x"}) == ""
    print("  [ok] 非 stdio 的不判")


def test_a_missing_command_is_named():
    """找不到就把那个名字还回去（调用方要拿它去拼文案）。"""
    ghost = "crannia-no-such-binary-w269"
    assert MGR.missing_runtime({"command": ghost}) == ghost
    print("  [ok] 缺的命令名被原样还回来")


def test_an_existing_command_passes():
    """反方向：真有的命令不许误报（写错一边这条护栏就只会恒红或恒绿）。"""
    assert MGR.missing_runtime({"command": sys.executable}) == ""
    print("  [ok] 存在的命令不误报")


def test_a_path_form_is_judged_as_a_file():
    """带路径的写法判文件在不在，不走 PATH（`which()` 对带路径的输入平台相关）。"""
    with tempfile.TemporaryDirectory() as tmp:
        exe = Path(tmp) / "fake-tool.exe"
        exe.write_text("", encoding="utf-8")
        assert MGR.missing_runtime({"command": str(exe)}) == ""
        gone = str(Path(tmp) / "nope.exe")
        assert MGR.missing_runtime({"command": gone}) == gone
    print("  [ok] 带路径的按文件判")


def test_an_empty_command_is_not_a_missing_runtime():
    """缺 `command` 是配置写坏了，不是"你没装东西" —— 交给真实的连接去报。"""
    assert MGR.missing_runtime({"transport": "stdio"}) == ""
    assert MGR.missing_runtime({"command": "   "}) == ""
    print("  [ok] 空 command 不冒充缺环境")


# ----------------------------------------------------------------------
# 2. 文案
# ----------------------------------------------------------------------

def test_the_reason_never_says_incompatible():
    """这一条的存在理由：这句话不许再把人往"插件坏了"上带。"""
    reason = MGR.missing_runtime_reason("files", "npx")
    for bad in ("不兼容", "不支持", "已屏蔽", "已被 Crannia 屏蔽"):
        assert bad not in reason, "文案里出现了 %r：%s" % (bad, reason)
    assert "npx" in reason, "没点名缺的是哪个命令：%s" % reason
    assert "Node.js" in reason, "没说清该装什么：%s" % reason
    print("  [ok] 文案点名缺什么、装什么，且不说不兼容")


def test_the_reason_names_the_server():
    """一个批次里可能有好几条，文案必须认得出是哪一条。"""
    reason = MGR.missing_runtime_reason("my-files", "uvx")
    assert "my-files" in reason and "uvx" in reason, reason
    assert "uv" in reason, "没提 uv（装什么说不清）：%s" % reason
    print("  [ok] 文案带服务器名")


# ----------------------------------------------------------------------
# 3. 分类：缺环境有自己的码
# ----------------------------------------------------------------------

def test_the_code_is_its_own():
    """复用 `mcp_connect_failed`，界面分不出「没装 Node」与「服务器挂了」。"""
    assert MGR.MCP_MISSING_RUNTIME == "mcp_missing_runtime"
    assert MGR.MCP_MISSING_RUNTIME != "mcp_connect_failed"
    print("  [ok] 分类码独立")


def test_connect_external_skips_and_records(monkeypatch=None):
    """缺命令时不连、记的是缺环境那个码，而且 `detail` 是纯 ASCII。

    把 `quarantine` 整个换掉：真账本是持久的，测试往里写就是污染生产
    （那种形状）。这里只验"记了什么"，不验"记到哪"。
    """
    import bus.quarantine as Q

    seen = []
    real = Q.quarantine
    Q.quarantine = lambda owner, **kw: (seen.append((owner, kw)) or {"owner": owner, **kw})
    try:
        mgr = MGR.MCPManager()
        n = mgr.connect_external([{
            "name": "files", "transport": "stdio",
            "command": "crannia-no-such-binary-w269",
        }])
    finally:
        Q.quarantine = real

    assert n == 0, "缺环境时不该注册任何工具，实得 %r" % n
    assert len(seen) == 1, "应当记一条账，实得 %r" % (seen,)
    owner, kw = seen[0]
    assert owner == "mcp:files", owner
    assert kw.get("code") == MGR.MCP_MISSING_RUNTIME, kw
    assert kw.get("detail") == "command=crannia-no-such-binary-w269", kw.get("detail")
    # `detail` 必须纯 ASCII：界面从这一格抠命令名，再拼当前语言的句子。
    assert kw.get("detail", "").isascii(), "detail 里混进了非 ASCII：%r" % kw.get("detail")
    print("  [ok] 缺环境 -> 不连接、记自己的码、detail 是 ASCII")


def test_a_successful_connect_clears_the_old_entry():
    """修好就没救的死结：连上了必须把旧账划掉。

    账本是持久的、闸只看账本，用户装好 Node 再重启时若账还在，
    服务器连上了、工具却被全摘掉，而且不会再弹窗（`hits` 已经不是 1）。
    """
    import bus.quarantine as Q

    calls = []
    real = Q.release
    Q.release = lambda owner: calls.append(owner)
    try:
        MGR.MCPManager._clear("files")
    finally:
        Q.release = real
    # 今天账本里没有 `mcp:files`，不该无差别 release（那会把别人的账也划掉）
    assert calls == [], "没有这条账时不许 release，实得 %r" % (calls,)

    # 有账，必须 release 掉那一个
    real_entries = Q.all_entries
    Q.all_entries = lambda: {"mcp:files": {"owner": "mcp:files"}}
    calls.clear()
    Q.release = lambda owner: calls.append(owner)
    try:
        MGR.MCPManager._clear("files")
    finally:
        Q.all_entries = real_entries
        Q.release = real
    assert calls == ["mcp:files"], "连上了却没解封，实得 %r" % (calls,)
    print("  [ok] 连上 -> 划掉那一格旧账（没有就不动）")


# ----------------------------------------------------------------------
# 4. `/mcp` 命令同样分类
# ----------------------------------------------------------------------

def test_the_mcp_command_separates_the_two_cases():
    """`/mcp` 里未连接分两种：缺运行环境 vs 真连不上。

    把"你没装 Node"显示成"未连接"，用户会去查服务器、而不是去装东西。
    """
    import mcpx.manager as MM

    class _Fake:
        _external_servers = {}
        _tools_registered = 0

    real_get, real_cfg = MM.get_manager, MM._load_external_config
    MM.get_manager = lambda: _Fake()
    MM._load_external_config = lambda: [
        {"name": "files", "transport": "stdio",
         "command": "crannia-no-such-binary-w269"},
    ]
    try:
        from core.pipeline.stages.pre_process import _handle_mcp_command
        text = _handle_mcp_command()
    finally:
        MM.get_manager, MM._load_external_config = real_get, real_cfg

    assert "运行环境缺失" in text, "没分类成缺环境：\n%s" % text
    assert "crannia-no-such-binary-w269" in text, "没点名缺哪个命令：\n%s" % text
    assert "不兼容" not in text, "又说起不兼容了：\n%s" % text
    assert "已被" not in text, "又说起屏蔽了：\n%s" % text
    print("  [ok] /mcp 把「缺环境」与「连不上」分开说")


def test_a_hung_server_times_out_with_a_readable_reason():
    """卡住的服务器不许把启动按在那里不动，而且原因要能看懂。

    现场（2026-12-13 实测）：`@apify/actors-mcp-server` 缺 token 时
    打印一句要求、不退出也不回 initialize；`submit()` 默认无限等。
    """
    err = MGR.explain_connect_error(TimeoutError())
    assert "连接超时" in err, err
    assert str(int(MGR.MCP_CONNECT_TIMEOUT_SECONDS)) in err, err
    print("  [ok] 超时说人话，并带上等待上限")


def test_the_server_s_own_last_words_are_surfaced_and_scrubbed():
    """服务器自己说了原因，就要接出来；顺手把凭据形状打码。

    现场：sentry 退出时 stderr 是「Not authenticated. Run ... auth login」，
    brave 是「BRAVE_API_KEY environment variable is required」——
    而用户看到的是 `McpError: Connection closed`。
    """
    import mcpx.client as CLIENT

    old = CLIENT.mcp_stderr_tail
    CLIENT.mcp_stderr_tail = lambda name, start: (
        "Error: BRAVE_API_KEY=abc123 is required\n"
        "Authorization: Bearer eyJhbGciOi.payload")
    try:
        got = MGR._with_server_output("brave", 0, "McpError: Connection closed")
    finally:
        CLIENT.mcp_stderr_tail = old
    assert got.startswith("McpError: Connection closed"), got
    assert "服务器输出" in got, got
    assert "abc123" not in got and "eyJhbGciOi.payload" not in got, got
    assert "BRAVE_API_KEY=***" in got, got
    print("  [ok] 服务器 stderr 的最后一两句接出来了，且凭据形状已打码")


def test_the_stderr_tail_only_reads_this_attempt():
    """日志是追加写的：连接前记偏移，失败后只读这一次写下的东西。"""
    import mcpx.client as CLIENT
    import os

    with tempfile.TemporaryDirectory() as tmp:
        name = "__probe_tail_offset"
        old_cwd = Path.cwd()
        try:
            os.chdir(tmp)
            path = CLIENT.mcp_log_path(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("OLD-FAILURE\n", encoding="utf-8")
            start = CLIENT.mcp_log_size(name)
            with open(path, "a", encoding="utf-8") as f:
                f.write("NEW-FAILURE\n")
            tail = CLIENT.mcp_stderr_tail(name, start)
            assert "NEW-FAILURE" in tail and "OLD-FAILURE" not in tail, tail
            path.unlink()
        finally:
            os.chdir(old_cwd)
    print("  [ok] 只读本次尝试的 stderr")


def _main():
    tests = [(n, o) for n, o in sorted(globals().items())
             if n.startswith("test_") and callable(o)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS  " + name)
        except AssertionError as exc:
            failed += 1
            print("FAIL  " + name + ": " + str(exc))
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print("ERROR " + name + ": " + type(exc).__name__ + ": " + str(exc))
    print("")
    print("%d/%d passed" % (len(tests) - failed, len(tests)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(_main())
