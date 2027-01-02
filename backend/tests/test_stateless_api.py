"""
The stateless API (ADR 0050): documents in shared storage, parses run by a
worker under Temporal, /healthz and /readyz, and the RAG embeddings kept
identical to what Chroma computed.
"""

import asyncio
import json
from pathlib import Path

import numpy as np
import pytest
import test_engagements as te
from auth_tokens import ORG

import main_api
from app.api import probes
from app.db.models import VendorDocument
from app.services import embeddings
from app.services import storage as storage_module
from app.settings import settings

FIXTURES = Path(__file__).parent / "fixtures"

# The engagement tests' fixtures, used here by name
Session = te.Session
database_url = te.database_url
storage = te.storage
parse_calls = te.parse_calls
_caller_is_our_org = te._caller_is_our_org


def run(coro):
    return asyncio.run(coro)


# ── Embeddings ────────────────────────────────────────────


def test_the_embeddings_are_the_ones_chroma_computed():
    """Chroma's ONNXMiniLM_L6_V2 output, recorded before chromadb was removed."""
    ref = json.loads((FIXTURES / "minilm_reference.json").read_text())
    got = embeddings.embed(ref["texts"])
    assert got.shape == (len(ref["texts"]), embeddings.DIMENSIONS)
    assert np.allclose(got, np.array(ref["vectors"], dtype=np.float32), atol=1e-6)
    assert np.allclose(np.linalg.norm(got, axis=1), 1.0, atol=1e-5)


# ── Document storage ──────────────────────────────────────


def test_local_storage_keeps_keys_inside_its_folder(tmp_path):
    store = storage_module.LocalStorage(str(tmp_path))
    source = tmp_path / "upload.tmp"
    source.write_bytes(b"%PDF-1.4")
    run(store.put(source, "org/eng/doc.pdf"))
    assert not source.exists()
    assert run(store.read("org/eng/doc.pdf")) == b"%PDF-1.4"
    with pytest.raises(ValueError):
        run(store.read("../outside.pdf"))
    run(store.delete("org/eng/doc.pdf"))
    with pytest.raises(storage_module.Missing):
        run(store.read("org/eng/doc.pdf"))


class FakeS3:
    """The four boto3 calls S3Storage makes, over a dict."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}

    def upload_file(self, path, bucket, key, ExtraArgs=None):
        self.objects[key] = Path(path).read_bytes()

    def get_object(self, Bucket, Key):
        from botocore.exceptions import ClientError

        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        import io

        return {"Body": io.BytesIO(self.objects[Key])}

    def delete_object(self, Bucket, Key):
        self.objects.pop(Key, None)

    def head_bucket(self, Bucket):
        return {}


def test_uploads_go_to_the_bucket_when_storage_is_s3(Session, monkeypatch):
    fake = FakeS3()
    s3 = object.__new__(storage_module.S3Storage)  # no real client, no network
    s3.bucket, s3._client = "vendoriq-documents", fake
    monkeypatch.setattr(settings, "document_storage", "s3")
    monkeypatch.setattr(storage_module, "_s3", lambda: s3)
    created = te.create()
    assert te.upload(created["invite_token"]).status_code == 201
    [doc] = te.rows(Session, VendorDocument)
    assert fake.objects == {doc.storage_key: te.PDF}
    # The parser reads it back from there
    from app.services.documents import pipeline

    assert run(pipeline._read_file(doc.storage_key)) == te.PDF


# ── Parsing under Temporal ────────────────────────────────


def test_under_temporal_the_upload_queues_a_workflow_not_a_task(
    Session,
    storage,
    parse_calls,
    monkeypatch,
):
    from app.workflows import client as workflow_client

    started = []

    async def start_parse(document_id, org_id):
        started.append((document_id, org_id))
        return True

    monkeypatch.setattr(settings, "workflow_engine", "temporal")
    monkeypatch.setattr(workflow_client, "start_parse", start_parse)
    created = te.create()
    assert te.upload(created["invite_token"]).status_code == 201
    [doc] = te.rows(Session, VendorDocument)
    assert started == [(doc.id, ORG)]
    assert parse_calls == []  # nothing parsed in the API process


def test_temporal_down_at_upload_leaves_the_document_pending(
    Session,
    storage,
    parse_calls,
    monkeypatch,
):
    from app.workflows import client as workflow_client

    async def down(*_a):
        raise workflow_client.Unavailable("no server")

    monkeypatch.setattr(settings, "workflow_engine", "temporal")
    monkeypatch.setattr(workflow_client, "start_parse", down)
    created = te.create()
    assert te.upload(created["invite_token"]).status_code == 201
    [doc] = te.rows(Session, VendorDocument)
    assert doc.parse_status == "pending" and parse_calls == []


# ── /healthz and /readyz ──────────────────────────────────


def get(path):
    import httpx

    async def go():
        transport = httpx.ASGITransport(app=main_api.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return await c.get(path)

    return run(go())


@pytest.fixture
def checks(monkeypatch):
    state = {"database": True, "temporal": True, "storage": True, "redis": False}

    def probe(name):
        async def check():
            if not state[name]:
                raise OSError(f"{name} down")
            return True

        return check

    for name in state:
        attr = "_bucket" if name == "storage" else f"_{name}"
        monkeypatch.setattr(probes, attr, probe(name))
    monkeypatch.setattr(probes, "_draining", False)
    return state


def test_ready_needs_the_database_not_redis(checks):
    response = get("/readyz")
    assert response.status_code == 200
    assert response.json()["checks"] == {"database": "ok", "redis": "down"}
    checks["database"] = False
    assert get("/readyz").status_code == 503
    assert get("/healthz").status_code == 200  # alive all the same


def test_ready_needs_temporal_and_the_bucket_when_they_are_used(checks, monkeypatch):
    monkeypatch.setattr(settings, "workflow_engine", "temporal")
    monkeypatch.setattr(settings, "document_storage", "s3")
    assert get("/readyz").status_code == 200
    checks["temporal"] = False
    body = get("/readyz").json()
    assert body["status"] == "unready" and body["checks"]["temporal"] == "down"


def test_a_draining_process_is_unready_but_alive(checks):
    probes.start_draining()
    response = get("/readyz")
    assert response.status_code == 503 and response.json()["draining"] is True
    assert get("/healthz").status_code == 200
