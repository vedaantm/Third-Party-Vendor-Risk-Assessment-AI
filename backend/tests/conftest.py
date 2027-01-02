"""
Shared test configuration.

Offline by default: every test except those marked `live` runs with outbound
network blocked (loopback only), a throwaway ChromaDB, in-memory Redis
(fakeredis) and a temporary SQLite database in place of Supabase.

Run live tests explicitly:   python -m pytest backend/tests/ -m live
"""

import asyncio
import os
import socket
import tempfile
from pathlib import Path

import pytest

# ── Environment — must be set before any `app.*` import ───────────────────
# app.settings reads real environment variables before backend/.env, so
# setting EVERY Settings field here means no value from your .env — not the
# real DATABASE_URL — ever reaches a test.
# tests/test_settings.py checks this list covers every field.


# Uploaded documents: a throwaway directory, never ./document_storage
_TEST_DOCUMENTS = tempfile.mkdtemp(prefix="vendorrisk-test-documents-")


def _real_groq_key() -> str | None:
    """For live tests only: a real key from the shell (e.g. CI) or backend/.env."""
    key = os.environ.get("GROQ_API_KEY")
    if not key:
        from dotenv import dotenv_values

        key = dotenv_values(Path(__file__).resolve().parents[1] / ".env").get(
            "GROQ_API_KEY"
        )
    return key if key and not key.startswith("test-key") else None


REAL_GROQ_API_KEY = _real_groq_key()  # captured before TEST_ENV overwrites it

TEST_ENV = {
    "GROQ_API_KEY": "test-key-not-used",  # live tests swap in the real key
    "DATABASE_URL": "postgresql+asyncpg://test:test@127.0.0.1:1/test",
    "REDIS_URL": "redis://127.0.0.1:1/0",  # nothing listens on port 1
    # Tests that screen passages install a fake (prompt_guard.classifying);
    # the rest run with the check off, never the real model
    "PROMPT_GUARD": "off",
    "PROMPT_GUARD_DIR": "/nonexistent/prompt-guard",
    "PROMPT_GUARD_THRESHOLD": "0.5",
    "PII_REDACTION": "on",  # the production default; the small spaCy model is local
    "MAX_PAGES_PER_VENDOR": "21",
    "EXTERNAL_CALL_TIMEOUT": "20",
    # The workflow steps run in-process; test_workflows.py runs them on a
    # Temporal test server
    "WORKFLOW_ENGINE": "inline",
    "TEMPORAL_ADDRESS": "127.0.0.1:1",
    "TEMPORAL_NAMESPACE": "default",
    "TEMPORAL_TASK_QUEUE": "evaluations",
    "ORG_MAX_RUNNING_EVALUATIONS": "3",
    # Redis is unreachable in tests (port 1): the cache is never used
    # unless a test installs a fake
    "INTEL_CACHE": "true",
    "INTEL_CACHE_FINANCIALS_TTL_SECONDS": "86400",
    "INTEL_CACHE_COMPLIANCE_TTL_SECONDS": "3600",
    "LLM_RATE_LIMIT": "true",
    "LLM_REQUESTS_PER_MINUTE": "30",
    "LLM_TOKENS_PER_MINUTE": "8000",
    "LLM_ORG_REQUESTS_PER_MINUTE": "20",
    "LLM_MAX_WAIT_SECONDS": "180",
    "LLM_INTERACTIVE_RESERVE": "0.3",
    "LLM_GATEWAY_URL": "",  # blank → unset: straight to Groq (which tests fake)
    "LLM_GATEWAY_KEY": "",
    "CORS_ALLOW_ORIGINS": "",  # blank → default; tests assert it
    "CERT_CACHE_VALID_AFTER": "",  # blank → no cutoff
    "MIGRATION_DATABASE_URL": "",  # blank → unset: Alembic uses DATABASE_URL
    "DATABASE_SSL": "require",  # the production default
    "LOG_LEVEL": "WARNING",  # quiet test output
    "LOG_FORMAT": "json",
    "AGENT_STRUCTURED_OUTPUT": "true",
    "AGENT_FALLBACK_MODELS": "openai/gpt-oss-20b",  # the production default
    "CERT_JUDGE_FALLBACK_MODELS": "qwen/qwen3.8-27b",  # the production default
    "SEARXNG_URL": "",  # blank → unset: tests never reach a search engine
    "DATABASE_POOL_SIZE": "5",
    "DATABASE_MAX_OVERFLOW": "10",
    "WORKER_MAX_ACTIVITIES": "10",
    "DOCUMENT_STORAGE": "local",
    "MALWARE_SCAN": "off",  # no clamd in tests; test_vendor_portal_v2 fakes one
    "DIRECT_UPLOAD_TTL_SECONDS": "900",
    "CLAMD_HOST": "127.0.0.1",
    "CLAMD_PORT": "1",  # nothing listens: a test that scans fakes clamd
    "CLAMD_TIMEOUT_SECONDS": "5",
    "KEYCLOAK_ADMIN_URL": "http://127.0.0.1:1",
    "KEYCLOAK_REALM": "vendoriq",
    "KEYCLOAK_ADMIN_CLIENT_ID": "vendoriq-admin",
    "KEYCLOAK_ADMIN_CLIENT_SECRET": "",  # blank: contact invites off unless a test sets it
    "KEYCLOAK_CONTACT_CLIENT_ID": "vendoriq-web",
    "KEYCLOAK_TIMEOUT_SECONDS": "5",
    "DOCUMENT_STORAGE_DIR": _TEST_DOCUMENTS,
    "S3_ENDPOINT_URL": "",  # blank → unset
    "S3_BUCKET": "vendoriq-documents",
    "S3_REGION": "us-east-1",
    "S3_ACCESS_KEY_ID": "",
    "S3_PUBLIC_ENDPOINT_URL": "",
    "S3_SECRET_ACCESS_KEY": "",
    "MAX_UPLOAD_BYTES": "1048576",  # 1 MiB keeps oversize tests cheap
    "INVITE_TTL_HOURS": "24",
    "PARSE_TIMEOUT_SECONDS": "30",
    "DEFAULT_ORG_ID": "00000000-0000-0000-0000-00000000aaaa",
    "ENABLE_VENDOR_PORTAL": "true",  # engagement tests need the routes
    # Test tokens are signed with a local key; the JWKS fetch is stubbed
    # (tests/auth_tokens.py), so nothing ever reaches this URL.
    "OIDC_ISSUER": "https://issuer.test/realms/vendoriq",
    "OIDC_AUDIENCE": "vendoriq-api",
    "OIDC_JWKS_URL": "http://127.0.0.1:1/certs",
    # Permission checks use tests/authz_fake.py, or TEST_OPENFGA_URL
    "OPENFGA_API_URL": "http://127.0.0.1:1",
    "OPENFGA_STORE_NAME": "vendoriq-test",
    "OPENFGA_API_TOKEN": "",
    "OPENFGA_TIMEOUT_SECONDS": "2",
    "STEP_UP_MAX_AGE_SECONDS": "300",
    "EVALUATIONS_PER_HOUR": "20",
    "LLM_TOKENS_PER_DAY": "2000000",
    "OTEL_ENABLED": "false",  # tests never export telemetry
    "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:1",
    "OTEL_SERVICE_NAME": "vendoriq-backend",
    "OTEL_ENVIRONMENT": "test",
}
os.environ.update(TEST_ENV)

FIXTURES = Path(__file__).parent / "fixtures"


# ── Live marker: opt-in, skipped by default ───────────────────────────────


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "live: calls real external services (Groq, SEC, FedRAMP, OFAC); "
        "skipped unless selected with -m live",
    )


def pytest_collection_modifyitems(config, items):
    markexpr = config.getoption("markexpr") or ""
    if "live" in markexpr and "not live" not in markexpr:
        return
    skip = pytest.mark.skip(reason="live test — run with: -m live")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip)


# ── Network guard ─────────────────────────────────────────────────────────

_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


@pytest.fixture(autouse=True)
def _block_network(request, monkeypatch):
    """Fail loudly if an offline test tries to reach the internet."""
    if request.node.get_closest_marker("live"):
        return

    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex

    def _check(address):
        host = address[0] if isinstance(address, tuple) else address
        if host not in _LOOPBACK:
            raise RuntimeError(f"Network access blocked in offline test: {address!r}")

    def connect(self, address):
        _check(address)
        return real_connect(self, address)

    def connect_ex(self, address):
        _check(address)
        return real_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)


# ── Not draining: a test that ran the app's shutdown leaves it set ────────


@pytest.fixture(autouse=True)
def _not_draining(monkeypatch):
    from app.api import probes

    monkeypatch.setattr(probes, "_draining", False)


# ── Redis: "down" unless a test installs fakeredis ────────────────────────


@pytest.fixture(autouse=True)
def _redis_down_by_default(monkeypatch):
    from app.services import cache

    monkeypatch.setattr(cache, "_redis_client", None)
    monkeypatch.setattr(cache, "_redis_available", False)
    # Never reconnect on its own — REDIS_URL from backend/.env may point at a
    # real local Redis, which the loopback-only network guard would allow.
    monkeypatch.setattr(cache, "_redis_retry_at", float("inf"))


@pytest.fixture(autouse=True)
def _no_company_directory_loaded(monkeypatch):
    """Every test starts with no directory in memory, and never asks GLEIF for real."""
    import httpx

    from app.services.companies import directory, gleif

    monkeypatch.setattr(directory, "_index", directory.Index())
    monkeypatch.setattr(directory, "_checked_at", 0.0)

    def refuse(request):
        raise httpx.ConnectError("GLEIF is not reachable from tests", request=request)

    monkeypatch.setattr(gleif, "_transport", httpx.MockTransport(refuse))


@pytest.fixture(autouse=True)
def _no_capacity_observed(monkeypatch):
    """Every test starts knowing nothing about the account's model capacity."""
    from app.llm import capacity

    monkeypatch.setattr(capacity, "_local", {})
    monkeypatch.setattr(capacity, "_local_holds", {})


# ── Sign-in: a stubbed JWKS serving the test signing key ──────────────────


class StubJwks:
    """
    Keycloak's JWKS endpoint as app/auth.py's client sees it: it serves
    `keys` and counts `fetches`; with `down` set the fetch fails like an
    unreachable Keycloak.
    """

    def __init__(self):
        from auth_tokens import SIGNING_KEY

        self.keys = [SIGNING_KEY]
        self.fetches = 0
        self.down = False

    def open(self, request, timeout=None):
        import io
        import json
        from urllib.error import URLError

        from auth_tokens import jwks

        self.fetches += 1
        if self.down:
            raise URLError("stub: Keycloak unreachable")
        return io.BytesIO(json.dumps(jwks(*self.keys)).encode())


@pytest.fixture(autouse=True)
def authorizer(monkeypatch):
    """
    Permission checks answered from model.json, offline (tests/authz_fake.py).
    tests/test_authz.py also runs against a real OpenFGA when
    TEST_OPENFGA_URL is set.
    """
    from authz_fake import LocalAuthorizer

    import app.authz

    fake = LocalAuthorizer()
    monkeypatch.setattr(app.authz, "_instance", fake)
    return fake


@pytest.fixture(autouse=True)
def jwks(monkeypatch):
    """
    Every test gets a fresh JWKS client (empty cache, no cooldown carried
    over). Only the HTTP opener is replaced, so PyJWKClient's own caching,
    unknown-kid refresh and cooldown run as in production.
    """
    import jwt.jwks_client

    from app import auth

    stub = StubJwks()
    monkeypatch.setattr(jwt.jwks_client.urllib.request, "build_opener", lambda *h: stub)
    auth.jwks_client.cache_clear()
    yield stub
    auth.jwks_client.cache_clear()


@pytest.fixture
def real_groq_key(monkeypatch):
    """Live tests: point settings at the real Groq key, or skip without one."""
    if not REAL_GROQ_API_KEY:
        pytest.skip("no real GROQ_API_KEY in the environment or backend/.env")
    from pydantic import SecretStr

    from app.settings import settings

    monkeypatch.setattr(settings, "groq_api_key", SecretStr(REAL_GROQ_API_KEY))


def install_fake_redis(monkeypatch, client=None):
    """
    Call from INSIDE the test's event loop — redis asyncio clients bind to
    the loop they are first used on.
    """
    import fakeredis

    from app.services import cache

    client = client or fakeredis.FakeAsyncRedis(decode_responses=True)
    monkeypatch.setattr(cache, "_redis_client", client)
    monkeypatch.setattr(cache, "_redis_available", True)
    return client


# ── Database: temporary SQLite in place of Supabase ───────────────────────


@pytest.fixture
def db_url(tmp_path):
    return f"sqlite+aiosqlite:///{(tmp_path / 'test.db').as_posix()}"


async def make_sessionmaker(db_url: str):
    """
    Create the schema and return an AsyncSession factory. NullPool means no
    connection outlives the event loop it was opened on.
    """
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import NullPool

    import app.db.models  # register tables
    from app.db.database import Base

    engine = create_async_engine(db_url, poolclass=NullPool)
    async with engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            from sqlalchemy import text

            # The RAG store's vector columns (migration 0012)
            await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        await conn.run_sync(Base.metadata.create_all)
    return engine, sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


def use_rag_store(monkeypatch, sessions, *, seed: bool = True):
    """
    Point rag_service at sessions' database (a test's own), seeded with the
    shared texts as scripts/seed_knowledge.py writes them. Returns the
    store's collections.
    """
    from app.services import knowledge_base, rag_service

    monkeypatch.setattr(rag_service, "AsyncSessionLocal", sessions)
    store = knowledge_base.db_collections(sessions)
    if seed:
        asyncio.run(knowledge_base.seed(store))
    return store


# ── Real PostgreSQL for API tests (opt-in: `make test-postgres`, and CI) ──
# A test that asks for `postgres_url` gets its own throwaway database on the
# server TEST_POSTGRES_URL points at, dropped afterwards. Without the
# variable it is skipped, so `make test` stays offline.

TEST_POSTGRES_URL = os.environ.get("TEST_POSTGRES_URL")


async def _postgres_admin(sql: str) -> None:
    import asyncpg
    from sqlalchemy.engine import make_url

    u = make_url(TEST_POSTGRES_URL)
    conn = await asyncpg.connect(
        user=u.username,
        password=u.password,
        host=u.host,
        port=u.port,
        database=u.database,
    )
    try:
        await conn.execute(sql)
    finally:
        await conn.close()


@pytest.fixture
def postgres_url():
    if not TEST_POSTGRES_URL:
        pytest.skip(
            "set TEST_POSTGRES_URL (make test-postgres) to run against Postgres"
        )
    import uuid

    from sqlalchemy.engine import make_url

    name = f"vendoriq_test_{uuid.uuid4().hex[:10]}"
    asyncio.run(_postgres_admin(f'CREATE DATABASE "{name}"'))
    try:
        yield (
            make_url(TEST_POSTGRES_URL)
            .set(database=name)
            .render_as_string(hide_password=False)
        )
    finally:
        asyncio.run(_postgres_admin(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


# ── Row-level security (ADR 0012) ──
# A throwaway database migrated to head by its owner (the TEST_POSTGRES_URL
# user), and a URL that signs in as vendoriq_app, the role the app runs as.
# The role belongs to the whole server, so its test password is set again
# each time.

RLS_APP_PASSWORD = "vendoriq-app-test"


@pytest.fixture
def rls_urls(postgres_url):
    import argparse
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy.engine import make_url

    from app.db.rls import APP_ROLE, grant_app_login

    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    cfg.attributes["skip_logging"] = True
    cfg.cmd_opts = argparse.Namespace(x=[f"url={postgres_url}", "ssl=disable"])
    command.upgrade(cfg, "head")
    app_url = (
        make_url(postgres_url)
        .set(username=APP_ROLE, password=RLS_APP_PASSWORD)
        .render_as_string(hide_password=False)
    )
    asyncio.run(grant_app_login(postgres_url, app_url, ssl="disable"))
    return postgres_url, app_url


# Shared API fixtures (db, client): tests/api_fixtures.py
pytest_plugins = ("api_fixtures",)
