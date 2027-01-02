# backend/main_api.py

import asyncio
import contextlib
import math
import re
import time
import uuid
from contextlib import asynccontextmanager

import structlog
from fastapi import Depends, FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.log import configure_logging, get_logger
from app.settings import Settings, settings

# Before importing the rest of the app: some modules log at import time
configure_logging(settings.log_level, settings.log_format)

from app.api import (
    api_keys,
    audit,
    decisions,
    engagements,
    job_events,
    probes,
    questionnaires,
)
from app.api.routes import public_router, router
from app.auth import get_principal
from app.authz import AuthorizationUnavailable, get_authorizer, require
from app.db import tenant
from app.db.database import engine
from app.db.rls import check_app_role
from app.services.documents import pipeline as document_pipeline
from app.telemetry import setup_telemetry, shutdown_telemetry

log = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    The schema is managed by Alembic migrations (backend/migrations), not
    created here: run `uv run alembic upgrade head` (the Docker image does
    this before starting the API). See docs/adr/0001-schema-migrations.md.

    With the vendor portal on, documents the last process left pending or
    parsing are recovered first (app/services/documents/pipeline.py); a
    failure there is logged and doesn't stop the API from starting.

    Before anything else, on Postgres: the app's database role must be held
    to row-level security, or the API refuses to start (app/db/rls.py).
    """
    await check_app_role(engine)
    # OpenFGA store and model (ADR 0013). If it can't be reached yet, start
    # anyway: every permission check fails closed (503) and tries again.
    try:
        await get_authorizer().ensure_ready()
    except AuthorizationUnavailable as e:
        log.warning("authz.unavailable_at_startup", error=str(e))
    requeue: asyncio.Task | None = None
    if settings.enable_vendor_portal and settings.workflow_engine == "temporal":
        # Workers parse (ADR 0050) and Temporal retries a parse whose worker
        # died: only documents left pending need queueing
        try:
            await document_pipeline.requeue_pending()
        except Exception:
            log.exception("documents.requeue_failed")
    elif settings.enable_vendor_portal:
        try:
            waiting = await document_pipeline.recover_stuck_documents()
        except Exception:
            log.exception("documents.recovery_failed")
            waiting = []
        if waiting:
            requeue = asyncio.create_task(document_pipeline.parse_all(waiting))
    # SIGTERM: /readyz answers 503 at once, while uvicorn drains (ADR 0050)
    undo_sigterm = probes.on_sigterm()
    yield
    probes.start_draining()
    undo_sigterm()
    if requeue is not None and not requeue.done():
        # Shutting down mid-requeue: the next start recovers what's left
        requeue.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await requeue
    # Cleanup on shutdown
    await engine.dispose()
    await get_authorizer().aclose()
    shutdown_telemetry()   # send the last spans and metrics


app = FastAPI(
    title="Vendor Risk Platform",
    description="Agentic AI-based vendor risk evaluation API",
    version="1.0.0",
    lifespan=lifespan
)

DEFAULT_CORS_ORIGINS = "http://localhost:5173"   # Vite dev server / docker frontend


def _cors_origins(raw: str | None) -> list[str]:
    """
    CORS_ALLOW_ORIGINS: comma-separated origins allowed to call the API from
    a browser, e.g. "http://localhost:5173,https://vendoriq.example.com".
    Unset or blank → DEFAULT_CORS_ORIGINS. Trailing slashes are removed,
    since browsers send the Origin header without one.
    """
    value = raw if raw and raw.strip() else DEFAULT_CORS_ORIGINS
    return [o.strip().rstrip("/") for o in value.split(",") if o.strip()]


# CORS — only the configured frontend origins (previously "*")
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(settings.cors_allow_origins),
    allow_methods=["*"],
    allow_headers=["*"],
    # The step-up 401 (app/api/decisions.py) says why in this header
    # and a replayed POST /evaluate says so in Idempotent-Replayed (ADR 0051)
    expose_headers=["WWW-Authenticate", "Idempotent-Replayed"],
)

# A client-supplied X-Request-ID is kept only if it's short and plain, so a
# caller can't inject arbitrary text into the logs; otherwise we generate one.
_REQUEST_ID_OK = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


@app.middleware("http")
async def request_context(request: Request, call_next):
    """
    Bind request_id to every log line for this request, echo it back, log the
    request. Logging context and tenant context start and end empty.
    """
    incoming = request.headers.get("x-request-id", "")
    request_id = incoming if _REQUEST_ID_OK.match(incoming) else uuid.uuid4().hex
    structlog.contextvars.clear_contextvars()
    tenant.clear()  # the org is set later, from this request's token (ADR 0011)
    structlog.contextvars.bind_contextvars(request_id=request_id)
    started = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        response.headers["X-Request-ID"] = request_id
        return response
    finally:
        log.info(
            "http.request",
            method=request.method,
            path=request.url.path,
            status=status,
            duration_ms=round((time.perf_counter() - started) * 1000, 1),
        )
        structlog.contextvars.clear_contextvars()
        tenant.clear()


def _json_safe(value):
    """Replace NaN / ±Infinity (not valid JSON) with their string form."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    return value


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    """
    Same 422 body as FastAPI's default handler, but JSON-safe: the default
    echoes the invalid input back, and a NaN/Infinity in it (accepted by
    Python's JSON parser) made the error response itself fail with a 500.
    """
    return JSONResponse(
        status_code=422,
        content={"detail": _json_safe(jsonable_encoder(exc.errors()))},
    )


# Routes that need no sign-in (tests/test_auth.py fails on any other route
# without get_principal): health checks, the vendor portal, whose invite
# token is its own credential (ADR 0005), and FastAPI's API docs.
SIGNED_IN = [Depends(get_principal)]


def register_routes(app: FastAPI, settings: Settings) -> None:
    """The core API always; the engagement and vendor portal routes only
    when ENABLE_VENDOR_PORTAL is true (otherwise they answer 404). Every
    route needs a verified access token (app/auth.py) except the public
    health check and the portal."""
    app.include_router(public_router, prefix="/api/v1")
    app.include_router(probes.router)   # /healthz, /readyz (ADR 0050)
    app.include_router(router, prefix="/api/v1", dependencies=SIGNED_IN)
    app.include_router(job_events.router, prefix="/api/v1", dependencies=SIGNED_IN)
    app.include_router(decisions.router, prefix="/api/v1", dependencies=SIGNED_IN)
    app.include_router(api_keys.router, prefix="/api/v1", dependencies=SIGNED_IN)
    app.include_router(audit.router, prefix="/api/v1", dependencies=SIGNED_IN)
    if settings.enable_vendor_portal:
        app.include_router(
            engagements.client_router, prefix="/api/v1", dependencies=SIGNED_IN
        )
        app.include_router(engagements.portal_router, prefix="/api/v1")
        app.include_router(
            questionnaires.client_router, prefix="/api/v1", dependencies=SIGNED_IN
        )
        app.include_router(questionnaires.portal_router, prefix="/api/v1")


register_routes(app, settings)

# OpenTelemetry traces and metrics; a no-op unless OTEL_ENABLED=true
setup_telemetry(app, engine, settings)


@app.get("/", dependencies=[*SIGNED_IN, require("can_view")])
async def root():
    return {
        "name":    "Vendor Risk Platform",
        "version": "1.0.0",
        "status":  "running",
        "docs":    "/docs"
    }


@app.get("/health")
async def health():
    return {"status": "ok"}