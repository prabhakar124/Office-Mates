"""The re-queue script: documents whose job failed before indexing existed get a new job."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import update

from officemates.documents.models import IngestionJob, IngestionStatus
from officemates.ingestion.errors import EMBEDDING_UNAVAILABLE
from officemates.scripts.requeue_ingestion import requeue
from tests.integration.conftest import DbUrls
from tests.integration.test_ingestion_jobs import Ids, _execute, _new_job
from tests.integration.test_tenant_isolation import World
from tests.integration.test_tenant_isolation import world as world  # pytest fixture

pytestmark = pytest.mark.integration


def _fail(urls: DbUrls, ids: Ids, code: str) -> None:
    _execute(
        urls,
        ids,
        update(IngestionJob)
        .where(IngestionJob.id == ids.job)
        .values(status=IngestionStatus.FAILED, attempts=1, error_code=code, error_detail="x"),
    )


def test_failed_jobs_with_the_code_are_queued_again_once(migrated_db: DbUrls, world: World) -> None:
    waiting = _new_job(migrated_db, world.tenant_a)
    _fail(migrated_db, waiting, EMBEDDING_UNAVAILABLE)
    other_tenant = _new_job(migrated_db, world.tenant_b)
    _fail(migrated_db, other_tenant, EMBEDDING_UNAVAILABLE)
    unrelated = _new_job(migrated_db, world.tenant_a)
    _fail(migrated_db, unrelated, "unreadable-file")
    dispatched: list[IngestionJob] = []

    assert asyncio.run(requeue(migrated_db.app, EMBEDDING_UNAVAILABLE, None)) == (2, 0)  # dry run
    assert dispatched == []

    found, queued = asyncio.run(requeue(migrated_db.app, EMBEDDING_UNAVAILABLE, dispatched.append))

    assert (found, queued) == (2, 2)
    assert {(j.tenant_id, j.document_version_id) for j in dispatched} == {
        (world.tenant_a, waiting.version),
        (world.tenant_b, other_tenant.version),
    }
    assert all(j.status == IngestionStatus.QUEUED for j in dispatched)

    # Their versions now have queued jobs, so a second run adds nothing.
    assert asyncio.run(requeue(migrated_db.app, EMBEDDING_UNAVAILABLE, dispatched.append)) == (2, 0)
    assert len(dispatched) == 2
