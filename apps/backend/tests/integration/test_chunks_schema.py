"""Chunk and ingestion-job tables against the real MySQL: what the database itself enforces.

Cross-tenant read/update/delete is covered by the generated tests in
test_tenant_isolation.py; this file checks the constraints that hold even without the ORM
guards (system scope skips them).
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from officemates.core.tenancy import tenant_scope
from officemates.documents.models import (
    Chunk,
    Document,
    IngestionJob,
    IngestionStatus,
    vector_id,
)
from tests.integration.conftest import DbUrls
from tests.integration.test_documents_schema import _document, _insert, _version
from tests.integration.test_tenant_isolation import World, run, with_session
from tests.integration.test_tenant_isolation import world as world  # pytest fixture

pytestmark = pytest.mark.integration


def _stored_version(urls: DbUrls, tenant: uuid.UUID) -> uuid.UUID:
    """A document with one stored version; returns the version id."""
    version = _version(tenant, _document(urls, tenant))
    version.id = uuid.uuid4()
    _insert(urls, version)
    return version.id


def _chunk(tenant: uuid.UUID, version: uuid.UUID, index: int = 0, **overrides: Any) -> Chunk:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "tenant_id": tenant,
        "document_version_id": version,
        "chunk_index": index,
        "text": "Employees may book economy flights.",
        "token_count": 6,
        "content_hash": "b" * 64,
        "vector_id": vector_id(version, index),
    }
    values.update(overrides)
    return Chunk(**values)


def test_vector_id_format() -> None:
    version = uuid.UUID("12345678-1234-5678-1234-567812345678")
    assert vector_id(version, 7) == "12345678-1234-5678-1234-567812345678#7"
    assert len(vector_id(version, 10**9)) <= 64  # fits the column


def test_new_chunk_defaults(migrated_db: DbUrls, world: World) -> None:
    version = _stored_version(migrated_db, world.tenant_a)
    chunk = _chunk(world.tenant_a, version, section_path=["Travel", "Flights"], page_start=2)
    _insert(migrated_db, chunk)

    async def work(session: AsyncSession) -> Chunk:
        return (await session.scalars(select(Chunk).where(Chunk.id == chunk.id))).one()

    with tenant_scope(world.tenant_a):
        loaded = run(with_session(migrated_db, work, commit=False))
    assert loaded.section_path == ["Travel", "Flights"]
    assert loaded.embedding_model is None
    assert loaded.page_end is None


def test_large_chunk_text_round_trips(migrated_db: DbUrls, world: World) -> None:
    version = _stored_version(migrated_db, world.tenant_a)
    big = "é" * 100_000  # well past TEXT's 64 KB, and multi-byte
    chunk = _chunk(world.tenant_a, version, text=big)
    _insert(migrated_db, chunk)

    async def work(session: AsyncSession) -> str:
        return (await session.scalars(select(Chunk.text).where(Chunk.id == chunk.id))).one()

    with tenant_scope(world.tenant_a):
        assert run(with_session(migrated_db, work, commit=False)) == big


def test_chunk_cannot_point_at_another_tenants_version(migrated_db: DbUrls, world: World) -> None:
    a_version = _stored_version(migrated_db, world.tenant_a)
    with pytest.raises(IntegrityError, match="fk_chunks_tenant_id_document_version_id"):
        _insert(migrated_db, _chunk(world.tenant_b, a_version))


def test_job_cannot_point_at_another_tenants_version(migrated_db: DbUrls, world: World) -> None:
    a_version = _stored_version(migrated_db, world.tenant_a)
    with pytest.raises(IntegrityError, match="fk_ingestion_jobs_tenant_id_document_version_id"):
        _insert(migrated_db, IngestionJob(tenant_id=world.tenant_b, document_version_id=a_version))


def test_chunk_index_is_unique_per_version(migrated_db: DbUrls, world: World) -> None:
    version = _stored_version(migrated_db, world.tenant_a)
    _insert(migrated_db, _chunk(world.tenant_a, version, 0))
    with pytest.raises(IntegrityError, match="chunk_index"):
        _insert(migrated_db, _chunk(world.tenant_a, version, 0, vector_id="other#0"))


def test_vector_ids_are_unique(migrated_db: DbUrls, world: World) -> None:
    version = _stored_version(migrated_db, world.tenant_a)
    _insert(migrated_db, _chunk(world.tenant_a, version, 0))
    with pytest.raises(IntegrityError, match="vector_id"):
        _insert(migrated_db, _chunk(world.tenant_a, version, 1, vector_id=vector_id(version, 0)))


@pytest.mark.parametrize(
    "bad",
    [
        {"model": "chunk", "chunk_index": -1},
        {"model": "chunk", "token_count": -1},
        {"model": "chunk", "page_start": 0},
        {"model": "chunk", "page_start": 5, "page_end": 4},
        {"model": "chunk", "page_end": 3},  # an end page with no start page
        {"model": "job", "status": "stuck"},
        {"model": "job", "attempts": -1},
    ],
    ids=[
        "chunk_index",
        "token_count",
        "page_start",
        "page_end_before_start",
        "page_end_without_start",
        "job_status",
        "job_attempts",
    ],
)
def test_check_constraints(migrated_db: DbUrls, world: World, bad: dict[str, Any]) -> None:
    version = _stored_version(migrated_db, world.tenant_a)
    values = {k: v for k, v in bad.items() if k != "model"}
    if bad["model"] == "chunk":
        row: Any = _chunk(world.tenant_a, version, **values)
    else:
        row = IngestionJob(tenant_id=world.tenant_a, document_version_id=version, **values)
    with pytest.raises(DBAPIError, match="ck_"):
        _insert(migrated_db, row)


def test_new_job_defaults(migrated_db: DbUrls, world: World) -> None:
    version = _stored_version(migrated_db, world.tenant_a)
    job = IngestionJob(id=uuid.uuid4(), tenant_id=world.tenant_a, document_version_id=version)
    _insert(migrated_db, job)

    async def work(session: AsyncSession) -> IngestionJob:
        return (await session.scalars(select(IngestionJob).where(IngestionJob.id == job.id))).one()

    with tenant_scope(world.tenant_a):
        loaded = run(with_session(migrated_db, work, commit=False))
    assert loaded.status == IngestionStatus.QUEUED
    assert loaded.attempts == 0
    assert loaded.started_at is None
    assert loaded.error_detail is None


def test_deleting_a_document_removes_its_chunks_and_jobs(migrated_db: DbUrls, world: World) -> None:
    doc = _document(migrated_db, world.tenant_a)
    version = _version(world.tenant_a, doc)
    version.id = uuid.uuid4()
    _insert(migrated_db, version)
    _insert(
        migrated_db,
        _chunk(world.tenant_a, version.id, 0),
        _chunk(world.tenant_a, version.id, 1),
        IngestionJob(tenant_id=world.tenant_a, document_version_id=version.id),
    )

    async def purge(session: AsyncSession) -> None:
        await session.execute(delete(Document).where(Document.id == doc))

    async def remaining(session: AsyncSession) -> int:
        chunks = await session.scalars(
            select(Chunk.id).where(Chunk.document_version_id == version.id)
        )
        jobs = await session.scalars(
            select(IngestionJob.id).where(IngestionJob.document_version_id == version.id)
        )
        return len(list(chunks)) + len(list(jobs))

    with tenant_scope(world.tenant_a):
        run(with_session(migrated_db, purge))
        assert run(with_session(migrated_db, remaining, commit=False)) == 0
