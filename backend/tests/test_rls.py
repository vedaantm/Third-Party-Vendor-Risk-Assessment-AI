"""
Row-level security (Phase 1 item 4, ADR 0012). Postgres only:
`make test-postgres`, and CI; skipped without TEST_POSTGRES_URL.

The app's role, vendoriq_app, on a database migrated to head:

- with no org set, every tenant table looks empty, including on a
  connection where an earlier transaction set one;
- with an org set, a query with no WHERE at all returns only that org's
  rows: the database filters, not the repository;
- it can't write a row for another org, or move a row to another org, or
  touch another org's rows;
- every table with org_id is under row-level security, forced;
- the two cross-org paths (the invite lookup, startup recovery) work only
  through their SECURITY DEFINER functions, and the app can't become the
  role that owns them;
- the startup check refuses the owner, and a table with RLS turned off.
"""

import argparse
import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from auth_tokens import ORG, OTHER_ORG
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.db import rls, tenant
from app.db.models import (
    ApiKey,
    AuditChainHead,
    AuditEvent,
    Decision,
    EngagementContact,
    Evaluation,
    EvaluationEmbedding,
    Job,
    QuestionnaireAnswer,
    VendorDocument,
    VendorEngagement,
)
from app.db.repositories import (
    DocumentRepository,
    EngagementRepository,
    MaintenanceRepository,
    find_contact_by_user,
    find_engagement_by_invite,
)
from app.db.tenant import tenant_scope

BACKEND = Path(__file__).resolve().parents[1]
TENANT_TABLES = rls.tenant_tables()


def run(coro):
    return asyncio.run(coro)


def _sessions(url: str, **engine_args):
    engine = create_async_engine(url, **(engine_args or {"poolclass": NullPool}))
    return engine, sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


@pytest.fixture
def owner(rls_urls):
    engine, Session = _sessions(rls_urls[0])
    yield Session
    run(engine.dispose())


@pytest.fixture
def app_db(rls_urls):
    engine, Session = _sessions(rls_urls[1])
    yield Session
    run(engine.dispose())


def _hash(n: int) -> str:
    return f"{n}" * 64


@pytest.fixture
def seeded(owner) -> dict[str, dict[str, str]]:
    """One row in every tenant table for each org, written by the owner."""

    async def go():
        ids = {}
        async with owner() as db:
            for n, org in enumerate((ORG, OTHER_ORG)):
                eng = VendorEngagement(
                    org_id=org,
                    vendor_name="Northwind",
                    company_name=f"Client {n}",
                    invite_token_hash=_hash(n),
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
                    sha256="a" * 64,
                    storage_key=f"{org}/d.pdf",
                    parse_status="parsing" if n == 0 else "pending",
                )
                db.add(doc)
                await db.flush()
                db.add_all(
                    [
                        Job(org_id=org, job_id=f"job-{n}", vendor_name="Okta"),
                        Evaluation(
                            org_id=org,
                            evaluation_id=f"eval-{n}",
                            vendor_name="Okta",
                            company_name=f"Client {n}",
                        ),
                        QuestionnaireAnswer(
                            org_id=org, engagement_id=eng.id, question_id="q1"
                        ),
                    ]
                )
                await db.flush()
                db.add(
                    Decision(
                        org_id=org,
                        evaluation_id=f"eval-{n}",
                        decided_by=f"approver-{n}",
                        decision="approve",
                    )
                )
                db.add(
                    ApiKey(
                        org_id=org,
                        name="ci",
                        prefix="viq_0000000" + str(n),
                        key_hash=str(n) * 64,
                        permissions=["can_view"],
                        created_by=f"admin-{n}",
                    )
                )
                db.add(
                    AuditEvent(
                        org_id=org,
                        seq=1,
                        actor=f"admin-{n}",
                        action="api_key.created",
                        details={},
                        prev_hash="0" * 64,
                        hash=str(n) * 64,
                    )
                )
                db.add(AuditChainHead(org_id=org, seq=1, hash=str(n) * 64))
                db.add(
                    EngagementContact(
                        org_id=org,
                        engagement_id=eng.id,
                        keycloak_user_id=f"contact-{n}",
                        email=f"contact-{n}@vendor.example",
                        invited_by=f"analyst-{n}",
                    )
                )
                db.add(
                    EvaluationEmbedding(
                        id=f"eval-{n}",
                        org_id=org,
                        vendor_name="Okta",
                        document="Vendor: Okta",
                        meta={"org_id": org, "vendor_name": "Okta"},
                        embedding=[1.0] + [0.0] * 383,
                    )
                )
                ids[org] = {"engagement": eng.id, "document": doc.id}
            await db.commit()
        return ids

    return run(go())


async def _counts(db) -> dict[str, list[str]]:
    """The orgs each tenant table shows, with no WHERE clause at all."""
    out = {}
    for table in TENANT_TABLES:
        rows = await db.execute(text(f"SELECT org_id FROM {table}"))
        out[table] = sorted(str(o) for (o,) in rows)
    return out


# ── Reads ─────────────────────────────────────────────────


def test_the_migrations_cover_every_tenant_table():
    """Each migration that adds tenant tables lists them; together, all of them."""
    from importlib import import_module

    covered = set()
    for name in (
        "0005_row_level_security",
        "0006_decisions",
        "0007_api_keys",
        "0008_audit_events",
        "0012_pgvector_rag_store",
        "0013_database_scaling",
        "0014_vendor_portal_contacts",
    ):
        covered |= set(import_module(f"migrations.versions.{name}").TENANT_TABLES)
    assert sorted(covered) == TENANT_TABLES


def test_with_no_org_every_tenant_table_looks_empty(app_db, seeded):
    async def go():
        async with app_db() as db:
            return await _counts(db)

    assert run(go()) == {t: [] for t in TENANT_TABLES}


def test_an_org_set_earlier_on_the_connection_leaves_it_empty_not_broken(
    rls_urls, seeded
):
    """
    After a LOCAL setting ends, current_setting() reads '' on that
    connection, not NULL. Without NULLIF in the policy, ''::uuid would make
    every query fail instead of returning nothing.
    """
    engine, Session = _sessions(rls_urls[1], pool_size=1, max_overflow=0)

    async def go():
        try:
            with tenant_scope(ORG):
                async with Session() as db:
                    mine = await _counts(db)
                    await db.commit()
            async with Session() as db:
                setting = (
                    await db.execute(text("SELECT current_setting('app.org_id', true)"))
                ).scalar()
                return mine, setting, await _counts(db)
        finally:
            await engine.dispose()

    mine, setting, after = run(go())
    assert mine == {t: [ORG] for t in TENANT_TABLES}
    assert setting == ""
    assert after == {t: [] for t in TENANT_TABLES}


def test_with_an_org_the_database_returns_only_its_rows(app_db, seeded):
    async def go(org):
        with tenant_scope(org):
            async with app_db() as db:
                return await _counts(db)

    assert run(go(ORG)) == {t: [ORG] for t in TENANT_TABLES}
    assert run(go(OTHER_ORG)) == {t: [OTHER_ORG] for t in TENANT_TABLES}


# ── Writes ────────────────────────────────────────────────


async def _write(Session, as_org, sql, **params):
    """Run one statement as as_org (None: no org), in its own transaction; its row count."""
    with tenant_scope(as_org) if as_org else _no_scope():
        async with Session() as db:
            result = await db.execute(text(sql), params)
            await db.commit()
            return result.rowcount


class _no_scope:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False


INSERT_JOB = (
    "INSERT INTO jobs (job_id, org_id, vendor_name, status, progress, created_at, "
    "updated_at) VALUES (:id, :org, 'Okta', 'pending', 0, now(), now())"
)


@pytest.mark.parametrize("org", [ORG, None], ids=["for-another-org", "with-no-org"])
def test_a_row_for_another_org_is_refused(app_db, org):
    with pytest.raises(DBAPIError, match="row-level security"):
        run(_write(app_db, org, INSERT_JOB, id="job-x", org=OTHER_ORG))


def test_a_row_can_be_written_for_the_current_org(app_db):
    assert run(_write(app_db, ORG, INSERT_JOB, id="job-x", org=ORG)) == 1


def test_a_row_cannot_be_moved_to_another_org(app_db, seeded):
    with pytest.raises(DBAPIError, match="row-level security"):
        run(
            _write(
                app_db,
                ORG,
                "UPDATE jobs SET org_id = :other WHERE job_id = 'job-0'",
                other=OTHER_ORG,
            )
        )


def test_another_orgs_rows_cannot_be_updated_or_deleted(app_db, owner, seeded):
    # Signed in as the other org, aimed squarely at ORG's rows. decisions is
    # append-only, tested below.
    for table in [t for t in TENANT_TABLES if t not in APPEND_ONLY]:
        for sql in (
            f"UPDATE {table} SET org_id = org_id WHERE org_id = :org",
            *(
                []
                if table in NO_DELETE
                else [f"DELETE FROM {table} WHERE org_id = :org"]
            ),
        ):
            assert run(_write(app_db, OTHER_ORG, sql, org=ORG)) == 0, sql

    async def left():
        async with owner() as db:
            return await _counts(db)

    assert run(left()) == {t: sorted([ORG, OTHER_ORG]) for t in TENANT_TABLES}


APPEND_ONLY = ("decisions", "audit_events")
# Updated (revoked, last used; an evaluation saved again), never deleted
NO_DELETE = (
    "api_keys",
    "evaluation_embeddings",
    "audit_chain_heads",
    "engagement_contacts",
)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE decisions SET reason = 'edited'",
        "DELETE FROM decisions",
        # Migration 0008: the audit log is append-only too
        "UPDATE audit_events SET action = 'edited'",
        "UPDATE audit_events SET hash = prev_hash",
        "DELETE FROM audit_events",
        # Migration 0007: a revoked key stays on record
        "DELETE FROM api_keys",
        # Migration 0012: a past evaluation's RAG entry is never deleted
        "DELETE FROM evaluation_embeddings",
        # Migration 0013: nor a chain's head
        "DELETE FROM audit_chain_heads",
    ],
)
def test_decisions_are_append_only_even_in_the_callers_own_org(app_db, seeded, sql):
    """Migrations 0006 to 0008: what the app may never change, even in its own org."""
    with pytest.raises(DBAPIError, match="permission denied"):
        run(_write(app_db, ORG, sql))


def test_shared_public_data_needs_no_org(app_db):
    sql = "INSERT INTO cert_cache (vendor_name, cached_at) VALUES ('okta', now())"
    assert run(_write(app_db, None, sql)) == 1


@pytest.mark.parametrize(
    "sql",
    [
        (
            "INSERT INTO companies (company_id, name, names, websites, listings, sources, "
            "refreshed_at) VALUES ('wd:Q1', 'X', '[]', '[]', '[]', '[]', now())"
        ),
        "UPDATE companies SET name = 'edited'",
        "DELETE FROM companies",
    ],
)
def test_the_company_directory_is_read_only_for_the_app(app_db, sql):
    """Migration 0009: only the refresh (as the owner) writes it (ADR 0023)."""
    with pytest.raises(DBAPIError, match="permission denied"):
        run(_write(app_db, None, sql))


def test_the_app_can_read_the_company_directory(app_db, owner):
    async def go():
        async with owner() as db:
            await db.execute(
                text(
                    "INSERT INTO companies (company_id, name, names, websites, listings, sources, "
                    "refreshed_at) VALUES ('wd:Q37156', 'IBM', '[]', '[]', '[]', '[]', now())"
                )
            )
            await db.commit()
        async with app_db() as db:
            return (
                (await db.execute(text("SELECT name FROM companies"))).scalars().all()
            )

    assert run(go()) == ["IBM"]


# ── The schema ────────────────────────────────────────────


def test_every_tenant_table_is_forced_under_the_tenant_policy(owner):
    async def go():
        async with owner() as db:
            rows = await db.execute(
                text(
                    "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity, "
                    "EXISTS (SELECT 1 FROM pg_policies p WHERE p.tablename = c.relname "
                    "AND p.policyname = 'tenant_isolation' "
                    "AND p.roles = '{vendoriq_app}') "
                    "FROM pg_class c WHERE c.relname = ANY(:t)"
                ),
                {"t": TENANT_TABLES},
            )
            return {name: rest for name, *rest in rows}

    assert run(go()) == {t: [True, True, True] for t in TENANT_TABLES}


def test_the_app_role_cannot_skip_row_level_security(app_db):
    async def go():
        async with app_db() as db:
            role = (
                await db.execute(
                    text(
                        "SELECT rolsuper, rolbypassrls, "
                        "pg_has_role('vendoriq_system', 'MEMBER') "
                        "FROM pg_roles WHERE rolname = current_user"
                    )
                )
            ).one()
            try:
                await db.execute(text("SET LOCAL ROLE vendoriq_system"))
                became_system = True
            except DBAPIError:
                became_system = False
            return tuple(role), became_system

    assert run(go()) == ((False, False, False), False)


# ── The cross-org paths ───────────────────────────────────


def test_an_invite_opens_its_engagement_in_any_org(app_db, seeded):
    async def go(token_hash):
        async with app_db() as db:
            eng = await find_engagement_by_invite(db, token_hash)
            if eng is None:
                return None
            await tenant.enter_org(db, eng.org_id)
            # Once in its org, the normal tenant queries see it
            again = await EngagementRepository(db).get(eng.id)
            docs = await DocumentRepository(db).for_engagement(eng.id)
            return eng.org_id, again is not None, len(docs)

    assert run(go(_hash(1))) == (OTHER_ORG, True, 1)
    assert run(go(_hash(0))) == (ORG, True, 1)
    assert run(go("f" * 64)) is None


def test_a_contact_finds_their_engagement_in_any_org_and_nothing_else(app_db, seeded):
    """The contact lookup (migration 0014) reads across orgs, by user id only."""

    async def go():
        async with app_db() as db:
            mine = await find_contact_by_user(db, "contact-1")
            nobody = await find_contact_by_user(db, "contact-9")
            # Without an org the table itself still looks empty
            rows = (
                await db.execute(text("SELECT count(*) FROM engagement_contacts"))
            ).scalar()
            return mine, nobody, rows

    mine, nobody, rows = run(go())
    assert mine is not None and mine.org_id == OTHER_ORG
    assert mine.engagement_id == seeded[OTHER_ORG]["engagement"]
    assert nobody is None and rows == 0


def test_without_the_function_the_app_cannot_find_an_invite(app_db, seeded):
    async def go():
        async with app_db() as db:
            return (
                await db.execute(
                    text(
                        "SELECT count(*) FROM vendor_engagements "
                        "WHERE invite_token_hash = :h"
                    ),
                    {"h": _hash(1)},
                )
            ).scalar()

    assert run(go()) == 0


def test_recovery_sees_every_org_and_fails_only_interrupted_parses(
    app_db, owner, seeded
):
    async def go():
        async with app_db() as db:
            maintenance = MaintenanceRepository(db)
            found = await maintenance.unfinished_documents()
            await maintenance.fail_interrupted(
                [seeded[ORG]["document"], seeded[OTHER_ORG]["document"]], "restarted"
            )
            await db.commit()
        async with owner() as db:
            after = await db.execute(
                text("SELECT org_id, parse_status, parse_error FROM vendor_documents")
            )
            return found, sorted((str(o), s, e) for o, s, e in after)

    found, after = run(go())
    assert sorted(found) == sorted(
        [
            (seeded[ORG]["document"], ORG, "parsing"),
            (seeded[OTHER_ORG]["document"], OTHER_ORG, "pending"),
        ]
    )
    # The pending one is left to be parsed; only the interrupted one fails
    assert after == sorted([(ORG, "failed", "restarted"), (OTHER_ORG, "pending", None)])


# ── The startup check ─────────────────────────────────────


def test_startup_accepts_the_app_role(rls_urls):
    engine = create_async_engine(rls_urls[1], poolclass=NullPool)
    try:
        assert run(rls.problems(engine)) == []
        run(rls.check_app_role(engine))
    finally:
        run(engine.dispose())


def test_startup_refuses_the_owner(rls_urls):
    engine = create_async_engine(rls_urls[0], poolclass=NullPool)
    try:
        with pytest.raises(rls.UnsafeDatabaseRoleError, match="superuser"):
            run(rls.check_app_role(engine))
    finally:
        run(engine.dispose())


def test_startup_refuses_a_table_with_row_level_security_off(rls_urls, owner):
    async def off():
        async with owner() as db:
            await db.execute(text("ALTER TABLE jobs NO FORCE ROW LEVEL SECURITY"))
            await db.commit()

    run(off())
    engine = create_async_engine(rls_urls[1], poolclass=NullPool)
    try:
        assert run(rls.problems(engine)) == ["jobs has row-level security off"]
    finally:
        run(engine.dispose())


def test_startup_refuses_an_unmigrated_database(postgres_url):
    engine = create_async_engine(postgres_url, poolclass=NullPool)
    try:
        # (The test server's roles may exist from other tests' databases)
        found = run(rls.problems(engine))
        assert found and any("missing" in p or "doesn't exist" in p for p in found)
    finally:
        run(engine.dispose())


def test_sqlite_is_not_checked(db_url):
    engine = create_async_engine(db_url, poolclass=NullPool)
    try:
        assert run(rls.problems(engine)) == []
    finally:
        run(engine.dispose())


# ── The app role's login ──────────────────────────────────


def test_the_login_takes_any_password_safely(rls_urls):
    from sqlalchemy.engine import make_url

    owner_url, app_url = rls_urls
    awkward = "it's a :pass%word\\with $$quotes"
    url = make_url(app_url).set(password=awkward).render_as_string(hide_password=False)
    run(rls.grant_app_login(owner_url, url, ssl="disable"))
    engine = create_async_engine(url, poolclass=NullPool)

    async def who():
        async with engine.connect() as conn:
            return (await conn.execute(text("SELECT current_user"))).scalar()

    try:
        assert run(who()) == "vendoriq_app"
    finally:
        run(engine.dispose())


@pytest.mark.parametrize(
    "url, error",
    [
        ("postgresql+asyncpg://postgres:pw@h/db", "must sign in as vendoriq_app"),
        ("postgresql+asyncpg://vendoriq_app@h/db", "no password"),
    ],
)
def test_the_login_is_only_for_the_app_role(url, error):
    with pytest.raises(ValueError, match=error):
        run(rls.grant_app_login("postgresql+asyncpg://o:p@h/db", url))


def test_supabase_pooler_user_names_are_read_as_the_role():
    assert (
        rls.app_role_of("postgresql+asyncpg://vendoriq_app.abcd:pw@h/db")
        == "vendoriq_app"
    )


# ── Downgrade ─────────────────────────────────────────────


def test_downgrade_turns_it_off_and_upgrade_runs_again(rls_urls, owner):
    cfg = Config(str(BACKEND / "alembic.ini"))
    cfg.attributes["skip_logging"] = True
    cfg.cmd_opts = argparse.Namespace(x=[f"url={rls_urls[0]}", "ssl=disable"])

    async def state():
        async with owner() as db:
            forced = (
                await db.execute(
                    text(
                        "SELECT bool_or(relrowsecurity) FROM pg_class "
                        "WHERE relname = ANY(:t)"
                    ),
                    {"t": TENANT_TABLES},
                )
            ).scalar()
            functions = (
                await db.execute(
                    text("SELECT count(*) FROM pg_proc WHERE proname LIKE 'vendoriq_%'")
                )
            ).scalar()
            return forced, functions

    command.downgrade(cfg, "0004")
    assert run(state()) == (False, 0)
    command.upgrade(cfg, "head")  # the roles already exist
    assert run(state()) == (
        True,
        7,
    )  # 0005's three, 0007's key lookup, 0008's audit orgs, 0013's partitions,
    # 0014's contact lookup
