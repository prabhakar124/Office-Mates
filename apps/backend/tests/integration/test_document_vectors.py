"""Vector upkeep after indexing: purge on delete, metadata sync on edit, and a delete that
lands while the document is being indexed. MySQL with in-memory fakes (tests/fakes.py)."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from officemates.core.tenancy import tenant_scope
from officemates.db.session import create_engine, create_session_factory
from officemates.documents.models import Document, DocumentStatus, DocumentVersion
from officemates.ingestion.document_vectors import purge_document_vectors, sync_document_metadata
from officemates.vectors import tenant_namespace
from tests.integration.conftest import DbUrls
from tests.integration.test_ingestion_jobs import (
    NEWER_POLICY,
    Ids,
    Search,
    _chunks,
    _execute,
    _load,
    _stored_job,
    _task,
)
from tests.integration.test_ingestion_jobs import search as search  # pytest fixture
from tests.integration.test_ingestion_jobs import worker as worker  # pytest fixture
from tests.integration.test_tenant_isolation import World, run
from tests.integration.test_tenant_isolation import world as world  # pytest fixture

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("worker")]


def _set_status(urls: DbUrls, ids: Ids, status: DocumentStatus) -> None:
    _execute(urls, ids, update(Document).where(Document.id == ids.document).values(status=status))


Upkeep = Callable[..., Awaitable[int]]


def _upkeep(
    urls: DbUrls, search: Search, tenant: uuid.UUID, work: Upkeep, document: uuid.UUID
) -> int:
    async def go() -> int:
        engine = create_engine(urls.app, pool_size=1, max_overflow=0)
        try:
            return await work(create_session_factory(engine), document, index=search.index)
        finally:
            await engine.dispose()

    with tenant_scope(tenant):
        return run(go())


def _ids(search: Search, ids: Ids) -> list[str]:
    return search.index.ids(tenant_namespace(ids.tenant))


def test_purge_removes_every_versions_vectors_of_a_deleted_document(
    migrated_db: DbUrls, world: World, search: Search
) -> None:
    v1 = _stored_job(migrated_db, search, world.tenant_a)
    assert _task(v1).get() == "succeeded"
    v2 = _stored_job(migrated_db, search, world.tenant_a, document=v1.document, data=NEWER_POLICY)
    assert _task(v2).get() == "succeeded"
    other = _stored_job(migrated_db, search, world.tenant_a)
    assert _task(other).get() == "succeeded"
    # Simulate a lingering v1 vector, as if Pinecone had not caught up yet.
    [old] = _chunks(migrated_db, v1)
    search.index.namespaces[tenant_namespace(world.tenant_a)][old.vector_id] = (
        search.index.namespaces[tenant_namespace(world.tenant_a)][
            _chunks(migrated_db, v2)[0].vector_id
        ]
    )

    assert (
        _upkeep(migrated_db, search, world.tenant_a, purge_document_vectors, v1.document) == 0
    )  # live
    _set_status(migrated_db, v1, DocumentStatus.DELETED)
    removed = _upkeep(migrated_db, search, world.tenant_a, purge_document_vectors, v1.document)

    assert removed == 2  # v2's vector and the lingering v1 one
    remaining = _ids(search, v1)
    assert not any(i.startswith((f"{v1.version}#", f"{v2.version}#")) for i in remaining)
    assert remaining == [c.vector_id for c in _chunks(migrated_db, other)]  # untouched


def test_metadata_sync_rewrites_the_searchable_versions_filters(
    migrated_db: DbUrls, world: World, search: Search
) -> None:
    ids = _stored_job(migrated_db, search, world.tenant_a)
    assert _task(ids).get() == "succeeded"
    _execute(
        migrated_db, ids, update(Document).where(Document.id == ids.document).values(doc_type="sop")
    )

    synced = _upkeep(migrated_db, search, world.tenant_a, sync_document_metadata, ids.document)

    [chunk] = _chunks(migrated_db, ids)
    record = search.index.namespaces[tenant_namespace(world.tenant_a)][chunk.vector_id]
    assert synced == 1
    assert record.metadata["doc_type"] == "sop"
    assert record.metadata["chunk_id"] == str(chunk.id)  # the other fields are kept


def test_a_delete_during_indexing_leaves_no_vectors(
    migrated_db: DbUrls, world: World, search: Search
) -> None:
    ids = _stored_job(migrated_db, search, world.tenant_a)

    async def delete_now() -> None:  # runs inside the job, right after the upsert
        engine = create_engine(migrated_db.app, pool_size=1, max_overflow=0)
        try:
            async with create_session_factory(engine)() as session:
                session_: AsyncSession = session
                await session_.execute(
                    update(Document)
                    .where(Document.id == ids.document)
                    .values(status=DocumentStatus.DELETED)
                )
                await session_.commit()
        finally:
            await engine.dispose()

    search.index.after_upsert = delete_now

    assert _task(ids).get() == "failed"

    job, doc = _load(migrated_db, ids)
    assert job.error_code == "superseded"
    assert "deleted" in (job.error_detail or "")
    assert doc.status == DocumentStatus.DELETED
    assert not any(i.startswith(f"{ids.version}#") for i in _ids(search, ids))


def test_a_new_version_uploaded_during_indexing_supersedes_this_one(
    migrated_db: DbUrls, world: World, search: Search
) -> None:
    """Regression: the check ran inside the job's read snapshot and could not see it."""
    ids = _stored_job(migrated_db, search, world.tenant_a)

    async def upload_v2_now() -> None:  # runs inside the job, right after the upsert
        engine = create_engine(migrated_db.app, pool_size=1, max_overflow=0)
        try:
            async with create_session_factory(engine)() as session:
                session.add(
                    DocumentVersion(
                        document_id=ids.document,
                        version_no=2,
                        original_filename="v2.pdf",
                        storage_key=f"tenant/{ids.tenant}/{uuid.uuid4()}",
                        mime_type="application/pdf",
                        size_bytes=1,
                        sha256="f" * 64,
                    )
                )
                await session.commit()
        finally:
            await engine.dispose()

    search.index.after_upsert = upload_v2_now

    assert _task(ids).get() == "failed"

    job, _ = _load(migrated_db, ids)
    assert job.error_code == "superseded"
    assert not any(i.startswith(f"{ids.version}#") for i in _ids(search, ids))
