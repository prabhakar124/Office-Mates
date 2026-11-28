"""document_versions.indexed_at: when a version became searchable

Search serves, per document, the newest version whose indexing completed: while a new
version is processing, or if it failed, the previous one keeps answering. Versions
already indexed before this column existed (their chunks record an embedding model)
are backfilled.

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from officemates.db.types import UTCDateTime

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("document_versions", sa.Column("indexed_at", UTCDateTime(), nullable=True))
    op.execute(
        "UPDATE document_versions v SET v.indexed_at = v.updated_at "
        "WHERE EXISTS (SELECT 1 FROM chunks c "
        "WHERE c.document_version_id = v.id AND c.embedding_model IS NOT NULL)"
    )


def downgrade() -> None:
    op.drop_column("document_versions", "indexed_at")
