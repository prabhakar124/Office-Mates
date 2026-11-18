"""Document models (BLUEPRINT §4.2).

A ``Document`` is the thing people see in the Knowledge Hub ("Travel policy"). Each file
uploaded for it is a ``DocumentVersion``; uploading a newer copy adds a version instead of
replacing the document. The current version is the one with the highest ``version_no``.

Both tables are tenant-scoped, and a version references its document with a composite
``(tenant_id, document_id)`` foreign key, so it can never point at another tenant's
document, even through raw SQL.

Not here yet (added when the feature that needs them is built): tags, department and
visibility/ACLs (Phase 8), chunks and ingestion jobs (next Phase 2 steps).
"""

from __future__ import annotations

import uuid
from datetime import date
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from officemates.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from officemates.db.tenancy import TenantScopedMixin, tenant_foreign_key
from officemates.db.types import UUIDBinary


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
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUIDBinary, ForeignKey("users.id", ondelete="SET NULL")
    )
