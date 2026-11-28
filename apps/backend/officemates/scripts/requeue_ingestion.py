"""Queue ingestion again for documents whose job failed with a given error code.

    uv run python -m officemates.scripts.requeue_ingestion              # embedding-unavailable
    uv run python -m officemates.scripts.requeue_ingestion --code search-quota-exceeded
    uv run python -m officemates.scripts.requeue_ingestion --dry-run

    # inside Docker Compose
    docker compose run --rm worker python -m officemates.scripts.requeue_ingestion

Documents uploaded before search indexing existed ended with ``embedding-unavailable``.
For each failed job with the code, a new queued job is created for its document version
(the failed job stays as history) and sent to the worker, exactly like the "retry"
endpoint. A version that already has a newer job, or whose document was deleted, is
skipped. Needs the database and the broker (Redis).
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid
from collections.abc import Callable

from sqlalchemy import select

from officemates.core.config import get_settings
from officemates.core.errors import NotFoundError
from officemates.core.tenancy import system_scope, tenant_scope
from officemates.db.session import create_engine, create_session_factory
from officemates.documents.models import IngestionJob, IngestionStatus
from officemates.ingestion.errors import EMBEDDING_UNAVAILABLE
from officemates.ingestion.jobs import JobNotRetryableError, retry_job


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="requeue_ingestion", description=__doc__.splitlines()[0])
    p.add_argument("--code", default=EMBEDDING_UNAVAILABLE, help="error code of the failed jobs")
    p.add_argument("--dry-run", action="store_true", help="only count them")
    return p


async def requeue(
    database_url: str,
    code: str,
    dispatch: Callable[[IngestionJob], None] | None,
) -> tuple[int, int]:
    """(jobs found, jobs queued). ``dispatch=None`` only counts."""
    engine = create_engine(database_url, pool_size=1, max_overflow=0)
    factory = create_session_factory(engine)
    try:
        async with factory() as session:
            with system_scope("scripts.requeue_ingestion"):
                found: list[tuple[uuid.UUID, uuid.UUID]] = [
                    (job_id, tenant_id)
                    for job_id, tenant_id in await session.execute(
                        select(IngestionJob.id, IngestionJob.tenant_id)
                        .where(
                            IngestionJob.status == IngestionStatus.FAILED,
                            IngestionJob.error_code == code,
                        )
                        .order_by(IngestionJob.created_at)
                    )
                ]
        queued = 0
        if dispatch is None:
            return len(found), queued
        for job_id, tenant_id in found:
            with tenant_scope(tenant_id):
                async with factory() as session:
                    try:
                        job = await retry_job(session, job_id)
                        await session.commit()
                    except (JobNotRetryableError, NotFoundError):
                        continue  # a newer job exists for the version, or it is gone
            dispatch(job)
            queued += 1
        return len(found), queued
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = get_settings()
    if settings.database_url is None:
        print("OM_DATABASE_URL is not set.", file=sys.stderr)
        return 2
    dispatch: Callable[[IngestionJob], None] | None = None
    if not args.dry_run:
        from officemates.workers.ingest import dispatch_ingestion  # needs the broker

        dispatch = dispatch_ingestion
    found, queued = asyncio.run(
        requeue(settings.database_url.get_secret_value(), args.code, dispatch)
    )
    if args.dry_run:
        print(f"{found} failed job(s) with code {args.code!r}.")
    else:
        print(f"Queued {queued} of {found} failed job(s) with code {args.code!r}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
