"""Creating documents and versions from validated uploads.

Order of work, so storage and database never disagree for long:

1. Reject a duplicate early: the same bytes (sha256) already belong to a document of this
   organisation that is not deleted → ``DuplicateDocumentError`` (409), nothing stored.
2. End the request's read transaction, so none stays open during the upload.
3. Store the file under ``tenant/{tenant_id}/documents/{document_id}/{version_id}``.
4. In a new transaction: lock the organisation's row, check for a duplicate **again**
   (two identical uploads at the same moment both pass step 1; the lock makes the
   second one see the first), insert the rows and a queued ingestion job, commit.
5. If step 4 fails for any reason, the stored file is deleted again (best effort; a
   leftover object is logged and harmless, because no row points at it).

The caller dispatches the job after this returns, when the rows are committed.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from officemates.core.errors import ConflictError, NotFoundError
from officemates.db.ids import uuid7
from officemates.documents.models import (
    Document,
    DocumentStatus,
    DocumentType,
    DocumentVersion,
    IngestionJob,
)
from officemates.documents.uploads import ValidUpload
from officemates.identity.models import Tenant
from officemates.ingestion.jobs import create_job
from officemates.storage import ObjectStore, StorageUnavailableError, document_key

log = structlog.get_logger(__name__)


class DuplicateDocumentError(ConflictError):
    code = "duplicate-document"
    title = "This file is already in the Knowledge Hub"


class DocumentNotFoundError(NotFoundError):
    code = "document-not-found"
    title = "Document not found"


@dataclass(frozen=True, slots=True)
class CreatedVersion:
    document: Document
    version: DocumentVersion
    job: IngestionJob


InsertFn = Callable[[], Awaitable[CreatedVersion]]  # inserts the rows inside the lock


async def find_duplicate(session: AsyncSession, sha256: str) -> Document | None:
    """A live document of this organisation with a version of exactly these bytes."""
    return await session.scalar(
        select(Document)
        .join(DocumentVersion, DocumentVersion.document_id == Document.id)
        .where(DocumentVersion.sha256 == sha256, Document.status != DocumentStatus.DELETED)
        .order_by(Document.created_at)
        .limit(1)
    )


async def _reject_duplicate(session: AsyncSession, sha256: str) -> None:
    existing = await find_duplicate(session, sha256)
    if existing is not None:
        raise DuplicateDocumentError(
            f'This exact file was already uploaded as "{existing.title}" '
            f"(document {existing.id}). Upload a changed file, or delete the existing one."
        )


async def _discard(store: ObjectStore, key: str) -> None:
    try:
        await store.delete(key)
    except StorageUnavailableError:
        log.warning("storage.orphaned_object", key=key)  # unreferenced; safe to sweep later


async def _store_then_insert(
    session: AsyncSession,
    store: ObjectStore,
    upload: ValidUpload,
    key: str,
    tenant_id: uuid.UUID,
    insert: InsertFn,
) -> CreatedVersion:
    await session.rollback()  # step 2: no transaction is held open during the upload
    await store.put(key, upload.data, content_type=upload.mime_type)
    try:
        await session.get(Tenant, tenant_id, with_for_update=True)  # step 4: serialise
        await _reject_duplicate(session, upload.sha256)
        created = await insert()
        await session.commit()
    except BaseException:
        await session.rollback()
        await _discard(store, key)
        raise
    return created


def _version(upload: ValidUpload, **fields: object) -> DocumentVersion:
    return DocumentVersion(
        original_filename=upload.filename,
        mime_type=upload.mime_type,
        size_bytes=upload.size,
        sha256=upload.sha256,
        page_count=upload.page_count,
        **fields,
    )


async def upload_document(
    session: AsyncSession,
    store: ObjectStore,
    upload: ValidUpload,
    *,
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    title: str,
    doc_type: DocumentType,
    effective_date: date | None,
) -> CreatedVersion:
    await _reject_duplicate(session, upload.sha256)  # step 1
    document_id, version_id = uuid7(), uuid7()
    key = document_key(tenant_id, document_id, version_id)

    async def insert() -> CreatedVersion:
        document = Document(id=document_id, title=title, doc_type=doc_type, created_by=user_id)
        session.add(document)
        await session.flush()
        version = _version(
            upload,
            id=version_id,
            document_id=document_id,
            version_no=1,
            storage_key=key,
            effective_date=effective_date,
            created_by=user_id,
        )
        session.add(version)
        await session.flush()
        return CreatedVersion(document, version, await create_job(session, version))

    return await _store_then_insert(session, store, upload, key, tenant_id, insert)


async def add_version(
    session: AsyncSession,
    store: ObjectStore,
    upload: ValidUpload,
    *,
    document_id: uuid.UUID,
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    effective_date: date | None,
) -> CreatedVersion:
    document = await session.get(Document, document_id)
    if document is None or document.status == DocumentStatus.DELETED:
        raise DocumentNotFoundError
    await _reject_duplicate(session, upload.sha256)
    version_id = uuid7()
    key = document_key(tenant_id, document_id, version_id)

    async def insert() -> CreatedVersion:
        locked = await session.get(Document, document_id, with_for_update=True)
        if locked is None or locked.status == DocumentStatus.DELETED:
            raise DocumentNotFoundError  # deleted while the file was uploading
        latest = await session.scalar(
            select(func.max(DocumentVersion.version_no)).where(
                DocumentVersion.document_id == document_id
            )
        )
        version = _version(
            upload,
            id=version_id,
            document_id=document_id,
            version_no=(latest or 0) + 1,
            storage_key=key,
            effective_date=effective_date,
            created_by=user_id,
        )
        session.add(version)
        await session.flush()
        job = await create_job(session, version)  # also marks the document queued
        return CreatedVersion(locked, version, job)

    return await _store_then_insert(session, store, upload, key, tenant_id, insert)
