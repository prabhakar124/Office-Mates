"""The work an ingestion job does for one document version (BLUEPRINT §6.1).

A pipeline is any async callable ``(session, version) -> None``. It runs inside the job's
tenant scope and must be **idempotent**: a job can run more than once (a retry, or a
redelivery after a worker died mid-task), so every step has to tolerate finding its own
earlier output. Chunks are keyed by ``(document_version_id, chunk_index)`` and vectors by
``{document_version_id}#{chunk_index}`` for exactly this reason: re-running replaces rows
and vectors rather than adding duplicates.

Raise ``TransientIngestionError`` for failures worth retrying and
``PermanentIngestionError`` for the rest; anything else is treated as a bug and fails the
job with a generic message.

The default pipeline downloads the version's file, parses and chunks it and stores the
chunks. Embedding and indexing are the next Phase 2 items: until they exist the job ends
with ``embedding-unavailable`` (after keeping the chunks), so a document is never shown
as ``ready`` while nothing about it can be searched.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession

from officemates.core.config import get_settings
from officemates.documents.models import DocumentVersion
from officemates.ingestion.content import store_content
from officemates.ingestion.errors import (
    EmbeddingUnavailableError,
    PermanentIngestionError,
    StoredFileMissingError,
    TransientIngestionError,
)
from officemates.storage import (
    ObjectNotFoundError,
    StorageNotConfiguredError,
    StorageUnavailableError,
    get_object_store,
)

Pipeline = Callable[[AsyncSession, DocumentVersion], Awaitable[None]]


async def ingest_stored_file(session: AsyncSession, version: DocumentVersion) -> None:
    try:
        data = await get_object_store().get(version.storage_key)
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

    stored = await store_content(
        session, version, data, max_pages=get_settings().max_document_pages
    )
    await session.commit()  # keep the chunks: indexing will use them once it exists

    raise EmbeddingUnavailableError(
        f"Text was extracted ({stored.chunks} passages), but search indexing is not "
        "available yet. Retry this job once it is."
    )


default_pipeline: Pipeline = ingest_stored_file
