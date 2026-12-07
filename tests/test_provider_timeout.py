"""Provider request-timeout wiring.

The benchmark needs a request timeout above the historical 120s: a single
long answer from the model otherwise times out, and the retry schedule can
consume a whole task budget without any progress being made.

This file is a standalone runner (no pytest), like the other tests here.
"""

import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))


def _provider(**kwargs):
    from providers.openai_compat import OpenAICompatProvider
    args: dict = {
        "api_key": "test-key",
        "base_url": "https://example.invalid/v1",
        "model": "test-model",
    }
    args.update(kwargs)
    return OpenAICompatProvider(**args)


def test_default_request_timeout_is_120():
    p = _provider()
    assert p._request_timeout == 120.0
    assert p._client.timeout.read == 120.0


def test_explicit_request_timeout_reaches_the_client():
    p = _provider(request_timeout=600)
    assert p._request_timeout == 600.0
    assert p._client.timeout.read == 600.0


def test_bad_values_fall_back_to_the_historical_default():
    assert _provider(request_timeout=0)._request_timeout == 120.0
    assert _provider(request_timeout=-5)._request_timeout == 120.0
    assert _provider(request_timeout="not-a-number")._request_timeout == 120.0


def test_factory_passes_the_config_value():
    from providers.factory import create_provider
    p = create_provider(
        "qwen",
        {"api_mode": "openai_compat", "default_model": "test-model"},
        {"model": {"model_name": "test-model",
                   "base_url": "https://example.invalid/v1",
                   "api_key": "test-key",
                   "request_timeout": 600}},
    )
    assert p._request_timeout == 600.0


if __name__ == "__main__":
    tests = [
        ("test_default_request_timeout_is_120",
         test_default_request_timeout_is_120),
        ("test_explicit_request_timeout_reaches_the_client",
         test_explicit_request_timeout_reaches_the_client),
        ("test_bad_values_fall_back_to_the_historical_default",
         test_bad_values_fall_back_to_the_historical_default),
        ("test_factory_passes_the_config_value",
         test_factory_passes_the_config_value),
    ]
    passed = 0
    failed = 0
    for name, fn in tests:
        try:
            fn()
            passed += 1
            print(f"  PASS  {name}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  FAIL  {name}: {exc}")
    print(f"\n{passed + failed} tests: {passed} passed, {failed} failed")
    sys.exit(0 if failed == 0 else 1)
