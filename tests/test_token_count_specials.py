"""Token estimation must not raise on special-token literals in the text.

tiktoken's Encoding.encode() defaults to disallowed_special="all":
any text containing the literal <|endoftext|> (or another special-token
name) raises ValueError. Conversation history legitimately contains such
literals (tool output, file contents, quoted token names), and the
post-turn compression gate measures every message through
estimate_request_tokens -- one literal used to fail the whole turn at
PostProcessStage even though the reply had already been saved.

Usage:
    cd <repo root>
    .venv/Scripts/python.exe tests/test_token_count_specials.py
"""

import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).parent.parent.resolve()
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from core.tokenizer import count_text, get_encoding
from providers.openai_compat import OpenAICompatProvider
from providers.anthropic.client import AnthropicProvider

_SPECIAL_TEXT = "prefix <|endoftext|> mid <|fim_prefix|> tail"
_PROVIDERS = (OpenAICompatProvider, AnthropicProvider)


def _bare(cls):
    """Real class, real tokenizer, no network client construction."""
    p = cls.__new__(cls)
    p._tokenizer = get_encoding("cl100k_base")
    return p


def test_count_text_treats_specials_as_plain_text() -> None:
    enc = get_encoding("cl100k_base")
    expected = len(enc.encode_ordinary(_SPECIAL_TEXT))
    assert expected > 0
    got = count_text(enc, _SPECIAL_TEXT)
    assert got == expected, (got, expected)
    print("  [ok] count_text == encode_ordinary on special-token literals")


def test_both_provider_count_tokens_accept_specials() -> None:
    enc = get_encoding("cl100k_base")
    expected = len(enc.encode_ordinary(_SPECIAL_TEXT))
    for cls in _PROVIDERS:
        p = _bare(cls)
        got = p.count_tokens(_SPECIAL_TEXT)
        assert got == expected, (cls.__name__, got, expected)
    print("  [ok] both providers count special-token literals without raising")


def test_estimate_request_tokens_survives_literals_everywhere() -> None:
    messages = [
        {"role": "user", "content": "show <|endoftext|>"},
        {"role": "assistant", "content": "ok",
         "reasoning_content": "think <|endofprompt|>",
         "tool_calls": [{"function": {"arguments": "{\"q\": \"<|endoftext|>\"}"}}]},
        {"role": "tool", "content": "<|endoftext|>" * 3},
    ]
    for cls in _PROVIDERS:
        p = _bare(cls)
        bd = p.estimate_request_tokens(
            messages,
            system="sys <|endoftext|>",
            tools=[{"name": "t", "description": "d <|endoftext|>"}],
        )
        assert bd["total"] > 0, (cls.__name__, bd)
        assert bd["messages"] > 0 and bd["system"] > 0 and bd["tools"] > 0, bd
    print("  [ok] estimate_request_tokens survives literals in messages/system/tools")


def test_text_around_the_literal_is_still_counted() -> None:
    """Regression guard: the fix must not return 0 / skip the text."""
    enc = get_encoding("cl100k_base")
    plain = count_text(enc, "abc")
    with_special = count_text(enc, "abc <|endoftext|> def")
    assert with_special > plain, (plain, with_special)
    print("  [ok] text around the literal is still counted")


def main() -> int:
    tests = [
        test_count_text_treats_specials_as_plain_text,
        test_both_provider_count_tokens_accept_specials,
        test_estimate_request_tokens_survives_literals_everywhere,
        test_text_around_the_literal_is_still_counted,
    ]
    print("=" * 60)
    print("token count specials")
    print("=" * 60)
    failed = 0
    for t in tests:
        try:
            t()
        except AssertionError as e:
            failed += 1
            print(f"  [FAIL] {t.__name__}: {e}")
        except Exception as e:
            failed += 1
            print(f"  [ERROR] {t.__name__}: {type(e).__name__}: {e}")
    print("=" * 60)
    print(f" {len(tests) - failed}/{len(tests)} passed")
    print("=" * 60)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
