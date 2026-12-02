"""The work an ingestion job does for one document version (BLUEPRINT §6.1).

A pipeline is any async callable ``(session, version) -> None``. It runs inside the job's
tenant scope and must be **idempotent**: a job can run more than once (a retry, or a
redelivery after a worker died mid-task), so every step tolerates finding its own
earlier output. Chunks are keyed by ``(document_version_id, chunk_index)`` and vectors by
``{document_version_id}#{chunk_index}`` for exactly this reason: re-running replaces rows
and vectors rather than adding duplicates.

Raise ``TransientIngestionError`` for failures worth retrying and
``PermanentIngestionError`` for the rest; anything else is treated as a bug and fails the
job with a generic message.

The default pipeline, ``ingest_stored_file``:

1. Refuses a version that a newer one has replaced (``superseded``): only the latest
   version of a document is searchable.
2. Loads the embedding model and opens the Pinecone index *before* any work, so a
   misconfiguration fails fast.
3. Downloads the file, parses and chunks it, with chunk sizes measured by the model's own
   tokenizer, and stores the chunks. MySQL first: it is the source of truth (ADR 003).
4. Embeds the chunks and upserts their vectors into the tenant's namespace, deletes any
   leftover vectors of this version from an earlier, longer run, and waits until Pinecone
   (eventually consistent) shows exactly this version's records.
5. Records the model on each chunk and marks the version indexed (``indexed_at``), which
   makes it the version search serves; only then removes the vectors of the document's
   older versions, so search never returns outdated text and never has a gap.

Returning normally lets the job succeed and the document become ``ready``. If anything
fails while indexing, this version's vectors are deleted again (best effort), so a
half-indexed version is never searchable.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

import structlog
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from officemates.chunking import ChunkingConfig
from officemates.core.config import get_settings
from officemates.db.types import utcnow
from officemates.documents.models import Chunk, Document, DocumentStatus, DocumentVersion
from officemates.embeddings import Embedder, EmbeddingConfigError, EmbeddingError, get_embedder
from officemates.identity.models import Tenant
from officemates.ingestion.content import store_content
from officemates.ingestion.errors import (
    IngestionError,
    PermanentIngestionError,
    SearchNotConfiguredError,
    SearchQuotaExceededError,
    StoredFileMissingError,
    SupersededVersionError,
    TransientIngestionError,
)
from officemates.storage import (
    ObjectNotFoundError,
    StorageNotConfiguredError,
    StorageUnavailableError,
    get_object_store,
)
from officemates.vectors import (
    VectorIndex,
    VectorIndexConfigError,
    VectorIndexError,
    VectorIndexQuotaError,
    VectorRecord,
    chunk_metadata,
    get_vector_index,
    tenant_namespace,
    version_prefix,
)

log = structlog.get_logger(__name__)

Pipeline = Callable[[AsyncSession, DocumentVersion], Awaitable[None]]

VISIBILITY_TIMEOUT_SECONDS = 60.0  # serverless writes normally show within seconds
VISIBILITY_POLL_SECONDS = 1.0

SEARCH_UNAVAILABLE = "The search service was unavailable. Retrying automatically."
MODEL_UNAVAILABLE = "The embedding model could not be loaded. Retrying automatically."


async def ingest_stored_file(session: AsyncSession, version: DocumentVersion) -> None:
    if await _newer_version_exists(session, version):
        raise SupersededVersionError
    embedder = _load_embedder()
    index = _open_index(embedder.dimension)
    data = await _download(version)

    config = ChunkingConfig(count_tokens=embedder.count_tokens).for_model(embedder.max_input_tokens)
    await store_content(
        session, version, data, config=config, max_pages=get_settings().max_document_pages
    )
    namespace = await _namespace(session, version)
    await session.commit()  # chunk text first: MySQL is the source of truth

    document = await session.get(Document, version.document_id)
    chunks = list(
        await session.scalars(
            select(Chunk).where(Chunk.document_version_id == version.id).order_by(Chunk.chunk_index)
        )
    )
    if document is None:  # deleted while this job ran
        raise SupersededVersionError("The document was deleted while it was being processed.")

    started = time.perf_counter()
    try:
        vectors = await embedder.embed_documents([c.text for c in chunks])
        records = [
            VectorRecord(
                id=chunk.vector_id,
                values=vector,
                metadata=chunk_metadata(
                    document_id=document.id,
                    document_version_id=version.id,
                    chunk_id=chunk.id,
                    doc_type=document.doc_type,
                    effective_date=version.effective_date,
                    page_start=chunk.page_start,
                ),
            )
            for chunk, vector in zip(chunks, vectors, strict=True)
        ]
        await index.upsert(namespace, records)
        expected = {r.id for r in records}
        await _remove_leftovers(index, namespace, version, expected)
        await _wait_until_visible(index, namespace, version, expected)
        # End the read snapshot first: MySQL's REPEATABLE READ would otherwise keep showing
        # the data as it was when this transaction began, hiding a new version or a
        # delete committed while the vectors were being written.
        await session.commit()
        if await _newer_version_exists(session, version):  # uploaded while this job ran
            raise SupersededVersionError
        current = await session.get(Document, version.document_id, populate_existing=True)
        if current is None or current.status == DocumentStatus.DELETED:  # deleted meanwhile
            raise SupersededVersionError("The document was deleted while it was being processed.")
    except Exception as exc:
        await _discard_vectors(index, namespace, version)
        translated = _translate(exc)
        if translated is exc:
            raise
        raise translated from exc

    # This version becomes the one search serves *before* the old one's vectors go, so
    # the document never drops out of search while it switches versions.
    await session.execute(
        update(Chunk)
        .where(Chunk.document_version_id == version.id)
        .values(embedding_model=embedder.model)
    )
    version.indexed_at = utcnow()
    await session.commit()
    try:
        await _retire_older_versions(session, index, namespace, version)
    except VectorIndexError as exc:  # this version is live; retry just the clean-up
        raise _translate(exc) from exc
    log.info(
        "ingest.indexed",
        chunks=len(chunks),
        namespace=namespace,
        model=embedder.model,
        seconds=round(time.perf_counter() - started, 2),
    )


# ------------------------------------------------------------------- steps ----


def _load_embedder() -> Embedder:
    try:
        return get_embedder()
    except EmbeddingConfigError as exc:
        log.error("ingest.embedding_misconfigured", error=str(exc))
        raise SearchNotConfiguredError from exc
    except EmbeddingError as exc:
        raise TransientIngestionError(MODEL_UNAVAILABLE) from exc


def _open_index(dimension: int) -> VectorIndex:
    try:
        return get_vector_index(dimension)
    except VectorIndexError as exc:
        if isinstance(exc, VectorIndexConfigError):
            log.error("ingest.search_misconfigured", error=str(exc))
        raise _translate(exc) from exc


async def _download(version: DocumentVersion) -> bytes:
    try:
        return await get_object_store().get(version.storage_key)
    except ObjectNotFoundError as exc:
        raise StoredFileMissingError from exc
    except StorageNotConfiguredError as exc:  # a deployment mistake; retrying cannot help
        raise PermanentIngestionError(
            "File storage is not configured for the worker.", code="storage-not-configured"
        ) from exc
    except StorageUnavailableError as exc:
        raise TransientIngestionError(
            "File storage was unavailable. Retrying automatically."
        ) from exc


async def _namespace(session: AsyncSession, version: DocumentVersion) -> str:
    """The tenant's namespace, assigned on first use (deterministic, so races agree)."""
    tenant = await session.get(Tenant, version.tenant_id)
    if tenant is None:
        raise PermanentIngestionError("The organisation no longer exists.", code="gone")
    if tenant.pinecone_namespace is None:
        tenant.pinecone_namespace = tenant_namespace(tenant.id)
        await session.flush()
    return tenant.pinecone_namespace


async def _newer_version_exists(session: AsyncSession, version: DocumentVersion) -> bool:
    latest = await session.scalar(
        select(func.max(DocumentVersion.version_no)).where(
            DocumentVersion.document_id == version.document_id
        )
    )
    return latest is not None and latest > version.version_no


async def _remove_leftovers(
    index: VectorIndex, namespace: str, version: DocumentVersion, expected: set[str]
) -> None:
    """Vectors of this version from an earlier run that produced more chunks."""
    existing = await index.list_ids(namespace, version_prefix(version.id))
    leftovers = sorted(set(existing) - expected)
    if leftovers:
        await index.delete_ids(namespace, leftovers)


async def _wait_until_visible(
    index: VectorIndex, namespace: str, version: DocumentVersion, expected: set[str]
) -> None:
    """Pinecone is eventually consistent: wait until it lists exactly these records."""
    deadline = time.monotonic() + VISIBILITY_TIMEOUT_SECONDS
    while True:
        seen = set(await index.list_ids(namespace, version_prefix(version.id)))
        if seen == expected:
            return
        if time.monotonic() > deadline:
            raise TransientIngestionError(
                "The search index has not caught up yet. Retrying automatically."
            )
        await asyncio.sleep(VISIBILITY_POLL_SECONDS)


async def _retire_older_versions(
    session: AsyncSession, index: VectorIndex, namespace: str, version: DocumentVersion
) -> None:
    older = await session.scalars(
        select(DocumentVersion.id).where(
            DocumentVersion.document_id == version.document_id,
            DocumentVersion.version_no < version.version_no,
        )
    )
    for older_id in older:
        removed = await index.delete_prefix(namespace, version_prefix(older_id))
        if removed:
            log.info("ingest.retired_version", document_version_id=str(older_id), vectors=removed)


async def _discard_vectors(index: VectorIndex, namespace: str, version: DocumentVersion) -> None:
    try:
        await index.delete_prefix(namespace, version_prefix(version.id))
    except VectorIndexError:  # Pinecone is down: the next attempt or a sweep removes them
        log.warning("ingest.vectors_not_discarded", document_version_id=str(version.id))


def _translate(exc: Exception) -> Exception:
    """Vector and embedding failures as ingestion errors; anything else unchanged."""
    if isinstance(exc, IngestionError):
        return exc
    if isinstance(exc, VectorIndexQuotaError):
        return SearchQuotaExceededError()
    if isinstance(exc, VectorIndexConfigError | EmbeddingConfigError):
        return SearchNotConfiguredError()
    if isinstance(exc, VectorIndexError):
        return TransientIngestionError(SEARCH_UNAVAILABLE)
    if isinstance(exc, EmbeddingError):
        return TransientIngestionError(MODEL_UNAVAILABLE)
    return exc


default_pipeline: Pipeline = ingest_stored_file
