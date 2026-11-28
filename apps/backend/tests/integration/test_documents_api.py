"""Document upload end to end: API → validation → SeaweedFS (S3 API) → MySQL → job,
and the ingestion task turning a stored upload into chunks."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from officemates.core.config import Settings
from officemates.core.tenancy import system_scope
from officemates.documents import service
from officemates.documents.models import (
    Chunk,
    Document,
    DocumentStatus,
    DocumentVersion,
    IngestionJob,
)
from officemates.identity.models import Membership, Role
from officemates.ingestion import pipeline as pipeline_module
from officemates.main import create_app
from officemates.storage import ObjectNotFoundError, S3ObjectStore
from officemates.workers import ingest
from officemates.workers.runtime import WorkerRuntime, set_runtime
from tests.fakes import FakeEmbedder, MemoryVectorIndex
from tests.integration.conftest import DbUrls
from tests.integration.test_auth import API, _settings, csrf, db_rows, register
from tests.integration.test_tenant_isolation import run, with_session
from tests.parsing.builders import PdfBuilder

pytestmark = pytest.mark.integration


class RecordingStore:
    """The real store, recording which keys were written."""

    def __init__(self, inner: S3ObjectStore) -> None:
        self.inner = inner
        self.keys: list[str] = []

    async def put(self, key: str, data: bytes, *, content_type: str) -> None:
        self.keys.append(key)
        await self.inner.put(key, data, content_type=content_type)

    async def get(self, key: str) -> bytes:
        return await self.inner.get(key)

    async def delete(self, key: str) -> None:
        await self.inner.delete(key)


def _pdf(text: str) -> bytes:
    return PdfBuilder().text(72, 100, text).build()


def _app(urls: DbUrls, store: Any, **settings: Any) -> TestClient:
    app = create_app(_settings(urls, **settings))
    app.state.object_store = store
    app.state.dispatched = []
    app.state.dispatch_ingestion = app.state.dispatched.append
    return TestClient(app)


@pytest.fixture
def store(s3_store: S3ObjectStore) -> RecordingStore:
    return RecordingStore(s3_store)


@pytest.fixture
def client(migrated_db: DbUrls, store: RecordingStore) -> Iterator[TestClient]:
    with _app(migrated_db, store) as c:
        yield c


def _upload(client: TestClient, name: str, data: bytes, **form: str) -> httpx.Response:
    resp: httpx.Response = client.post(
        f"{API}/documents",
        files={"file": (name, data, "application/octet-stream")},
        data=form,
        headers=csrf(client),
    )
    return resp


def _documents(urls: DbUrls, tenant: str) -> list[Document]:
    return db_rows(urls, select(Document).where(Document.tenant_id == uuid.UUID(tenant)))


# ------------------------------------------------------------------ upload ----


def test_upload_stores_the_file_and_queues_a_job(
    migrated_db: DbUrls, client: TestClient, store: RecordingStore
) -> None:
    me = register(client)
    data = _pdf("Employees may book economy flights.")

    resp = _upload(client, "travel-policy.pdf", data)

    assert resp.status_code == 202, resp.text
    body = resp.json()
    doc, version, job = body["document"], body["version"], body["job"]
    assert (doc["title"], doc["doc_type"], doc["status"]) == ("travel-policy", "other", "queued")
    assert version["version_no"] == 1
    assert version["original_filename"] == "travel-policy.pdf"
    assert (version["mime_type"], version["size_bytes"]) == ("application/pdf", len(data))
    assert version["page_count"] == 1
    assert (job["status"], job["document_version_id"]) == ("queued", version["id"])
    assert [str(j.id) for j in client.app.state.dispatched] == [job["id"]]  # type: ignore[attr-defined]

    version_id = uuid.UUID(version["id"])
    [row] = db_rows(migrated_db, select(DocumentVersion).where(DocumentVersion.id == version_id))
    tenant = me["tenant"]["id"]
    assert row.storage_key == f"tenant/{tenant}/documents/{doc['id']}/{version['id']}"
    assert store.keys == [row.storage_key]
    assert asyncio.run(store.get(row.storage_key)) == data


def test_metadata_and_document_details(client: TestClient) -> None:
    register(client)
    resp = _upload(
        client,
        "tp.md",
        b"# Travel\n\nEconomy only.",
        title="  Travel policy 2026 ",
        doc_type="policy",
        effective_date="2026-01-01",
    )
    assert resp.status_code == 202, resp.text
    doc_id = resp.json()["document"]["id"]

    detail = client.get(f"{API}/documents/{doc_id}").json()

    assert (detail["title"], detail["doc_type"]) == ("Travel policy 2026", "policy")
    [version] = detail["versions"]
    assert (version["effective_date"], version["mime_type"]) == ("2026-01-01", "text/markdown")


# -------------------------------------------------------------- duplicates ----


def test_duplicate_upload_is_rejected_before_storing_anything(
    migrated_db: DbUrls, client: TestClient, store: RecordingStore
) -> None:
    me = register(client)
    data = _pdf("Leave policy text.")
    assert _upload(client, "leave.pdf", data, title="Leave policy").status_code == 202

    again = _upload(client, "leave-copy.pdf", data)

    assert again.status_code == 409
    problem = again.json()
    assert problem["type"].endswith("/duplicate-document")
    assert '"Leave policy"' in problem["detail"]
    assert len(store.keys) == 1  # the copy was never stored
    assert len(_documents(migrated_db, me["tenant"]["id"])) == 1


def test_duplicate_check_is_per_organisation_and_ignores_deleted_documents(
    migrated_db: DbUrls, client: TestClient
) -> None:
    data = _pdf("Expense policy text.")
    register(client, org="Acme")
    first = _upload(client, "expenses.pdf", data).json()["document"]["id"]

    register(client, org="Globex")  # now signed in to another organisation
    assert _upload(client, "expenses.pdf", data).status_code == 202

    async def soft_delete(session: AsyncSession) -> None:
        await session.execute(
            update(Document)
            .where(Document.id == uuid.UUID(first))
            .values(status=DocumentStatus.DELETED)
        )

    with system_scope("test.delete"):
        run(with_session(migrated_db, soft_delete))
    register(client, org="Acme again")
    assert _upload(client, "expenses.pdf", data).status_code == 202


# -------------------------------------------------------------- rejections ----


@pytest.mark.parametrize(
    ("name", "data", "status", "code"),
    [
        ("invoice.pdf", b"MZ\x90\x00" + b"\x00" * 64, 422, "executable-file"),
        ("page.html", b"<html></html>", 415, "unsupported-file-type"),
        ("policy.pdf", b"Not really a PDF.", 422, "file-type-mismatch"),
        ("empty.txt", b"", 422, "empty-file"),
    ],
)
def test_rejected_uploads_store_nothing(
    migrated_db: DbUrls,
    client: TestClient,
    store: RecordingStore,
    name: str,
    data: bytes,
    status: int,
    code: str,
) -> None:
    me = register(client)

    resp = _upload(client, name, data)

    assert resp.status_code == status, resp.text
    assert resp.json()["type"].endswith(f"/{code}")
    assert store.keys == []
    assert _documents(migrated_db, me["tenant"]["id"]) == []


def test_oversized_upload_is_refused_before_parsing(
    migrated_db: DbUrls, store: RecordingStore
) -> None:
    with _app(migrated_db, store, max_upload_bytes=1024) as small:
        register(small)
        resp = _upload(small, "big.txt", b"x" * 200_000)

    assert resp.status_code == 413
    assert resp.json()["type"].endswith("/file-too-large")
    assert "request_id" in resp.json()
    assert store.keys == []


def test_members_can_read_but_not_upload(migrated_db: DbUrls, client: TestClient) -> None:
    me = register(client)
    doc_id = _upload(client, "a.txt", b"Hello there.").json()["document"]["id"]

    async def demote(session: AsyncSession) -> None:
        await session.execute(
            update(Membership)
            .where(Membership.user_id == uuid.UUID(me["user"]["id"]))
            .values(role=Role.MEMBER)
        )

    with system_scope("test.demote"):
        run(with_session(migrated_db, demote))

    assert _upload(client, "b.txt", b"Another file.").status_code == 403
    assert client.get(f"{API}/documents/{doc_id}").status_code == 200


# ---------------------------------------------------------------- versions ----


def _upload_version(client: TestClient, doc_id: str, name: str, data: bytes) -> httpx.Response:
    resp: httpx.Response = client.post(
        f"{API}/documents/{doc_id}/versions",
        files={"file": (name, data, "application/pdf")},
        headers=csrf(client),
    )
    return resp


def test_new_versions(client: TestClient) -> None:
    register(client)
    v1 = _pdf("Hotel cap is 180.")
    doc_id = _upload(client, "hotels.pdf", v1).json()["document"]["id"]

    resp = _upload_version(client, doc_id, "hotels-2026.pdf", _pdf("Hotel cap is 200."))

    assert resp.status_code == 202, resp.text
    assert resp.json()["version"]["version_no"] == 2
    detail = client.get(f"{API}/documents/{doc_id}").json()
    assert [v["version_no"] for v in detail["versions"]] == [2, 1]
    assert detail["status"] == "queued"

    assert _upload_version(client, doc_id, "again.pdf", v1).status_code == 409
    assert _upload_version(client, str(uuid.uuid4()), "x.pdf", _pdf("x")).status_code == 404


def test_another_organisation_cannot_see_or_version_a_document(
    client: TestClient, store: RecordingStore
) -> None:
    register(client, org="Acme")
    doc_id = _upload(client, "a.pdf", _pdf("Acme only.")).json()["document"]["id"]
    register(client, org="Globex")

    assert client.get(f"{API}/documents/{doc_id}").status_code == 404
    assert _upload_version(client, doc_id, "b.pdf", _pdf("Globex text.")).status_code == 404
    assert len(store.keys) == 1  # nothing stored for the refused version


# --------------------------------------------------------- storage failures ----


def test_storage_down_returns_503_and_creates_nothing(migrated_db: DbUrls) -> None:
    down = S3ObjectStore.from_settings(
        Settings(_env_file=None, s3_bucket="b", s3_endpoint_url="http://127.0.0.1:9")
    )
    with _app(migrated_db, down) as c:
        me = register(c)
        resp = _upload(c, "a.txt", b"Hello.")

    assert resp.status_code == 503
    assert resp.json()["type"].endswith("/storage-unavailable")
    assert _documents(migrated_db, me["tenant"]["id"]) == []


def test_stored_file_is_removed_when_the_rows_cannot_be_saved(
    migrated_db: DbUrls, client: TestClient, store: RecordingStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_: object, **__: object) -> None:
        raise RuntimeError("database fell over")

    monkeypatch.setattr(service, "create_job", broken)
    me = register(client)

    resp = _upload(client, "a.txt", b"Hello.")

    assert resp.status_code == 500
    [key] = store.keys
    with pytest.raises(ObjectNotFoundError):
        asyncio.run(store.get(key))
    assert _documents(migrated_db, me["tenant"]["id"]) == []


# -------------------------------------------------- upload → ingestion task ----


def test_uploaded_file_is_chunked_indexed_and_ready(
    migrated_db: DbUrls,
    client: TestClient,
    s3_store: S3ObjectStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real storage and MySQL; in-memory embedder and index (test_search_index.py runs
    the same flow against the real Pinecone service)."""
    me = register(client)
    markdown = b"# Travel\n\nEconomy for short trips.\n\n## Hotels\n\nStay within the cap.\n"
    body = _upload(client, "travel.md", markdown).json()

    index = MemoryVectorIndex()
    monkeypatch.setattr(pipeline_module, "get_object_store", lambda: s3_store)
    monkeypatch.setattr(pipeline_module, "get_embedder", FakeEmbedder)
    monkeypatch.setattr(pipeline_module, "get_vector_index", lambda _dimension: index)
    set_runtime(WorkerRuntime(migrated_db.app, pool_size=1))
    try:
        result = ingest.process_version.apply(args=[me["tenant"]["id"], body["job"]["id"]])
    finally:
        set_runtime(None)

    assert result.get() == "succeeded"
    job_id = uuid.UUID(body["job"]["id"])
    [job] = db_rows(migrated_db, select(IngestionJob).where(IngestionJob.id == job_id))
    assert (job.status, job.error_code) == ("succeeded", None)
    chunks = db_rows(
        migrated_db,
        select(Chunk).where(Chunk.document_version_id == uuid.UUID(body["version"]["id"])),
    )
    # A small document: the tiny "Hotels" section merges with its parent into one chunk.
    assert [(c.chunk_index, c.section_path) for c in chunks] == [(0, ["Travel"])]
    assert chunks[0].text == (
        "# Travel\n\nEconomy for short trips.\n\n## Hotels\n\nStay within the cap."
    )
    assert index.ids(f"t_{me['tenant']['id']}") == [chunks[0].vector_id]
    assert chunks[0].embedding_model == FakeEmbedder.model
    detail = client.get(f"{API}/documents/{body['document']['id']}").json()
    assert detail["status"] == "ready"
