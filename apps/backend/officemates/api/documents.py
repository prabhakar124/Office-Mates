"""Knowledge Hub document endpoints (BLUEPRINT §5.3).

Reading (list, details, download, chunk preview) needs any membership; changing (upload,
new version, edit, delete) needs the editor role or higher. Documents are tenant-scoped,
so another organisation's document id is "not found". Changes are audited. The upload
body is capped by ``UploadSizeLimitMiddleware`` before it is parsed.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import re
import uuid
from collections.abc import Callable
from datetime import date, datetime
from pathlib import PurePosixPath
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Query, Request, Response, UploadFile, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from officemates.api.ingestion import IngestionJobOut
from officemates.auth.dependencies import (
    CurrentPrincipal,
    Principal,
    client_info,
    require_role,
    settings_of,
)
from officemates.auth.service import record_audit
from officemates.core.errors import AppError, NotFoundError
from officemates.db.session import get_session
from officemates.documents.models import (
    Chunk,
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
from officemates.documents.uploads import (
    ALLOWED_EXTENSIONS,
    ValidUpload,
    read_limited,
    validate_upload,
)
from officemates.identity.models import Role
from officemates.storage import ObjectNotFoundError, ObjectStore, StorageNotConfiguredError

router = APIRouter(prefix="/documents", tags=["documents"])

# The request paths whose bodies UploadSizeLimitMiddleware caps (without the API prefix).
UPLOAD_PATHS = re.compile(r"/documents(/[^/]+/versions)?")
MULTIPART_OVERHEAD = 64 * 1024  # boundaries and the small metadata fields
DEFAULT_PAGE_SIZE = 25

Session = Annotated[AsyncSession, Depends(get_session)]
Editor = Annotated[Principal, Depends(require_role(Role.EDITOR))]
Title = Annotated[str | None, Form(max_length=300)]
EffectiveDate = Annotated[date | None, Form(description="When the policy applies from")]


class InvalidCursorError(AppError):
    status = 422
    code = "invalid-cursor"
    title = "The page cursor is not valid"


class StoredFileMissingError(AppError):
    status = 404
    code = "file-missing"
    title = "The stored file is missing"


# ------------------------------------------------------------------ schemas ----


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


class VersionDetailOut(VersionOut):
    indexed_at: datetime | None  # set once this version is searchable
    latest_job: IngestionJobOut | None


class DocumentOut(BaseModel):
    id: uuid.UUID
    title: str
    doc_type: DocumentType
    status: DocumentStatus
    created_at: datetime
    updated_at: datetime


class DocumentSummaryOut(DocumentOut):
    latest_version: VersionOut | None
    latest_job: IngestionJobOut | None  # of the latest version: why it failed, or progress


class DocumentPage(BaseModel):
    items: list[DocumentSummaryOut]
    next_cursor: str | None  # pass back as ?cursor= for the next page


class DocumentDetailOut(DocumentOut):
    versions: list[VersionDetailOut]  # newest first


class UploadOut(BaseModel):
    document: DocumentOut
    version: VersionOut
    job: IngestionJobOut


class DocumentUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, max_length=300)
    doc_type: DocumentType | None = None

    @field_validator("title")
    @classmethod
    def _title_not_blank(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("title must not be blank")
        return value


class ChunkOut(BaseModel):
    id: uuid.UUID
    document_id: uuid.UUID
    document_version_id: uuid.UUID
    chunk_index: int
    text: str
    section_path: list[str]
    page_start: int | None
    page_end: int | None


class UploadLimitsOut(BaseModel):
    max_upload_bytes: int = Field(description="Largest file accepted, in bytes")
    extensions: list[str] = Field(description="File name endings accepted, e.g. .pdf")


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


# ------------------------------------------------------------------ helpers ----


def _store(request: Request) -> ObjectStore:
    store: ObjectStore | None = request.app.state.object_store
    if store is None:
        raise StorageNotConfiguredError
    return store


async def _live_document(
    session: AsyncSession, document_id: uuid.UUID, *, lock: bool = False
) -> Document:
    doc = await session.get(Document, document_id, with_for_update=lock)
    if doc is None or doc.status == DocumentStatus.DELETED:
        raise DocumentNotFoundError
    return doc


async def _latest_jobs(
    session: AsyncSession, version_ids: list[uuid.UUID]
) -> dict[uuid.UUID, IngestionJob]:
    """Newest job of each version (ids are time-ordered UUIDv7, so the highest is newest)."""
    if not version_ids:
        return {}
    latest: dict[uuid.UUID, IngestionJob] = {}
    jobs = await session.scalars(
        select(IngestionJob)
        .where(IngestionJob.document_version_id.in_(version_ids))
        .order_by(IngestionJob.created_at, IngestionJob.id)
    )
    for job in jobs:
        latest[job.document_version_id] = job
    return latest


def _encode_cursor(doc: Document) -> str:
    raw = f"{doc.created_at.isoformat()}|{doc.id}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        created, _, doc_id = raw.partition("|")
        return datetime.fromisoformat(created), uuid.UUID(doc_id)
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise InvalidCursorError from exc


def _content_disposition(filename: str) -> str:
    """``attachment`` with an ASCII fallback and the exact UTF-8 name (RFC 6266/5987)."""
    fallback = re.sub(r"[^A-Za-z0-9._ -]", "_", filename) or "download"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"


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


async def _accepted(
    request: Request, session: AsyncSession, principal: Principal, created: CreatedVersion
) -> UploadOut:
    # The rows are committed by the service, so the worker can be told now; the audit
    # entry follows in its own small transaction.
    dispatch: Callable[[IngestionJob], None] = request.app.state.dispatch_ingestion
    dispatch(created.job)
    await record_audit(
        session,
        tenant_id=principal.tenant_id,
        action="document.upload" if created.version.version_no == 1 else "document.version",
        actor_user_id=principal.user_id,
        client=client_info(request),
        target=("document", created.document.id),
        details={
            "version_no": created.version.version_no,
            "size_bytes": created.version.size_bytes,
        },
    )
    await session.commit()
    return UploadOut(
        document=_document_out(created.document),
        version=_version_out(created.version),
        job=_job_out(created.job, created.document.id),
    )


# ---------------------------------------------------------------- endpoints ----


@router.get("")
async def list_documents(
    _: CurrentPrincipal,
    session: Session,
    status_filter: Annotated[list[DocumentStatus] | None, Query(alias="status")] = None,
    doc_type: Annotated[list[DocumentType] | None, Query()] = None,
    q: Annotated[str | None, Query(max_length=200, description="Words in the title")] = None,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = DEFAULT_PAGE_SIZE,
) -> DocumentPage:
    """Newest first. Deleted documents are never listed."""
    stmt = select(Document).where(Document.status != DocumentStatus.DELETED)
    if status_filter:
        stmt = stmt.where(Document.status.in_(status_filter))
    if doc_type:
        stmt = stmt.where(Document.doc_type.in_(doc_type))
    if q and q.strip():
        stmt = stmt.where(Document.title.contains(q.strip(), autoescape=True))
    if cursor:
        created, doc_id = _decode_cursor(cursor)
        stmt = stmt.where(
            or_(
                Document.created_at < created,
                and_(Document.created_at == created, Document.id < doc_id),
            )
        )
    docs = list(
        await session.scalars(
            stmt.order_by(Document.created_at.desc(), Document.id.desc()).limit(limit + 1)
        )
    )
    has_more = len(docs) > limit
    docs = docs[:limit]

    latest_version: dict[uuid.UUID, DocumentVersion] = {}
    if docs:
        versions = await session.scalars(
            select(DocumentVersion)
            .where(DocumentVersion.document_id.in_([d.id for d in docs]))
            .order_by(DocumentVersion.version_no)
        )
        for version in versions:
            latest_version[version.document_id] = version
    jobs = await _latest_jobs(session, [v.id for v in latest_version.values()])

    items = []
    for doc in docs:
        newest = latest_version.get(doc.id)
        job = jobs.get(newest.id) if newest else None
        items.append(
            DocumentSummaryOut(
                **_document_out(doc).model_dump(),
                latest_version=_version_out(newest) if newest else None,
                latest_job=_job_out(job, doc.id) if job else None,
            )
        )
    return DocumentPage(items=items, next_cursor=_encode_cursor(docs[-1]) if has_more else None)


@router.get("/limits")
async def upload_limits(_: CurrentPrincipal, request: Request) -> UploadLimitsOut:
    """What an upload may be. The browser checks a file against it before sending it: a
    body over the limit is refused from its Content-Length and the connection closed, which
    a browser can only report as a network error."""
    return UploadLimitsOut(
        max_upload_bytes=settings_of(request).max_upload_bytes,
        extensions=sorted(ALLOWED_EXTENSIONS),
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
    return await _accepted(request, session, principal, created)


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
    return await _accepted(request, session, principal, created)


@router.get("/{document_id}")
async def get_document(
    document_id: uuid.UUID, _: CurrentPrincipal, session: Session
) -> DocumentDetailOut:
    doc = await _live_document(session, document_id)
    versions = list(
        await session.scalars(
            select(DocumentVersion)
            .where(DocumentVersion.document_id == document_id)
            .order_by(DocumentVersion.version_no.desc())
        )
    )
    jobs = await _latest_jobs(session, [v.id for v in versions])
    return DocumentDetailOut(
        **_document_out(doc).model_dump(),
        versions=[
            VersionDetailOut(
                **_version_out(v).model_dump(),
                indexed_at=v.indexed_at,
                latest_job=_job_out(jobs[v.id], doc.id) if v.id in jobs else None,
            )
            for v in versions
        ],
    )


@router.patch("/{document_id}")
async def update_document(
    request: Request,
    document_id: uuid.UUID,
    body: DocumentUpdate,
    principal: Editor,
    session: Session,
) -> DocumentOut:
    """Rename or re-type a document. A new type is also written to its vectors' filters."""
    doc = await _live_document(session, document_id, lock=True)
    changes: dict[str, str] = {}
    if body.title is not None and body.title != doc.title:
        doc.title = changes["title"] = body.title
    if body.doc_type is not None and body.doc_type != doc.doc_type:
        doc.doc_type = changes["doc_type"] = body.doc_type.value
    if changes:
        await record_audit(
            session,
            tenant_id=principal.tenant_id,
            action="document.update",
            actor_user_id=principal.user_id,
            client=client_info(request),
            target=("document", doc.id),
            details={"fields": sorted(changes)},
        )
    await session.commit()
    if "doc_type" in changes:
        sync: Callable[[uuid.UUID, uuid.UUID], None] = request.app.state.dispatch_metadata_sync
        sync(principal.tenant_id, doc.id)
    return _document_out(doc)


@router.delete("/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_document(
    request: Request, document_id: uuid.UUID, principal: Editor, session: Session
) -> Response:
    """Soft delete: gone from the list and from search at once; vectors removed after."""
    doc = await _live_document(session, document_id, lock=True)
    doc.status = DocumentStatus.DELETED
    await record_audit(
        session,
        tenant_id=principal.tenant_id,
        action="document.delete",
        actor_user_id=principal.user_id,
        client=client_info(request),
        target=("document", doc.id),
        details={"title": doc.title},
    )
    await session.commit()
    purge: Callable[[uuid.UUID, uuid.UUID], None] = request.app.state.dispatch_vector_purge
    purge(principal.tenant_id, doc.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/{document_id}/download",
    response_class=Response,
    responses={200: {"content": {"application/octet-stream": {}}}},
)
async def download_document(
    request: Request,
    document_id: uuid.UUID,
    _: CurrentPrincipal,
    session: Session,
    version: Annotated[
        int | None, Query(ge=1, description="Version number; default latest")
    ] = None,
) -> Response:
    """The original file, as an attachment (never rendered inline on our origin)."""
    await _live_document(session, document_id)
    stmt = select(DocumentVersion).where(DocumentVersion.document_id == document_id)
    if version is not None:
        stmt = stmt.where(DocumentVersion.version_no == version)
    row = await session.scalar(stmt.order_by(DocumentVersion.version_no.desc()).limit(1))
    if row is None:
        raise NotFoundError("version not found")
    try:
        data = await _store(request).get(row.storage_key)
    except ObjectNotFoundError as exc:
        raise StoredFileMissingError from exc
    return Response(
        content=data,
        media_type=row.mime_type,
        headers={
            "Content-Disposition": _content_disposition(row.original_filename),
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/{document_id}/chunks/{chunk_id}")
async def get_chunk(
    document_id: uuid.UUID, chunk_id: uuid.UUID, _: CurrentPrincipal, session: Session
) -> ChunkOut:
    """One passage of a document, for citation previews."""
    await _live_document(session, document_id)
    row = (
        await session.execute(
            select(Chunk, DocumentVersion.document_id)
            .join(DocumentVersion, DocumentVersion.id == Chunk.document_version_id)
            .where(Chunk.id == chunk_id, DocumentVersion.document_id == document_id)
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError("passage not found")
    chunk, doc_id = row
    return ChunkOut(
        id=chunk.id,
        document_id=doc_id,
        document_version_id=chunk.document_version_id,
        chunk_index=chunk.chunk_index,
        text=chunk.text,
        section_path=[str(s) for s in chunk.section_path],
        page_start=chunk.page_start,
        page_end=chunk.page_end,
    )
