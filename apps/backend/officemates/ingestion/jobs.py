"""Ingestion job lifecycle (BLUEPRINT §4.2, §6.1).

One ``IngestionJob`` row is one request to process a document version. Its status moves:

    queued ──claim──► running ──► succeeded
       ▲                 │
       └── transient ────┤        (retries left: back to queued, last error kept)
                         └──────► failed      (permanent error, or retries used up)

``succeeded`` and ``failed`` are final. A manual retry never revives a failed row; it
adds a new job for the same version, so the history of attempts stays intact.

Idempotency, because Celery may deliver the same task more than once:

* Claiming locks the job row (``SELECT … FOR UPDATE``). A job already final is skipped,
  so a duplicate delivery after success does nothing.
* A ``running`` job *can* be claimed again: with ``acks_late`` that only happens when the
  worker running it died (or hit its time limit), and the pipeline is idempotent.
* Creating a job locks the version row and refuses if the version already has a job that
  is queued, running or succeeded, so two clicks on "retry" cannot start two jobs.

The document's status follows its *latest* version's job (``processing``, ``ready``,
``failed``), and is never changed once the document is ``deleted``.

Each run uses three short transactions (claim, pipeline, finish) so the UI sees
``running`` while the pipeline works, and a pipeline failure cannot roll back the status
write that records it.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

import structlog
from sqlalchemy import exc as sa_exc
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from officemates.core.errors import ConflictError, NotFoundError
from officemates.db.types import utcnow
from officemates.documents.models import (
    Document,
    DocumentStatus,
    DocumentVersion,
    IngestionJob,
    IngestionStatus,
)
from officemates.ingestion.errors import (
    IngestionError,
    PermanentIngestionError,
    TransientIngestionError,
)
from officemates.ingestion.pipeline import Pipeline

log = structlog.get_logger(__name__)

FINAL_STATUSES = frozenset({IngestionStatus.SUCCEEDED, IngestionStatus.FAILED})
# A version with one of these jobs needs no new job: it is in hand or already done.
BLOCKING_STATUSES = (IngestionStatus.QUEUED, IngestionStatus.RUNNING, IngestionStatus.SUCCEEDED)

# Failures outside our own error classes that are still worth retrying.
TRANSIENT_EXCEPTIONS: tuple[type[BaseException], ...] = (
    TimeoutError,
    ConnectionError,
    sa_exc.OperationalError,  # lost connection, lock wait timeout, deadlock
    sa_exc.InterfaceError,
)

INTERNAL_ERROR = PermanentIngestionError(
    "Something went wrong while processing this document. Try again later.",
    code="internal-error",
)


class JobNotRetryableError(ConflictError):
    code = "job-not-retryable"
    title = "This ingestion job cannot be retried"


class Outcome(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    RETRY = "retry"  # transient failure, job is queued again; the caller schedules it
    SKIPPED = "skipped"  # nothing to do: job missing, already final, or document deleted


@dataclass(frozen=True, slots=True)
class RunResult:
    outcome: Outcome
    error_code: str | None = None


# ------------------------------------------------------------------- creating ----


async def create_job(session: AsyncSession, version: DocumentVersion) -> IngestionJob:
    """Add a queued job for ``version``. The caller commits, then dispatches the task.

    Raises ``JobNotRetryableError`` if the version already has a queued, running or
    succeeded job.
    """
    # Serialises job creation per version (see module docstring).
    locked = await session.get(DocumentVersion, version.id, with_for_update=True)
    if locked is None:
        raise NotFoundError("document version not found")
    active = await session.scalar(
        select(IngestionJob.id)
        .where(
            IngestionJob.document_version_id == version.id,
            IngestionJob.status.in_(BLOCKING_STATUSES),
        )
        .limit(1)
    )
    if active is not None:
        raise JobNotRetryableError("this document version is already processed or in progress")

    job = IngestionJob(
        document_version_id=version.id,
        status=IngestionStatus.QUEUED,
        attempts=0,
        # Chosen up front so the id is stored before the task can possibly run.
        celery_task_id=str(uuid.uuid4()),
    )
    session.add(job)
    await _set_document_status(session, locked, DocumentStatus.QUEUED)
    await session.flush()
    return job


async def retry_job(session: AsyncSession, job_id: uuid.UUID) -> IngestionJob:
    """Manual retry: a new queued job for the version of a failed job."""
    job = await session.get(IngestionJob, job_id)
    if job is None:
        raise NotFoundError("ingestion job not found")
    if job.status != IngestionStatus.FAILED:
        raise JobNotRetryableError("only failed jobs can be retried")
    version = await session.get(DocumentVersion, job.document_version_id)
    document = await session.get(Document, version.document_id) if version else None
    if version is None or document is None or document.status == DocumentStatus.DELETED:
        raise NotFoundError("the document of this job no longer exists")
    return await create_job(session, version)


# -------------------------------------------------------------------- running ----


@dataclass(frozen=True, slots=True)
class _Claim:
    version_id: uuid.UUID
    attempt: int


async def run_job(
    factory: async_sessionmaker[AsyncSession],
    job_id: uuid.UUID,
    *,
    pipeline: Pipeline,
    can_retry: bool,
    is_transient: Callable[[BaseException], bool] | None = None,
) -> RunResult:
    """Run one attempt of a job. Call inside the job's ``tenant_scope``.

    ``can_retry`` says whether the caller will schedule another attempt if this one fails
    transiently; without one, a transient failure is final. Database errors while
    claiming or recording the result propagate so the caller can retry the whole attempt.
    """
    bound = log.bind(job_id=str(job_id))

    async with factory() as session:
        claim = await _claim(session, job_id)
        await session.commit()
    if isinstance(claim, str):
        if claim == "not-found":  # wrong tenant in the message, or a purged job: look into it
            bound.warning("ingest.skipped", reason=claim)
        else:  # a duplicate delivery, or a deleted document: expected
            bound.info("ingest.skipped", reason=claim)
        return RunResult(Outcome.SKIPPED)
    bound = bound.bind(document_version_id=str(claim.version_id), attempt=claim.attempt)
    bound.info("ingest.started")

    error = await _run_pipeline(factory, claim.version_id, pipeline, is_transient, bound)

    async with factory() as session:
        if error is None:
            outcome = await _finish(session, job_id, IngestionStatus.SUCCEEDED, None)
        elif error.transient and can_retry:
            outcome = await _requeue(session, job_id, error)
        else:
            outcome = await _finish(session, job_id, IngestionStatus.FAILED, error)
        await session.commit()

    code = error.code if error else None
    bound.info("ingest.finished", outcome=outcome, error_code=code)
    return RunResult(outcome, code)


async def _run_pipeline(
    factory: async_sessionmaker[AsyncSession],
    version_id: uuid.UUID,
    pipeline: Pipeline,
    is_transient: Callable[[BaseException], bool] | None,
    bound: structlog.typing.FilteringBoundLogger,
) -> IngestionError | None:
    try:
        async with factory() as session:
            version = await session.get(DocumentVersion, version_id)
            if version is None:  # deleted after the claim; nothing left to process
                raise PermanentIngestionError("The document no longer exists.", code="gone")
            await pipeline(session, version)
            await session.commit()
    except IngestionError as exc:
        bound.warning("ingest.error", error_code=exc.code, transient=exc.transient)
        return exc
    except Exception as exc:  # noqa: BLE001 - every failure must be recorded on the job
        if isinstance(exc, TRANSIENT_EXCEPTIONS) or (is_transient and is_transient(exc)):
            bound.warning("ingest.transient_error", exc_info=True)
            return TransientIngestionError()
        bound.exception("ingest.unexpected_error")
        return INTERNAL_ERROR
    return None


async def _claim(session: AsyncSession, job_id: uuid.UUID) -> _Claim | str:
    """The claimed job, or why there is nothing to do."""
    job = await session.get(IngestionJob, job_id, with_for_update=True)
    if job is None:
        return "not-found"
    if job.status in FINAL_STATUSES:
        return "already-final"
    version = await session.get(DocumentVersion, job.document_version_id)
    document = await session.get(Document, version.document_id) if version else None
    if version is None or document is None or document.status == DocumentStatus.DELETED:
        _close(job, IngestionStatus.FAILED, "document-deleted", "The document was deleted.")
        return "document-deleted"

    job.status = IngestionStatus.RUNNING
    job.attempts += 1
    job.started_at = utcnow()
    await _set_document_status(session, version, DocumentStatus.PROCESSING)
    return _Claim(version_id=version.id, attempt=job.attempts)


async def _requeue(session: AsyncSession, job_id: uuid.UUID, error: IngestionError) -> Outcome:
    job = await session.get(IngestionJob, job_id, with_for_update=True)
    if job is None or job.status in FINAL_STATUSES:
        return Outcome.SKIPPED
    job.status = IngestionStatus.QUEUED
    job.error_code, job.error_detail = error.code, error.detail  # shown while it waits
    return Outcome.RETRY


async def _finish(
    session: AsyncSession,
    job_id: uuid.UUID,
    status: IngestionStatus,
    error: IngestionError | None,
) -> Outcome:
    job = await session.get(IngestionJob, job_id, with_for_update=True)
    if job is None or job.status in FINAL_STATUSES:
        return Outcome.SKIPPED
    _close(job, status, error.code if error else None, error.detail if error else None)
    version = await session.get(DocumentVersion, job.document_version_id)
    if version is not None:
        ready = status == IngestionStatus.SUCCEEDED
        await _set_document_status(
            session, version, DocumentStatus.READY if ready else DocumentStatus.FAILED
        )
    return Outcome.SUCCEEDED if status == IngestionStatus.SUCCEEDED else Outcome.FAILED


def _close(
    job: IngestionJob, status: IngestionStatus, code: str | None, detail: str | None
) -> None:
    job.status = status
    job.error_code, job.error_detail = code, detail
    job.finished_at = utcnow()


async def _set_document_status(
    session: AsyncSession, version: DocumentVersion, status: DocumentStatus
) -> None:
    """Mirror a job's progress on its document, if ``version`` is the current one."""
    document = await session.get(Document, version.document_id, with_for_update=True)
    if document is None or document.status == DocumentStatus.DELETED:
        return
    latest = await session.scalar(
        select(func.max(DocumentVersion.version_no)).where(
            DocumentVersion.document_id == version.document_id
        )
    )
    if latest is not None and version.version_no < latest:
        return  # an older version finishing must not overwrite the newer one's status
    document.status = status
