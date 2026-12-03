"""Redis storage for exact chat responses."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from redis.exceptions import RedisError

from prism.core.types import ChatResponse

if TYPE_CHECKING:
    from redis.asyncio import Redis

log = logging.getLogger(__name__)
_NAMESPACE = "prism:response:exact:v1:"


class RedisResponseCache:
    def __init__(self, client: Redis) -> None:
        self._client = client

    async def get(self, key: str) -> ChatResponse | None:
        try:
            async with asyncio.timeout(1):
                data = await self._client.get(_NAMESPACE + key)
            return ChatResponse.model_validate_json(data) if data is not None else None
        except (RedisError, TimeoutError, ValueError):
            log.warning("Unable to read the exact response cache", exc_info=True)
            return None

    async def put(self, key: str, response: ChatResponse, ttl_s: int) -> None:
        try:
            async with asyncio.timeout(1):
                await self._client.set(
                    _NAMESPACE + key, response.model_dump_json(exclude_none=True), ex=ttl_s
                )
        except (RedisError, TimeoutError):
            log.warning("Unable to write the exact response cache", exc_info=True)
