"""The web app."""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from prism import __version__
from prism.api import openai as openai_api
from prism.api.admin import routes as admin_api
from prism.api.admin.services import AdminServices
from prism.api.request_ids import request_id
from prism.api.tracing import ChatTracingMiddleware
from prism.config import PrismConfig, load_config
from prism.core.errors import ErrorKind, PrismError
from prism.core.gateway import Gateway
from prism.core.governance.budgets import BudgetTracker
from prism.core.governance.keys import Authenticator, InMemoryKeyCache, KeyCache
from prism.core.governance.rate_limits import InMemoryRateLimiter, RateLimiter
from prism.core.response_cache import InMemoryResponseCache, ResponseCache
from prism.core.usage.batching import BatchingUsageRecorder
from prism.providers.registry import build_gateway
from prism.runtime import GatewayRuntime, GatewaySnapshot, GatewaySnapshotMiddleware
from prism.telemetry.attempts import TracingAttemptObserver
from prism.telemetry.setup import Tracing, configure_tracing

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

    from prism.store.admin import Sessions

log = logging.getLogger(__name__)


class Service(Protocol):
    """Something that runs in the background while the app is up."""

    async def start(self) -> None: ...

    async def aclose(self) -> None: ...


@dataclass
class Governance:
    """Virtual key authentication and the background services it needs."""

    authenticator: Authenticator
    services: Sequence[Service] = field(default_factory=lambda: [])
    budgets: BudgetTracker | None = None
    rate_limiter: RateLimiter = field(default_factory=InMemoryRateLimiter)
    response_cache: ResponseCache = field(default_factory=InMemoryResponseCache)


@dataclass
class Database:
    """One connection pool, shared by key lookups and usage writes. Closed last."""

    engine: AsyncEngine
    sessions: Sessions

    async def start(self) -> None:
        return None

    async def aclose(self) -> None:
        await self.engine.dispose()


def connect_database(environ: Mapping[str, str]) -> Database:
    """Open the database named by PRISM_DATABASE_URL (default: SQLite in ./prism.db)."""
    from prism.store.db import DEFAULT_DATABASE_URL, make_engine, make_session_factory

    engine = make_engine(environ.get("PRISM_DATABASE_URL") or DEFAULT_DATABASE_URL)
    return Database(engine, make_session_factory(engine))


def build_governance(environ: Mapping[str, str], database: Database) -> Governance:
    """Look virtual keys up in the database, cached in memory or in Redis if configured.

    Raises ValueError when PRISM_KEY_PEPPER is missing or too short.
    """
    from prism.core.governance.keys import check_pepper
    from prism.core.governance.watcher import KeyChangeWatcher
    from prism.store.budgets import SqlBudgetStore
    from prism.store.keys import SqlKeyChangeSource, SqlKeyLookup

    pepper = check_pepper(environ.get("PRISM_KEY_PEPPER"))
    sessions = database.sessions
    services: list[Service] = []

    # Redis or InMemory Cache
    cache: KeyCache
    rate_limiter: RateLimiter
    response_cache: ResponseCache
    redis_url = environ.get("PRISM_REDIS_URL")
    if redis_url:
        from prism.store.redis_cache import RedisKeyCache, connect
        from prism.store.redis_rate_limits import RedisRateLimiter
        from prism.store.redis_response_cache import RedisResponseCache

        client = connect(redis_url)
        cache = RedisKeyCache(client)
        rate_limiter = RedisRateLimiter(client)
        response_cache = RedisResponseCache(client)
        services.append(cache)
    else:
        cache = InMemoryKeyCache()
        rate_limiter = InMemoryRateLimiter()
        response_cache = InMemoryResponseCache()

    # Started and stopped by create_app's lifespan, like every Service.
    services.append(KeyChangeWatcher(SqlKeyChangeSource(sessions), cache))
    budgets = BudgetTracker(SqlBudgetStore(sessions))
    services.append(budgets)
    return Governance(
        Authenticator(SqlKeyLookup(sessions), cache, pepper),
        services,
        budgets,
        rate_limiter,
        response_cache,
    )


def build_admin(environ: Mapping[str, str], database: Database) -> AdminServices | None:
    """The read-only admin API over the database, or None when PRISM_ADMIN_TOKEN is not set.

    Raises ValueError when the token is set but too short.
    """
    if not environ.get("PRISM_ADMIN_TOKEN"):
        return None
    from prism.core.governance.admin_token import AdminToken
    from prism.store.budgets import SqlBudgetStore
    from prism.store.teams_and_keys import SqlTeamsAndKeys
    from prism.store.usage_query import SqlUsageQuery

    sessions = database.sessions
    return AdminServices(
        AdminToken(environ["PRISM_ADMIN_TOKEN"]),
        SqlUsageQuery(sessions),
        SqlBudgetStore(sessions),
        SqlTeamsAndKeys(sessions),
    )


def build_usage_recorder(database: Database) -> BatchingUsageRecorder:
    """Write usage records to the usage_events table in batches."""
    from prism.store.usage import SqlUsageSink

    return BatchingUsageRecorder(SqlUsageSink(database.sessions))


def create_app(
    config: PrismConfig | None = None,
    *,
    gateway: Gateway | None = None,
    governance: Governance | None = None,
    usage: BatchingUsageRecorder | None = None,
    database: Service | None = None,
    auth_disabled: bool = False,
    environ: Mapping[str, str] | None = None,
    config_path: Path | None = None,
    tracing: Tracing | None = None,
    admin: AdminServices | None = None,
) -> FastAPI:
    """Build the app. Pass a config path to watch it for changes.

    Every /v1 request needs a virtual key, checked by `governance`. With no
    governance, /v1 refuses every request, unless `auth_disabled` is set.
    With a `usage` recorder, every /v1/chat/completions request leaves a usage record.
    `tracing` defaults to the global (usually no-op) OpenTelemetry tracer.
    Without `admin`, every /admin/v1 request is refused.
    """
    env = os.environ if environ is None else environ
    if config is None and config_path is not None:
        config = load_config(config_path)
    if gateway is None and config is not None:
        gateway = build_gateway(config, env)
    runtime = GatewayRuntime(GatewaySnapshot(config, gateway), config_path, env)
    tracing = tracing if tracing is not None else configure_tracing({})
    # Started in this order and stopped in reverse: the usage recorder writes its
    # last batch before the database it writes to is closed, and spans are
    # exported last, after everything that could still end one.
    services: list[Service] = [
        tracing,
        *([database] if database else []),
        *(governance.services if governance else []),
        *([usage] if usage else []),
    ]

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with AsyncExitStack() as cleanup:
            cleanup.push_async_callback(runtime.aclose)
            for service in services:
                await service.start()
                cleanup.push_async_callback(service.aclose)
            await runtime.start()
            yield

    app = FastAPI(title="Prism", version=__version__, lifespan=lifespan)
    app.add_middleware(GatewaySnapshotMiddleware, runtime=runtime)
    app.add_middleware(ChatTracingMiddleware, tracer=tracing.tracer)
    app.state.attempt_observer = TracingAttemptObserver(tracing.tracer)
    app.state.authenticator = governance.authenticator if governance else None
    app.state.budgets = governance.budgets if governance else None
    app.state.rate_limiter = governance.rate_limiter if governance else InMemoryRateLimiter()
    app.state.response_cache = governance.response_cache if governance else InMemoryResponseCache()
    app.state.usage = usage
    app.state.auth_disabled = auth_disabled
    app.state.admin = admin

    @app.exception_handler(PrismError)
    async def _prism_error(request: Request, exc: PrismError) -> JSONResponse:
        headers = {**exc.headers(), "x-prism-request-id": request_id(request)}
        return JSONResponse(exc.to_openai_error(), status_code=exc.http_status, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def _invalid_body(request: Request, exc: RequestValidationError) -> JSONResponse:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in error['loc'] if p != 'body')}: {error['msg']}"
            for error in exc.errors()
        )
        error = PrismError(ErrorKind.INVALID_REQUEST, problems or "The request body is invalid.")
        return await _prism_error(request, error)

    @app.get("/healthz", tags=["Health"], summary="Liveness check")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", tags=["Health"], summary="Readiness check")
    async def readyz(request: Request) -> dict[str, object]:
        loaded: PrismConfig | None = request.state.gateway_snapshot.config
        return {
            "status": "ready",
            "version": __version__,
            "config_loaded": loaded is not None,
            "providers": len(loaded.providers) if loaded else 0,
            "routes": len(loaded.routes) if loaded else 0,
        }

    app.include_router(openai_api.router)
    app.include_router(admin_api.router)
    return app


def app_from_env() -> FastAPI:
    """Build the app from environment variables (for uvicorn --factory).

    PRISM_CONFIG names the config file. Virtual keys are checked against
    PRISM_DATABASE_URL using PRISM_KEY_PEPPER, with PRISM_REDIS_URL as a shared
    cache when it is set. Usage records go to the same database. Traces go to
    OTEL_EXPORTER_OTLP_ENDPOINT when it is set. PRISM_ADMIN_TOKEN turns on the
    read-only admin API.
    """
    path = os.environ.get("PRISM_CONFIG")
    database = connect_database(os.environ)
    return create_app(
        config_path=Path(path) if path else None,
        governance=build_governance(os.environ, database),
        usage=build_usage_recorder(database),
        database=database,
        tracing=configure_tracing(os.environ),
        admin=build_admin(os.environ, database),
    )
