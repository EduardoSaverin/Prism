"""Listing teams and virtual keys for the admin API, without key secrets or hashes."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select

from prism.core.governance.teams_and_keys import KeyEntry, TeamEntry
from prism.store.admin import Sessions
from prism.store.key_admin import KeyListing
from prism.store.models import Team, VirtualKey


class SqlTeamsAndKeys:
    def __init__(self, sessions: Sessions) -> None:
        self._sessions = sessions

    async def teams(self) -> list[TeamEntry]:
        async with self._sessions() as session:
            rows = await session.scalars(select(Team).order_by(Team.name))
            return [TeamEntry(team.id, team.name) for team in rows]

    async def keys(self, team_id: str | None = None) -> list[KeyEntry]:
        query = (
            select(VirtualKey, Team.name)
            .join(Team, Team.id == VirtualKey.team_id)
            .order_by(Team.name, VirtualKey.created_at)
        )
        if team_id is not None:
            query = query.where(VirtualKey.team_id == team_id)
        async with self._sessions() as session:
            rows = (await session.execute(query)).all()
        return [_entry(KeyListing(key, team_name)) for key, team_name in rows]


def _entry(listing: KeyListing) -> KeyEntry:
    key = listing.key
    return KeyEntry(
        id=key.id,
        prefix=key.key_prefix,
        name=key.name,
        team_id=key.team_id,
        team_name=listing.team_name,
        routes=list(key.allowed_routes),
        status=listing.status,
        created_at=_utc(key.created_at),
        expires_at=_utc(key.expires_at) if key.expires_at is not None else None,
        rpm=key.rpm,
        tpm=key.tpm,
    )


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
