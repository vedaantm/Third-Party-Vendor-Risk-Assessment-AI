"""
API test fixtures shared by several test files, loaded by conftest
(pytest_plugins): `db`, the app's database on SQLite and on Postgres, and
`client`, the app with its startup checks stubbed.
"""

import asyncio
from types import SimpleNamespace

import pytest
from conftest import make_sessionmaker
from fastapi.testclient import TestClient

import main_api
from app.db.database import get_db


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(params=["sqlite", "postgres"])
def db(request, db_url, monkeypatch):
    """
    (app sessions, inspection sessions). On Postgres the app runs as
    vendoriq_app under row-level security; the test's setup and reads run
    as the owner.
    """
    if request.param == "sqlite":
        app_url = inspect_url = db_url
    else:
        inspect_url, app_url = request.getfixturevalue("rls_urls")
    engine, AppSession = run(make_sessionmaker(app_url))
    inspect_engine, Session = (
        run(make_sessionmaker(inspect_url))
        if inspect_url != app_url
        else (engine, AppSession)
    )

    async def override_get_db():
        async with AppSession() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    main_api.app.dependency_overrides[get_db] = override_get_db
    yield SimpleNamespace(app=AppSession, inspect=Session, kind=request.param)
    main_api.app.dependency_overrides.clear()
    run(engine.dispose())
    if inspect_engine is not engine:
        run(inspect_engine.dispose())


@pytest.fixture
def client(monkeypatch):
    async def role_is_fine(engine):
        return None

    async def nothing_to_recover():
        return []

    # No real database behind the app's own engine here
    monkeypatch.setattr(main_api, "check_app_role", role_is_fine)
    monkeypatch.setattr(
        main_api.document_pipeline, "recover_stuck_documents", nothing_to_recover
    )
    with TestClient(main_api.app) as c:
        yield c
