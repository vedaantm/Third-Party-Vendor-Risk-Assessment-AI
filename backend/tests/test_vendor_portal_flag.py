"""
ENABLE_VENDOR_PORTAL: main_api.register_routes adds the engagement and
vendor portal routes only when it is true. conftest turns it on, so the
engagement tests run against the full app; these tests build a fresh app
with it off.
"""

import asyncio
import uuid

import httpx
import pytest
from fastapi import FastAPI

import main_api
from app.settings import Settings

ENGAGEMENT_ID = str(uuid.uuid4())

VENDOR_PORTAL_ROUTES = [
    ("POST", "/api/v1/engagements"),
    ("GET", "/api/v1/engagements"),
    ("GET", f"/api/v1/engagements/{ENGAGEMENT_ID}"),
    ("POST", f"/api/v1/engagements/{ENGAGEMENT_ID}/invite"),
    ("GET", "/api/v1/portal/some-token"),
    ("POST", "/api/v1/portal/some-token/documents"),
]


def _settings(**values) -> Settings:
    return Settings(_env_file=None, **values)


def _app(enabled: bool) -> FastAPI:
    app = FastAPI()
    main_api.register_routes(app, _settings(enable_vendor_portal=enabled))
    return app


def _paths(app: FastAPI) -> set[str]:
    # FastAPI wraps included routers lazily, so app.routes has no plain
    # paths; the OpenAPI schema lists every registered one.
    return set(app.openapi()["paths"])


def _call(app: FastAPI, method: str, url: str) -> httpx.Response:
    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            return await client.request(method, url)

    return asyncio.run(go())


def test_off_by_default(monkeypatch):
    monkeypatch.delenv("ENABLE_VENDOR_PORTAL", raising=False)
    assert _settings().enable_vendor_portal is False


@pytest.mark.parametrize("raw, expected", [("true", True), ("false", False)])
def test_read_from_the_environment(monkeypatch, raw, expected):
    monkeypatch.setenv("ENABLE_VENDOR_PORTAL", raw)
    assert _settings().enable_vendor_portal is expected


@pytest.mark.parametrize("method, url", VENDOR_PORTAL_ROUTES)
def test_vendor_portal_routes_are_404_when_off(method, url):
    assert _call(_app(enabled=False), method, url).status_code == 404


def test_core_routes_stay_registered_when_off():
    paths = _paths(_app(enabled=False))
    assert "/api/v1/evaluate" in paths
    assert "/api/v1/jobs/{job_id}" in paths
    assert not any(
        p.startswith(("/api/v1/engagements", "/api/v1/portal")) for p in paths
    )


def test_vendor_portal_routes_are_registered_when_on():
    paths = _paths(_app(enabled=True))
    assert "/api/v1/engagements" in paths
    assert "/api/v1/engagements/{engagement_id}/invite" in paths
    assert "/api/v1/portal/{token}" in paths
    assert "/api/v1/portal/{token}/documents" in paths


def test_the_test_app_runs_with_the_vendor_portal_on():
    # conftest sets ENABLE_VENDOR_PORTAL=true for the engagement and parser tests
    assert main_api.settings.enable_vendor_portal is True
    assert "/api/v1/engagements" in _paths(main_api.app)
