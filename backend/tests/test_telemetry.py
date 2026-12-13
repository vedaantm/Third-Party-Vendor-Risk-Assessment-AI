"""
OpenTelemetry (app/telemetry.py): off by default; when on, requests, database
queries and outgoing HTTP calls become spans, request metrics are recorded,
and log lines carry the trace id. Spans are captured in memory; nothing is
exported.
"""

import asyncio
import io
import json

import httpx
import pytest
import structlog
from fastapi import FastAPI
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app import telemetry
from app.log import configure_logging, get_logger
from app.settings import Settings, settings


def _settings(**overrides) -> Settings:
    base = {"groq_api_key": "test", "database_url": "sqlite+aiosqlite://"}
    return Settings(_env_file=None, **(base | overrides))


def _app(engine) -> FastAPI:
    app = FastAPI(version="9.9.9")
    log = get_logger("telemetry-test")

    @app.get("/api/v1/things/{thing_id}")
    async def thing(thing_id: str):
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        log.info("thing.read", thing_id=thing_id)
        return {"id": thing_id}

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    return app


def _get(app, *paths):
    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://t"
        ) as client:
            return [await client.get(p) for p in paths]

    return asyncio.run(go())


@pytest.fixture
def traced():
    """An instrumented app whose spans and metrics are kept in memory."""
    engine = create_async_engine("sqlite+aiosqlite://")
    app = _app(engine)
    spans = InMemorySpanExporter()
    tracer_provider = TracerProvider(
        resource=telemetry.build_resource(_settings(), "9.9.9")
    )
    tracer_provider.add_span_processor(SimpleSpanProcessor(spans))
    reader = InMemoryMetricReader()
    meter_provider = MeterProvider(metric_readers=[reader])
    telemetry.instrument(app, engine, tracer_provider, meter_provider)
    yield app, spans, reader, tracer_provider
    telemetry.uninstrument(app)
    asyncio.run(engine.dispose())


def test_off_by_default():
    assert _settings().otel_enabled is False
    app = FastAPI()
    engine = create_async_engine("sqlite+aiosqlite://")
    assert telemetry.setup_telemetry(app, engine, _settings()) is False
    assert not getattr(app, "_is_instrumented_by_opentelemetry", False)


def test_settings_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("OTEL_ENABLED", "true")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://otel-lgtm:4318")
    s = _settings()
    assert s.otel_enabled is True
    assert s.otel_exporter_otlp_endpoint == "http://otel-lgtm:4318"
    assert s.otel_service_name == "vendoriq-backend"


def test_a_request_becomes_a_server_span_with_a_database_child(traced):
    app, spans, _, _ = traced
    (resp,) = _get(app, "/api/v1/things/abc")
    assert resp.status_code == 200

    finished = spans.get_finished_spans()
    server = next(s for s in finished if s.kind.name == "SERVER")
    assert server.attributes["http.route"] == "/api/v1/things/{thing_id}"
    assert server.resource.attributes["service.name"] == "vendoriq-backend"
    assert server.resource.attributes["service.version"] == "9.9.9"

    db = next(s for s in finished if s.attributes.get("db.system") == "sqlite")
    assert db.context.trace_id == server.context.trace_id  # same trace


def test_health_checks_are_not_traced(traced):
    app, spans, _, _ = traced
    _get(app, "/health")
    assert spans.get_finished_spans() == ()


def test_request_metrics_are_recorded(traced):
    app, _, reader, _ = traced
    _get(app, "/api/v1/things/a", "/api/v1/things/b")
    names = {
        m.name
        for rm in reader.get_metrics_data().resource_metrics
        for sm in rm.scope_metrics
        for m in sm.metrics
    }
    assert any(n.startswith("http.server") for n in names), names


def test_outgoing_httpx_calls_join_the_trace(traced):
    _, spans, _, tracer_provider = traced

    # Global instrumentation hooks httpx's real transports; a mock transport
    # (no network in tests) needs the per-client hook instead.
    assert HTTPXClientInstrumentor().is_instrumented_by_opentelemetry

    async def call():
        transport = httpx.MockTransport(lambda request: httpx.Response(200))
        async with httpx.AsyncClient(transport=transport) as client:
            HTTPXClientInstrumentor.instrument_client(
                client, tracer_provider=tracer_provider
            )
            await client.get("https://api.groq.com/openai/v1/models")

    with tracer_provider.get_tracer("t").start_as_current_span("job") as parent:
        asyncio.run(call())
    client_span = next(s for s in spans.get_finished_spans() if s.kind.name == "CLIENT")
    assert client_span.parent.span_id == parent.get_span_context().span_id
    assert any("api.groq.com" in str(v) for v in client_span.attributes.values())


def test_log_lines_carry_the_trace_id():
    buf = io.StringIO()
    configure_logging("INFO", "json", stream=buf)
    structlog.contextvars.clear_contextvars()
    try:
        tracer = TracerProvider().get_tracer("t")
        with tracer.start_as_current_span("work") as span:
            get_logger("x").info("inside")
        get_logger("x").info("outside")
    finally:
        configure_logging(settings.log_level, settings.log_format)
    inside, outside = (json.loads(line) for line in buf.getvalue().splitlines())
    ctx = span.get_span_context()
    assert inside["trace_id"] == format(ctx.trace_id, "032x")
    assert inside["span_id"] == format(ctx.span_id, "016x")
    assert "trace_id" not in outside


def test_enabled_setup_instruments_the_app(monkeypatch):
    # Global providers can only be set once per process; capture instead
    monkeypatch.setattr(telemetry.trace, "set_tracer_provider", lambda p: None)
    monkeypatch.setattr(telemetry.metrics, "set_meter_provider", lambda p: None)
    engine = create_async_engine("sqlite+aiosqlite://")
    app = _app(engine)
    spans = InMemorySpanExporter()
    try:
        assert telemetry.setup_telemetry(
            app,
            engine,
            _settings(otel_enabled=True),
            span_exporter=spans,
            metric_reader=InMemoryMetricReader(),
        )
        assert app._is_instrumented_by_opentelemetry
    finally:
        telemetry.uninstrument(app)
        asyncio.run(engine.dispose())


def test_compose_keeps_observability_opt_in_and_local():
    import pathlib
    import re

    import yaml

    repo = pathlib.Path(__file__).resolve().parents[2]
    compose = yaml.safe_load((repo / "docker-compose.yml").read_text(encoding="utf-8"))
    lgtm = compose["services"]["otel-lgtm"]
    assert lgtm["profiles"] == ["observability"]  # not started by a plain `make up`
    assert re.fullmatch(r"grafana/otel-lgtm:[\d.]+@sha256:[0-9a-f]{64}", lgtm["image"])
    # Grafana runs with anonymous admin: it must never listen beyond this machine
    assert all(p.startswith("127.0.0.1:") for p in lgtm["ports"])
    env = compose["services"]["backend"]["environment"]
    assert env["OTEL_ENABLED"] == "${OTEL_ENABLED:-false}"
    assert env["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://otel-lgtm:4318"


def test_shutdown_flushes_the_global_providers(monkeypatch):
    calls = []

    class Provider:
        def __init__(self, name):
            self.name = name

        def shutdown(self):
            calls.append(self.name)

    monkeypatch.setattr(
        telemetry.trace, "get_tracer_provider", lambda: Provider("traces")
    )
    monkeypatch.setattr(
        telemetry.metrics, "get_meter_provider", lambda: Provider("metrics")
    )
    telemetry.shutdown_telemetry()
    assert calls == ["traces", "metrics"]


def test_shutdown_is_safe_when_telemetry_was_never_enabled():
    telemetry.shutdown_telemetry()  # the default no-op providers have no shutdown()


def _secret_spans(monkeypatch, capture: str, sanitize: str | None = None):
    """Spans from one request with secret headers, with header capture on."""
    monkeypatch.setenv(
        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST", capture
    )
    if sanitize is None:
        monkeypatch.delenv(telemetry.SANITIZE_ENV, raising=False)
    else:
        monkeypatch.setenv(telemetry.SANITIZE_ENV, sanitize)
    engine = create_async_engine("sqlite+aiosqlite://")
    app = _app(engine)
    spans = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(spans))
    telemetry.instrument(app, engine, provider)
    try:

        async def go():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
                await c.get(
                    "/things/1",
                    headers={
                        "authorization": "Invite secret-invite-token",
                        "cookie": "session=secret-cookie",
                        "x-api-key": "secret-api-key",
                        "x-request-id": "visible-id",
                    },
                )

        asyncio.run(go())
    finally:
        telemetry.uninstrument(app)
        asyncio.run(engine.dispose())
    return spans.get_finished_spans()


def _values(spans) -> str:
    return " ".join(str(v) for s in spans for v in s.attributes.values())


def test_credential_headers_are_redacted_even_when_capture_is_on(monkeypatch):
    values = _values(_secret_spans(monkeypatch, capture=".*"))
    assert "visible-id" in values  # capture really is on
    assert "secret-invite-token" not in values
    assert "secret-cookie" not in values
    assert "[REDACTED]" in values


def test_configured_sanitize_fields_are_kept_alongside_ours(monkeypatch):
    values = _values(_secret_spans(monkeypatch, capture=".*", sanitize="x-api-key"))
    assert "secret-api-key" not in values
    assert "secret-invite-token" not in values
