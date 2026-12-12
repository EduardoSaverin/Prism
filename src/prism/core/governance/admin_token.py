"""The admin credential: one shared secret, separate from every virtual key."""

from __future__ import annotations

import hashlib
import hmac

MIN_ADMIN_TOKEN_LENGTH = 32


class AdminToken:
    """Checks a presented token against PRISM_ADMIN_TOKEN in constant time."""

    def __init__(self, token: str | None) -> None:
        if not token:
            raise ValueError("PRISM_ADMIN_TOKEN is not set.")
        if len(token) < MIN_ADMIN_TOKEN_LENGTH:
            raise ValueError(
                f"PRISM_ADMIN_TOKEN must be at least {MIN_ADMIN_TOKEN_LENGTH} characters."
            )
        self._digest = _digest(token)

    def matches(self, presented: str | None) -> bool:
        # Comparing digests keeps the time the same whatever the presented length.
        return presented is not None and hmac.compare_digest(_digest(presented), self._digest)


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()
