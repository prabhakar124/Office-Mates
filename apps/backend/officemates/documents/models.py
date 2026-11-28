"""Document models (BLUEPRINT §4.2).

A ``Document`` is the thing people see in the Knowledge Hub ("Travel policy"). Each file
uploaded for it is a ``DocumentVersion``; uploading a newer copy adds a version instead of
replacing the document. The current version is the one with the highest ``version_no``.

Both tables are tenant-scoped, and a version references its document with a composite
``(tenant_id, document_id)`` foreign key, so it can never point at another tenant's
document, even through raw SQL.

A ``Chunk`` is one searchable passage of a version. MySQL is the source of truth for chunk
text; Pinecone holds only the vector and small filter metadata (ADR 003), so any index can
be rebuilt from this table. An ``IngestionJob`` records one run of the worker over a
version: its status, attempts and a short, safe failure reason for the UI.

All four tables are tenant-scoped and reference their parent with a composite
``(tenant_id, ...)`` foreign key, so a row can never point at another tenant's row, even
through raw SQL.

Not here yet (added when the feature that needs them is built): tags, department and
visibility/ACLs (Phase 8), and the injection-scan risk flag on chunks.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from sqlalchemy.orm import Mapped, mapped_column

from officemates.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from officemates.db.tenancy import TenantScopedMixin, tenant_foreign_key
from officemates.db.types import UTCDateTime, UUIDBinary


def _in(column: str, values: type[StrEnum]) -> str:
    return f"`{column}` IN ({', '.join(repr(v.value) for v in values)})"


class DocumentStatus(StrEnum):
    QUEUED = "queued"  # stored, waiting for the ingestion worker
    PROCESSING = "processing"
    READY = "ready"  # searchable
    FAILED = "failed"
    DELETED = "deleted"  # soft-deleted; file, chunks and vectors are purged later


class DocumentType(StrEnum):
    POLICY = "policy"
    HANDBOOK = "handbook"
    SOP = "sop"
    REPORT = "report"
    OTHER = "other"


class IngestionStatus(StrEnum):
    QUEUED = "queued"  # waiting for a worker
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


def vector_id(document_version_id: uuid.UUID, chunk_index: int) -> str:
    """Pinecone record id of a chunk. The prefix lists/deletes a whole version (ADR 003)."""
    return f"{document_version_id}#{chunk_index}"


class Document(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    __tablename__ = "documents"
    __tenant_table_args__ = (
        Index(None, "tenant_id", "status"),  # the Knowledge Hub list
        CheckConstraint(_in("status", DocumentStatus), name="status"),
        CheckConstraint(_in("doc_type", DocumentType), name="doc_type"),
    )

    title: Mapped[str] = mapped_column(String(300), nullable=False)
    doc_type: Mapped[str] = mapped_column(String(32), nullable=False, default=DocumentType.OTHER)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default=DocumentStatus.QUEUED)
    # SET NULL keeps the document when its uploader's account is deleted.
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUIDBinary, ForeignKey("users.id", ondelete="SET NULL")
    )


class DocumentVersion(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    __tablename__ = "document_versions"
    __tenant_table_args__ = (
        # Versions go when their document is purged; soft delete never removes rows.
        tenant_foreign_key("document_id", "documents", ondelete="CASCADE"),
        UniqueConstraint("tenant_id", "document_id", "version_no"),
        Index(None, "tenant_id", "sha256"),  # "has this exact file been uploaded already?"
        CheckConstraint("`version_no` >= 1", name="version_no"),
        CheckConstraint("`size_bytes` >= 0", name="size_bytes"),
        CheckConstraint("`page_count` IS NULL OR `page_count` >= 0", name="page_count"),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(UUIDBinary, nullable=False)
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    # Object-store key, always under tenant/{tenant_id}/; never built from the filename.
    storage_key: Mapped[str] = mapped_column(String(512), nullable=False, unique=True)
    mime_type: Mapped[str] = mapped_column(String(127), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)  # hex digest
    page_count: Mapped[int | None] = mapped_column(Integer)  # set by the parser
    effective_date: Mapped[date | None] = mapped_column(Date)  # when the policy applies from
    parser_version: Mapped[str | None] = mapped_column(String(32))  # re-ingest on change
    # When this version's vectors were verified in Pinecone. Search serves the newest
    # indexed version of each document (migration 0006).
    indexed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUIDBinary, ForeignKey("users.id", ondelete="SET NULL")
    )


class Chunk(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    __tablename__ = "chunks"
    __tenant_table_args__ = (
        # Chunks go with their version; re-ingesting replaces them rather than adding.
        tenant_foreign_key("document_version_id", "document_versions", ondelete="CASCADE"),
        # Makes ingestion idempotent: re-running a job cannot create a second chunk 0.
        UniqueConstraint("tenant_id", "document_version_id", "chunk_index"),
        CheckConstraint("`chunk_index` >= 0", name="chunk_index"),
        CheckConstraint("`token_count` >= 0", name="token_count"),
        CheckConstraint(
            "`page_start` IS NULL OR `page_start` >= 1",
            name="page_start",
        ),
        CheckConstraint(
            "`page_end` IS NULL OR (`page_start` IS NOT NULL AND `page_end` >= `page_start`)",
            name="page_end",
        ),
    )

    document_version_id: Mapped[uuid.UUID] = mapped_column(UUIDBinary, nullable=False)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(MEDIUMTEXT, nullable=False)  # up to 16 MB
    token_count: Mapped[int] = mapped_column(Integer, nullable=False)
    page_start: Mapped[int | None] = mapped_column(Integer)  # 1-based; None for TXT/MD
    page_end: Mapped[int | None] = mapped_column(Integer)
    # Heading path for citations, e.g. ["Travel", "Flights"]; [] when there is no heading.
    section_path: Mapped[list[Any]] = mapped_column(JSON, nullable=False, default=list)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)  # sha256 of text
    vector_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    embedding_model: Mapped[str | None] = mapped_column(String(100))  # set once embedded


class IngestionJob(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    __tablename__ = "ingestion_jobs"
    __tenant_table_args__ = (
        tenant_foreign_key("document_version_id", "document_versions", ondelete="CASCADE"),
        Index(None, "tenant_id", "document_version_id"),  # latest job for a version
        Index(None, "tenant_id", "status"),  # failed / stuck jobs
        CheckConstraint(_in("status", IngestionStatus), name="status"),
        CheckConstraint("`attempts` >= 0", name="attempts"),
    )

    document_version_id: Mapped[uuid.UUID] = mapped_column(UUIDBinary, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default=IngestionStatus.QUEUED)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Short and safe to show in the UI; stack traces go to the logs, never here.
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_detail: Mapped[str | None] = mapped_column(String(500))
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    celery_task_id: Mapped[str | None] = mapped_column(String(64))
