"""The contract for listing teams and virtual keys, without their secrets."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True)
class TeamEntry:
    id: str
    name: str


@dataclass(frozen=True)
class KeyEntry:
    """A virtual key as an admin sees it. Only the display prefix of the secret."""

    id: str
    prefix: str
    name: str
    team_id: str
    team_name: str
    routes: list[str]
    status: str  # "active", "expired" or "revoked"
    created_at: datetime
    expires_at: datetime | None
    rpm: int | None
    tpm: int | None


class TeamsAndKeys(Protocol):
    async def teams(self) -> list[TeamEntry]: ...

    async def keys(self, team_id: str | None = None) -> list[KeyEntry]: ...
