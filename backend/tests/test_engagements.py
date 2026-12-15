"""
Engagement and vendor portal endpoints (app/api/engagements.py).

The app runs in-process through httpx's ASGI transport against a temporary
SQLite database. Uploads go to a per-test tmp directory, and the document
parser is replaced by a recorder, so nothing is parsed or sent anywhere.
"""

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from auth_tokens import ORG, OTHER_ORG, bearer
from conftest import make_sessionmaker
from sqlalchemy import select

import main_api
from app.api import engagements
from app.db.database import get_db
from app.db.models import VendorDocument, VendorEngagement
from app.db.repositories import DocumentRepository
from app.services.documents import pipeline
from app.settings import settings

app = main_api.app

PDF = b"%PDF-1.7\n1 0 obj << /Type /Catalog >> endobj\n%%EOF\n"
BODY = {"vendor_name": "Okta", "company_name": "Acme Manufacturing Corp"}


# ── Fixtures ──────────────────────────────────────────────


@pytest.fixture(params=["sqlite", "postgres"])
def database_url(request, db_url):
    """
    (app URL, inspection URL). Every test runs on SQLite, and on Postgres
    when TEST_POSTGRES_URL is set: there on a migrated database, the app as
    its own role under row-level security (ADR 0012), and the test's own
    reads and setup as the owner, who sees every org.
    """
    if request.param == "sqlite":
        return db_url, db_url
    owner_url, app_url = request.getfixturevalue("rls_urls")
    return app_url, owner_url


@pytest.fixture
def Session(database_url):
    app_url, inspect_url = database_url
    engine, AppSession = asyncio.run(make_sessionmaker(app_url))
    inspect_engine, Session = asyncio.run(make_sessionmaker(inspect_url))

    async def override_get_db():
        async with AppSession() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[get_db] = override_get_db
    yield Session
    app.dependency_overrides.clear()
    asyncio.run(engine.dispose())
    asyncio.run(inspect_engine.dispose())


@pytest.fixture
def storage(tmp_path, monkeypatch):
    path = tmp_path / "documents"
    monkeypatch.setattr(settings, "document_storage_dir", str(path))
    return path


@pytest.fixture(autouse=True)
def parse_calls(monkeypatch):
    """The parser never runs here; record what would have been queued."""
    calls = []
    QUEUED_ORGS.clear()

    async def record(document_id: str, org_id: str) -> None:
        calls.append(document_id)
        QUEUED_ORGS.append(org_id)

    monkeypatch.setattr(pipeline, "parse_document", record)
    return calls


# The org each queued parse was handed (parse_calls has the document ids)
QUEUED_ORGS: list[str] = []


# The org of the signed-in client making the engagement calls
caller = {"org_id": ORG}


@pytest.fixture(autouse=True)
def _caller_is_our_org():
    caller["org_id"] = ORG
    yield
    caller["org_id"] = ORG


def call(method, url, **kwargs):
    """
    Client routes go out signed in as `caller`'s org. Portal routes, and any
    call that passes its own headers, carry only the headers given: the
    portal must work with nothing but the invite header.
    """
    if "headers" not in kwargs and not url.startswith("/api/v1/portal"):
        kwargs["headers"] = bearer(org_id=caller["org_id"])

    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            return await client.request(method, url, **kwargs)

    return asyncio.run(go())


def create(body=BODY):
    response = call("POST", "/api/v1/engagements", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def invite(token):
    """The header the portal page sends: the token never goes in a URL."""
    return {"authorization": f"Invite {token}"}


def portal(token):
    return call("GET", "/api/v1/portal", headers=invite(token))


def upload(token, data=PDF, *, filename="soc2.pdf", content_type="application/pdf"):
    return call(
        "POST",
        "/api/v1/portal/documents",
        files={"file": (filename, data, content_type)},
        headers=invite(token),
    )


def as_other_org():
    """From here on, client calls carry a token for another tenant."""
    caller["org_id"] = OTHER_ORG


def rows(Session, model):
    async def go():
        async with Session() as session:
            return list((await session.execute(select(model))).scalars())

    return asyncio.run(go())


def update_engagement(Session, engagement_id, **values):
    async def go():
        async with Session() as session:
            eng = await session.get(VendorEngagement, engagement_id)
            for key, value in values.items():
                setattr(eng, key, value)
            await session.commit()

    asyncio.run(go())


# ── Create, list, show ────────────────────────────────────


def test_create_returns_invite_once_and_stores_only_the_hash(Session):
    created = create()
    token = created["invite_token"]

    assert created["vendor_name"] == "Okta"
    assert created["status"] == "invited"
    assert created["documents"] == []
    assert created["invite_path"] == f"/portal#{token}"
    assert created["invite_url"] == f"http://localhost:5173/portal#{token}"
    assert "invite_token_hash" not in created

    [eng] = rows(Session, VendorEngagement)
    assert eng.org_id == ORG
    assert eng.invite_token_hash == hashlib.sha256(token.encode()).hexdigest()
    assert token not in eng.invite_token_hash
    expires = eng.invite_expires_at.replace(tzinfo=UTC)
    expected = datetime.now(UTC) + timedelta(hours=settings.invite_ttl_hours)
    assert abs((expires - expected).total_seconds()) < 60


def test_create_rejects_org_id_in_body(Session):
    response = call("POST", "/api/v1/engagements", json={**BODY, "org_id": OTHER_ORG})
    assert response.status_code == 422
    assert rows(Session, VendorEngagement) == []


@pytest.mark.parametrize(
    "body",
    [
        {"vendor_name": "Okta"},
        {"vendor_name": "  ", "company_name": "Acme"},
        {"vendor_name": "x" * 256, "company_name": "Acme"},
    ],
)
def test_create_validates_body(Session, body):
    assert call("POST", "/api/v1/engagements", json=body).status_code == 422


def test_list_and_detail_never_expose_tokens(Session, storage):
    created = create()
    token = created["invite_token"]
    assert upload(token).status_code == 201

    listing = call("GET", "/api/v1/engagements")
    detail = call("GET", f"/api/v1/engagements/{created['id']}")
    assert listing.status_code == detail.status_code == 200

    [eng] = rows(Session, VendorEngagement)
    for response in (listing, detail):
        assert token not in response.text
        assert eng.invite_token_hash not in response.text
        assert "invite_token" not in response.text
    [item] = listing.json()
    assert item["id"] == created["id"]
    assert [d["parse_status"] for d in item["documents"]] == ["pending"]
    assert detail.json()["documents"][0]["filename"] == "soc2.pdf"


@pytest.mark.parametrize(
    "engagement_id",
    ["abc", "1", "' OR 1=1 --", "00000000-0000-0000-0000-00000000000g", "x" * 300],
)
def test_malformed_engagement_id_is_404_not_500(Session, engagement_id):
    """
    The ids are native uuid on Postgres, where a malformed one used to raise
    in the driver and give 500 (review finding m1). It's a 404 like any id
    that doesn't exist, and nothing reaches the database.
    """
    create()
    assert call("GET", f"/api/v1/engagements/{engagement_id}").status_code == 404
    url = f"/api/v1/engagements/{engagement_id}/invite"
    assert call("POST", url).status_code == 404


def test_engagement_id_in_another_uuid_spelling_is_found(Session):
    created = create()
    for spelling in (created["id"].upper(), created["id"].replace("-", "")):
        response = call("GET", f"/api/v1/engagements/{spelling}")
        assert response.status_code == 200
        assert response.json()["id"] == created["id"]


def test_detail_unknown_engagement_404(Session):
    response = call("GET", "/api/v1/engagements/00000000-0000-0000-0000-000000000000")
    assert response.status_code == 404


# ── Re-issue invite ───────────────────────────────────────


def test_reissue_invite_replaces_the_old_link(Session):
    created = create()
    old = created["invite_token"]

    response = call("POST", f"/api/v1/engagements/{created['id']}/invite")
    assert response.status_code == 200
    new = response.json()["invite_token"]
    assert new != old

    assert portal(old).status_code == 404
    assert portal(new).status_code == 200


def test_reissue_invite_renews_an_expired_link(Session):
    created = create()
    update_engagement(
        Session, created["id"], invite_expires_at=datetime.now(UTC) - timedelta(hours=1)
    )
    new = call("POST", f"/api/v1/engagements/{created['id']}/invite").json()[
        "invite_token"
    ]
    assert portal(new).status_code == 200


# ── Portal ────────────────────────────────────────────────


def test_portal_shows_only_its_engagement(Session, storage):
    a = create()
    b = create({"vendor_name": "Datadog", "company_name": "Acme Manufacturing Corp"})
    assert upload(b["invite_token"]).status_code == 201

    response = portal(a["invite_token"])
    assert response.status_code == 200
    body = response.json()
    assert body["vendor_name"] == "Okta"
    assert body["documents"] == []
    assert "id" not in body
    assert "invite_token_hash" not in response.text


@pytest.mark.parametrize("token", ["not-a-real-token", "x" * 43])
def test_portal_unknown_token_404(Session, token):
    create()
    assert portal(token).status_code == 404
    assert upload(token).status_code == 404


def test_portal_expired_token_404(Session, storage):
    created = create()
    update_engagement(
        Session,
        created["id"],
        invite_expires_at=datetime.now(UTC) - timedelta(seconds=1),
    )
    token = created["invite_token"]
    assert portal(token).status_code == 404
    assert upload(token).status_code == 404
    assert rows(Session, VendorDocument) == []


def test_portal_closed_engagement_404(Session, storage):
    created = create()
    update_engagement(Session, created["id"], status="closed")
    assert portal(created["invite_token"]).status_code == 404
    assert upload(created["invite_token"]).status_code == 404


# ── Upload ────────────────────────────────────────────────


def test_valid_upload_stores_file_and_queues_parser(Session, storage, parse_calls):
    created = create()
    response = upload(created["invite_token"], filename="../../etc/SOC 2 Report.pdf")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["duplicate"] is False
    assert body["filename"] == "SOC 2 Report.pdf"
    assert body["size_bytes"] == len(PDF)
    assert body["sha256"] == hashlib.sha256(PDF).hexdigest()
    assert body["parse_status"] == "pending"

    [doc] = rows(Session, VendorDocument)
    assert doc.org_id == ORG
    assert doc.engagement_id == created["id"]
    assert doc.storage_key == f"{doc.org_id}/{created['id']}/{doc.id}.pdf"
    assert "SOC" not in doc.storage_key
    stored = storage / doc.storage_key
    assert stored.read_bytes() == PDF
    assert Path(stored).resolve().is_relative_to(storage.resolve())
    assert parse_calls == [doc.id]
    assert QUEUED_ORGS == [ORG]  # the engagement's org, for the parse's context


def test_duplicate_upload_is_deduplicated_per_engagement(Session, storage, parse_calls):
    a = create()
    b = create({"vendor_name": "Datadog", "company_name": "Acme Manufacturing Corp"})
    first = upload(a["invite_token"])
    again = upload(a["invite_token"], filename="copy.pdf")
    other = upload(b["invite_token"])

    assert first.status_code == 201
    assert again.status_code == 200
    assert again.json()["duplicate"] is True
    assert again.json()["id"] == first.json()["id"]
    assert other.status_code == 201
    assert len(rows(Session, VendorDocument)) == 2
    assert len(parse_calls) == 2
    assert len([p for p in storage.rglob("*.pdf")]) == 2


@pytest.mark.parametrize(
    "data,content_type",
    [
        (b"PK\x03\x04 not a pdf", "application/pdf"),  # wrong magic bytes
        (PDF, "text/plain"),  # wrong content type
        (PDF, "application/octet-stream"),
        (b"", "application/pdf"),  # empty
    ],
)
def test_non_pdf_rejected(Session, storage, parse_calls, data, content_type):
    created = create()
    response = upload(created["invite_token"], data, content_type=content_type)
    assert response.status_code == 415
    assert rows(Session, VendorDocument) == []
    assert parse_calls == []
    assert not storage.exists() or not any(storage.rglob("*.pdf"))


def test_oversize_rejected(Session, storage, parse_calls):
    created = create()
    big = PDF + b"0" * settings.max_upload_bytes
    response = upload(created["invite_token"], big)
    assert response.status_code == 413
    assert rows(Session, VendorDocument) == []
    assert parse_calls == []


def test_upload_at_exact_limit_accepted(Session, storage):
    created = create()
    exact = PDF + b"0" * (settings.max_upload_bytes - len(PDF))
    assert upload(created["invite_token"], exact).status_code == 201


def test_upload_requires_a_file(Session):
    created = create()
    response = call(
        "POST", "/api/v1/portal/documents", headers=invite(created["invite_token"])
    )
    assert response.status_code == 422


# ── Streaming upload limits (app/api/uploads.py) ──────────

BOUNDARY = "vendoriq-test-boundary"
MULTIPART = {"content-type": f"multipart/form-data; boundary={BOUNDARY}"}
CHUNK = 64 * 1024


def part_header(name="file", filename="soc2.pdf", content_type="application/pdf"):
    return (
        f"--{BOUNDARY}\r\n"
        f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode()


CLOSING = f"\r\n--{BOUNDARY}--\r\n".encode()


class CountingBody:
    """A streamed request body that records how much the server pulled."""

    def __init__(self, *chunks: bytes):
        self.chunks = chunks
        self.sent = 0

    async def stream(self):
        for chunk in self.chunks:
            self.sent += len(chunk)
            yield chunk


def pdf_body(file_bytes: int, *, start=PDF, **header) -> CountingBody:
    """One multipart file part of `file_bytes` bytes, sent in 64 KiB chunks."""
    filler = file_bytes - len(start)
    chunks = [part_header(**header), start]
    chunks += [b"0" * CHUNK] * (filler // CHUNK)
    chunks += [b"0" * (filler % CHUNK), CLOSING]
    return CountingBody(*chunks)


def stream_upload(token, body: CountingBody, headers=MULTIPART):
    return call(
        "POST",
        "/api/v1/portal/documents",
        content=body.stream(),
        headers={**headers, **invite(token)},
    )


def stored_files(storage: Path) -> list[Path]:
    """Every file under storage, temp files in .incoming included."""
    return [p for p in storage.rglob("*") if p.is_file()] if storage.exists() else []


def test_streamed_upload_is_stored_and_leaves_no_temp_file(Session, storage):
    created = create()
    body = pdf_body(200_000)
    response = stream_upload(created["invite_token"], body)
    assert response.status_code == 201, response.text
    assert response.json()["size_bytes"] == 200_000
    [doc] = rows(Session, VendorDocument)
    assert stored_files(storage) == [storage / doc.storage_key]
    data = (storage / doc.storage_key).read_bytes()
    assert data.startswith(PDF) and len(data) == 200_000
    assert doc.sha256 == hashlib.sha256(data).hexdigest()


def test_bad_token_upload_is_refused_before_the_body_is_read(Session, storage):
    create()
    body = pdf_body(settings.max_upload_bytes * 4)
    assert stream_upload("not-a-real-token", body).status_code == 404
    assert body.sent == 0
    assert stored_files(storage) == []


def test_declared_oversize_is_refused_before_the_body_is_read(Session, storage):
    created = create()
    body = pdf_body(settings.max_upload_bytes * 4)
    headers = {**MULTIPART, "content-length": str(settings.max_upload_bytes * 4)}
    assert stream_upload(created["invite_token"], body, headers).status_code == 413
    assert body.sent == 0
    assert stored_files(storage) == []


def test_chunked_oversize_is_cut_off_at_the_limit(Session, storage, parse_calls):
    """No Content-Length: the limit is enforced while the body streams."""
    created = create()
    body = pdf_body(settings.max_upload_bytes * 4)
    response = stream_upload(created["invite_token"], body)
    assert response.status_code == 413
    # Read up to the limit plus at most one chunk, never the whole 4x body
    assert body.sent <= settings.max_upload_bytes + 2 * CHUNK
    assert rows(Session, VendorDocument) == []
    assert parse_calls == []
    assert stored_files(storage) == []


def test_body_padded_with_other_fields_is_cut_off(Session, storage):
    """Bytes outside the file part count toward the body limit too."""
    created = create()
    junk = [b"x" * CHUNK] * (settings.max_upload_bytes * 2 // CHUNK)
    body = CountingBody(
        part_header(name="padding", filename="pad.txt", content_type="text/plain"),
        *junk,
        CLOSING,
    )
    assert stream_upload(created["invite_token"], body).status_code == 413
    assert body.sent <= settings.max_upload_bytes + 2 * CHUNK
    assert stored_files(storage) == []


def test_non_pdf_is_refused_at_the_first_bytes(Session, storage):
    created = create()
    body = pdf_body(settings.max_upload_bytes, start=b"PK\x03\x04 a zip file")
    assert stream_upload(created["invite_token"], body).status_code == 415
    assert body.sent <= 2 * CHUNK
    assert stored_files(storage) == []


def test_declared_non_pdf_part_is_refused_unread(Session, storage):
    created = create()
    body = pdf_body(settings.max_upload_bytes, content_type="text/plain")
    assert stream_upload(created["invite_token"], body).status_code == 415
    assert body.sent <= 2 * CHUNK


def test_two_files_in_one_upload_are_refused(Session, storage):
    created = create()
    body = CountingBody(
        part_header(), PDF, b"\r\n", part_header(filename="two.pdf"), PDF, CLOSING
    )
    assert stream_upload(created["invite_token"], body).status_code == 422
    assert rows(Session, VendorDocument) == []
    assert stored_files(storage) == []


def test_truncated_body_is_refused(Session, storage):
    created = create()
    body = CountingBody(part_header(), PDF)  # no closing boundary
    assert stream_upload(created["invite_token"], body).status_code == 400
    assert rows(Session, VendorDocument) == []
    assert stored_files(storage) == []


@pytest.mark.parametrize(
    "headers",
    [
        {"content-type": "application/pdf"},
        {"content-type": "multipart/form-data"},  # no boundary
    ],
)
def test_upload_that_is_not_multipart_is_422(Session, storage, headers):
    created = create()
    body = CountingBody(PDF)
    assert stream_upload(created["invite_token"], body, headers).status_code == 422
    assert stored_files(storage) == []


def test_duplicate_streamed_upload_leaves_no_temp_file(Session, storage):
    created = create()
    assert stream_upload(created["invite_token"], pdf_body(100_000)).status_code == 201
    again = stream_upload(created["invite_token"], pdf_body(100_000))
    assert again.status_code == 200 and again.json()["duplicate"] is True
    assert len(stored_files(storage)) == 1


# ── Cross-engagement and cross-tenant ─────────────────────


def test_token_for_a_cannot_read_or_upload_to_b(Session, storage):
    a = create()
    b = create({"vendor_name": "Datadog", "company_name": "Acme Manufacturing Corp"})
    upload(b["invite_token"])

    view = portal(a["invite_token"]).json()
    assert view["vendor_name"] == "Okta" and view["documents"] == []
    # The route has no engagement id: a token only ever reaches its own
    # engagement, and anything else in the token slot is a 404.
    assert portal(b["id"]).status_code == 404
    assert upload(b["id"]).status_code == 404

    docs = rows(Session, VendorDocument)
    assert [d.engagement_id for d in docs] == [b["id"]]


def test_other_org_cannot_see_engagements_or_documents(Session, storage):
    created = create()
    assert upload(created["invite_token"]).status_code == 201

    as_other_org()
    listing = call("GET", "/api/v1/engagements")
    assert listing.status_code == 200 and listing.json() == []
    assert call("GET", f"/api/v1/engagements/{created['id']}").status_code == 404
    assert (
        call("POST", f"/api/v1/engagements/{created['id']}/invite").status_code == 404
    )
    assert len(rows(Session, VendorDocument)) == 1
    # The invite still works for the vendor: it isn't tied to a signed-in org
    assert portal(created["invite_token"]).status_code == 200


def test_portal_works_with_only_the_invite_header(Session, storage):
    """No access token: the invite opens the portal, uploads land in the
    engagement's org, and the token's org would make no difference."""
    created = create()
    as_other_org()  # proves nothing below reads the signed-in caller's org

    view = portal(created["invite_token"])
    assert view.status_code == 200 and view.json()["vendor_name"] == "Okta"
    assert upload(created["invite_token"]).status_code == 201
    [doc] = rows(Session, VendorDocument)
    assert doc.org_id == ORG
    assert doc.storage_key.startswith(f"{ORG}/{created['id']}/")


def test_portal_ignores_an_access_token(Session, storage):
    """A bearer token is not an invite: the portal refuses it (404), and a
    signed-in client can't use it to read an engagement."""
    created = create()
    assert call("GET", "/api/v1/portal", headers=bearer()).status_code == 404
    response = call(
        "POST",
        "/api/v1/portal/documents",
        files={"file": ("soc2.pdf", PDF, "application/pdf")},
        headers=bearer(),
    )
    assert response.status_code == 404
    assert portal(created["invite_token"]).status_code == 200


def test_document_from_another_org_is_not_listed(Session, storage):
    """A row with another org_id never shows up, even on our own engagement."""
    created = create()

    async def plant():
        async with Session() as session:
            session.add(
                VendorDocument(
                    org_id=OTHER_ORG,
                    engagement_id=created["id"],
                    filename="planted.pdf",
                    content_type="application/pdf",
                    size_bytes=1,
                    sha256="0" * 64,
                    storage_key="x/y/z.pdf",
                )
            )
            await session.commit()

    asyncio.run(plant())

    detail = call("GET", f"/api/v1/engagements/{created['id']}").json()
    view = portal(created["invite_token"]).json()
    listing = call("GET", "/api/v1/engagements").json()
    for docs in (detail["documents"], view["documents"], listing[0]["documents"]):
        assert docs == []


def test_engagement_from_another_org_returns_404(Session):
    """An engagement planted under another org is invisible to this org's
    users; its invite opens only that engagement, with that org's data."""

    async def plant():
        async with Session() as session:
            eng = VendorEngagement(
                org_id=OTHER_ORG,
                vendor_name="Okta",
                company_name="Other Co",
                invite_token_hash=engagements.hash_token("other-token"),
                invite_expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
            session.add(eng)
            await session.commit()
            return eng.id

    other_id = asyncio.run(plant())

    assert call("GET", f"/api/v1/engagements/{other_id}").status_code == 404
    assert call("GET", "/api/v1/engagements").json() == []
    view = portal("other-token")
    assert view.status_code == 200
    assert view.json()["company_name"] == "Other Co"
    assert view.json()["documents"] == []


# ── Invite expiry chosen by the client ────────────────────


def expires_in_hours(response_json):
    expires = datetime.fromisoformat(response_json["invite_expires_at"])
    return (expires - datetime.now(UTC)).total_seconds() / 3600


def test_default_expiry_is_the_setting_7_days(Session, monkeypatch):
    monkeypatch.setattr(settings, "invite_ttl_hours", 168)
    created = create()
    assert abs(expires_in_hours(created) - 168) < 0.1
    assert created["long_expiry_acknowledged_at"] is None
    [eng] = rows(Session, VendorEngagement)
    stored = eng.invite_expires_at.replace(tzinfo=UTC)
    assert stored.isoformat() == created["invite_expires_at"]


@pytest.mark.parametrize(
    "days,extra", [(3, {}), (30, {}), (90, {"acknowledge_long_expiry": True})]
)
def test_custom_expiry(Session, days, extra):
    created = create({**BODY, "expires_in_days": days, **extra})
    assert abs(expires_in_hours(created) - days * 24) < 0.1
    assert portal(created["invite_token"]).status_code == 200


@pytest.mark.parametrize("days", [0, 91, -1, 2.5])
def test_expiry_out_of_range_is_422(Session, days):
    body = {**BODY, "expires_in_days": days, "acknowledge_long_expiry": True}
    assert call("POST", "/api/v1/engagements", json=body).status_code == 422
    assert rows(Session, VendorEngagement) == []


def test_long_expiry_needs_acknowledgement(Session):
    response = call("POST", "/api/v1/engagements", json={**BODY, "expires_in_days": 31})
    assert response.status_code == 422
    assert "Invites longer than 30 days need acknowledge_long_expiry" in response.text
    assert rows(Session, VendorEngagement) == []

    body = {**BODY, "expires_in_days": 31, "acknowledge_long_expiry": True}
    created = create(body)
    assert abs(expires_in_hours(created) - 31 * 24) < 0.1
    acknowledged = datetime.fromisoformat(created["long_expiry_acknowledged_at"])
    assert abs((datetime.now(UTC) - acknowledged).total_seconds()) < 60

    thirty = create({**BODY, "expires_in_days": 30})
    assert thirty["long_expiry_acknowledged_at"] is None


def test_reinvite_with_new_expiry_invalidates_old_link(Session):
    created = create()
    old = created["invite_token"]
    response = call(
        "POST",
        f"/api/v1/engagements/{created['id']}/invite",
        json={"expires_in_days": 5},
    )
    assert response.status_code == 200
    assert abs(expires_in_hours(response.json()) - 5 * 24) < 0.1
    assert portal(old).status_code == 404
    assert portal(response.json()["invite_token"]).status_code == 200


@pytest.mark.parametrize(
    "body,status",
    [
        ({"expires_in_days": 0}, 422),
        ({"expires_in_days": 91, "acknowledge_long_expiry": True}, 422),
        ({"expires_in_days": 45}, 422),
        ({"expires_in_days": 45, "acknowledge_long_expiry": True}, 200),
        ({"org_id": OTHER_ORG}, 422),
    ],
)
def test_reinvite_validates_expiry(Session, body, status):
    created = create()
    url = f"/api/v1/engagements/{created['id']}/invite"
    response = call("POST", url, json=body)
    assert response.status_code == status
    if status == 422:  # the old link still works when the request is refused
        assert portal(created["invite_token"]).status_code == 200


# ── The invite token stays out of URLs, logs and traces ───


@pytest.mark.parametrize(
    "headers",
    [
        {},  # no header
        {"authorization": "Bearer {token}"},  # another scheme
        {"authorization": "Invite"},  # no token
        {"authorization": "Invite   "},
        {"authorization": "{token}"},  # no scheme
    ],
)
def test_portal_needs_the_invite_header(Session, storage, headers):
    created = create()
    headers = {k: v.format(token=created["invite_token"]) for k, v in headers.items()}
    assert call("GET", "/api/v1/portal", headers=headers).status_code == 404
    response = call(
        "POST",
        "/api/v1/portal/documents",
        files={"file": ("soc2.pdf", PDF, "application/pdf")},
        headers=headers,
    )
    assert response.status_code == 404
    assert rows(Session, VendorDocument) == []


def test_invite_scheme_is_case_insensitive(Session):
    created = create()
    headers = {"authorization": f"INVITE {created['invite_token']}"}
    assert call("GET", "/api/v1/portal", headers=headers).status_code == 200


def test_the_old_token_in_path_routes_are_gone(Session):
    token = create()["invite_token"]
    assert call("GET", f"/api/v1/portal/{token}").status_code == 404
    assert upload_to_path(token).status_code == 404


def upload_to_path(token):
    return call(
        "POST",
        f"/api/v1/portal/{token}/documents",
        files={"file": ("soc2.pdf", PDF, "application/pdf")},
    )


def test_the_token_never_reaches_the_request_log(Session, storage):
    import io

    from app.log import configure_logging

    token = create()["invite_token"]
    buf = io.StringIO()
    configure_logging("INFO", "json", stream=buf)
    try:
        assert portal(token).status_code == 200
        assert upload(token).status_code == 201
        assert portal(token + "x").status_code == 404
    finally:
        configure_logging(settings.log_level, settings.log_format)
    logs = buf.getvalue()
    # The requests were logged, with their paths, and without the token
    assert '"path": "/api/v1/portal"' in logs
    assert '"path": "/api/v1/portal/documents"' in logs
    assert token not in logs


def test_the_token_never_reaches_trace_spans(Session, storage):
    from fastapi import FastAPI
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )
    from sqlalchemy.ext.asyncio import create_async_engine

    from app import telemetry

    token = create()["invite_token"]
    traced = FastAPI()
    main_api.register_routes(traced, settings)
    traced.dependency_overrides = app.dependency_overrides  # the test database
    engine = create_async_engine("sqlite+aiosqlite://")
    spans = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(spans))
    telemetry.instrument(traced, engine, provider)

    async def go():
        transport = httpx.ASGITransport(app=traced)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            view = await c.get("/api/v1/portal", headers=invite(token))
            sent = await c.post(
                "/api/v1/portal/documents",
                files={"file": ("soc2.pdf", PDF, "application/pdf")},
                headers=invite(token),
            )
            return view.status_code, sent.status_code

    try:
        assert asyncio.run(go()) == (200, 201)
    finally:
        telemetry.uninstrument(traced)
        asyncio.run(engine.dispose())

    finished = spans.get_finished_spans()
    targets = [
        s.attributes.get("http.target") or s.attributes.get("url.path")
        for s in finished
    ]
    # Server spans were recorded with their URLs, and none holds the token
    assert "/api/v1/portal" in targets and "/api/v1/portal/documents" in targets
    for span in finished:
        assert token not in span.name
        assert all(token not in str(value) for value in span.attributes.values())


# ── Duplicate uploads: the race, and retrying a failed parse (m2) ─────────


def set_document(Session, document_id, **values):
    async def go():
        async with Session() as session:
            doc = await session.get(VendorDocument, document_id)
            for key, value in values.items():
                setattr(doc, key, value)
            await session.commit()

    asyncio.run(go())


def test_duplicate_upload_race_stores_the_file_once(
    Session, storage, parse_calls, monkeypatch
):
    """
    Two uploads of one file at the same moment both pass the duplicate check.
    The second one is simulated by a check that misses once: the database's
    unique constraint stops the second row, and that request answers with
    the first one's row.
    """
    token = create()["invite_token"]
    first = upload(token)
    assert first.status_code == 201

    real = DocumentRepository.find_duplicate
    misses = []

    async def miss_once(self, *args):
        if not misses:
            misses.append(True)
            return None
        return await real(self, *args)

    monkeypatch.setattr(DocumentRepository, "find_duplicate", miss_once)
    again = upload(token, filename="copy.pdf")
    assert again.status_code == 200, again.text
    assert again.json()["duplicate"] is True
    assert again.json()["id"] == first.json()["id"]
    assert misses == [True]  # the race path really ran
    assert len(rows(Session, VendorDocument)) == 1
    assert stored_files(storage) == [
        storage / rows(Session, VendorDocument)[0].storage_key
    ]
    assert parse_calls == [first.json()["id"]]


def test_uploading_a_failed_document_again_retries_its_parse(
    Session, storage, parse_calls
):
    token = create()["invite_token"]
    doc_id = upload(token).json()["id"]
    [doc] = rows(Session, VendorDocument)
    # The parse failed because the stored file went missing
    (storage / doc.storage_key).unlink()
    set_document(Session, doc_id, parse_status="failed", parse_error="file missing")

    again = upload(token)
    assert again.status_code == 200
    body = again.json()
    assert body["duplicate"] is True and body["reparse_queued"] is True
    assert body["parse_status"] == "pending" and body["parse_error"] is None
    assert parse_calls == [doc_id, doc_id]
    assert (storage / doc.storage_key).read_bytes() == PDF  # restored
    assert stored_files(storage) == [storage / doc.storage_key]  # no temp left


@pytest.mark.parametrize("status", ["pending", "parsing", "parsed"])
def test_a_duplicate_that_did_not_fail_is_not_parsed_again(
    Session, storage, parse_calls, status
):
    token = create()["invite_token"]
    doc_id = upload(token).json()["id"]
    set_document(Session, doc_id, parse_status=status)
    again = upload(token)
    assert again.status_code == 200
    assert again.json()["reparse_queued"] is False
    assert parse_calls == [doc_id]


def test_a_retry_is_queued_once(Session, storage, parse_calls):
    """The second retry finds the document pending again, not failed."""
    token = create()["invite_token"]
    doc_id = upload(token).json()["id"]
    set_document(Session, doc_id, parse_status="failed", parse_error="boom")
    assert upload(token).json()["reparse_queued"] is True
    assert upload(token).json()["reparse_queued"] is False
    assert parse_calls == [doc_id, doc_id]


def test_a_new_upload_reports_no_reparse(Session, storage):
    response = upload(create()["invite_token"])
    assert response.status_code == 201
    assert response.json()["duplicate"] is False
    assert response.json()["reparse_queued"] is False
