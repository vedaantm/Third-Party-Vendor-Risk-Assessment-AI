"""
OpenTelemetry tracing and metrics for the API.

Off by default. With OTEL_ENABLED=true, every request, database query,
outgoing HTTP call (Groq, EDGAR, scrapers) and Redis command becomes a span,
and request metrics are exported. Both go over OTLP/HTTP to
OTEL_EXPORTER_OTLP_ENDPOINT. Locally that is the grafana/otel-lgtm container
(`make up-observability`): Grafana on http://localhost:3000, with Tempo for
traces and Prometheus for metrics. See docs/adr/0007-tracing.md.

Log lines carry the current trace_id and span_id (app/log.py), so a log line
leads to its trace and back.
"""

import os

from fastapi import FastAPI
from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.instrumentation.requests import RequestsInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter
from sqlalchemy.ext.asyncio import AsyncEngine

from app.log import get_logger
from app.settings import Settings

log = get_logger(__name__)

# Health checks run every few seconds; tracing them would bury real traffic
EXCLUDED_URLS = "health"

# Headers that carry credentials (the vendor portal's invite token travels in
# Authorization). Request-header capture is off unless
# OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST is set; if someone
# turns it on to debug, these are still recorded only as "[REDACTED]".
ALWAYS_REDACTED_HEADERS = (
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
)
SANITIZE_ENV = "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS"


def sanitized_headers() -> list[str]:
    """
    ALWAYS_REDACTED_HEADERS plus any names in the sanitize environment
    variable. Passing a list to the instrumentor replaces the variable rather
    than adding to it, so both are merged here.
    """
    extra = [h.strip() for h in os.environ.get(SANITIZE_ENV, "").split(",")]
    return [*ALWAYS_REDACTED_HEADERS, *(h for h in extra if h)]


def build_resource(settings: Settings, service_version: str) -> Resource:
    return Resource.create(
        {
            "service.name": settings.otel_service_name,
            "service.version": service_version,
            "deployment.environment.name": settings.otel_environment,
        }
    )


def instrument(
    app: FastAPI,
    engine: AsyncEngine,
    tracer_provider: TracerProvider,
    meter_provider: MeterProvider | None = None,
) -> None:
    """Attach the instrumentations to this app and engine (no globals set)."""
    FastAPIInstrumentor.instrument_app(
        app,
        tracer_provider=tracer_provider,
        meter_provider=meter_provider,
        excluded_urls=EXCLUDED_URLS,
        http_capture_headers_sanitize_fields=sanitized_headers(),
    )
    # The instrumentation declares SQLAlchemy < 2.1 (as of 0.66b3) but only
    # uses the core cursor-execute events, unchanged in 2.1; the version
    # check is skipped, and tests/test_telemetry.py proves spans come out.
    SQLAlchemyInstrumentor().instrument(
        engine=engine.sync_engine,
        tracer_provider=tracer_provider,
        skip_dep_check=True,
    )
    HTTPXClientInstrumentor().instrument(tracer_provider=tracer_provider)
    RequestsInstrumentor().instrument(tracer_provider=tracer_provider)
    RedisInstrumentor().instrument(tracer_provider=tracer_provider)


def uninstrument(app: FastAPI) -> None:
    """Undo instrument() (tests)."""
    FastAPIInstrumentor.uninstrument_app(app)
    for instrumentor in (
        SQLAlchemyInstrumentor(),
        HTTPXClientInstrumentor(),
        RequestsInstrumentor(),
        RedisInstrumentor(),
    ):
        if instrumentor.is_instrumented_by_opentelemetry:
            instrumentor.uninstrument()


def shutdown_telemetry() -> None:
    """Flush and stop the global providers, so the last spans and metrics are sent."""
    for provider in (trace.get_tracer_provider(), metrics.get_meter_provider()):
        shutdown = getattr(provider, "shutdown", None)  # the no-op defaults lack it
        if shutdown is not None:
            shutdown()


def setup_telemetry(
    app: FastAPI,
    engine: AsyncEngine,
    settings: Settings,
    *,
    span_exporter: SpanExporter | None = None,
    metric_reader: MetricReader | None = None,
) -> bool:
    """
    Turn tracing and metrics on when settings.otel_enabled is true. Returns
    whether it did. The exporter and reader parameters let tests capture
    spans in memory instead of sending them.
    """
    if not settings.otel_enabled:
        return False

    base = settings.otel_exporter_otlp_endpoint.rstrip("/")
    resource = build_resource(settings, app.version)

    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(
        BatchSpanProcessor(
            span_exporter or OTLPSpanExporter(endpoint=f"{base}/v1/traces")
        )
    )
    reader = metric_reader or PeriodicExportingMetricReader(
        OTLPMetricExporter(endpoint=f"{base}/v1/metrics")
    )
    meter_provider = MeterProvider(resource=resource, metric_readers=[reader])

    # Global, so manual spans (trace.get_tracer) join the same traces
    trace.set_tracer_provider(tracer_provider)
    metrics.set_meter_provider(meter_provider)

    instrument(app, engine, tracer_provider, meter_provider)
    log.info(
        "telemetry.enabled",
        endpoint=base,
        service=settings.otel_service_name,
        environment=settings.otel_environment,
    )
    return True
