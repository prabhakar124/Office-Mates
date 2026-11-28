"""Knowledge Hub document endpoints (BLUEPRINT §5.3): upload, new version, details.

Uploading needs the editor role or higher; reading a document needs any membership.
Documents are tenant-scoped, so another organisation's document id is "not found".
The upload body is capped by ``UploadSizeLimitMiddleware`` before it is parsed.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Callable
from datetime import date, datetime
from pathlib import PurePosixPath
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from officemates.api.ingestion import IngestionJobOut
from officemates.auth.dependencies import CurrentPrincipal, Principal, require_role, settings_of
from officemates.db.session import get_session
from officemates.documents.models import (
    Document,
    DocumentStatus,
    DocumentType,
    DocumentVersion,
    IngestionJob,
    IngestionStatus,
)
from officemates.documents.service import (
    CreatedVersion,
    DocumentNotFoundError,
    add_version,
    upload_document,
)
from officemates.documents.uploads import ValidUpload, read_limited, validate_upload
from officemates.identity.models import Role
from officemates.storage import ObjectStore, StorageNotConfiguredError

router = APIRouter(prefix="/documents", tags=["documents"])

# The request paths whose bodies UploadSizeLimitMiddleware caps (without the API prefix).
UPLOAD_PATHS = re.compile(r"/documents(/[^/]+/versions)?")
MULTIPART_OVERHEAD = 64 * 1024  # boundaries and the small metadata fields

Session = Annotated[AsyncSession, Depends(get_session)]
Editor = Annotated[Principal, Depends(require_role(Role.EDITOR))]
Title = Annotated[str | None, Form(max_length=300)]
EffectiveDate = Annotated[date | None, Form(description="When the policy applies from")]


class VersionOut(BaseModel):
    id: uuid.UUID
    version_no: int
    original_filename: str
    mime_type: str
    size_bytes: int
    sha256: str
    page_count: int | None
    effective_date: date | None
    created_at: datetime


class DocumentOut(BaseModel):
    id: uuid.UUID
    title: str
    doc_type: DocumentType
    status: DocumentStatus
    created_at: datetime
    updated_at: datetime


class DocumentDetailOut(DocumentOut):
    versions: list[VersionOut]  # newest first


class UploadOut(BaseModel):
    document: DocumentOut
    version: VersionOut
    job: IngestionJobOut


def _document_out(doc: Document) -> DocumentOut:
    return DocumentOut(
        id=doc.id,
        title=doc.title,
        doc_type=DocumentType(doc.doc_type),
        status=DocumentStatus(doc.status),
        created_at=doc.created_at,
        updated_at=doc.updated_at,
    )


def _version_out(version: DocumentVersion) -> VersionOut:
    return VersionOut(
        id=version.id,
        version_no=version.version_no,
        original_filename=version.original_filename,
        mime_type=version.mime_type,
        size_bytes=version.size_bytes,
        sha256=version.sha256,
        page_count=version.page_count,
        effective_date=version.effective_date,
        created_at=version.created_at,
    )


def _job_out(job: IngestionJob, document_id: uuid.UUID) -> IngestionJobOut:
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


def _store(request: Request) -> ObjectStore:
    store: ObjectStore | None = request.app.state.object_store
    if store is None:
        raise StorageNotConfiguredError
    return store


async def _validated(request: Request, file: UploadFile) -> ValidUpload:
    settings = settings_of(request)
    data = await read_limited(file, settings.max_upload_bytes)
    # Opening a PDF to check it is CPU work: keep it off the event loop.
    return await asyncio.to_thread(
        validate_upload,
        file.filename,
        data,
        max_bytes=settings.max_upload_bytes,
        max_pages=settings.max_document_pages,
    )


def _accepted(request: Request, created: CreatedVersion) -> UploadOut:
    dispatch: Callable[[IngestionJob], None] = request.app.state.dispatch_ingestion
    dispatch(created.job)  # after the commit, so the worker always finds the rows
    return UploadOut(
        document=_document_out(created.document),
        version=_version_out(created.version),
        job=_job_out(created.job, created.document.id),
    )


@router.post("", status_code=status.HTTP_202_ACCEPTED)
async def upload(
    request: Request,
    principal: Editor,
    session: Session,
    file: Annotated[UploadFile, File(description="PDF, .docx, .md or .txt")],
    title: Title = None,
    doc_type: Annotated[DocumentType, Form()] = DocumentType.OTHER,
    effective_date: EffectiveDate = None,
) -> UploadOut:
    """Upload a new document. Returns 202: it is searchable once its job succeeds."""
    valid = await _validated(request, file)
    created = await upload_document(
        session,
        _store(request),
        valid,
        tenant_id=principal.tenant_id,
        user_id=principal.user_id,
        title=(title or "").strip() or PurePosixPath(valid.filename).stem[:300] or "Untitled",
        doc_type=doc_type,
        effective_date=effective_date,
    )
    return _accepted(request, created)


@router.post("/{document_id}/versions", status_code=status.HTTP_202_ACCEPTED)
async def upload_version(
    request: Request,
    document_id: uuid.UUID,
    principal: Editor,
    session: Session,
    file: Annotated[UploadFile, File(description="PDF, .docx, .md or .txt")],
    effective_date: EffectiveDate = None,
) -> UploadOut:
    """Upload a newer copy of a document. Earlier versions are kept."""
    valid = await _validated(request, file)
    created = await add_version(
        session,
        _store(request),
        valid,
        document_id=document_id,
        tenant_id=principal.tenant_id,
        user_id=principal.user_id,
        effective_date=effective_date,
    )
    return _accepted(request, created)


@router.get("/{document_id}")
async def get_document(
    document_id: uuid.UUID, _: CurrentPrincipal, session: Session
) -> DocumentDetailOut:
    doc = await session.get(Document, document_id)
    if doc is None or doc.status == DocumentStatus.DELETED:
        raise DocumentNotFoundError
    versions = await session.scalars(
        select(DocumentVersion)
        .where(DocumentVersion.document_id == document_id)
        .order_by(DocumentVersion.version_no.desc())
    )
    return DocumentDetailOut(
        **_document_out(doc).model_dump(), versions=[_version_out(v) for v in versions]
    )
