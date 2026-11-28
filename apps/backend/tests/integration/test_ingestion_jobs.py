"""Ingestion jobs end to end against the real MySQL: the Celery task (run eagerly, with
eager retries), job and document status, idempotency, and the job endpoints."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from officemates.core.tenancy import system_scope, tenant_scope
from officemates.documents.models import (
    Chunk,
    Document,
    DocumentStatus,
    DocumentVersion,
    IngestionJob,
    IngestionStatus,
)
from officemates.embeddings import EmbeddingConfigError, EmbeddingError
from officemates.identity.models import Membership, Role, Tenant
from officemates.ingestion import pipeline as pipeline_module
from officemates.ingestion.errors import PermanentIngestionError, TransientIngestionError
from officemates.ingestion.jobs import JobNotRetryableError, create_job, retry_job
from officemates.main import create_app
from officemates.storage import (
    StorageNotConfiguredError,
)
from officemates.vectors import (
    VectorIndexConfigError,
    VectorIndexQuotaError,
    VectorIndexUnavailableError,
    VectorRecord,
    tenant_namespace,
)
from officemates.workers import ingest
from officemates.workers.runtime import WorkerRuntime, set_runtime
from tests.fakes import FakeEmbedder, MemoryStore, MemoryVectorIndex
from tests.integration.conftest import DbUrls
from tests.integration.test_auth import API, _settings, csrf, register
from tests.integration.test_tenant_isolation import World, run, with_session
from tests.integration.test_tenant_isolation import world as world  # pytest fixture
from tests.parsing.builders import PdfBuilder

pytestmark = pytest.mark.integration


@dataclass(frozen=True)
class Ids:
    tenant: uuid.UUID
    document: uuid.UUID
    version: uuid.UUID
    job: uuid.UUID


def _new_job(urls: DbUrls, tenant: uuid.UUID, *, document: uuid.UUID | None = None) -> Ids:
    """A document (or a new version of ``document``) with one queued job."""

    async def work(session: AsyncSession) -> Ids:
        doc_id = document
        version_no = 1
        if doc_id is None:
            doc = Document(title="Travel policy")
            session.add(doc)
            await session.flush()
            doc_id = doc.id
        else:
            version_no = 2
        version = DocumentVersion(
            document_id=doc_id,
            version_no=version_no,
            original_filename="travel.pdf",
            storage_key=f"tenant/{tenant}/{uuid.uuid4()}",
            mime_type="application/pdf",
            size_bytes=1024,
            sha256="c" * 64,
        )
        session.add(version)
        await session.flush()
        job = await create_job(session, version)
        return Ids(tenant, doc_id, version.id, job.id)

    with tenant_scope(tenant):
        return run(with_session(urls, work))


def _load(urls: DbUrls, ids: Ids) -> tuple[IngestionJob, Document]:
    async def work(session: AsyncSession) -> tuple[IngestionJob, Document]:
        job = await session.get(IngestionJob, ids.job)
        doc = await session.get(Document, ids.document)
        assert job is not None
        assert doc is not None
        return job, doc

    with tenant_scope(ids.tenant):
        return run(with_session(urls, work, commit=False))


def _execute(urls: DbUrls, ids: Ids, statement: Any) -> None:
    async def work(session: AsyncSession) -> None:
        await session.execute(statement)

    with tenant_scope(ids.tenant):
        run(with_session(urls, work))


class Pipeline:
    """A scripted pipeline: each call pops the next step (None = succeed)."""

    def __init__(self, *script: BaseException | None) -> None:
        self.script = list(script)
        self.versions: list[uuid.UUID] = []

    async def __call__(self, _session: AsyncSession, version: DocumentVersion) -> None:
        self.versions.append(version.id)
        step = self.script.pop(0) if self.script else None
        if step is not None:
            raise step


@pytest.fixture
def worker(migrated_db: DbUrls, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The task's runtime pointed at the test database, with retries scheduled at once."""
    set_runtime(WorkerRuntime(migrated_db.app, pool_size=1))
    monkeypatch.setattr(ingest, "backoff_seconds", lambda _retries: 0)
    yield
    set_runtime(None)


def _use(monkeypatch: pytest.MonkeyPatch, pipeline: Pipeline) -> Pipeline:
    monkeypatch.setattr(pipeline_module, "default_pipeline", pipeline)
    return pipeline


def _task(ids: Ids, *, tenant: uuid.UUID | None = None) -> Any:
    return ingest.process_version.apply(args=[str(tenant or ids.tenant), str(ids.job)])


# ---------------------------------------------------------------- lifecycle ----


@pytest.mark.usefixtures("worker")
def test_success_marks_job_succeeded_and_document_ready(
    migrated_db: DbUrls, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _new_job(migrated_db, world.tenant_a)
    pipeline = _use(monkeypatch, Pipeline(None))

    assert _task(ids).get() == "succeeded"

    job, doc = _load(migrated_db, ids)
    assert pipeline.versions == [ids.version]
    assert job.status == IngestionStatus.SUCCEEDED
    assert job.attempts == 1
    assert job.started_at is not None
    assert job.finished_at is not None
    assert job.error_code is None
    assert doc.status == DocumentStatus.READY


# ------------------------------------------------------ the default pipeline ----
# File storage, the embedding model and Pinecone are in-memory fakes here (tests/fakes.py);
# test_search_index.py runs the same flow against the real Pinecone service.


@dataclass
class Search:
    store: MemoryStore
    embedder: FakeEmbedder
    index: MemoryVectorIndex


@pytest.fixture
def search(monkeypatch: pytest.MonkeyPatch) -> Search:
    fakes = Search(MemoryStore(), FakeEmbedder(), MemoryVectorIndex())
    monkeypatch.setattr(pipeline_module, "get_object_store", lambda: fakes.store)
    monkeypatch.setattr(pipeline_module, "get_embedder", lambda: fakes.embedder)
    monkeypatch.setattr(pipeline_module, "get_vector_index", lambda _dimension: fakes.index)
    monkeypatch.setattr(pipeline_module, "VISIBILITY_POLL_SECONDS", 0.01)
    return fakes


POLICY = PdfBuilder().text(72, 100, "Employees may book economy flights.").build()
NEWER_POLICY = PdfBuilder().text(72, 100, "Business class needs a director's approval.").build()


def _storage_key(urls: DbUrls, ids: Ids) -> str:
    async def work(session: AsyncSession) -> str:
        version = await session.get(DocumentVersion, ids.version)
        assert version is not None
        return version.storage_key

    with tenant_scope(ids.tenant):
        return run(with_session(urls, work, commit=False))


def _stored_job(
    urls: DbUrls,
    search: Search,
    tenant: uuid.UUID,
    *,
    document: uuid.UUID | None = None,
    data: bytes = POLICY,
) -> Ids:
    """A queued job whose version's file is in the (fake) store."""
    ids = _new_job(urls, tenant, document=document)
    search.store.files[_storage_key(urls, ids)] = data
    return ids


def _chunks(urls: DbUrls, ids: Ids) -> list[Chunk]:
    async def work(session: AsyncSession) -> list[Chunk]:
        rows = await session.scalars(
            select(Chunk)
            .where(Chunk.document_version_id == ids.version)
            .order_by(Chunk.chunk_index)
        )
        return list(rows.all())

    with tenant_scope(ids.tenant):
        return run(with_session(urls, work, commit=False))


def _stored_namespace(urls: DbUrls, tenant: uuid.UUID) -> str | None:
    async def work(session: AsyncSession) -> str | None:
        row = await session.get(Tenant, tenant)
        assert row is not None
        return row.pinecone_namespace

    with tenant_scope(tenant):
        return run(with_session(urls, work, commit=False))


def _version_ids(search: Search, ids: Ids) -> list[str]:
    prefix = f"{ids.version}#"
    return [i for i in search.index.ids(tenant_namespace(ids.tenant)) if i.startswith(prefix)]


@pytest.mark.usefixtures("worker")
def test_default_pipeline_indexes_the_chunks_and_marks_the_document_ready(
    migrated_db: DbUrls, world: World, search: Search
) -> None:
    ids = _stored_job(migrated_db, search, world.tenant_a)

    assert _task(ids).get() == "succeeded"

    job, doc = _load(migrated_db, ids)
    assert (job.status, job.attempts, doc.status) == ("succeeded", 1, DocumentStatus.READY)
    chunks = _chunks(migrated_db, ids)
    assert chunks
    assert _version_ids(search, ids) == [c.vector_id for c in chunks]
    assert all(c.embedding_model == FakeEmbedder.model for c in chunks)
    assert _stored_namespace(migrated_db, ids.tenant) == tenant_namespace(ids.tenant)

    record = search.index.namespaces[tenant_namespace(ids.tenant)][chunks[0].vector_id]
    assert record.values == FakeEmbedder.vector(chunks[0].text)
    assert record.metadata == {  # filter fields only: never the chunk text
        "document_id": str(ids.document),
        "document_version_id": str(ids.version),
        "chunk_id": str(chunks[0].id),
        "doc_type": "other",
        "page_start": 1,
    }


@pytest.mark.usefixtures("worker")
def test_one_worker_process_serves_every_tenant(
    migrated_db: DbUrls, world: World, search: Search
) -> None:
    """Regression: the worker's event loop ran every job in the context of the first job
    it ever ran, so the second tenant's job was looked up as the first tenant's (found
    nothing, fail-closed) and silently skipped."""
    first = _stored_job(migrated_db, search, world.tenant_a)
    second = _stored_job(migrated_db, search, world.tenant_b)

    assert _task(first).get() == "succeeded"  # both through the same runtime
    assert _task(second).get() == "succeeded"

    assert _version_ids(search, second) == [c.vector_id for c in _chunks(migrated_db, second)]
    _, doc = _load(migrated_db, second)
    assert doc.status == DocumentStatus.READY


@pytest.mark.usefixtures("worker")
def test_a_new_version_replaces_the_old_versions_vectors(
    migrated_db: DbUrls, world: World, search: Search
) -> None:
    v1 = _stored_job(migrated_db, search, world.tenant_a)
    assert _task(v1).get() == "succeeded"
    v2 = _stored_job(migrated_db, search, world.tenant_a, document=v1.document, data=NEWER_POLICY)

    assert _task(v2).get() == "succeeded"

    assert _version_ids(search, v1) == []  # search never returns the outdated text
    assert _version_ids(search, v2) == [c.vector_id for c in _chunks(migrated_db, v2)]
    _, doc = _load(migrated_db, v2)
    assert doc.status == DocumentStatus.READY


@pytest.mark.usefixtures("worker")
def test_an_older_versions_job_finishing_late_is_superseded(
    migrated_db: DbUrls, world: World, search: Search
) -> None:
    v1 = _stored_job(migrated_db, search, world.tenant_a)
    v2 = _stored_job(migrated_db, search, world.tenant_a, document=v1.document, data=NEWER_POLICY)
    assert _task(v2).get() == "succeeded"

    assert _task(v1).get() == "failed"

    job, doc = _load(migrated_db, v1)
    assert job.error_code == "superseded"
    assert doc.status == DocumentStatus.READY  # the newer version still decides
    assert _version_ids(search, v1) == []


@pytest.mark.usefixtures("worker")
def test_leftover_vectors_from_a_longer_earlier_run_are_removed(
    migrated_db: DbUrls, world: World, search: Search
) -> None:
    ids = _stored_job(migrated_db, search, world.tenant_a)
    leftover = VectorRecord(f"{ids.version}#99", FakeEmbedder.vector("old"), {"doc_type": "x"})
    run(search.index.upsert(tenant_namespace(ids.tenant), [leftover]))

    assert _task(ids).get() == "succeeded"

    assert f"{ids.version}#99" not in _version_ids(search, ids)


@pytest.mark.usefixtures("worker")
def test_waits_until_the_index_shows_the_new_records(
    migrated_db: DbUrls, world: World, search: Search
) -> None:
    search.index.lag = 4  # the first listings come back empty, as before replication
    ids = _stored_job(migrated_db, search, world.tenant_a)

    assert _task(ids).get() == "succeeded"

    job, _ = _load(migrated_db, ids)
    assert job.attempts == 1  # waited, did not fail


@pytest.mark.parametrize(
    ("error", "code", "attempts"),
    [
        (VectorIndexQuotaError("quota"), "search-quota-exceeded", 1),
        (VectorIndexConfigError("bad request"), "search-not-configured", 1),
        (VectorIndexUnavailableError("503"), "temporarily-unavailable", ingest.MAX_RETRIES + 1),
    ],
)
@pytest.mark.usefixtures("worker")
def test_a_failed_write_leaves_no_vectors_behind(
    migrated_db: DbUrls,
    world: World,
    search: Search,
    error: Exception,
    code: str,
    attempts: int,
) -> None:
    search.index.fail_after_upsert = error  # records written, then the call fails
    ids = _stored_job(migrated_db, search, world.tenant_a)

    assert _task(ids).get() == "failed"

    job, doc = _load(migrated_db, ids)
    assert (job.error_code, job.attempts) == (code, attempts)
    assert doc.status == DocumentStatus.FAILED
    assert _version_ids(search, ids) == []  # a half-indexed version is never searchable
    assert _chunks(migrated_db, ids)  # the chunk text stays in MySQL


@pytest.mark.parametrize(
    ("error", "code", "attempts"),
    [
        (VectorIndexConfigError("index missing"), "search-not-configured", 1),
        (VectorIndexQuotaError("quota"), "search-quota-exceeded", 1),
        (VectorIndexUnavailableError("down"), "temporarily-unavailable", ingest.MAX_RETRIES + 1),
        (EmbeddingConfigError("unknown model"), "search-not-configured", 1),
        (EmbeddingError("download failed"), "temporarily-unavailable", ingest.MAX_RETRIES + 1),
    ],
)
@pytest.mark.usefixtures("worker")
def test_index_and_model_problems_are_found_before_any_work(
    migrated_db: DbUrls,
    world: World,
    search: Search,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    code: str,
    attempts: int,
) -> None:
    def broken(*_: object) -> object:
        raise error

    target = "get_embedder" if isinstance(error, EmbeddingError) else "get_vector_index"
    monkeypatch.setattr(pipeline_module, target, broken)
    ids = _stored_job(migrated_db, search, world.tenant_a)

    assert _task(ids).get() == "failed"

    job, _ = _load(migrated_db, ids)
    assert (job.error_code, job.attempts) == (code, attempts)
    assert _chunks(migrated_db, ids) == []  # failed fast: nothing was parsed or stored


@pytest.mark.parametrize(
    ("broken", "code", "attempts"),
    [
        (False, "file-missing", 1),
        (True, "temporarily-unavailable", ingest.MAX_RETRIES + 1),
    ],
)
@pytest.mark.usefixtures("worker")
def test_default_pipeline_storage_failures(
    migrated_db: DbUrls,
    world: World,
    search: Search,
    broken: bool,
    code: str,
    attempts: int,
) -> None:
    search.store.broken = broken
    ids = _new_job(migrated_db, world.tenant_a)  # its file was never stored

    assert _task(ids).get() == "failed"

    job, _ = _load(migrated_db, ids)
    assert (job.error_code, job.attempts) == (code, attempts)  # only unreachable is retried


@pytest.mark.usefixtures("worker", "search")
def test_worker_without_storage_configuration_fails_without_retrying(
    migrated_db: DbUrls, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unconfigured() -> MemoryStore:
        raise StorageNotConfiguredError

    ids = _new_job(migrated_db, world.tenant_a)
    monkeypatch.setattr(pipeline_module, "get_object_store", unconfigured)

    assert _task(ids).get() == "failed"

    job, _ = _load(migrated_db, ids)
    assert (job.error_code, job.attempts) == ("storage-not-configured", 1)


@pytest.mark.usefixtures("worker")
def test_transient_errors_are_retried_then_succeed(
    migrated_db: DbUrls, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _new_job(migrated_db, world.tenant_a)
    _use(monkeypatch, Pipeline(TransientIngestionError(), TimeoutError("embed"), None))

    assert _task(ids).get() == "succeeded"

    job, doc = _load(migrated_db, ids)
    assert job.attempts == 3
    assert job.status == IngestionStatus.SUCCEEDED
    assert job.error_code is None  # the earlier transient errors are cleared
    assert doc.status == DocumentStatus.READY


@pytest.mark.usefixtures("worker")
def test_transient_errors_fail_the_job_once_retries_run_out(
    migrated_db: DbUrls, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _new_job(migrated_db, world.tenant_a)
    attempts = ingest.MAX_RETRIES + 1
    pipeline = _use(monkeypatch, Pipeline(*[TransientIngestionError()] * (attempts + 5)))

    assert _task(ids).get() == "failed"

    job, doc = _load(migrated_db, ids)
    assert len(pipeline.versions) == attempts
    assert job.attempts == attempts
    assert job.status == IngestionStatus.FAILED
    assert job.error_code == "temporarily-unavailable"
    assert doc.status == DocumentStatus.FAILED


@pytest.mark.usefixtures("worker")
def test_permanent_error_fails_at_once(
    migrated_db: DbUrls, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _new_job(migrated_db, world.tenant_a)
    error = PermanentIngestionError("This PDF is encrypted.", code="encrypted-file")
    pipeline = _use(monkeypatch, Pipeline(error))

    assert _task(ids).get() == "failed"

    job, _ = _load(migrated_db, ids)
    assert len(pipeline.versions) == 1
    assert (job.error_code, job.error_detail) == ("encrypted-file", "This PDF is encrypted.")


@pytest.mark.usefixtures("worker")
def test_unexpected_error_is_recorded_without_internals(
    migrated_db: DbUrls, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _new_job(migrated_db, world.tenant_a)
    _use(monkeypatch, Pipeline(KeyError("/srv/secret/path.pdf")))

    assert _task(ids).get() == "failed"

    job, _ = _load(migrated_db, ids)
    assert job.error_code == "internal-error"
    assert job.error_detail is not None
    assert "secret" not in job.error_detail


@pytest.mark.usefixtures("worker")
def test_pipeline_writes_are_rolled_back_when_it_fails(
    migrated_db: DbUrls, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _new_job(migrated_db, world.tenant_a)

    async def half_done(session: AsyncSession, version: DocumentVersion) -> None:
        await session.execute(
            update(DocumentVersion).where(DocumentVersion.id == version.id).values(page_count=9)
        )
        raise PermanentIngestionError("boom", code="boom")

    monkeypatch.setattr(pipeline_module, "default_pipeline", half_done)
    assert _task(ids).get() == "failed"

    async def page_count(session: AsyncSession) -> int | None:
        return await session.scalar(
            select(DocumentVersion.page_count).where(DocumentVersion.id == ids.version)
        )

    with tenant_scope(ids.tenant):
        assert run(with_session(migrated_db, page_count, commit=False)) is None


# ------------------------------------------------------------- idempotency ----


@pytest.mark.usefixtures("worker")
def test_duplicate_delivery_after_success_does_nothing(
    migrated_db: DbUrls, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _new_job(migrated_db, world.tenant_a)
    pipeline = _use(monkeypatch, Pipeline(None, None))
    assert _task(ids).get() == "succeeded"

    assert _task(ids).get() == "skipped"

    job, _ = _load(migrated_db, ids)
    assert len(pipeline.versions) == 1
    assert job.attempts == 1


@pytest.mark.usefixtures("worker")
def test_job_left_running_by_a_dead_worker_is_picked_up_again(
    migrated_db: DbUrls, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _new_job(migrated_db, world.tenant_a)
    _execute(
        migrated_db,
        ids,
        update(IngestionJob)
        .where(IngestionJob.id == ids.job)
        .values(status=IngestionStatus.RUNNING, attempts=1),
    )
    _use(monkeypatch, Pipeline(None))

    assert _task(ids).get() == "succeeded"

    job, _ = _load(migrated_db, ids)
    assert job.attempts == 2


@pytest.mark.usefixtures("worker")
def test_message_for_the_wrong_tenant_touches_nothing(
    migrated_db: DbUrls, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _new_job(migrated_db, world.tenant_a)
    pipeline = _use(monkeypatch, Pipeline(None))

    assert _task(ids, tenant=world.tenant_b).get() == "skipped"

    job, _ = _load(migrated_db, ids)
    assert pipeline.versions == []
    assert (job.status, job.attempts) == (IngestionStatus.QUEUED, 0)


@pytest.mark.usefixtures("worker")
def test_deleted_document_is_not_processed_or_revived(
    migrated_db: DbUrls, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _new_job(migrated_db, world.tenant_a)
    _execute(
        migrated_db,
        ids,
        update(Document).where(Document.id == ids.document).values(status=DocumentStatus.DELETED),
    )
    pipeline = _use(monkeypatch, Pipeline(None))

    assert _task(ids).get() == "skipped"

    job, doc = _load(migrated_db, ids)
    assert pipeline.versions == []
    assert (job.status, job.error_code) == (IngestionStatus.FAILED, "document-deleted")
    assert doc.status == DocumentStatus.DELETED


@pytest.mark.usefixtures("worker")
def test_older_version_finishing_late_keeps_the_newer_status(
    migrated_db: DbUrls, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    v1 = _new_job(migrated_db, world.tenant_a)
    v2 = _new_job(migrated_db, world.tenant_a, document=v1.document)
    _use(monkeypatch, Pipeline(None, PermanentIngestionError("bad", code="bad")))

    assert _task(v2).get() == "succeeded"  # newest version is ready ...
    assert _task(v1).get() == "failed"  # ... then the old one fails

    _, doc = _load(migrated_db, v1)
    assert doc.status == DocumentStatus.READY


# ------------------------------------------------------ creating / retrying ----


def _try(urls: DbUrls, tenant: uuid.UUID, work: Any) -> Any:
    with tenant_scope(tenant):
        return run(with_session(urls, work))


@pytest.mark.usefixtures("worker")
def test_retry_adds_a_new_job_and_only_for_failed_ones(
    migrated_db: DbUrls, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _new_job(migrated_db, world.tenant_a)

    async def retry(session: AsyncSession) -> uuid.UUID:
        return (await retry_job(session, ids.job)).id

    with pytest.raises(JobNotRetryableError):  # still queued
        _try(migrated_db, ids.tenant, retry)

    _use(monkeypatch, Pipeline(PermanentIngestionError("x", code="x")))
    assert _task(ids).get() == "failed"

    new_job = _try(migrated_db, ids.tenant, retry)
    assert new_job != ids.job
    job, doc = _load(migrated_db, Ids(ids.tenant, ids.document, ids.version, new_job))
    assert (job.status, job.attempts, job.celery_task_id is not None) == ("queued", 0, True)
    assert doc.status == DocumentStatus.QUEUED

    with pytest.raises(JobNotRetryableError):  # the version already has a queued job
        _try(migrated_db, ids.tenant, retry)


# ------------------------------------------------------------------- API ----


@pytest.fixture
def client(migrated_db: DbUrls) -> Iterator[TestClient]:
    app = create_app(_settings(migrated_db))
    app.state.dispatched = []
    app.state.dispatch_ingestion = app.state.dispatched.append
    with TestClient(app) as c:
        yield c


def _failed_job_for(urls: DbUrls, tenant: uuid.UUID) -> Ids:
    ids = _new_job(urls, tenant)
    _execute(
        urls,
        ids,
        update(IngestionJob)
        .where(IngestionJob.id == ids.job)
        .values(status=IngestionStatus.FAILED, attempts=1, error_code="x", error_detail="Bad."),
    )
    return ids


def test_job_status_endpoint(migrated_db: DbUrls, client: TestClient) -> None:
    me = register(client)
    ids = _new_job(migrated_db, uuid.UUID(me["tenant"]["id"]))

    resp = client.get(f"{API}/ingestion-jobs/{ids.job}")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["id"] == str(ids.job)
    assert body["document_id"] == str(ids.document)
    assert body["status"] == "queued"
    assert "celery_task_id" not in body


def test_job_of_another_tenant_is_not_found(
    migrated_db: DbUrls, world: World, client: TestClient
) -> None:
    register(client)
    other = _new_job(migrated_db, world.tenant_b)
    assert client.get(f"{API}/ingestion-jobs/{other.job}").status_code == 404
    resp = client.post(f"{API}/ingestion-jobs/{other.job}/retry", headers=csrf(client))
    assert resp.status_code == 404


def test_retry_endpoint_queues_and_dispatches_a_new_job(
    migrated_db: DbUrls, client: TestClient
) -> None:
    me = register(client)
    ids = _failed_job_for(migrated_db, uuid.UUID(me["tenant"]["id"]))

    resp = client.post(f"{API}/ingestion-jobs/{ids.job}/retry", headers=csrf(client))

    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["id"] != str(ids.job)
    assert (body["status"], body["attempts"]) == ("queued", 0)
    dispatched = client.app.state.dispatched  # type: ignore[attr-defined]
    assert [str(j.id) for j in dispatched] == [body["id"]]

    again = client.post(f"{API}/ingestion-jobs/{ids.job}/retry", headers=csrf(client))
    assert again.status_code == 409
    assert again.json()["type"].endswith("/job-not-retryable")


def test_job_endpoints_need_the_editor_role(migrated_db: DbUrls, client: TestClient) -> None:
    me = register(client)
    tenant = uuid.UUID(me["tenant"]["id"])
    ids = _failed_job_for(migrated_db, tenant)

    async def demote(session: AsyncSession) -> None:
        await session.execute(
            update(Membership)
            .where(Membership.user_id == uuid.UUID(me["user"]["id"]))
            .values(role=Role.MEMBER)
        )

    with system_scope("test.demote"):
        run(with_session(migrated_db, demote))

    assert client.get(f"{API}/ingestion-jobs/{ids.job}").status_code == 403
    resp = client.post(f"{API}/ingestion-jobs/{ids.job}/retry", headers=csrf(client))
    assert resp.status_code == 403
