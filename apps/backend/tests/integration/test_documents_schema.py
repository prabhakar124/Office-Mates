"""Document tables against the real MySQL: the constraints the database itself enforces.

Cross-tenant read/update/delete for both tables is covered by the generated tests in
test_tenant_isolation.py; this file checks what holds even without the ORM guards.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from officemates.core.tenancy import system_scope, tenant_scope
from officemates.documents.models import Document, DocumentStatus, DocumentVersion
from tests.integration.conftest import DbUrls
from tests.integration.test_tenant_isolation import World, run, with_session
from tests.integration.test_tenant_isolation import world as world  # pytest fixture

pytestmark = pytest.mark.integration


def _version(tenant: uuid.UUID, document: uuid.UUID, **overrides: Any) -> DocumentVersion:
    values: dict[str, Any] = {
        "tenant_id": tenant,
        "document_id": document,
        "version_no": 1,
        "original_filename": "handbook.pdf",
        "storage_key": f"tenant/{tenant}/{uuid.uuid4()}",
        "mime_type": "application/pdf",
        "size_bytes": 2048,
        "sha256": "a" * 64,
    }
    values.update(overrides)
    return DocumentVersion(**values)


def _document(urls: DbUrls, tenant: uuid.UUID) -> uuid.UUID:
    async def work(session: AsyncSession) -> uuid.UUID:
        doc = Document(title="Handbook")
        session.add(doc)
        await session.flush()
        return doc.id

    with tenant_scope(tenant):
        return run(with_session(urls, work))


def _insert(urls: DbUrls, *rows: Any) -> None:
    async def work(session: AsyncSession) -> None:
        session.add_all(rows)
        await session.flush()

    # System scope skips the ORM tenant checks, so only the database stands in the way.
    with system_scope("test.constraints"):
        run(with_session(urls, work))


def test_new_document_defaults(migrated_db: DbUrls, world: World) -> None:
    doc_id = _document(migrated_db, world.tenant_a)

    async def work(session: AsyncSession) -> Document | None:
        return await session.get(Document, doc_id)

    with tenant_scope(world.tenant_a):
        doc = run(with_session(migrated_db, work, commit=False))
    assert doc is not None
    assert doc.tenant_id == world.tenant_a
    assert doc.status == DocumentStatus.QUEUED
    assert doc.doc_type == "other"


def test_version_cannot_point_at_another_tenants_document(
    migrated_db: DbUrls, world: World
) -> None:
    a_document = _document(migrated_db, world.tenant_a)
    with pytest.raises(IntegrityError, match="fk_document_versions_tenant_id_document_id"):
        _insert(migrated_db, _version(world.tenant_b, a_document))


def test_version_numbers_are_unique_per_document(migrated_db: DbUrls, world: World) -> None:
    doc = _document(migrated_db, world.tenant_a)
    _insert(migrated_db, _version(world.tenant_a, doc, version_no=1))
    _insert(migrated_db, _version(world.tenant_a, doc, version_no=2))
    with pytest.raises(IntegrityError, match="version_no"):
        _insert(migrated_db, _version(world.tenant_a, doc, version_no=2))


def test_storage_keys_are_unique(migrated_db: DbUrls, world: World) -> None:
    key = f"tenant/{world.tenant_a}/{uuid.uuid4()}"
    _insert(
        migrated_db,
        _version(world.tenant_a, _document(migrated_db, world.tenant_a), storage_key=key),
    )
    with pytest.raises(IntegrityError, match="storage_key"):
        _insert(
            migrated_db,
            _version(world.tenant_a, _document(migrated_db, world.tenant_a), storage_key=key),
        )


@pytest.mark.parametrize(
    "bad",
    [
        {"model": "document", "status": "archived"},
        {"model": "document", "doc_type": "memo"},
        {"model": "version", "version_no": 0},
        {"model": "version", "size_bytes": -1},
    ],
    ids=["status", "doc_type", "version_no", "size_bytes"],
)
def test_check_constraints(migrated_db: DbUrls, world: World, bad: dict[str, Any]) -> None:
    values = {k: v for k, v in bad.items() if k != "model"}
    if bad["model"] == "document":
        row: Any = Document(tenant_id=world.tenant_a, title="X", **values)
    else:
        row = _version(world.tenant_a, _document(migrated_db, world.tenant_a), **values)
    with pytest.raises(DBAPIError, match="ck_"):
        _insert(migrated_db, row)


def test_deleting_a_document_removes_its_versions(migrated_db: DbUrls, world: World) -> None:
    doc = _document(migrated_db, world.tenant_a)
    _insert(migrated_db, _version(world.tenant_a, doc))

    async def purge(session: AsyncSession) -> None:
        await session.execute(delete(Document).where(Document.id == doc))

    async def remaining(session: AsyncSession) -> list[uuid.UUID]:
        rows = await session.scalars(
            select(DocumentVersion.id).where(DocumentVersion.document_id == doc)
        )
        return list(rows)

    with tenant_scope(world.tenant_a):
        run(with_session(migrated_db, purge))
        assert run(with_session(migrated_db, remaining, commit=False)) == []
