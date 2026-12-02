"""Document upkeep tasks on the ``ingest`` queue: vector purge after a delete, and a
metadata refresh after an edit. Messages carry only ids; each task runs in the
document's tenant scope. Pinecone outages are retried with the ingest backoff; anything
else (quota, configuration) is logged and given up, because search already ignores
deleted documents and the edit itself is saved in MySQL.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from officemates.core.config import get_settings
from officemates.core.tenancy import tenant_scope
from officemates.embeddings import model_dimension
from officemates.ingestion.document_vectors import purge_document_vectors, sync_document_metadata
from officemates.vectors import (
    VectorIndex,
    VectorIndexError,
    VectorIndexUnavailableError,
    get_vector_index,
)
from officemates.workers.celery_app import celery_app
from officemates.workers.ingest import INGEST_QUEUE, MAX_RETRIES, backoff_seconds
from officemates.workers.runtime import get_runtime

log = structlog.get_logger(__name__)

PURGE_TASK = "ingest.purge_document_vectors"
SYNC_TASK = "ingest.sync_document_metadata"

Work = Callable[[async_sessionmaker[AsyncSession], uuid.UUID, VectorIndex], Awaitable[int]]


def _index() -> VectorIndex:
    # The dimension comes from the model's registry entry: no need to load the model.
    return get_vector_index(model_dimension(get_settings().embedding_model))


def _run(task: Any, tenant_id: str, document_id: str, work: Work) -> int:
    retries: int = task.request.retries
    with structlog.contextvars.bound_contextvars(tenant_id=tenant_id, document_id=document_id):
        try:
            with tenant_scope(uuid.UUID(tenant_id)):
                return get_runtime().run(
                    lambda factory: work(factory, uuid.UUID(document_id), _index())
                )
        except VectorIndexUnavailableError as exc:
            if retries >= MAX_RETRIES:
                log.error("vectors.upkeep_gave_up", task=task.name)
                raise
            raise task.retry(exc=exc, countdown=backoff_seconds(retries)) from exc
        except VectorIndexError:
            log.exception("vectors.upkeep_failed", task=task.name)
            return 0


@celery_app.task(bind=True, name=PURGE_TASK, max_retries=MAX_RETRIES, acks_late=True)
def purge_document_vectors_task(self: Any, tenant_id: str, document_id: str) -> int:
    return _run(self, tenant_id, document_id, lambda f, d, i: purge_document_vectors(f, d, index=i))


@celery_app.task(bind=True, name=SYNC_TASK, max_retries=MAX_RETRIES, acks_late=True)
def sync_document_metadata_task(self: Any, tenant_id: str, document_id: str) -> int:
    return _run(self, tenant_id, document_id, lambda f, d, i: sync_document_metadata(f, d, index=i))


def dispatch_vector_purge(tenant_id: uuid.UUID, document_id: uuid.UUID) -> None:
    purge_document_vectors_task.apply_async(
        args=[str(tenant_id), str(document_id)], queue=INGEST_QUEUE
    )


def dispatch_metadata_sync(tenant_id: uuid.UUID, document_id: uuid.UUID) -> None:
    sync_document_metadata_task.apply_async(
        args=[str(tenant_id), str(document_id)], queue=INGEST_QUEUE
    )
