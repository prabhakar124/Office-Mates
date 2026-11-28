"""The ``ingest`` queue: one task that runs one attempt of an ingestion job.

Messages carry only ids (``tenant_id``, ``job_id``), never file contents or text. The task
runs inside that tenant's scope, so a message naming the wrong tenant finds no job and is
skipped rather than touching another tenant's data.

Retries: a transient failure re-queues the job and re-schedules the task with exponential
backoff and jitter (about 10 s, 20 s, 40 s, 80 s, 160 s, capped at 10 minutes), up to
``MAX_RETRIES`` times; after that, or on a permanent failure, the job is ``failed``.
If the database itself is unreachable, the status cannot be written, so the whole attempt
is retried on the same schedule.

Known gap, closed by a ``maintenance`` beat job later: a job whose task was never
delivered (broker down right after the upload committed), or whose final attempt could
not reach the database, stays ``queued``/``running`` until swept.
"""

from __future__ import annotations

import random
import uuid
from typing import Any

import structlog
from celery.exceptions import SoftTimeLimitExceeded

from officemates.core.tenancy import tenant_scope
from officemates.documents.models import IngestionJob
from officemates.ingestion import pipeline as pipeline_module
from officemates.ingestion.jobs import TRANSIENT_EXCEPTIONS, Outcome, run_job
from officemates.workers.celery_app import celery_app
from officemates.workers.runtime import get_runtime

INGEST_QUEUE = "ingest"
TASK_NAME = "ingest.process_version"
MAX_RETRIES = 5
# Embedding a large document on the CPU takes minutes (about 1,500 chunks for 300 pages),
# so ingestion gets longer limits than the app default. Redis's visibility timeout
# (celery_app.py) must stay above TIME_LIMIT_SECONDS plus the longest backoff.
SOFT_TIME_LIMIT_SECONDS = 1740
TIME_LIMIT_SECONDS = 1800
BACKOFF_BASE_SECONDS = 10.0
BACKOFF_MAX_SECONDS = 600.0


def backoff_seconds(retries: int) -> float:
    """Delay before retry number ``retries + 1``: exponential, capped, with jitter.

    "Equal jitter": half the delay is fixed, half random, so retries from many jobs that
    failed together (a provider outage) spread out instead of arriving at once.
    """
    ceiling = min(BACKOFF_MAX_SECONDS, BACKOFF_BASE_SECONDS * 2.0**retries)
    return ceiling / 2 + random.uniform(0, ceiling / 2)  # noqa: S311 - not for security


def _is_transient(exc: BaseException) -> bool:
    return isinstance(exc, SoftTimeLimitExceeded)


@celery_app.task(
    bind=True,
    name=TASK_NAME,
    max_retries=MAX_RETRIES,
    acks_late=True,
    soft_time_limit=SOFT_TIME_LIMIT_SECONDS,
    time_limit=TIME_LIMIT_SECONDS,
)
def process_version(self: Any, tenant_id: str, job_id: str) -> str:
    task = self  # the bound celery.Task (Celery is untyped)
    request = task.request
    retries: int = request.retries
    can_retry = retries < MAX_RETRIES
    job = uuid.UUID(job_id)

    with structlog.contextvars.bound_contextvars(
        tenant_id=tenant_id, job_id=job_id, task_id=request.id, retries=retries
    ):
        try:
            with tenant_scope(uuid.UUID(tenant_id)):
                result = get_runtime().run(
                    lambda factory: run_job(
                        factory,
                        job,
                        pipeline=pipeline_module.default_pipeline,
                        can_retry=can_retry,
                        is_transient=_is_transient,
                    )
                )
        except (*TRANSIENT_EXCEPTIONS, SoftTimeLimitExceeded) as exc:
            # The job's status could not be read or written. Try the whole attempt again.
            structlog.get_logger(__name__).warning("ingest.attempt_aborted", exc_info=True)
            if not can_retry:
                raise
            raise task.retry(exc=exc, countdown=backoff_seconds(retries)) from exc

        if result.outcome == Outcome.RETRY:
            raise task.retry(countdown=backoff_seconds(retries))
        return result.outcome.value


def dispatch_ingestion(job: IngestionJob) -> None:
    """Send ``job`` to the ``ingest`` queue. Call only after the job row is committed."""
    process_version.apply_async(
        args=[str(job.tenant_id), str(job.id)],
        task_id=job.celery_task_id,
        queue=INGEST_QUEUE,
    )
