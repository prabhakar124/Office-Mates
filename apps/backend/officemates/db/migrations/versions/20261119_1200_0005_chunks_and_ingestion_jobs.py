"""chunks and ingestion_jobs

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-19
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import MEDIUMTEXT

from officemates.db.types import UTCDateTime, UUIDBinary

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _timestamps() -> list[sa.Column[object]]:
    return [
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        "chunks",
        sa.Column("id", UUIDBinary(), nullable=False),
        sa.Column("tenant_id", UUIDBinary(), nullable=False),
        sa.Column("document_version_id", UUIDBinary(), nullable=False),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("text", MEDIUMTEXT(), nullable=False),
        sa.Column("token_count", sa.Integer(), nullable=False),
        sa.Column("page_start", sa.Integer(), nullable=True),
        sa.Column("page_end", sa.Integer(), nullable=True),
        sa.Column("section_path", sa.JSON(), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("vector_id", sa.String(64), nullable=False),
        sa.Column("embedding_model", sa.String(100), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_chunks"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_chunks_tenant_id_id"),
        sa.UniqueConstraint(
            "tenant_id",
            "document_version_id",
            "chunk_index",
            name="uq_chunks_tenant_id_document_version_id_chunk_index",
        ),
        sa.UniqueConstraint("vector_id", name="uq_chunks_vector_id"),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_chunks_tenant_id_tenants", ondelete="RESTRICT"
        ),
        # Composite: a chunk can only belong to a version of the same tenant.
        sa.ForeignKeyConstraint(
            ["tenant_id", "document_version_id"],
            ["document_versions.tenant_id", "document_versions.id"],
            name="fk_chunks_tenant_id_document_version_id_document_versions",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("`chunk_index` >= 0", name="ck_chunks_chunk_index"),
        sa.CheckConstraint("`token_count` >= 0", name="ck_chunks_token_count"),
        sa.CheckConstraint(
            "`page_start` IS NULL OR `page_start` >= 1", name="ck_chunks_page_start"
        ),
        sa.CheckConstraint(
            "`page_end` IS NULL OR (`page_start` IS NOT NULL AND `page_end` >= `page_start`)",
            name="ck_chunks_page_end",
        ),
    )

    op.create_table(
        "ingestion_jobs",
        sa.Column("id", UUIDBinary(), nullable=False),
        sa.Column("tenant_id", UUIDBinary(), nullable=False),
        sa.Column("document_version_id", UUIDBinary(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("error_detail", sa.String(500), nullable=True),
        sa.Column("started_at", UTCDateTime(), nullable=True),
        sa.Column("finished_at", UTCDateTime(), nullable=True),
        sa.Column("celery_task_id", sa.String(64), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_ingestion_jobs"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_ingestion_jobs_tenant_id_id"),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_ingestion_jobs_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        # Composite: a job can only belong to a version of the same tenant. The name is the
        # one SQLAlchemy derives; the full form is longer than MySQL's 64-character limit.
        sa.ForeignKeyConstraint(
            ["tenant_id", "document_version_id"],
            ["document_versions.tenant_id", "document_versions.id"],
            name="fk_ingestion_jobs_tenant_id_document_version_id_document_d76f",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "`status` IN ('queued', 'running', 'succeeded', 'failed')",
            name="ck_ingestion_jobs_status",
        ),
        sa.CheckConstraint("`attempts` >= 0", name="ck_ingestion_jobs_attempts"),
    )
    op.create_index(
        "ix_ingestion_jobs_tenant_id_document_version_id",
        "ingestion_jobs",
        ["tenant_id", "document_version_id"],
    )
    op.create_index("ix_ingestion_jobs_tenant_id_status", "ingestion_jobs", ["tenant_id", "status"])


def downgrade() -> None:
    op.drop_table("ingestion_jobs")
    op.drop_table("chunks")
