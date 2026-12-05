"""Activate validated gateway configurations and keep old requests running."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from starlette.types import ASGIApp, Receive, Scope, Send

from prism.config import ConfigError, PrismConfig, load_config
from prism.core.gateway import Gateway
from prism.providers.registry import build_gateway

log = logging.getLogger(__name__)
_POLL_SECONDS = 0.25


@dataclass
class GatewaySnapshot:
    config: PrismConfig | None
    gateway: Gateway | None
    requests: int = 0


class GatewayRuntime:
    def __init__(
        self,
        snapshot: GatewaySnapshot,
        config_path: Path | None,
        environ: Mapping[str, str],
    ) -> None:
        self.current = snapshot
        self._config_path = config_path.absolute() if config_path is not None else None
        self._environ = environ
        self._retired: list[GatewaySnapshot] = []
        self._stamp: tuple[int, ...] | None = None
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._config_path is not None:
            self._stop.clear()
            self._task = asyncio.create_task(self._watch(self._config_path))

    async def aclose(self) -> None:
        if self._task is not None:
            self._stop.set()
            await self._task
            self._task = None
        await self._close_retired()
        if self.current.gateway is not None:
            await self.current.gateway.aclose()

    def _read_change(self, path: Path) -> PrismConfig | None:
        try:
            stat = path.stat()
        except OSError as exc:
            if self._stamp is not None:
                self._stamp = None
                raise ConfigError(f"Cannot access config file: {exc.strerror}") from exc
            return None
        stamp = (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
        if stamp == self._stamp:
            return None
        self._stamp = stamp
        return load_config(path)

    async def _watch(self, path: Path) -> None:
        while not self._stop.is_set():
            try:
                config = await asyncio.to_thread(self._read_change, path)
                if self._stop.is_set():
                    return
                if config is not None and config != self.current.config:
                    gateway = build_gateway(config, self._environ)
                    self._retired.append(self.current)
                    self.current = GatewaySnapshot(config, gateway)
                    log.info("Reloaded config from %s", path)
            except ConfigError as exc:
                log.warning("Kept the active config after a reload failed: %s", exc)

            await self._close_retired()
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=_POLL_SECONDS)
            except TimeoutError:
                continue

    async def _close_retired(self) -> None:
        retained: list[GatewaySnapshot] = []
        for snapshot in self._retired:
            if snapshot.requests:
                retained.append(snapshot)
            elif snapshot.gateway is not None:
                try:
                    await snapshot.gateway.aclose()
                except Exception:
                    log.exception("Failed to close a retired gateway")
        self._retired = retained


class GatewaySnapshotMiddleware:
    def __init__(self, app: ASGIApp, runtime: GatewayRuntime) -> None:
        self.app = app
        self.runtime = runtime

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        snapshot = self.runtime.current
        snapshot.requests += 1
        scope.setdefault("state", {})["gateway_snapshot"] = snapshot
        try:
            # ASGI returns after the response body, including any streaming chunks.
            await self.app(scope, receive, send)
        finally:
            snapshot.requests -= 1
