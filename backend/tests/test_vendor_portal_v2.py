"""
Phase 5 items 1-3 (ADR 0052): malware scanning, direct uploads, the
questionnaire and its autofill, vendor contacts, ISO register checks, and
SOC 2 sections. The app runs in-process as in test_engagements.py, whose
fixtures these reuse; clamd, the bucket and Keycloak are fakes.
"""

import asyncio
import json
import threading
from datetime import date

import httpx
import pytest
from auth_tokens import ORG, OTHER_ORG, bearer
from pydantic import SecretStr
from test_documents_parser import extraction_of, pages_of

# Test arguments named after these fixtures redefine them, as pytest intends.
# ruff: noqa: F811
from test_engagements import (  # noqa: F401 (fixtures)
    PDF,
    Session,
    _caller_is_our_org,
    call,
    create,
    database_url,
    invite,
    parse_calls,
    rows,
    storage,
    upload,
)

from app.db.models import (
    AuditEvent,
    EngagementContact,
    QuestionnaireAnswer,
    VendorDocument,
)
from app.db.tenant import tenant_scope
from app.services import keycloak_admin, malware, questionnaire
from app.services import storage as storage_module
from app.services.documents import (
    assessment,
    citations,
    extraction,
    pipeline,
    registries,
    sections,
)
from app.services.documents.text import extract_pages
from app.settings import settings

CONTACT = "c0c0c0c0-0000-4000-8000-0000000000c1"
TODAY = date(2027, 1, 2)


def audit_actions(Session) -> list[str]:
    return [e.action for e in rows(Session, AuditEvent)]


def add(Session, *objects):
    async def go():
        async with Session() as s:
            s.add_all(objects)
            await s.commit()

    asyncio.run(go())


# ── Malware scanning ──────────────────────────────────────


def test_clamd_replies_are_read_strictly():
    assert malware.parse_reply(b"stream: OK\0").clean
    found = malware.parse_reply(b"stream: Eicar-Test-Signature FOUND\0")
    assert not found.clean and found.signature == "Eicar-Test-Signature"
    with pytest.raises(malware.ScanUnavailable):
        malware.parse_reply(b"INSTREAM size limit exceeded. ERROR\0")
    with pytest.raises(malware.ScanUnavailable):
        malware.parse_reply(b"")


@pytest.fixture
def clamd(monkeypatch):
    """A clamd on a free local port; `reply` is what it answers."""
    state = {"reply": b"stream: OK\0", "received": b""}

    async def handle(reader, writer):
        assert await reader.readexactly(10) == b"zINSTREAM\0"
        while size := int.from_bytes(await reader.readexactly(4), "big"):
            state["received"] += await reader.readexactly(size)
        writer.write(state["reply"])
        await writer.drain()
        writer.close()

    started = threading.Event()
    loop = asyncio.new_event_loop()

    async def serve():
        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        state["port"] = server.sockets[0].getsockname()[1]
        started.set()
        async with server:
            await server.serve_forever()

    task = loop.create_task(serve())
    thread = threading.Thread(
        target=lambda: loop.run_until_complete(
            asyncio.gather(task, return_exceptions=True)
        ),
        daemon=True,
    )
    thread.start()
    assert started.wait(5)
    monkeypatch.setattr(settings, "malware_scan", "clamav")
    monkeypatch.setattr(settings, "clamd_port", state["port"])
    yield state
    loop.call_soon_threadsafe(task.cancel)
    thread.join(5)
    loop.close()


def test_a_clean_upload_is_scanned_and_kept(Session, storage, clamd):
    created = create()
    assert upload(created["invite_token"]).status_code == 201
    assert clamd["received"] == PDF  # the whole file went to clamd


def test_an_infected_upload_is_refused_and_audited(Session, storage, clamd):
    clamd["reply"] = b"stream: Eicar-Test-Signature FOUND\0"
    created = create()
    response = upload(created["invite_token"])
    assert response.status_code == 422
    assert "Eicar-Test-Signature" in response.json()["detail"]
    assert rows(Session, VendorDocument) == []
    assert "document.malware_detected" in audit_actions(Session)
    assert not any(p.is_file() for p in storage.rglob("*.pdf"))


def test_an_upload_that_cant_be_scanned_is_refused_not_kept(
    Session, storage, monkeypatch
):
    monkeypatch.setattr(settings, "malware_scan", "clamav")  # nothing on port 1
    created = create()
    assert upload(created["invite_token"]).status_code == 503
    assert rows(Session, VendorDocument) == []


# ── Direct (presigned) uploads ────────────────────────────


class FakeBucket(storage_module.LocalStorage):
    """LocalStorage that also takes direct uploads, as S3 would."""

    def __init__(self, root: str):
        super().__init__(root)
        self.presigned: list[str] = []

    async def presign_upload(self, key, max_bytes, expires_in):
        self.presigned.append(key)
        return storage_module.PresignedUpload(
            url="http://bucket.test/vendoriq-documents",
            fields={"key": key, "Content-Type": "application/pdf"},
            expires_at=__import__("datetime").datetime.now(),
        )

    async def fetch_to(self, key, target, max_bytes):
        data = await self.read(key)
        if len(data) > max_bytes:
            raise ValueError("too large")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return len(data)


@pytest.fixture
def bucket(storage, monkeypatch):
    fake = FakeBucket(str(storage))
    monkeypatch.setattr(storage_module, "store", lambda: fake)
    return fake


def test_direct_upload_needs_a_bucket(Session, storage):
    created = create()
    response = call(
        "POST",
        "/api/v1/portal/documents/upload-url",
        headers=invite(created["invite_token"]),
    )
    assert response.status_code == 409
    assert response.json()["detail"] == "direct_upload_unavailable"


def test_a_direct_upload_is_checked_and_registered(Session, bucket):
    created = create()
    headers = invite(created["invite_token"])
    form = call("POST", "/api/v1/portal/documents/upload-url", headers=headers).json()
    key = form["fields"]["key"]
    assert key == f"incoming/{ORG}/{created['id']}/{form['upload_id']}.pdf"
    asyncio.run(bucket.put_bytes(PDF, key, "application/pdf"))  # the browser's POST

    done = call(
        "POST", form["complete_path"], headers=headers, json={"filename": "soc2.pdf"}
    )
    assert done.status_code == 201, done.text
    assert done.json()["filename"] == "soc2.pdf"
    assert len(rows(Session, VendorDocument)) == 1
    with pytest.raises(storage_module.Missing):  # incoming/ is emptied
        asyncio.run(bucket.read(key))
    # Completing twice finds nothing
    assert call("POST", form["complete_path"], headers=headers).status_code == 404


def test_a_direct_upload_that_isnt_a_pdf_is_refused_and_removed(Session, bucket):
    created = create()
    headers = invite(created["invite_token"])
    form = call("POST", "/api/v1/portal/documents/upload-url", headers=headers).json()
    asyncio.run(bucket.put_bytes(b"MZ\x90\x00 not a pdf", form["fields"]["key"], "x"))
    assert call("POST", form["complete_path"], headers=headers).status_code == 415
    assert rows(Session, VendorDocument) == []
    with pytest.raises(storage_module.Missing):
        asyncio.run(bucket.read(form["fields"]["key"]))


def test_a_direct_upload_id_is_only_ever_a_uuid_of_this_engagement(Session, bucket):
    a, b = create(), create()
    form = call(
        "POST", "/api/v1/portal/documents/upload-url", headers=invite(a["invite_token"])
    ).json()
    asyncio.run(bucket.put_bytes(PDF, form["fields"]["key"], "application/pdf"))
    # Another engagement's invite can't complete it, and a non-UUID id is 404
    assert (
        call(
            "POST", form["complete_path"], headers=invite(b["invite_token"])
        ).status_code
        == 404
    )
    bad = "/api/v1/portal/documents/uploads/..%2F..%2Fx/complete"
    assert call("POST", bad, headers=invite(a["invite_token"])).status_code == 404


# ── Questionnaire ─────────────────────────────────────────


def test_the_questionnaire_is_a_valid_json_schema_of_about_forty_questions():
    assert 40 <= len(questionnaire.question_ids()) <= 45
    with pytest.raises(questionnaire.InvalidAnswers):
        questionnaire.validate({"IAM-01": {"answer": "maybe"}})
    with pytest.raises(questionnaire.InvalidAnswers):
        questionnaire.validate({"NOPE-01": {"answer": "yes"}})


def test_vendor_answers_and_client_review(Session, storage):
    created = create()
    headers = invite(created["invite_token"])
    shown = call("GET", "/api/v1/portal/questionnaire", headers=headers).json()
    assert shown["progress"] == {"total": 42, "unanswered": 42}

    bad = call(
        "PUT",
        "/api/v1/portal/questionnaire/answers",
        headers=headers,
        json={"answers": {"IAM-01": {"answer": "sometimes"}}},
    )
    assert bad.status_code == 422
    saved = call(
        "PUT",
        "/api/v1/portal/questionnaire/answers",
        headers=headers,
        json={"answers": {"IAM-01": {"answer": "yes", "comment": "Okta everywhere"}}},
    )
    assert saved.status_code == 200 and saved.json()["saved"] == ["IAM-01"]

    path = f"/api/v1/engagements/{created['id']}/questionnaire"
    client = call("GET", path).json()
    assert client["answers"]["IAM-01"]["status"] == "answered"
    accepted = call("PATCH", f"{path}/answers/IAM-01", json={"action": "accept"})
    assert accepted.status_code == 200 and accepted.json()["status"] == "accepted"
    edited = call(
        "PATCH",
        f"{path}/answers/DSP-01",
        json={"action": "edit", "answer": "no", "comment": "not in the contract"},
    )
    assert edited.json()["status"] == "edited"
    # Nothing to accept where nobody answered
    assert (
        call("PATCH", f"{path}/answers/LOG-01", json={"action": "accept"}).status_code
        == 409
    )

    # Reviewed answers are final for the vendor, and nothing of the batch is saved
    locked = call(
        "PUT",
        "/api/v1/portal/questionnaire/answers",
        headers=headers,
        json={"answers": {"IAM-01": {"answer": "no"}, "LOG-02": {"answer": "yes"}}},
    )
    assert locked.status_code == 409
    assert {a.question_id for a in rows(Session, QuestionnaireAnswer)} == {
        "IAM-01",
        "DSP-01",
    }
    assert {
        "questionnaire.answered",
        "questionnaire.answer_accepted",
        "questionnaire.answer_edited",
    } <= set(audit_actions(Session))


def _parsed(name: str, kind: str, engagement_id: str, org: str = ORG) -> VendorDocument:
    pages = pages_of(name)
    fields = citations.verify_all(extraction_of(name), pages)
    if kind == "soc2":
        verdict = assessment.assess_soc2(fields, TODAY, [])
    else:
        verdict = assessment.assess_iso27001(fields, TODAY, [])
    extracted = {
        "kind": kind,
        "fields": fields,
        "assessment": verdict,
        "suspicious_instructions": [],
    }
    if kind == "iso27001":
        extracted["registry_lookups"] = registries.lookups(fields)
    return VendorDocument(
        org_id=org,
        engagement_id=engagement_id,
        kind=kind,
        filename=f"{name}.pdf",
        content_type="application/pdf",
        size_bytes=1,
        sha256=name.ljust(64, "0")[:64],
        storage_key=f"{name}.pdf",
        parse_status="parsed",
        extracted=extracted,
        evidence_tier=verdict["tier"],
    )


def test_autofill_suggests_from_verified_quotes_only_and_never_over_a_person():
    soc2 = _parsed("soc2_type2_exceptions", "soc2", "e")
    soc2.id = "doc-soc2"
    iso = _parsed("iso27001_valid", "iso27001", "e")
    iso.id = "doc-iso"
    found = questionnaire.suggestions([soc2, iso])
    assert found["GRC-01"].answer == "yes" and found["GRC-01"].page == 1
    assert found["AAC-01"].answer == "yes"  # the exceptions are quoted
    assert found["GRC-03"].document_id == "doc-iso"
    assert found["BCR-01"].answer == "yes"  # Availability is in scope
    assert "IAM-01" not in found  # nothing in a report answers it

    qualified = _parsed("soc2_qualified", "soc2", "e")
    qualified.id = "doc-q"
    assert questionnaire.suggestions([qualified])["GRC-02"].answer == "no"
    injected = _parsed("soc2_type2_clean", "soc2", "e")
    injected.extracted["suspicious_instructions"] = [{"page": 2, "text": "x"}]
    assert questionnaire.suggestions([injected]) == {}

    mine = QuestionnaireAnswer(
        question_id="GRC-01", status="answered", value={"answer": "no", "comment": ""}
    )
    new, changed = questionnaire.apply_suggestions({"GRC-01": mine}, found)
    assert "GRC-01" not in changed and mine.value["answer"] == "no"
    assert {r.question_id for r in new} == set(changed)


def test_a_parse_autofills_the_engagement(Session, storage, monkeypatch):
    created = create()
    doc = _parsed("soc2_type2_clean", "soc2", created["id"])
    add(Session, doc)
    monkeypatch.setattr(pipeline, "AsyncSessionLocal", Session)
    with tenant_scope(ORG):
        changed = asyncio.run(pipeline.autofill_questionnaire(doc.id))
    assert "GRC-01" in changed
    shown = call("GET", f"/api/v1/engagements/{created['id']}/questionnaire").json()
    grc = shown["answers"]["GRC-01"]
    assert grc["status"] == "suggested" and grc["source"]["document_id"] == doc.id
    assert grc["source"]["quote"]
    assert "questionnaire.autofilled" in audit_actions(Session)


# ── ISO certificates on the public register ───────────────


def test_registry_links_follow_the_named_bodies():
    fields = {
        "certification_body": {"value": "BSI Assurance UK Ltd"},
        "accreditation_body": {"value": "UKAS"},
        "certificate_number": {"value": "IS 123456"},
    }
    ids = [r["id"] for r in registries.lookups(fields)]
    assert ids == ["bsi", "ukas", "iaf"]
    assert registries.lookups({})[0]["id"] == "iaf"  # always offered


def test_an_analyst_confirms_a_certificate_on_the_register(Session, storage):
    created = create()
    iso = _parsed("iso27001_valid", "iso27001", created["id"])
    soc2 = _parsed("soc2_type2_clean", "soc2", created["id"])
    add(Session, iso, soc2)
    assert iso.evidence_tier == "CORROBORATED"
    path = f"/api/v1/engagements/{created['id']}/documents"
    body = {"registry": "iaf", "outcome": "confirmed", "note": "listed, valid"}
    done = call("POST", f"{path}/{iso.id}/registry-check", json=body)
    assert done.status_code == 200, done.text
    assert done.json()["evidence_tier"] == "VERIFIED_REGISTRY"
    missing = call(
        "POST", f"{path}/{iso.id}/registry-check", json={**body, "outcome": "not_found"}
    )
    assert missing.json()["evidence_tier"] == "UNVERIFIED_DOCUMENT"
    assert (
        call("POST", f"{path}/{soc2.id}/registry-check", json=body).status_code == 409
    )
    wrong = call(
        "POST", f"{path}/{iso.id}/registry-check", json={**body, "registry": "x"}
    )
    assert wrong.status_code == 422
    assert audit_actions(Session).count("document.registry_checked") == 2


def test_an_expired_certificate_cant_be_confirmed(Session, storage):
    created = create()
    iso = _parsed("iso27001_expired", "iso27001", created["id"])
    add(Session, iso)
    response = call(
        "POST",
        f"/api/v1/engagements/{created['id']}/documents/{iso.id}/registry-check",
        json={"registry": "iaf", "outcome": "confirmed"},
    )
    assert response.status_code == 409


# ── Vendor contacts ───────────────────────────────────────


class FakeKeycloak:
    """Keycloak's admin API, as far as keycloak_admin.py uses it."""

    def __init__(self):
        self.users: dict[str, dict] = {}
        self.roles: dict[str, set[str]] = {}
        self.emails: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        base = "/admin/realms/vendoriq"
        if path.endswith("/openid-connect/token"):
            return httpx.Response(200, json={"access_token": "admin-token"})
        assert request.headers["authorization"] == "Bearer admin-token"
        if path == f"{base}/users" and method == "GET":
            email = request.url.params["email"]
            return httpx.Response(
                200, json=[u for u in self.users.values() if u["email"] == email]
            )
        if path == f"{base}/users" and method == "POST":
            body = json.loads(request.content)
            user_id = f"kc-{len(self.users) + 1}"
            self.users[user_id] = {"id": user_id, **body}
            self.roles[user_id] = set()
            return httpx.Response(
                201, headers={"Location": f"http://kc{base}/users/{user_id}"}
            )
        if path == f"{base}/roles/vendor_contact":
            return httpx.Response(200, json={"id": "r1", "name": "vendor_contact"})
        user_id = path.split("/users/")[-1].split("/")[0]
        if path.endswith("/role-mappings/realm/composite"):
            return httpx.Response(200, json=[{"name": r} for r in self.roles[user_id]])
        if path.endswith("/role-mappings/realm") and method == "POST":
            self.roles[user_id].add("vendor_contact")
            return httpx.Response(204)
        if path.endswith("/role-mappings/realm") and method == "DELETE":
            self.roles[user_id].discard("vendor_contact")
            return httpx.Response(204)
        if path.endswith("/execute-actions-email"):
            self.emails.append(user_id)
            return httpx.Response(204)
        if path.endswith("/logout"):
            return httpx.Response(204)
        return httpx.Response(404)


@pytest.fixture
def keycloak(monkeypatch):
    fake = FakeKeycloak()
    monkeypatch.setattr(settings, "keycloak_admin_client_secret", SecretStr("s"))
    monkeypatch.setattr(keycloak_admin, "_transport", httpx.MockTransport(fake))
    return fake


def test_contacts_need_keycloak_configured(Session, storage):
    created = create()
    response = call(
        "POST",
        f"/api/v1/engagements/{created['id']}/contacts",
        json={"email": "sam@vendor.example"},
    )
    assert response.status_code == 503


def test_inviting_a_contact_makes_a_keycloak_user_limited_to_one_engagement(
    Session, storage, keycloak
):
    a, b = create(), create()
    made = call(
        "POST",
        f"/api/v1/engagements/{a['id']}/contacts",
        json={"email": "Sam@Vendor.example", "first_name": "Sam"},
    )
    assert made.status_code == 201, made.text
    assert made.json()["email_sent"] is True
    user = next(iter(keycloak.users.values()))
    assert user["attributes"] == {"org_id": [ORG]}
    assert keycloak.roles[user["id"]] == {"vendor_contact"}
    # Again for the same engagement: the email again, no second row
    again = call(
        "POST",
        f"/api/v1/engagements/{a['id']}/contacts",
        json={"email": "sam@vendor.example"},
    )
    assert again.status_code == 200 and again.json()["already_invited"] is True
    assert len(keycloak.emails) == 2
    # One engagement at a time
    other = call(
        "POST",
        f"/api/v1/engagements/{b['id']}/contacts",
        json={"email": "sam@vendor.example"},
    )
    assert other.status_code == 409
    assert len(rows(Session, EngagementContact)) == 1


def test_an_existing_vendoriq_user_cant_be_made_a_contact(Session, storage, keycloak):
    keycloak.users["kc-9"] = {
        "id": "kc-9",
        "email": "ana@client.example",
        "attributes": {"org_id": [ORG]},
    }
    keycloak.roles["kc-9"] = {"analyst"}
    created = create()
    response = call(
        "POST",
        f"/api/v1/engagements/{created['id']}/contacts",
        json={"email": "ana@client.example"},
    )
    assert response.status_code == 409
    assert keycloak.roles["kc-9"] == {"analyst"}


def _contact_row(engagement_id: str, org: str = ORG, status: str = "active"):
    return EngagementContact(
        org_id=org,
        engagement_id=engagement_id,
        keycloak_user_id=CONTACT,
        email="sam@vendor.example",
        invited_by="analyst",
        status=status,
    )


def contact_token(org: str = ORG, roles=("vendor_contact",)):
    return bearer(sub=CONTACT, org_id=org, roles=list(roles))


def test_a_signed_in_contact_uses_the_portal_and_nothing_else(Session, storage):
    created = create()
    add(Session, _contact_row(created["id"]))
    portal = call("GET", "/api/v1/portal", headers=contact_token())
    assert portal.status_code == 200, portal.text
    assert portal.json()["signed_in_as"] == "contact"
    saved = call(
        "PUT",
        "/api/v1/portal/questionnaire/answers",
        headers=contact_token(),
        json={"answers": {"HRS-03": {"answer": "yes"}}},
    )
    assert saved.status_code == 200
    assert any(e.actor == f"contact:{CONTACT}" for e in rows(Session, AuditEvent))
    # A contact's token carries no org role: every client route refuses it
    assert (
        call("GET", "/api/v1/engagements", headers=contact_token()).status_code == 403
    )
    assert (
        call(
            "GET", f"/api/v1/engagements/{created['id']}", headers=contact_token()
        ).status_code
        == 403
    )


def test_a_contact_reaches_nothing_once_revoked_or_in_another_org(Session, storage):
    created = create()
    add(Session, _contact_row(created["id"]))
    # The token names another org than the contact's row: 404, not that org's data
    assert (
        call("GET", "/api/v1/portal", headers=contact_token(OTHER_ORG)).status_code
        == 404
    )
    # Without the role, or with a bad token: 404 like a wrong invite
    assert (
        call("GET", "/api/v1/portal", headers=contact_token(roles=())).status_code
        == 404
    )
    assert (
        call(
            "GET", "/api/v1/portal", headers={"Authorization": "Bearer not-a-jwt"}
        ).status_code
        == 404
    )
    contact = rows(Session, EngagementContact)[0]
    revoked = call(
        "DELETE", f"/api/v1/engagements/{created['id']}/contacts/{contact.id}"
    )
    assert revoked.status_code == 200 and revoked.json()["status"] == "revoked"
    assert call("GET", "/api/v1/portal", headers=contact_token()).status_code == 404
    assert "engagement.contact_revoked" in audit_actions(Session)


def test_a_contact_of_another_org_is_invisible(Session, storage):
    created = create()
    add(Session, _contact_row(created["id"]))
    contact = rows(Session, EngagementContact)[0]
    import test_engagements

    test_engagements.as_other_org()
    assert (
        call("GET", f"/api/v1/engagements/{created['id']}/contacts").status_code == 404
    )
    assert (
        call(
            "DELETE", f"/api/v1/engagements/{created['id']}/contacts/{contact.id}"
        ).status_code
        == 404
    )


# ── SOC 2 sections and text ───────────────────────────────


def test_sections_are_found_and_a_long_report_keeps_the_decisive_ones(monkeypatch):
    pages = pages_of("soc2_type2_clean")
    found = [s.name for s in sections.sections(pages)]
    assert found == ["front", "auditor_report", "testing"]
    long = [
        pages[0],
        pages[1],
        "Section 3 - Description of the System\n" + "x " * 3000,
        "more description " * 300,
        pages[2],
    ]
    monkeypatch.setattr(extraction, "MAX_DOCUMENT_CHARS", 4_000)
    fenced, truncated = extraction.fence_document(
        long, "r.pdf", sections.reading_order(long)
    )
    assert truncated
    assert "[page 5]" in fenced and "[page 2]" in fenced  # tests and opinion kept
    assert "[page 3]" not in fenced
    assert "left out, the document is too long to read whole: 3-4" in fenced


def test_a_table_reads_row_by_row(tmp_path):
    # Cells written column by column, as many PDF generators do
    rows_ = [
        ("CC6.1", "Access is restricted", "No exceptions noted"),
        ("CC6.2", "Access is removed on termination", "2 of 25 removed late"),
    ]
    ops = ["BT", "/F1 9 Tf"]
    for col, x in ((0, 50), (1, 120), (2, 380)):
        for i, r in enumerate(rows_):
            ops.append(f"1 0 0 1 {x} {700 - i * 14} Tm ({r[col]}) Tj")
    ops.append("ET")
    stream = "\n".join(ops).encode()
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents 5 0 R >>"
        ),
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + o + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    text = extract_pages(out)[0]
    assert "CC6.2 Access is removed on termination 2 of 25 removed late" in text


def test_fixture_quotes_still_verify_with_the_new_text(tmp_path):
    for name in ("soc2_type2_exceptions", "iso27001_valid", "soc2_qualified"):
        fields = citations.verify_all(extraction_of(name), pages_of(name))
        assert all(
            v["verified"]
            for v in fields.values()
            if isinstance(v, dict) and "verified" in v
        ), name


def test_storage_sweep_is_a_no_op_on_local(storage):
    from datetime import timedelta

    assert asyncio.run(storage_module.store().sweep_incoming(timedelta(hours=1))) == 0
