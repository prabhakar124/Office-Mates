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

The real steps (parse, clean, chunk, embed, index) are the next Phase 2 items. Until they
exist the default pipeline fails jobs honestly instead of marking documents ``ready``
with nothing searchable in them.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession

from officemates.documents.models import DocumentVersion
from officemates.ingestion.errors import PipelineNotReadyError

Pipeline = Callable[[AsyncSession, DocumentVersion], Awaitable[None]]


async def not_ready_pipeline(_session: AsyncSession, _version: DocumentVersion) -> None:
    raise PipelineNotReadyError


default_pipeline: Pipeline = not_ready_pipeline
