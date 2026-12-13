"""工具调用稳定性：schema 形状闸 / 工具名大小写 / final_output 真 schema 绑定。

## 它治什么

模型生成的 tool 参数有三类问题，在同一个派发口上：

  1. 不是合法 JSON                -> 已有闸（`test_arg_parse.py`），这里只做回归
  2. 合法 JSON、形状与 schema 不符 -> 本文件新增的闸（类型 / 枚举 / 嵌套路径）
  3. 工具名大小写不对              -> 唯一一种可识别的修正（只修名字、不修内容）

另外钉住 `final_output` 的根因修复：任务包的 `output_schema` 真的绑进
发给模型的工具定义（此前只在提交后校验）；schema 全属性必填时才带
`strict: true`，且 provider 画像没明确支持时 wire 层会把它剥掉。

## 钉住的事

  1. 类型不符：不执行、成对回填、回执带路径
  2. 嵌套路径（`arguments.plan.steps[0].count`）出现在回执里
  3. 正对照：合法参数照常执行
  4. 只查形状：manifest 的 `required` 与 handler 签名漂移时，不误拒
  5. 大小写修复：执行一次、历史保留模型写的名字、成对回填
  6. 大小写修复只认"已注册 + 本会话可见"
  7. sync / stream 两条路的形状回执逐字相同（锁步）
  8. `final_output` 绑定：strict-ready 的 schema 带 strict，data 真 schema 嵌入
  9. 可选字段的 schema：不强行开 strict，但 schema 仍嵌入
 10. 绑定不动注册表那份；别的会话看不到这次任务的 schema
 11. provider 画像：unknown 端剥掉 strict，明确支持的端保留
 12. 只读预取不会先跑一次形状不对的调用

用法：
    cd <仓库根>
    .venv/Scripts/python.exe tests/test_tool_call_stability.py
"""

import asyncio
import json
import sys
import types
from pathlib import Path

_PROJECT_ROOT = Path(__file__).parent.parent.resolve()
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from providers.base import StreamChunk  # noqa: E402
from _sandbox import neutralise_settings  # noqa: E402

neutralise_settings()

_SESS = "probe:stability"
_PASS = 0
_FAIL = 0


def check(desc, ok, note=""):
    global _PASS, _FAIL
    print("  [%s] %s%s" % ("ok" if ok else "!!", desc,
                           ("  -- " + note) if note and not ok else ""))
    if ok:
        _PASS += 1
    else:
        _FAIL += 1


def _tc(name, args, cid="call_1"):
    raw = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
    return {"id": cid, "type": "function",
            "function": {"name": name, "arguments": raw}}


class _SyncProvider:
    _model = "probe-model"

    def __init__(self, script):
        self._script, self._i = script, 0

    def chat(self, messages, tools, system=None, thinking=None):
        step = self._script[min(self._i, len(self._script) - 1)]
        self._i += 1
        return types.SimpleNamespace(
            content=step.get("content", ""), tool_calls=step.get("tool_calls"),
            total_tokens=5, reasoning_content=None)


class _StreamProvider:
    _model = "probe-model"

    def __init__(self, script):
        self._script, self._i = script, 0

    async def chat_stream(self, messages, tools, system=None, thinking=None):
        step = self._script[min(self._i, len(self._script) - 1)]
        self._i += 1
        if step.get("content"):
            yield StreamChunk(content=step["content"], finish_reason="stop")
        for i, tc in enumerate(step.get("tool_calls") or []):
            yield StreamChunk(tool_call={"id": tc["id"], "type": "function",
                                         "function": tc["function"]},
                              tool_call_index=i)
        yield StreamChunk(
            finish_reason="tool_calls" if step.get("tool_calls") else "stop",
            usage={"prompt_tokens": 1, "completion_tokens": 1})


def _setup(name, schema, sess=_SESS, active=True, handler=None):
    import bus.registry as R
    from core.cancellation import clear
    R.reset()
    R.forget_discovered(sess)
    clear(sess)
    calls = []

    def _h(**kw):
        calls.append(kw)
        return "ok"

    R.register_tool(name, handler or _h,
                    {"description": "probe", "inputSchema": schema})
    if active:
        R.note_discovered(sess, [name])
    return R, calls


def _run_sync(name, schema, call_args, sess=_SESS, active=True):
    _, calls = _setup(name, schema, sess=sess, active=active)
    from core.agent_loop import agent_loop
    _c, messages, _, _ = agent_loop(
        "hi", _SyncProvider([{"tool_calls": [_tc(name, call_args)]},
                             {"content": "done"}]),
        session_id=sess)
    return messages, calls


def _run_stream(name, schema, call_args, sess=_SESS, active=True):
    _, calls = _setup(name, schema, sess=sess, active=active)
    from core.agent_loop import agent_loop_stream

    async def _drain():
        last = None
        async for st in agent_loop_stream(
                "hi", _StreamProvider([{"tool_calls": [_tc(name, call_args)]},
                                       {"content": "done"}]),
                session_id=sess):
            last = st
        return last

    state = asyncio.run(_drain())
    return state[1], calls


def _tool_results(messages):
    return [m for m in messages if m.get("role") == "tool"]


def _dangling(messages):
    want = []
    for m in messages:
        if m.get("role") == "assistant":
            want.extend(tc.get("id") for tc in (m.get("tool_calls") or []))
    have = [m.get("tool_call_id") for m in _tool_results(messages)]
    return [i for i in want if i not in have]


_SCHEMA_INT = {"type": "object",
               "properties": {"n": {"type": "integer"}},
               "required": ["n"]}


def test_type_mismatch_is_refused():
    messages, calls = _run_sync("probe_shape", _SCHEMA_INT, {"n": "3"})
    res = _tool_results(messages)[-1]["content"]
    check("类型不符：handler 零调用", calls == [], str(calls))
    check("类型不符：回执带路径与期望类型",
          "arguments.n" in res and "integer" in res, res)
    check("类型不符：回执是拒绝形状（带下一步）",
          res.startswith("Error: 'probe_shape'"), res)
    check("类型不符：成对回填、无悬空", _dangling(messages) == [], str(messages))


def test_nested_path_is_reported():
    schema = {"type": "object", "properties": {
        "plan": {"type": "object", "properties": {
            "steps": {"type": "array", "items": {
                "type": "object",
                "properties": {"count": {"type": "integer"}},
                "required": ["count"]}}},
            "required": ["steps"]}},
        "required": ["plan"]}
    messages, calls = _run_sync(
        "probe_shape", schema, {"plan": {"steps": [{"count": "many"}]}})
    res = _tool_results(messages)[-1]["content"]
    check("嵌套路径出现在回执里", "arguments.plan.steps[0].count" in res, res)
    check("嵌套形状不符：零调用", calls == [], str(calls))


def test_valid_shape_still_executes():
    messages, calls = _run_sync("probe_shape", _SCHEMA_INT, {"n": 3})
    check("正对照：合法参数照常执行", len(calls) == 1, str(calls))
    check("正对照：结果成对回填", _dangling(messages) == [], str(messages))


def test_manifest_required_does_not_override_signature():
    """manifest 说 required、handler 有默认值 -> 按 handler（执行侧的事实）放行。"""
    def _h(n=0):
        return "ok:%s" % n

    import bus.registry as R
    R.reset()
    R.forget_discovered(_SESS + ":drift")
    R.register_tool("probe_shape", _h,
                    {"description": "probe", "inputSchema": _SCHEMA_INT})
    R.note_discovered(_SESS + ":drift", ["probe_shape"])
    from core.agent_loop import agent_loop
    _c, messages, _, _ = agent_loop(
        "hi", _SyncProvider([{"tool_calls": [_tc("probe_shape", {})]},
                             {"content": "done"}]),
        session_id=_SESS + ":drift")
    res = _tool_results(messages)[-1]["content"]
    check("manifest 的 required 不与签名抢判", "ok:0" in res, res)


def test_case_repair_executes_and_keeps_history_name():
    _, calls = _setup("probecase", {"type": "object"})
    from core.agent_loop import agent_loop
    _c, messages, _, _ = agent_loop(
        "hi", _SyncProvider([{"tool_calls": [_tc("ProbeCase", {})]},
                             {"content": "done"}]),
        session_id=_SESS)
    check("大小写修复：执行一次", len(calls) == 1, str(calls))
    assistant = next(m for m in messages
                     if m.get("role") == "assistant" and m.get("tool_calls"))
    check("大小写修复：历史保留模型写的名字",
          assistant["tool_calls"][0]["function"]["name"] == "ProbeCase",
          str(assistant))
    check("大小写修复：成对回填", _dangling(messages) == [], str(messages))


def test_case_repair_requires_active_tool():
    _, calls = _setup("probecase", {"type": "object"}, active=False)
    from core.agent_loop import agent_loop
    _c, messages, _, _ = agent_loop(
        "hi", _SyncProvider([{"tool_calls": [_tc("ProbeCase", {})]},
                             {"content": "done"}]),
        session_id=_SESS)
    res = _tool_results(messages)[-1]["content"]
    check("不在暴露集：不修、不执行", calls == [], str(calls))
    check("不在暴露集：回执说名字不存在", "no tool named" in res, res)


def test_sync_and_stream_messages_are_identical():
    m_sync, c1 = _run_sync("probe_shape", _SCHEMA_INT, {"n": "3"}, sess=_SESS + ":a")
    m_stream, c2 = _run_stream("probe_shape", _SCHEMA_INT, {"n": "3"}, sess=_SESS + ":b")
    a = _tool_results(m_sync)[-1]["content"]
    b = _tool_results(m_stream)[-1]["content"]
    check("锁步：两条路的形状回执逐字相同", a == b, a + "\n---\n" + b)
    check("锁步：两条路都零调用", c1 == [] and c2 == [], str((c1, c2)))


_READY = {"type": "object",
          "properties": {"a": {"type": "string"},
                         "n": {"type": "integer"}},
          "required": ["a", "n"]}
_OPTIONAL = {"type": "object",
             "properties": {"a": {"type": "string"},
                            "b": {"type": "integer"}},
             "required": ["a"]}


def _fo_bound(sid, schema):
    import bus.registry as R
    from core import final_output as fo
    R.reset()
    R.register_final_output_tool()
    fo.clear(sid)
    fo.set_expected(sid, schema)
    R.note_discovered(sid, ["final_output"])
    tools = R.get_tool_schemas_active(sid)
    row = next(t for t in tools if t["function"]["name"] == "final_output")
    return R, fo, tools, row


def test_final_output_strict_binding():
    sid = _SESS + ":fo"
    _R, _fo, tools, row = _fo_bound(sid, _READY)
    fn = row["function"]
    data = fn["parameters"]["properties"]["data"]
    check("绑定：strict 打开", fn.get("strict") is True, str(fn))
    check("绑定：data 是任务 schema", data.get("required") == ["a", "n"], str(data))
    check("绑定：对象节点补了 additionalProperties=false",
          data.get("additionalProperties") is False, str(data))
    check("绑定：parameters 只收 data",
          fn["parameters"].get("required") == ["data"]
          and fn["parameters"].get("additionalProperties") is False, str(fn))
    check("绑定：工具顺序不变",
          [t["function"]["name"] for t in tools].count("final_output") == 1)


def test_final_output_optional_schema_has_no_strict():
    sid = _SESS + ":fo2"
    _R, _fo, _tools, row = _fo_bound(sid, _OPTIONAL)
    fn = row["function"]
    check("可选字段：不强行开 strict", "strict" not in fn, str(fn))
    check("可选字段：schema 仍然嵌入",
          fn["parameters"]["properties"]["data"].get("properties", {}).get("b")
          == {"type": "integer"}, str(fn["parameters"]["properties"]["data"]))


def test_binding_does_not_leak_or_mutate():
    sid = _SESS + ":fo3"
    R, fo, _tools, _row = _fo_bound(sid, _READY)
    base = R.get_tool_parameter_schema("final_output")
    check("绑定：注册表那份没被改",
          base["properties"]["data"] == {"description": "结构化结果（对象或数组，按要求的 schema）"},
          str(base))
    other = R.get_tool_schemas_active(_SESS + ":fo-other")
    if other:
        other_row = next(t for t in other
                         if t["function"]["name"] == "final_output")
        check("绑定：别的会话看不到这次任务的 schema",
              "strict" not in other_row["function"], str(other_row))
    fo.clear(sid)


def test_profile_strict_filter():
    from core import model_profiles as mp
    td = {"type": "function", "function": {
        "name": "final_output", "strict": True,
        "parameters": {"type": "object"}}}
    check("画像：openai 明确支持 -> 保留 strict",
          "strict" in mp.filter_tool_strict([td], "openai", "gpt-5")[0]["function"])
    check("画像：qwen3.8-flash 经测试反馈 -> 保留 strict",
          "strict" in mp.filter_tool_strict(
              [td], "qwen", "Qwen3.8-Flash")[0]["function"])
    check("画像：unknown 端 -> 剥掉 strict",
          "strict" not in mp.filter_tool_strict(
              [td], "custom", "x")[0]["function"])
    check("画像：入参那份不被改", "strict" in td["function"])


def test_prefetch_declines_invalid_shape():
    """只读工具也不能在并发预取里先跑一次形状不对的调用。"""
    messages, calls = _run_sync("get_probe_shape", _SCHEMA_INT, {"n": "3"})
    res = _tool_results(messages)[-1]["content"]
    check("预取：形状不对的只读调用没被执行", calls == [], str(calls))
    check("预取：回执照样是形状错误", "arguments.n" in res, res)


def test_sync_missing_ids_are_generated():
    """端点没给 id / 给了重复 id：补唯一值，历史与结果必须仍然配对。"""
    import bus.registry as R
    from core.cancellation import clear
    sid = _SESS + ":noid"
    R.reset()
    R.forget_discovered(sid)
    clear(sid)
    calls = []

    def _h(**kw):
        calls.append(kw)
        return "ok"

    R.register_tool("probe_shape", _h,
                    {"description": "probe", "inputSchema": {"type": "object"}})
    R.note_discovered(sid, ["probe_shape"])
    three = [{"type": "function",
              "function": {"name": "probe_shape", "arguments": '{"n": 1}'}},
             {"id": "dup", "type": "function",
              "function": {"name": "probe_shape", "arguments": '{"n": 2}'}},
             {"id": "dup", "type": "function",
              "function": {"name": "probe_shape", "arguments": '{"n": 3}'}}]
    from core.agent_loop import agent_loop
    _c, messages, _, _ = agent_loop(
        "hi", _SyncProvider([{"tool_calls": three}, {"content": "done"}]),
        session_id=sid)
    assistant = next(m for m in messages
                     if m.get("role") == "assistant" and m.get("tool_calls"))
    ids = [tc.get("id") for tc in assistant["tool_calls"]]
    check("缺 id / 重复 id：补成唯一值",
          all(ids) and len(set(ids)) == 3, str(ids))
    check("缺 id / 重复 id：三次调用都执行", len(calls) == 3, str(calls))
    check("缺 id / 重复 id：结果按 id 成对回填",
          _dangling(messages) == [], str(messages))


def test_replay_repairs_case_mismatched_name():
    """挂起时记的是历史里的原名；重放前要再修一次大小写。"""
    import bus.registry as R
    from core.cancellation import clear
    sid = _SESS + ":replay"
    R.reset()
    R.forget_discovered(sid)
    clear(sid)
    calls = []

    def _h(**kw):
        calls.append(kw)
        return "ok"

    R.register_tool("probecase", _h,
                    {"description": "probe", "inputSchema": {"type": "object"}})
    R.note_discovered(sid, ["probecase"])
    messages = [
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "call_1", "type": "function",
                         "function": {"name": "ProbeCase", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_1",
         "content": "pending_approval"},
    ]
    from core.agent_loop import replay_pending_call
    ok = replay_pending_call(messages, call_id="call_1",
                             tool_name="ProbeCase", raw_args="{}",
                             session_id=sid, max_chars=6000)
    check("重放：找得到那条挂起消息", ok is True, str(ok))
    check("重放：大小写修复后真的执行了", len(calls) == 1, str(calls))
    check("重放：那条 tool 消息被真结果替换",
          "ok" in str(messages[1].get("content")), str(messages[1]))


def test_bom_prefixed_arguments_are_accepted():
    """有的端点会给参数带 UTF-8 BOM；它不是空白，默认会被当成坏 JSON。"""
    # 别把 BOM 写成字面量：GBK 控制台打印它会崩（`test_gbk_guard` 会数到）。
    bom = chr(0xFEFF)
    messages, calls = _run_sync("probe_shape", _SCHEMA_INT,
                                bom + '{"n": 3}')
    check("BOM 前缀：合法参数照常执行", len(calls) == 1, str(calls))
    check("BOM 前缀：结果成对回填", _dangling(messages) == [], str(messages))


def test_wire_arguments_normalizes_non_strings():
    """协议要字符串；对象 / None 在 provider 边界就归一化（历史也跟着对）。"""
    from providers.openai_compat import _wire_arguments
    check("None -> 空串（合法的无参调用）", _wire_arguments(None) == "")
    check("字符串原样",
          _wire_arguments('{"a": 1}') == '{"a": 1}')
    check("对象 -> JSON 文本",
          json.loads(_wire_arguments({"a": 1})) == {"a": 1})


def test_call_id_normalization_is_type_safe():
    """非字符串 id 也要补掉：数字 id 进历史同样会被上游判成坏形状。"""
    from core.agent_loop import _ensure_unique_call_ids
    calls = [{"id": 123}, {"id": "dup"}, {"id": "dup"}, {}]
    _ensure_unique_call_ids(calls, 7)
    ids = [c["id"] for c in calls]
    check("非字符串 / 重复 / 缺失 id 都补成唯一字符串",
          all(isinstance(i, str) and i for i in ids)
          and len(set(ids)) == 4, str(ids))
    _ensure_unique_call_ids(calls, 7)
    check("幂等：再跑一次不变", [c["id"] for c in calls] == ids, str(calls))
    # 合成 id 也不许撞上同一批里已有的真 id
    clash = [{"id": "call_7_1"}, {}, {"id": "call_7_1_1"}]
    _ensure_unique_call_ids(clash, 7)
    check("合成 id 不与真 id 相撞",
          len({c["id"] for c in clash}) == 3, str(clash))


def test_anthropic_tool_arguments_normalization():
    """Anthropic 的 `input` 可能是 dict / 已是 JSON 文本 / None —— 都归一成文本。"""
    from providers.anthropic.client import _tool_arguments
    check("dict -> JSON 文本", json.loads(_tool_arguments({"a": 1})) == {"a": 1})
    check("字符串原样（不再二次编码）", _tool_arguments('{"a": 1}') == '{"a": 1}')
    check("None -> 空对象", _tool_arguments(None) == "{}")


def main():
    global _PASS, _FAIL
    print("== tool call stability ==")
    # 自动发现：手写清单漏掉一个新 `test_*` 时，它"绿了但没跑"。
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    for _name, _fn in tests:
        _fn()
    total = _PASS + _FAIL
    print("\n%d tests: %d passed, %d failed" % (total, _PASS, _FAIL))
    return 0 if _FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
