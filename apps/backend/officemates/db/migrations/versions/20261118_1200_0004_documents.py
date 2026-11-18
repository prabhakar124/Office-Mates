"""documents and document_versions

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-18
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from officemates.db.types import UTCDateTime, UUIDBinary

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _timestamps() -> list[sa.Column[object]]:
    return [
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        "documents",
        sa.Column("id", UUIDBinary(), nullable=False),
        sa.Column("tenant_id", UUIDBinary(), nullable=False),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("doc_type", sa.String(32), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("created_by", UUIDBinary(), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_documents"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_documents_tenant_id_id"),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_documents_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["users.id"], name="fk_documents_created_by_users", ondelete="SET NULL"
        ),
        sa.CheckConstraint(
            "`status` IN ('queued', 'processing', 'ready', 'failed', 'deleted')",
            name="ck_documents_status",
        ),
        sa.CheckConstraint(
            "`doc_type` IN ('policy', 'handbook', 'sop', 'report', 'other')",
            name="ck_documents_doc_type",
        ),
    )
    op.create_index("ix_documents_tenant_id_status", "documents", ["tenant_id", "status"])

    op.create_table(
        "document_versions",
        sa.Column("id", UUIDBinary(), nullable=False),
        sa.Column("tenant_id", UUIDBinary(), nullable=False),
        sa.Column("document_id", UUIDBinary(), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("original_filename", sa.String(255), nullable=False),
        sa.Column("storage_key", sa.String(512), nullable=False),
        sa.Column("mime_type", sa.String(127), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("page_count", sa.Integer(), nullable=True),
        sa.Column("effective_date", sa.Date(), nullable=True),
        sa.Column("parser_version", sa.String(32), nullable=True),
        sa.Column("created_by", UUIDBinary(), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_document_versions"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_document_versions_tenant_id_id"),
        sa.UniqueConstraint(
            "tenant_id",
            "document_id",
            "version_no",
            name="uq_document_versions_tenant_id_document_id_version_no",
        ),
        sa.UniqueConstraint("storage_key", name="uq_document_versions_storage_key"),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_document_versions_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        # Composite: a version can only belong to a document of the same tenant.
        sa.ForeignKeyConstraint(
            ["tenant_id", "document_id"],
            ["documents.tenant_id", "documents.id"],
            name="fk_document_versions_tenant_id_document_id_documents",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name="fk_document_versions_created_by_users",
            ondelete="SET NULL",
        ),
        sa.CheckConstraint("`version_no` >= 1", name="ck_document_versions_version_no"),
        sa.CheckConstraint("`size_bytes` >= 0", name="ck_document_versions_size_bytes"),
        sa.CheckConstraint(
            "`page_count` IS NULL OR `page_count` >= 0", name="ck_document_versions_page_count"
        ),
    )
    op.create_index(
        "ix_document_versions_tenant_id_sha256", "document_versions", ["tenant_id", "sha256"]
    )


def downgrade() -> None:
    op.drop_table("document_versions")
    op.drop_table("documents")
