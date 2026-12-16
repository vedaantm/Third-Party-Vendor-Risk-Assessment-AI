"""
Tenant context and repositories (Phase 1 item 3, ADR 0011).

- The context variable: set, restored, kept apart between tasks, and
  refused when it isn't a UUID.
- A request's org comes from its token and doesn't outlive the request.
- Repositories: refuse to run with no org, never return or change another
  org's rows, and stamp new rows with the context's org. On SQLite, and on
  Postgres when TEST_POSTGRES_URL is set (make test-postgres).
- Postgres: every transaction gets `app.org_id` as a LOCAL setting, so it
  never carries over to the next user of a pooled connection.
- A static check that no code outside app/db builds SQL.
"""

import ast
import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from auth_tokens import ORG, OTHER_ORG, bearer
from conftest import make_sessionmaker
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

import main_api
from app.auth import CurrentPrincipal
from app.db import tenant
from app.db.models import Evaluation, Job, VendorDocument, VendorEngagement
from app.db.repositories import (
    DecisionRepository,
    DocumentRepository,
    EngagementRepository,
    EvaluationRepository,
    JobRepository,
    MaintenanceRepository,
)
from app.db.tenant import NoTenantError, current_org, require_org, tenant_scope

BACKEND = Path(__file__).resolve().parents[1]
TENANT_REPOSITORIES = [
    DecisionRepository,
    JobRepository,
    EvaluationRepository,
    EngagementRepository,
    DocumentRepository,
]


# ── The context variable ──────────────────────────────────


def test_no_org_is_set_outside_a_request_or_scope():
    assert current_org() is None
    with pytest.raises(NoTenantError):
        require_org()


def test_a_scope_sets_the_org_and_restores_the_previous_one():
    with tenant_scope(ORG):
        assert require_org() == ORG
        with tenant_scope(OTHER_ORG):
            assert require_org() == OTHER_ORG
        assert require_org() == ORG
    assert current_org() is None


def test_a_scope_is_restored_when_the_work_fails():
    with pytest.raises(RuntimeError), tenant_scope(ORG):
        raise RuntimeError("pipeline failed")
    assert current_org() is None


def test_the_org_is_kept_in_canonical_form():
    with tenant_scope(ORG.upper()):
        assert require_org() == ORG


@pytest.mark.parametrize(
    "bad", ["", "acme", "' OR 1=1 --", f"{ORG}; RESET ALL", None, uuid.UUID(ORG)]
)
def test_anything_but_a_uuid_string_is_refused(bad):
    with pytest.raises(NoTenantError), tenant_scope(bad):
        pass
    assert current_org() is None


def test_concurrent_tasks_each_keep_their_own_org():
    """Two pipelines interleaving on one event loop never see each other's org."""
    seen: dict[str, list[str]] = {ORG: [], OTHER_ORG: []}

    async def work(org):
        with tenant_scope(org):
            for _ in range(5):
                await asyncio.sleep(0)  # let the other task run in between
                seen[org].append(require_org())

    async def both():
        await asyncio.gather(work(ORG), work(OTHER_ORG))

    asyncio.run(both())
    assert seen == {ORG: [ORG] * 5, OTHER_ORG: [OTHER_ORG] * 5}


# ── A request's org comes from its token ──────────────────

# Routes that report the org they see, behind the app's real request
# middleware. The portal enters an org without a token, like /portal-like.
probe = FastAPI()
probe.middleware("http")(main_api.request_context)


@probe.get("/signed-in")
async def _signed_in(principal: CurrentPrincipal):
    return {"org": current_org()}


@probe.get("/anonymous")
async def _anonymous():
    return {"org": current_org()}


@probe.get("/portal-like")
async def _portal_like():
    tenant.bind_org(OTHER_ORG)  # what the invite lookup does
    return {"org": current_org()}


def _requests(*calls):
    async def go():
        transport = httpx.ASGITransport(app=probe)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            return [
                (await c.get(url, headers=headers)).json() for url, headers in calls
            ]

    return asyncio.run(go())


def test_a_request_never_inherits_an_org_left_in_its_context():
    """
    The middleware clears the org as a request starts and ends: an org left
    in the calling context (an in-process client, a server that reuses a
    task) is neither seen by the route nor kept after it.
    """

    async def go():
        tenant.bind_org(ORG)  # left over from earlier work in this task
        transport = httpx.ASGITransport(app=probe)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            seen = (await c.get("/anonymous")).json()
        return seen, current_org()

    assert asyncio.run(go()) == ({"org": None}, None)


def test_the_request_org_is_the_tokens_and_does_not_outlive_the_request():
    results = _requests(
        ("/signed-in", bearer()),
        ("/anonymous", {}),
        ("/signed-in", bearer(org_id=OTHER_ORG)),
        ("/anonymous", {}),
        ("/portal-like", {}),
        ("/anonymous", {}),
    )
    assert results == [
        {"org": ORG},
        {"org": None},  # nothing left over from the request before
        {"org": OTHER_ORG},
        {"org": None},
        {"org": OTHER_ORG},
        {"org": None},
    ]
    assert current_org() is None


# ── Repositories ──────────────────────────────────────────


@pytest.mark.parametrize("repository", TENANT_REPOSITORIES)
def test_a_tenant_repository_refuses_to_run_with_no_org(repository):
    with pytest.raises(NoTenantError):
        repository(session=None)


@pytest.fixture(params=["sqlite", "postgres"])
def Session(request, db_url):
    # On Postgres: a migrated database, as the app's role, so row-level
    # security (ADR 0012) applies under the repository filter too
    url = (
        db_url if request.param == "sqlite" else request.getfixturevalue("rls_urls")[1]
    )
    engine, Session = asyncio.run(make_sessionmaker(url))
    yield Session
    asyncio.run(engine.dispose())


def run(coro):
    return asyncio.run(coro)


@asynccontextmanager
async def _session_in(Session, org):
    with tenant_scope(org):
        async with Session() as db:
            yield db


def _seed(Session) -> dict[str, dict[str, str]]:
    """Each org gets a job, an evaluation, an engagement and a failed document."""

    async def go():
        ids: dict[str, dict[str, str]] = {}
        # Each org's rows in its own scope: row-level security refuses
        # rows for any other org
        for n, org in enumerate((ORG, OTHER_ORG)):
            async with _session_in(Session, org) as db:
                eng = VendorEngagement(
                    org_id=org,
                    vendor_name="Northwind",
                    company_name=f"Client {n}",
                    invite_token_hash=f"{n}" * 64,
                    invite_expires_at=datetime.now(UTC) + timedelta(days=1),
                )
                db.add(eng)
                await db.flush()
                doc = VendorDocument(
                    org_id=org,
                    engagement_id=eng.id,
                    filename="soc2.pdf",
                    content_type="application/pdf",
                    size_bytes=1,
                    sha256="a" * 64,  # the same file in both orgs
                    storage_key=f"{org}/{eng.id}/d.pdf",
                    parse_status="failed",
                )
                db.add_all(
                    [
                        doc,
                        Job(
                            org_id=org,
                            job_id=f"job-{n}",
                            vendor_name="Okta",
                            status="pending",
                        ),
                        Evaluation(
                            org_id=org,
                            evaluation_id=f"eval-{n}",
                            vendor_name="Okta",
                            company_name=f"Client {n}",
                        ),
                    ]
                )
                await db.flush()
                ids[org] = {
                    "job": f"job-{n}",
                    "evaluation": f"eval-{n}",
                    "engagement": eng.id,
                    "document": doc.id,
                }
                await db.commit()
        return ids

    return run(go())


async def _in(Session, org, use):
    with tenant_scope(org):
        async with Session() as db:
            result = await use(db)
            await db.commit()
            return result


def test_reads_never_return_another_orgs_rows(Session):
    ids = _seed(Session)
    mine, theirs = ids[ORG], ids[OTHER_ORG]

    async def reads(db):
        jobs, evals = JobRepository(db), EvaluationRepository(db)
        engs, docs = EngagementRepository(db), DocumentRepository(db)
        return {
            "own job": (await jobs.get(mine["job"])) is not None,
            "their job": await jobs.get(theirs["job"]),
            "jobs": [j.job_id for j in await jobs.recent(10)],
            "their evaluation": await evals.get(theirs["evaluation"]),
            "evaluations": [e.evaluation_id for e in await evals.recent(10)],
            "their engagement": await engs.get(theirs["engagement"]),
            "engagements": [e.id for e in await engs.newest_first()],
            "malformed engagement id": await engs.get("not-a-uuid"),
            "their document": await docs.get(theirs["document"]),
            "their engagement's documents": await docs.for_engagement(
                theirs["engagement"]
            ),
            "documents": [d.id for d in await docs.all_oldest_first()],
            # Same file in both orgs: only ours is a duplicate
            "duplicate in their engagement": await docs.find_duplicate(
                theirs["engagement"], "a" * 64
            ),
        }

    seen = run(_in(Session, ORG, reads))
    assert seen == {
        "own job": True,
        "their job": None,
        "jobs": [mine["job"]],
        "their evaluation": None,
        "evaluations": [mine["evaluation"]],
        "their engagement": None,
        "engagements": [mine["engagement"]],
        "malformed engagement id": None,
        "their document": None,
        "their engagement's documents": [],
        "documents": [mine["document"]],
        "duplicate in their engagement": None,
    }


def test_writes_never_touch_another_orgs_rows(Session):
    ids = _seed(Session)
    theirs = ids[OTHER_ORG]

    async def writes(db):
        await JobRepository(db).update(theirs["job"], status="failed", error="hijacked")
        return await DocumentRepository(db).claim_failed_for_reparse(theirs["document"])

    assert run(_in(Session, ORG, writes)) is False

    async def check(db):
        job = await JobRepository(db).get(theirs["job"])
        doc = await DocumentRepository(db).get(theirs["document"])
        return job.status, job.error, doc.parse_status

    assert run(_in(Session, OTHER_ORG, check)) == ("pending", None, "failed")


def test_new_rows_get_the_context_org_whatever_they_were_given(Session):
    async def add(db):
        JobRepository(db).add(
            Job(
                org_id=OTHER_ORG, job_id="job-new", vendor_name="Okta", status="pending"
            )
        )

    run(_in(Session, ORG, add))

    async def lookup(db):
        return await JobRepository(db).get("job-new")

    assert run(_in(Session, ORG, lookup)) is not None
    assert run(_in(Session, OTHER_ORG, lookup)) is None


def test_maintenance_sees_every_org_and_says_whose_each_document_is(Session):
    ids = _seed(Session)

    async def go():
        # Each org updates its own: under row-level security, a statement
        # with no org set changes nothing
        for org in (ORG, OTHER_ORG):
            async with _session_in(Session, org) as db:
                await db.execute(
                    text("UPDATE vendor_documents SET parse_status = 'pending'")
                )
                await db.commit()
        async with Session() as db:
            return await MaintenanceRepository(db).unfinished_documents()

    found = run(go())
    assert sorted(found) == sorted(
        (ids[org]["document"], org, "pending") for org in (ORG, OTHER_ORG)
    )


# ── Postgres learns the org, for one transaction only ─────

SHOW_ORG = text("SELECT current_setting('app.org_id', true)")


@pytest.fixture
def one_connection(postgres_url):
    """A pool of exactly one connection, so every session reuses it."""
    engine = create_async_engine(postgres_url, pool_size=1, max_overflow=0)
    yield sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    run(engine.dispose())


async def _setting(Session) -> str | None:
    """
    Read the setting and commit, as a request does. A rolled-back
    transaction would undo even a plain SET, hiding the leak.
    """
    async with Session() as db:
        value = (await db.execute(SHOW_ORG)).scalar()
        await db.commit()
        return value


def test_every_transaction_starts_with_the_scope_org(one_connection):
    async def go():
        with tenant_scope(ORG):
            async with one_connection() as db:
                first = (await db.execute(SHOW_ORG)).scalar()
                await db.commit()
                second = (await db.execute(SHOW_ORG)).scalar()  # a new transaction
            return first, second

    assert run(go()) == (ORG, ORG)


def test_the_setting_never_carries_over_on_a_pooled_connection(one_connection):
    """
    The leak a plain SET would cause: the next user of the same pooled
    connection (another org's request, or a task with no org) would inherit
    it. SET LOCAL ends with the transaction.
    """

    async def go():
        async with one_connection() as db:
            pid = (await db.execute(text("SELECT pg_backend_pid()"))).scalar()
        with tenant_scope(ORG):
            assert await _setting(one_connection) == ORG
        unscoped = await _setting(one_connection)
        with tenant_scope(OTHER_ORG):
            other = await _setting(one_connection)
        async with one_connection() as db:
            same = (await db.execute(text("SELECT pg_backend_pid()"))).scalar() == pid
        return unscoped, other, same

    unscoped, other, same_connection = run(go())
    assert same_connection  # really the one connection throughout
    assert unscoped in (None, "")  # Postgres reports a once-set custom setting as ''
    assert other == OTHER_ORG


def test_entering_an_org_mid_transaction_tells_postgres_at_once(one_connection):
    """The portal learns its org from its first query, inside a transaction."""

    async def go():
        async with one_connection() as db:
            before = (await db.execute(SHOW_ORG)).scalar()
            await tenant.enter_org(db, ORG)
            after = (await db.execute(SHOW_ORG)).scalar()
            await db.rollback()
        return before, after

    # A fresh task, so enter_org's binding ends with it
    assert run(go()) in ((None, ORG), ("", ORG))
    assert current_org() is None


def test_sqlite_has_no_setting_and_is_left_alone(db_url):
    engine, Session = run(make_sessionmaker(db_url))

    async def go():
        with tenant_scope(ORG):
            async with Session() as db:
                return (await db.execute(text("SELECT 1"))).scalar()

    try:
        assert run(go()) == 1
    finally:
        run(engine.dispose())


# ── No SQL outside app/db ─────────────────────────────────

QUERY_BUILDERS = {"select", "update", "delete", "insert", "text"}
SESSION_NAMES = {"db", "session", "conn", "connection"}


def sql_outside_repositories(source: str) -> list[str]:
    """Query builders imported from sqlalchemy, and execute() on a session."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
            "sqlalchemy"
        ):
            found += [
                f"imports {a.name}" for a in node.names if a.name in QUERY_BUILDERS
            ]
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"execute", "scalars", "scalar", "get"}
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in SESSION_NAMES
        ):
            found.append(
                f"{node.func.value.id}.{node.func.attr}() on line {node.lineno}"
            )
    return found


def _app_modules():
    files = sorted((BACKEND / "app").rglob("*.py")) + [BACKEND / "main_api.py"]
    return [f for f in files if (BACKEND / "app" / "db") not in f.parents]


def test_no_code_outside_app_db_builds_sql():
    offenders = {
        str(f.relative_to(BACKEND)): hits
        for f in _app_modules()
        if (hits := sql_outside_repositories(f.read_text()))
    }
    assert offenders == {}


def test_the_sql_check_catches_what_it_looks_for():
    sample = (
        "from sqlalchemy import select, desc\n"
        "async def f(db):\n"
        "    await db.execute(select(Job))\n"
        "    await db.get(Job, 1)\n"
    )
    assert sql_outside_repositories(sample) == [
        "imports select",
        "db.execute() on line 3",
        "db.get() on line 4",
    ]
    # Unrelated execute() calls (a Redis pipeline) are not sessions
    assert (
        sql_outside_repositories("async def f(pipe):\n    await pipe.execute()\n") == []
    )
