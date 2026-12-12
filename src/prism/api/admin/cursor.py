"""Opaque page cursors for /admin/v1/usage."""

from __future__ import annotations

import base64
import binascii
import json
from datetime import datetime

from prism.core.errors import ErrorKind, PrismError
from prism.core.usage.query import UsagePosition


def encode_cursor(position: UsagePosition) -> str:
    raw = json.dumps({"ts": position.ts.isoformat(), "id": position.id}).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> UsagePosition:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        data = json.loads(raw)
        return UsagePosition(datetime.fromisoformat(data["ts"]), str(data["id"]))
    except (binascii.Error, ValueError, KeyError, TypeError) as exc:
        raise PrismError(ErrorKind.INVALID_REQUEST, "The cursor is not valid.") from exc
