"""The request ID: the caller's X-Request-ID when it is safe, otherwise a new one."""

from __future__ import annotations

import re
import uuid

from starlette.requests import Request

_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def request_id(request: Request) -> str:
    """The same ID for the whole request: tracing, the handler and error responses share it."""
    existing = getattr(request.state, "request_id", None)
    if existing:
        return str(existing)
    incoming = request.headers.get("x-request-id", "")
    value = incoming if _REQUEST_ID.match(incoming) else uuid.uuid4().hex
    request.state.request_id = value
    return value
