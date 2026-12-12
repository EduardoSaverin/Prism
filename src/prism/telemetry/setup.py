"""Send traces to an OTLP collector when the standard OTEL_* variables ask for it.

With no endpoint set, Prism uses the global tracer: a no-op unless something
else (such as `opentelemetry-instrument`) installed a tracer provider.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from opentelemetry.trace import Tracer, get_tracer

from prism import __version__

if TYPE_CHECKING:
    from opentelemetry.sdk.trace.export import SpanExporter

TRACER_NAME = "prism"
_INSTALL_HINT = "Tracing needs the otel extra. Install it with: pip install 'prismgw[otel]'"


class TracingSetupError(RuntimeError):
    pass


class _Shutdown(Protocol):
    def shutdown(self) -> None: ...


@dataclass
class Tracing:
    """The tracer the app uses, and the SDK provider to flush on shutdown, if Prism owns one."""

    tracer: Tracer
    provider: _Shutdown | None = None

    async def start(self) -> None:
        return None

    async def aclose(self) -> None:
        if self.provider is not None:
            # Exports the spans still queued. It blocks, so keep it off the event loop.
            await asyncio.to_thread(self.provider.shutdown)


def traces_endpoint(environ: Mapping[str, str]) -> str | None:
    """The OTLP/HTTP traces URL, following the OpenTelemetry environment variable rules."""
    if environ.get("OTEL_SDK_DISABLED", "").strip().lower() == "true":
        return None
    traces = environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "").strip()
    if traces:
        return traces
    base = environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    return f"{base.rstrip('/')}/v1/traces" if base else None


def configure_tracing(
    environ: Mapping[str, str], *, exporter: SpanExporter | None = None
) -> Tracing:
    """Build the app's tracing. `exporter` replaces the OTLP exporter (used by tests)."""
    endpoint = traces_endpoint(environ)
    if endpoint is None and exporter is None:
        return Tracing(get_tracer(TRACER_NAME, __version__))
    try:
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        if exporter is None:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

            exporter = OTLPSpanExporter(endpoint=endpoint)
    except ImportError as exc:
        raise TracingSetupError(_INSTALL_HINT) from exc

    resource = Resource.create(
        {
            "service.name": environ.get("OTEL_SERVICE_NAME", "").strip() or "prism",
            "service.version": __version__,
        }
    )
    provider = TracerProvider(resource=resource, shutdown_on_exit=False)
    provider.add_span_processor(BatchSpanProcessor(exporter))
    return Tracing(provider.get_tracer(TRACER_NAME, __version__), provider)
