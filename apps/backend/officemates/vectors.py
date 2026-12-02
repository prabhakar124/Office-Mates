"""Chunk vectors in Pinecone (ADR 003): the write side used by ingestion.

* One serverless index per environment and version (``om-chunks-{env}-v{n}``, cosine),
  created by ``python -m officemates.scripts.pinecone_index ensure``, never by the app.
* One namespace per tenant, ``t_{tenant_id}``, stored on ``tenants.pinecone_namespace``.
* Record ids are ``{document_version_id}#{chunk_index}`` (``Chunk.vector_id``), so every
  vector of a version can be listed and deleted by id prefix.
* Metadata is small and filter-only. **Chunk text is never sent**: it stays in MySQL and is
  loaded by ``chunk_id`` through the tenant-scoped ORM after retrieval.

Reading has one entry point, ``VectorIndex.query``, and it takes a ``RetrievalScope``
rather than a namespace: only the scope, built from the signed-in principal, decides
which namespace is read and which filters are mandatory.

The SDK is synchronous, so calls run in a worker thread. Failures are sorted into what
the ingestion job does about them:

* ``VectorIndexUnavailableError``: timeouts, connection errors, rate limits, 5xx. Retry.
* ``VectorIndexQuotaError``: the Starter plan's monthly quota is used up. Stop, say so.
* ``VectorIndexConfigError``: no key, a rejected key, a missing index, the wrong
  dimension, or a request Pinecone refuses. Stop: retrying cannot help.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from typing import Any

import structlog
from pinecone import (
    ApiError,
    ForbiddenError,
    NotFoundError,
    PaymentRequiredError,
    Pinecone,
    PineconeConnectionError,
    PineconeError,
    PineconeTimeoutError,
    RateLimitError,
    ServiceError,
    UnauthorizedError,
)

from officemates.core.config import Settings, get_settings
from officemates.retrieval.scope import RetrievalScope, SearchFilters

log = structlog.get_logger(__name__)

CLOUD, REGION = "aws", "us-east-1"  # the Starter plan's only region
METRIC = "cosine"
UPSERT_BATCH = 100  # a 384-d record is ~4 KB: far below 1,000 records / 2 MB per request
DELETE_BATCH = 1000  # Pinecone's limit of ids per delete
SETUP_HINT = "run: python -m officemates.scripts.pinecone_index ensure"

Metadata = dict[str, str | int | float | bool | list[str]]


class VectorIndexError(Exception):
    pass


class VectorIndexUnavailableError(VectorIndexError):
    pass


class VectorIndexQuotaError(VectorIndexError):
    pass


class VectorIndexConfigError(VectorIndexError):
    pass


def tenant_namespace(tenant_id: uuid.UUID) -> str:
    return f"t_{tenant_id}"


def version_prefix(document_version_id: uuid.UUID) -> str:
    return f"{document_version_id}#"


@dataclass(frozen=True, slots=True)
class VectorRecord:
    id: str
    values: list[float]
    metadata: Metadata


@dataclass(frozen=True, slots=True)
class VectorMatch:
    id: str
    score: float  # cosine similarity
    metadata: dict[str, Any]


def chunk_metadata(
    *,
    document_id: uuid.UUID,
    document_version_id: uuid.UUID,
    chunk_id: uuid.UUID,
    doc_type: str,
    effective_date: date | None,
    page_start: int | None,
) -> Metadata:
    """Filter fields only (BLUEPRINT §4.3). Tags, department and ACLs arrive in Phase 8."""
    metadata: Metadata = {
        "document_id": str(document_id),
        "document_version_id": str(document_version_id),
        "chunk_id": str(chunk_id),
        "doc_type": doc_type,
    }
    if effective_date is not None:  # an integer, so range filters work
        metadata["effective_date"] = int(effective_date.strftime("%Y%m%d"))
    if page_start is not None:
        metadata["page_start"] = page_start
    return metadata


def classify(exc: BaseException) -> VectorIndexError:
    """Map a Pinecone SDK (or network) failure onto retry / stop."""
    if isinstance(exc, VectorIndexError):
        return exc
    if isinstance(
        exc, (RateLimitError, ServiceError, PineconeTimeoutError, PineconeConnectionError)
    ):
        return VectorIndexUnavailableError(str(exc))
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return VectorIndexUnavailableError(str(exc))
    if isinstance(exc, (ForbiddenError, PaymentRequiredError)):
        text = f"{getattr(exc, 'error_code', '')} {getattr(exc, 'body', '')} {exc}".upper()
        if "QUOTA" in text or isinstance(exc, PaymentRequiredError):
            return VectorIndexQuotaError(str(exc))
        return VectorIndexConfigError(f"Pinecone refused the request: {exc}")
    if isinstance(exc, UnauthorizedError):
        return VectorIndexConfigError("the Pinecone API key was rejected")
    if isinstance(exc, ApiError):
        status = int(getattr(exc, "status_code", 0) or 0)
        if status == 429 or status >= 500:
            return VectorIndexUnavailableError(str(exc))
        return VectorIndexConfigError(f"Pinecone rejected the request ({status}): {exc}")
    if isinstance(exc, PineconeError):
        return VectorIndexConfigError(str(exc))
    return VectorIndexUnavailableError(f"{type(exc).__name__}: {exc}")  # unknown: retry


class VectorIndex:
    def __init__(self, index: Any, *, name: str, dimension: int) -> None:
        self._index = index
        self.name = name
        self.dimension = dimension

    @classmethod
    def connect(cls, settings: Settings, *, dimension: int) -> VectorIndex:
        """Open the configured index and check it matches the embedding model."""
        key = settings.pinecone_api_key.get_secret_value() if settings.pinecone_api_key else ""
        if not key or not settings.pinecone_index:
            raise VectorIndexConfigError(
                "Pinecone is not configured (OM_PINECONE_API_KEY, OM_PINECONE_INDEX)"
            )
        name = settings.pinecone_index
        try:
            client = Pinecone(api_key=key)
            description = client.describe_index(name)
        except NotFoundError as exc:
            raise VectorIndexConfigError(
                f"Pinecone index {name!r} does not exist; {SETUP_HINT}"
            ) from exc
        except Exception as exc:
            raise classify(exc) from exc
        if int(description.dimension or 0) != dimension or str(description.metric) != METRIC:
            raise VectorIndexConfigError(
                f"Pinecone index {name!r} is {description.dimension}-d {description.metric}; "
                f"the embedding model needs {dimension}-d {METRIC}. Build a new index version."
            )
        if not description.host:
            raise VectorIndexConfigError(f"Pinecone index {name!r} has no host yet; retry shortly")
        return cls(client.Index(host=description.host), name=name, dimension=dimension)

    async def _call(self, operation: Callable[[], Any]) -> Any:
        try:
            return await asyncio.to_thread(operation)
        except Exception as exc:
            error = classify(exc)
            log.warning(
                "vectors.error", index=self.name, kind=type(error).__name__, error=str(exc)[:300]
            )
            raise error from exc

    async def upsert(self, namespace: str, records: Sequence[VectorRecord]) -> None:
        for start in range(0, len(records), UPSERT_BATCH):
            batch = [
                {"id": r.id, "values": r.values, "metadata": r.metadata}
                for r in records[start : start + UPSERT_BATCH]
            ]

            def run(batch: list[dict[str, Any]] = batch) -> None:
                self._index.upsert(vectors=batch, namespace=namespace, show_progress=False)

            await self._call(run)

    async def list_ids(self, namespace: str, prefix: str) -> list[str]:
        def run() -> list[str]:
            try:
                pages = list(self._index.list(prefix=prefix, namespace=namespace))
            except NotFoundError:  # the namespace does not exist yet: nothing in it
                return []
            return [item.id for page in pages for item in page.vectors if item.id]

        result: list[str] = await self._call(run)
        return result

    async def delete_ids(self, namespace: str, ids: Sequence[str]) -> None:
        for start in range(0, len(ids), DELETE_BATCH):
            batch = list(ids[start : start + DELETE_BATCH])

            def run(batch: list[str] = batch) -> None:
                # NotFound: already gone, or the namespace never existed.
                with contextlib.suppress(NotFoundError):
                    self._index.delete(ids=batch, namespace=namespace)

            await self._call(run)

    async def update_metadata(self, namespace: str, record_id: str, metadata: Metadata) -> None:
        """Replace the filter fields of one record (its vector stays as it is)."""

        def run() -> None:
            self._index.update(id=record_id, set_metadata=metadata, namespace=namespace)

        await self._call(run)

    async def delete_prefix(self, namespace: str, prefix: str) -> int:
        ids = await self.list_ids(namespace, prefix)
        await self.delete_ids(namespace, ids)
        return len(ids)

    async def query(
        self,
        scope: RetrievalScope,
        vector: Sequence[float],
        *,
        top_k: int,
        filters: SearchFilters | None = None,
    ) -> list[VectorMatch]:
        """The only read. Namespace and mandatory filters come from ``scope``, never from
        the caller; ``filters`` are AND-ed after them."""
        if not isinstance(scope, RetrievalScope):  # a namespace string must never get in
            raise TypeError("VectorIndex.query needs a RetrievalScope")
        if scope.namespace is None:
            return []
        if len(vector) != self.dimension:
            raise ValueError(
                f"query vector has {len(vector)} dimensions, the index {self.dimension}"
            )
        namespace, flt = scope.namespace, scope.pinecone_filter(filters)

        def run() -> list[VectorMatch]:
            response = self._index.query(
                vector=list(vector),
                top_k=top_k,
                namespace=namespace,
                filter=flt,
                include_metadata=True,
                include_values=False,
            )
            return [
                VectorMatch(id=m.id, score=float(m.score or 0.0), metadata=dict(m.metadata or {}))
                for m in response.matches
            ]

        matches: list[VectorMatch] = await self._call(run)
        return matches


@lru_cache
def get_vector_index(dimension: int) -> VectorIndex:
    """This process's index connection (checked against ``dimension`` once)."""
    return VectorIndex.connect(get_settings(), dimension=dimension)
