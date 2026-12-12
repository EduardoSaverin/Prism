from typing import Any

import pytest

from prism.core.errors import ErrorKind
from prism.providers.model_limits import model_limit


@pytest.mark.parametrize(
    ("body", "message", "kind"),
    [
        (
            {"error": {"code": "context_length_exceeded"}},
            "Input too long.",
            ErrorKind.CONTEXT_TOO_LONG,
        ),
        (
            {"error": {"code": "unsupported_parameter"}},
            "'max_tokens' is not supported with this model.",
            ErrorKind.TARGET_UNSUITABLE,
        ),
        (
            {"error": {"code": "unsupported_value"}},
            "'temperature' does not support 0.2 with this model.",
            ErrorKind.TARGET_UNSUITABLE,
        ),
        (
            None,
            "This model's maximum context length is 8192 tokens. However, you requested 9000.",
            ErrorKind.CONTEXT_TOO_LONG,
        ),
        (None, "prompt is too long: 210000 tokens > 200000 maximum", ErrorKind.CONTEXT_TOO_LONG),
        (
            None,
            "input length and `max_tokens` exceed context limit: 190000 + 20000 > 200000",
            ErrorKind.CONTEXT_TOO_LONG,
        ),
        (
            [{"error": {"code": 400, "status": "INVALID_ARGUMENT"}}],
            "The input token count (1200000) exceeds the maximum number of tokens allowed.",
            ErrorKind.CONTEXT_TOO_LONG,
        ),
        (
            None,
            "Prompt contains 40000 tokens, too large for model with 32768 maximum context length",
            ErrorKind.CONTEXT_TOO_LONG,
        ),
        (
            None,
            "max_tokens is too large: 100000. This model supports at most 16384 completion tokens",
            ErrorKind.TARGET_UNSUITABLE,
        ),
        (
            None,
            "max_tokens: 100000 > 64000, which is the maximum allowed number of output tokens",
            ErrorKind.TARGET_UNSUITABLE,
        ),
    ],
)
def test_a_limit_of_this_model_is_recognised(body: Any, message: str, kind: ErrorKind) -> None:
    assert model_limit(body, message) is kind


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"error": {"code": "invalid_value"}}, "messages[0].role is not valid"),
        ({"error": {"code": None}}, "Invalid schema for function 'f'"),
        ("not json", "Bad request"),
        ({"error": "plain string"}, "Could not process image"),
    ],
)
def test_anything_else_is_left_as_an_invalid_request(body: Any, message: str) -> None:
    assert model_limit(body, message) is None
