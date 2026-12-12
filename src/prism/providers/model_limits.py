"""Tell a request the provider rejected from one this model cannot serve.

A provider answers 400 both for a broken request and for one that is fine but
too big, or uses a parameter this model does not support. Only the second kind
is worth sending to the next target. Providers report it with an error code when
they have one, and in the message when they do not, so both are checked.

Anything not recognised here stays an invalid request and stops the request,
which is how Prism behaved before this module existed.
"""

from __future__ import annotations

import re
from typing import Any, cast

from prism.core.errors import ErrorKind

_CODES = {
    "context_length_exceeded": ErrorKind.CONTEXT_TOO_LONG,
    "unsupported_parameter": ErrorKind.TARGET_UNSUITABLE,
    "unsupported_value": ErrorKind.TARGET_UNSUITABLE,
}

# OpenAI and vLLM: "maximum context length is 8192 tokens". Anthropic: "prompt is
# too long" and "input length and `max_tokens` exceed context limit". Gemini: "The
# input token count (N) exceeds the maximum number of tokens allowed". Mistral:
# "too large for model with N maximum context length".
_CONTEXT = re.compile(
    r"context length|context window|prompt is too long|exceeds? (?:the )?context limit"
    r"|input token count .* exceeds",
    re.IGNORECASE,
)

# The requested max_tokens is above what this model can write. OpenAI: "This model
# supports at most 16384 completion tokens". Anthropic: "which is the maximum
# allowed number of output tokens".
_OUTPUT = re.compile(
    r"supports at most \d+ completion tokens|maximum allowed number of output tokens",
    re.IGNORECASE,
)


def model_limit(body: Any, message: str) -> ErrorKind | None:
    """The limit kind a rejected request hit, or None if it looks truly invalid."""
    kind = _CODES.get(_error_code(body))
    if kind is not None:
        return kind
    if _CONTEXT.search(message):
        return ErrorKind.CONTEXT_TOO_LONG
    if _OUTPUT.search(message):
        return ErrorKind.TARGET_UNSUITABLE
    return None


def _error_code(body: Any) -> str:
    data = cast(dict[str, Any], body) if isinstance(body, dict) else {}
    error: Any = data.get("error", data)
    code = cast(dict[str, Any], error).get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) else ""
