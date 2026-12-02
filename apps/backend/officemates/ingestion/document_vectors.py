"""Keeping a document's vectors in step after it was indexed (ADR 003).

* ``purge_document_vectors``: a deleted document's vectors, every version, removed by id
  prefix. Search already ignores deleted documents (it checks MySQL); this frees the
  index and stops the vectors lingering. Refuses to touch a document that is not deleted.
* ``sync_document_metadata``: after an edit that changes filter fields (``doc_type``),
  rewrite the metadata of the searchable version's vectors so filters stay correct.

Both run in the worker, inside the document's tenant scope, and are idempotent.
"""

from __future__ import annotations

import uuid

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from officemates.documents.models import Chunk, Document, DocumentStatus, DocumentVersion
from officemates.identity.models import Tenant
from officemates.vectors import VectorIndex, chunk_metadata, version_prefix

log = structlog.get_logger(__name__)


async def _namespace(session: AsyncSession, tenant_id: uuid.UUID) -> str | None:
    tenant = await session.get(Tenant, tenant_id)
    return tenant.pinecone_namespace if tenant else None


async def purge_document_vectors(
    factory: async_sessionmaker[AsyncSession], document_id: uuid.UUID, *, index: VectorIndex
) -> int:
    async with factory() as session:
        document = await session.get(Document, document_id)
        if document is None:
            return 0
        if document.status != DocumentStatus.DELETED:
            log.warning(
                "vectors.purge_refused", document_id=str(document_id), status=document.status
            )
            return 0
        namespace = await _namespace(session, document.tenant_id)
        versions = list(
            await session.scalars(
                select(DocumentVersion.id).where(DocumentVersion.document_id == document_id)
            )
        )
    if namespace is None:  # never indexed anything
        return 0
    removed = 0
    for version_id in versions:
        removed += await index.delete_prefix(namespace, version_prefix(version_id))
    log.info("vectors.purged", document_id=str(document_id), vectors=removed)
    return removed


async def sync_document_metadata(
    factory: async_sessionmaker[AsyncSession], document_id: uuid.UUID, *, index: VectorIndex
) -> int:
    async with factory() as session:
        document = await session.get(Document, document_id)
        if document is None or document.status == DocumentStatus.DELETED:
            return 0
        namespace = await _namespace(session, document.tenant_id)
        latest = await session.scalar(
            select(func.max(DocumentVersion.version_no)).where(
                DocumentVersion.document_id == document_id,
                DocumentVersion.indexed_at.is_not(None),
            )
        )
        if namespace is None or latest is None:
            return 0
        version = await session.scalar(
            select(DocumentVersion).where(
                DocumentVersion.document_id == document_id, DocumentVersion.version_no == latest
            )
        )
        if version is None:  # deleted meanwhile
            return 0
        chunks = list(
            await session.scalars(select(Chunk).where(Chunk.document_version_id == version.id))
        )
        updates = [
            (
                chunk.vector_id,
                chunk_metadata(
                    document_id=document.id,
                    document_version_id=version.id,
                    chunk_id=chunk.id,
                    doc_type=document.doc_type,
                    effective_date=version.effective_date,
                    page_start=chunk.page_start,
                ),
            )
            for chunk in chunks
        ]
    for record_id, metadata in updates:
        await index.update_metadata(namespace, record_id, metadata)
    log.info("vectors.metadata_synced", document_id=str(document_id), vectors=len(updates))
    return len(updates)
