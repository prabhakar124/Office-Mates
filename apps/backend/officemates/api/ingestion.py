"""Ingestion job endpoints (BLUEPRINT §5.2): read a job's status, retry a failed one.

Both need the editor role or higher. Jobs are tenant-scoped like everything else, so a
job id from another organisation is simply "not found".
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from officemates.auth.dependencies import Principal, require_role
from officemates.core.errors import NotFoundError
from officemates.db.session import get_session
from officemates.documents.models import DocumentVersion, IngestionJob, IngestionStatus
from officemates.identity.models import Role
from officemates.ingestion.jobs import retry_job

router = APIRouter(prefix="/ingestion-jobs", tags=["ingestion"])

Session = Annotated[AsyncSession, Depends(get_session)]
Editor = Annotated[Principal, Depends(require_role(Role.EDITOR))]


class IngestionJobOut(BaseModel):
    id: uuid.UUID
    document_id: uuid.UUID
    document_version_id: uuid.UUID
    status: IngestionStatus
    attempts: int
    error_code: str | None
    error_detail: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


async def _job_out(session: AsyncSession, job_id: uuid.UUID) -> IngestionJobOut:
    row = (
        await session.execute(
            select(IngestionJob, DocumentVersion.document_id)
            .join(DocumentVersion, DocumentVersion.id == IngestionJob.document_version_id)
            .where(IngestionJob.id == job_id)
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError("ingestion job not found")
    job, document_id = row
    return IngestionJobOut(
        id=job.id,
        document_id=document_id,
        document_version_id=job.document_version_id,
        status=IngestionStatus(job.status),
        attempts=job.attempts,
        error_code=job.error_code,
        error_detail=job.error_detail,
        created_at=job.created_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
    )


@router.get("/{job_id}")
async def get_job(job_id: uuid.UUID, _: Editor, session: Session) -> IngestionJobOut:
    return await _job_out(session, job_id)


@router.post("/{job_id}/retry", status_code=status.HTTP_202_ACCEPTED)
async def retry(
    job_id: uuid.UUID, _: Editor, session: Session, request: Request
) -> IngestionJobOut:
    """Queue a new job for the version of a failed job. Returns the new job."""
    job = await retry_job(session, job_id)
    await session.commit()
    dispatch: Callable[[IngestionJob], None] = request.app.state.dispatch_ingestion
    dispatch(job)  # after the commit, so the worker always finds the row
    return await _job_out(session, job.id)
