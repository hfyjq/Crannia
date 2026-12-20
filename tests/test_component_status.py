"""组件状态：状态码、原因、下一步。

## 判据

1. 顺序承重：停用 > 屏蔽 > 缺配置 > 缺运行环境 > 连上（MCP）；
   屏蔽 > 停用 > 缺配置 > 体检失败 > 体检告警（技能）。
2. 非 ok 必须带 `next` —— 模型拿到的必须是"下一步"，不是"失败了"。
3. `${VAR}` 只报名字、不报值；插件根占位符不算用户要填的变量。

用法::

    cd <仓库根>
    .venv/Scripts/python.exe tests/test_component_status.py

ASCII-only 输出。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).parent.parent.resolve()
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from core import component_status as CS                # noqa: E402


def _assert_next(entry):
    assert entry.get("next"), entry


def test_mcp_order_is_load_bearing():
    """停用压过一切；屏蔽压过缺配置；缺配置压过缺运行环境。"""
    off = CS.classify_mcp(name="s", disabled=True, blocked={"code": "x"},
                          missing_command="uvx", missing_env=["T"])
    assert off["state"] == CS.DISABLED, off
    _assert_next(off)

    blocked = CS.classify_mcp(name="s", blocked={"code": "dup",
                                                 "reason": "工具重名：foo"})
    assert blocked["state"] == CS.BLOCKED, blocked
    assert "工具重名" in blocked["detail"], blocked
    _assert_next(blocked)

    cfg = CS.classify_mcp(name="s", missing_env=["TOKEN"],
                          missing_command="uvx")
    assert cfg["state"] == CS.NEEDS_CONFIG, cfg
    assert "TOKEN" in cfg["detail"], cfg
    _assert_next(cfg)

    runtime = CS.classify_mcp(name="s", missing_command="uvx")
    assert runtime["state"] == CS.MISSING_RUNTIME, runtime
    _assert_next(runtime)

    ok = CS.classify_mcp(name="s", connected=True, tool_count=3)
    assert ok["state"] == CS.OK and ok["tool_count"] == 3, ok
    assert ok["next"] == "", ok

    bad = CS.classify_mcp(name="s", detail="握手超时")
    assert bad["state"] == CS.FAILING and "握手超时" in bad["detail"], bad
    _assert_next(bad)


def test_mcp_needs_auth_comes_after_missing_config():
    auth = CS.classify_mcp(name="s", needs_auth=True)
    assert auth["state"] == CS.NEEDS_AUTH, auth
    assert auth["next"], auth
    # 缺配置比"需要登录"更前置：凭证类配置没填时，登录也无从谈起。
    cfg = CS.classify_mcp(name="s", needs_auth=True, missing_env=["TOKEN"])
    assert cfg["state"] == CS.NEEDS_CONFIG, cfg


def test_mcp_builtin_is_connected_unless_disabled():
    ok = CS.classify_mcp(name="web_search", builtin=True, connected=True,
                         tool_count=2)
    assert ok["state"] == CS.OK, ok
    off = CS.classify_mcp(name="web_search", builtin=True, connected=True,
                          disabled=True)
    assert off["state"] == CS.DISABLED, off


def test_skill_order_is_load_bearing():
    blocked = CS.classify_skill(name="k", blocked={"code": "dead_package",
                                                   "reason": "一调就炸"},
                                missing_config=["mail"])
    assert blocked["state"] == CS.BLOCKED, blocked
    _assert_next(blocked)

    off = CS.classify_skill(name="k", state="off", missing_config=["mail"])
    assert off["state"] == CS.DISABLED, off

    cfg = CS.classify_skill(name="k", missing_config=["mail", "github"])
    assert cfg["state"] == CS.NEEDS_CONFIG, cfg
    assert "mail" in cfg["detail"] and "github" in cfg["detail"], cfg
    _assert_next(cfg)

    fail = CS.classify_skill(name="k", fail_codes=["manifest_unparsable"])
    assert fail["state"] == CS.FAILING, fail
    assert fail["code"] == "manifest_unparsable", fail
    _assert_next(fail)

    warn = CS.classify_skill(name="k", warn_codes=["output_kind_missing"])
    assert warn["state"] == CS.WARNING, warn
    _assert_next(warn)

    ok = CS.classify_skill(name="k")
    assert ok["state"] == CS.OK and ok["next"] == "", ok


def test_missing_env_reports_names_not_values():
    os.environ.pop("CRANNIA_TEST_MISSING", None)
    os.environ["CRANNIA_TEST_PRESENT"] = "secret-value"
    try:
        names = CS.missing_env_names(
            "Bearer ${CRANNIA_TEST_MISSING}",
            "Bearer ${CRANNIA_TEST_PRESENT}",
            "${CLAUDE_PLUGIN_ROOT}/x",
            "${CRANNIA_PLUGIN_ROOT}/y",
        )
    finally:
        os.environ.pop("CRANNIA_TEST_PRESENT", None)
    assert names == ["CRANNIA_TEST_MISSING"], names
    # 只报名字：值不许出现在任何一格。
    assert all("secret-value" not in str(n) for n in names), names


def test_config_summary_hides_secret_values():
    """给模型看的配置摘要只有结构，没有任何值。"""
    got = CS._config_summary({
        "url": "https://user:pw@example.com:8443/sse/abc123def456ghi789jkl?x=1",
        "headers": {"Authorization": "Bearer secret"},
        "env": {"API_KEY": "secret2"},
        "oauth": True,
    })
    assert got["transport"] == "http", got
    assert got["url"] == "https://example.com:8443/sse/…?…", got
    assert got["header_names"] == ["Authorization"], got
    assert "secret" not in str(got), got
    stdio = CS._config_summary({
        "command": "C:/tools/npx.cmd",
        "args": ["-y", "pkg", "--key", "secret3"],
    })
    assert stdio["command"] == "npx.cmd", stdio
    assert stdio["args_count"] == 4, stdio
    assert "secret3" not in str(stdio), stdio
    print("  [ok] 配置摘要只给结构、不给值")


def test_every_non_ok_entry_has_next():
    """全表扫一遍：这条不变量是模型侧"能照做"的前提。"""
    samples = [
        CS.classify_mcp(name="a", disabled=True),
        CS.classify_mcp(name="b", blocked={"code": "x"}),
        CS.classify_mcp(name="c", missing_env=["T"]),
        CS.classify_mcp(name="d", missing_command="uvx"),
        CS.classify_mcp(name="e"),
        CS.classify_skill(name="f", state="off"),
        CS.classify_skill(name="g", blocked={"code": "x"}),
        CS.classify_skill(name="h", missing_config=["m"]),
        CS.classify_skill(name="i", fail_codes=["bad"]),
        CS.classify_skill(name="j", warn_codes=["weak"]),
    ]
    for entry in samples:
        if entry["state"] != CS.OK:
            _assert_next(entry)
    print("  [ok] 非 ok 的条目都带 next")


def test_summary_counts_states():
    text = CS.summary([{"state": CS.OK}, {"state": CS.OK},
                       {"state": CS.DISABLED}])
    assert "共 3 个" in text and "ok 2" in text and "disabled 1" in text, text
    assert "没有可报告的组件" in CS.summary([])


def test_skill_warning_carries_the_specific_problem_and_path():
    """模型看到的不只是 `unstable_import`，还要有"哪一行/哪个模块"和目录。

    症状：点开一张技能卡看到「已屏蔽」（前端错标），问模型时模型只能读到
    `体检告警：unstable_import` —— 既不知道是哪个 import，也不知道去哪个目录改。
    """
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "probe_skill"
        d.mkdir()
        (d / "manifest.yaml").write_text(
            "kind: skill\nname: probe_skill\nversion: 0.0.1\n"
            "description: probe\ntools:\n  - name: probe_noop\n"
            "    permission: read\n    destructive: false\n"
            "    inputSchema:\n      type: object\n      properties: {}\n",
            encoding="utf-8")
        (d / "handler.py").write_text(
            "from core.agent_loop import AgentLoop\n"
            "def probe_noop(**kw):\n    return {}\n", encoding="utf-8")
        got = CS.skill_entries(rows=[{"name": "probe_skill",
                                      "path": str(d), "state": "on"}])
    assert len(got) == 1, got
    e = got[0]
    assert e["state"] == CS.WARNING, e
    assert "core.agent_loop" in e.get("detail", ""), e
    assert e.get("path") == str(d), e


def test_builtin_skill_unstable_import_is_not_a_user_warning():
    """内置技能的 `unstable_import` 是框架侧的迁移欠账，不显示成告警。

    负对照：同样的包换成非内置名字（外部安装）仍报告警 ——
    稳定面是给第三方技能作者的契约，不是给框架自带技能的。
    """
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        manifest = (
            "kind: skill\nname: %s\nversion: 0.0.1\n"
            "description: probe\ntools:\n  - name: probe_noop\n"
            "    permission: read\n    destructive: false\n"
            "    inputSchema:\n      type: object\n      properties: {}\n")
        handler = (
            "from core.agent_loop import AgentLoop\n"
            "def probe_noop(**kw):\n    return {}\n")
        # 各自一个父目录：`_sibling_declared_names` 按父目录找兄弟包，
        #   放一起会把同名工具误判成跨包撞名。
        builtin_dir = Path(tmp) / "a" / "file_parser"
        builtin_dir.mkdir(parents=True)
        (builtin_dir / "manifest.yaml").write_text(
            (manifest % "file_parser"), encoding="utf-8")
        (builtin_dir / "handler.py").write_text(handler, encoding="utf-8")
        external_dir = Path(tmp) / "b" / "probe_external"
        external_dir.mkdir(parents=True)
        (external_dir / "manifest.yaml").write_text(
            (manifest % "probe_external"), encoding="utf-8")
        (external_dir / "handler.py").write_text(handler, encoding="utf-8")
        got = CS.skill_entries(rows=[
            {"name": "file_parser", "path": str(builtin_dir),
             "state": "on", "kind": "tool"},
            {"name": "probe_external", "path": str(external_dir),
             "state": "on", "kind": "tool"},
        ])
    by_name = {e["name"]: e for e in got}
    assert by_name["file_parser"]["state"] == CS.OK, by_name["file_parser"]
    assert by_name["probe_external"]["state"] == CS.WARNING, by_name["probe_external"]


def test_prompt_skill_without_manifest_is_not_a_warning():
    """指令型技能本来就没有 manifest.yaml —— `manifest_missing` 不转成告警。

    负对照：同一目录按工具型（`kind="tool"` / 缺省）上报时仍算告警。
    """
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "probe_prompt"
        d.mkdir()
        (d / "SKILL.md").write_text(
            "---\nname: probe_prompt\ndescription: probe\n---\n", encoding="utf-8")
        got = CS.skill_entries(rows=[
            {"name": "probe_prompt", "path": str(d),
             "state": "on", "kind": "prompt"},
            {"name": "probe_prompt_tool", "path": str(d),
             "state": "on", "kind": "tool"},
        ])
    by_name = {e["name"]: e for e in got}
    assert by_name["probe_prompt"]["state"] == CS.OK, by_name["probe_prompt"]
    assert by_name["probe_prompt_tool"]["state"] == CS.WARNING, by_name["probe_prompt_tool"]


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
