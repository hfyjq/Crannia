"""厂家端点的机械读者：地址、协议、鉴权头。

地址与协议是逐家对过官方文档的固定值；默认模型不在本表里（它随厂商
改版而变，不能当契约）。

另有一条 Azure 的鉴权：API Key 走 `api-key` 头，不走 Bearer。

ASCII-only 输出。
"""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

EXPECTED = {
    "anthropic": ("anthropic_native", ""),
    "azure": ("openai_compat",
              "https://YOUR_RESOURCE.openai.azure.com/openai/v1"),
    "deepinfra": ("openai_compat",
                  "https://api.deepinfra.com/v1/openai"),
    "deepseek": ("openai_compat", "https://api.deepseek.com/v1"),
    "gemini": ("openai_compat",
               "https://generativelanguage.googleapis.com/v1beta/openai"),
    "grok": ("openai_compat", "https://api.x.ai/v1"),
    "hunyuan": ("openai_compat",
                "https://api.hunyuan.cloud.tencent.com/v1"),
    "lmstudio": ("openai_compat", "http://localhost:1234/v1"),
    "longcat": ("openai_compat", "https://api.longcat.chat/openai/v1"),
    "mimo": ("openai_compat", "https://api.xiaomimimo.com/v1"),
    "minimax": ("openai_compat", "https://api.minimaxi.com/v1"),
    "mistral": ("openai_compat", "https://api.mistral.ai/v1"),
    "moonshot": ("openai_compat", "https://api.moonshot.cn/v1"),
    "ollama": ("openai_compat", "http://localhost:11434/v1"),
    "openai": ("openai_compat", "https://api.openai.com/v1"),
    "openrouter": ("openai_compat", "https://openrouter.ai/api/v1"),
    "qwen": ("openai_compat",
             "https://dashscope.aliyuncs.com/compatible-mode/v1"),
    "siliconflow": ("openai_compat", "https://api.siliconflow.cn/v1"),
    "stepfun": ("openai_compat", "https://api.stepfun.com/v1"),
    "together": ("openai_compat", "https://api.together.ai/v1"),
    "volcengine": ("openai_compat",
                   "https://ark.cn-beijing.volces.com/api/v3"),
    "zhipu": ("openai_compat", "https://open.bigmodel.cn/api/paas/v4"),
}


def test_manifests_match_the_verified_endpoints():
    import yaml
    found = {}
    for path in sorted((_ROOT / "providers").glob("*/manifest.yaml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        found[path.parent.name] = (data.get("api_mode"),
                                   (data.get("config") or {}).get("base_url"))
    assert found == EXPECTED, (
        "端点表漂了：\n%s\n期望：\n%s" % (found, EXPECTED))
    print("  [ok] %d 家 provider 的协议与地址" % len(found))


def test_azure_header_and_placeholder():
    import providers.openai_compat as OC
    rows = []
    old_openai, old_http = OC.OpenAI, OC.net_proxy.httpx_client
    OC.OpenAI = lambda **kw: rows.append(kw)
    OC.net_proxy.httpx_client = lambda **kw: None
    try:
        az = object.__new__(OC.OpenAICompatProvider)
        az._base_url = "https://x.openai.azure.com/openai/v1"
        az._provider_name = "azure"
        az._default_headers = {}
        az._build_client("sk-azure")

        plain = object.__new__(OC.OpenAICompatProvider)
        plain._base_url = "https://api.deepseek.com/v1"
        plain._provider_name = "deepseek"
        plain._default_headers = {}
        plain._build_client("sk-deepseek")
    finally:
        OC.OpenAI, OC.net_proxy.httpx_client = old_openai, old_http

    assert rows[0]["api_key"] == OC._KEYLESS_PLACEHOLDER
    assert rows[0]["default_headers"] == {"api-key": "sk-azure"}
    assert rows[1]["api_key"] == "sk-deepseek"
    assert rows[1]["default_headers"] is None
    print("  [ok] Azure 走 api-key 头，普通端点走 Bearer")


def test_custom_headers_reach_the_client():
    """用户填的请求头必须真的进客户端；Azure 的鉴权头优先。"""
    import providers.openai_compat as OC
    rows = []
    old_openai, old_http = OC.OpenAI, OC.net_proxy.httpx_client
    OC.OpenAI = lambda **kw: rows.append(kw)
    OC.net_proxy.httpx_client = lambda **kw: None
    try:
        p = object.__new__(OC.OpenAICompatProvider)
        p._base_url = "https://relay.example/v1"
        p._provider_name = "openai"
        p._default_headers = {"x-api-key": "relay-key", "x-org": "me"}
        p._build_client("sk-relay")

        az = object.__new__(OC.OpenAICompatProvider)
        az._base_url = "https://x.openai.azure.com/openai/v1"
        az._provider_name = "azure"
        az._default_headers = {"api-key": "user-tried", "x-extra": "1"}
        az._build_client("sk-azure")
    finally:
        OC.OpenAI, OC.net_proxy.httpx_client = old_openai, old_http

    assert rows[0]["default_headers"] == {
        "x-api-key": "relay-key", "x-org": "me"}, rows[0]["default_headers"]
    # Azure 的 api-key 必须由客户端覆盖，用户填的那条不能赢
    assert rows[1]["default_headers"] == {"api-key": "sk-azure", "x-extra": "1"}
    print("  [ok] 自定义请求头进客户端，Azure 的 api-key 优先")


def test_card_modes_point_at_verified_endpoints():
    """卡片里的「套餐」通道：地址是官方给的，目录真实存在。"""
    from core import model_configs as MC
    want = {
        ("stepfun", "plan"): "https://api.stepfun.com/step_plan/v1",
        ("glm", "plan"): "https://open.bigmodel.cn/api/coding/paas/v4",
        ("qwen", "plan"): "https://coding.dashscope.aliyuncs.com/v1",
        ("volcengine", "plan"): "https://ark.cn-beijing.volces.com/api/coding/v3",
        ("hunyuan", "plan"): "https://api.lkeap.cloud.tencent.com/coding/v3",
        ("mimo", "plan"): "https://token-plan-cn.xiaomimimo.com/v1",
    }
    got = {}
    for card, modes in MC.CARD_MODES.items():
        assert len(modes) >= 2, card
        for m in modes:
            assert (_ROOT / "providers" / str(m["provider"]) / "manifest.yaml").exists(), (card, m["id"])
            assert str(m["base_url"]).startswith("https://"), (card, m["id"])
        got[(card, "plan")] = next(m["base_url"] for m in modes if m["id"] == "plan")
    assert got == want, "套餐地址漂了：\n%s\n期望：\n%s" % (got, want)
    print("  [ok] %d 张卡的套餐通道地址与目录" % len(MC.CARD_MODES))


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    passed = failed = 0
    for t in tests:
        try:
            t()
            passed += 1
        except Exception as e:  # noqa: BLE001
            failed += 1
            print("  FAIL  %s: %s" % (t.__name__, e))
    print("\n%d tests: %d passed, %d failed" % (passed + failed, passed, failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
