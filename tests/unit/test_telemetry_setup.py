import sys

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from prism import __version__
from prism.telemetry.setup import TracingSetupError, configure_tracing, traces_endpoint


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({}, None),
        (
            {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318"},
            "http://collector:4318/v1/traces",
        ),
        (
            {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318/"},
            "http://collector:4318/v1/traces",
        ),
        (
            {
                "OTEL_EXPORTER_OTLP_ENDPOINT": "http://base:4318",
                "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://traces:4318/custom",
            },
            "http://traces:4318/custom",
        ),
        (
            {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318", "OTEL_SDK_DISABLED": "TRUE"},
            None,
        ),
    ],
)
def test_the_traces_endpoint_follows_the_otel_variables(
    environ: dict[str, str], expected: str | None
) -> None:
    assert traces_endpoint(environ) == expected


async def test_without_an_endpoint_prism_uses_the_global_tracer() -> None:
    tracing = configure_tracing({})
    assert tracing.provider is None
    await tracing.start()
    with tracing.tracer.start_as_current_span("x") as span:
        assert not span.is_recording()
    await tracing.aclose()


async def test_spans_are_exported_with_the_service_name_and_flushed_on_close() -> None:
    exporter = InMemorySpanExporter()
    tracing = configure_tracing({"OTEL_SERVICE_NAME": "prism-eu"}, exporter=exporter)
    assert isinstance(tracing.provider, TracerProvider)
    with tracing.tracer.start_as_current_span("request"):
        pass
    await tracing.aclose()  # the batch processor only exports on flush or shutdown
    (span,) = exporter.get_finished_spans()
    assert span.resource.attributes["service.name"] == "prism-eu"
    assert span.resource.attributes["service.version"] == __version__


async def test_an_endpoint_builds_the_otlp_exporter() -> None:
    tracing = configure_tracing({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:9"})
    assert isinstance(tracing.provider, TracerProvider)
    await tracing.aclose()  # nothing was traced, so nothing is sent


def test_a_missing_otel_extra_says_how_to_install_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "opentelemetry.exporter.otlp.proto.http.trace_exporter", None)
    with pytest.raises(TracingSetupError, match=r"prismgw\[otel\]"):
        configure_tracing({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318"})
