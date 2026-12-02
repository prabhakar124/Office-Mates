"""In-process stand-ins for the embedding model, the vector index and file storage.

ADR 003: anything a fake does must also be covered against the real service. The
operations ``MemoryVectorIndex`` offers (upsert, list by id prefix, delete, and query
with ``$eq``/``$in``/``$nin``/range/``$and`` filters) are exactly the ones
``test_pinecone_contract.py``, ``test_search_index.py`` and ``test_retrieval_leakage.py``
check on Pinecone, and ``FakeEmbedder`` is 8-dimensional to fit the small
``om-contract-test`` index.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from officemates.chunking import estimate_tokens
from officemates.retrieval.scope import RetrievalScope, SearchFilters
from officemates.storage import ObjectNotFoundError, StorageUnavailableError
from officemates.vectors import VectorMatch, VectorRecord


class FakeEmbedder:
    """Deterministic unit vectors from a hash of the text; no model, no CPU cost."""

    model = "test/fake-embedder-8d"
    dimension = 8
    max_input_tokens = 510

    def __init__(self) -> None:
        self.batches: list[int] = []

    def count_tokens(self, text: str) -> int:
        return estimate_tokens(text)

    @staticmethod
    def vector(text: str) -> list[float]:
        raw = [b - 127.5 for b in hashlib.sha256(text.encode()).digest()[:8]]
        norm = math.sqrt(sum(x * x for x in raw)) or 1.0
        return [x / norm for x in raw]

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        self.batches.append(len(texts))
        return [self.vector(t) for t in texts]

    async def embed_query(self, text: str) -> list[float]:
        return self.vector(text)


class MemoryVectorIndex:
    """Namespaces of records in memory.

    ``fail[operation]`` raises that error on every call of ``upsert``/``list``/``delete``.
    ``fail_after_upsert`` stores the records first and then raises: a partial write.
    ``lag`` makes the first N ``list_ids`` calls return nothing, like an index that has
    not caught up yet (Pinecone serverless is eventually consistent).
    """

    name = "memory"
    dimension = 8

    def __init__(self) -> None:
        self.namespaces: dict[str, dict[str, VectorRecord]] = {}
        self.fail: dict[str, BaseException] = {}
        self.fail_after_upsert: BaseException | None = None
        self.lag = 0
        self.queries: list[Query] = []
        # Runs right after a successful upsert, e.g. to delete the document mid-indexing.
        self.after_upsert: Callable[[], Awaitable[None]] | None = None

    def _check(self, operation: str) -> None:
        if operation in self.fail:
            raise self.fail[operation]

    async def upsert(self, namespace: str, records: Sequence[VectorRecord]) -> None:
        self._check("upsert")
        stored = self.namespaces.setdefault(namespace, {})
        for record in records:
            assert len(record.values) == self.dimension
            stored[record.id] = record
        if self.fail_after_upsert is not None:
            raise self.fail_after_upsert
        if self.after_upsert is not None:
            await self.after_upsert()

    async def list_ids(self, namespace: str, prefix: str) -> list[str]:
        self._check("list")
        if self.lag > 0:
            self.lag -= 1
            return []
        return sorted(i for i in self.namespaces.get(namespace, {}) if i.startswith(prefix))

    async def delete_ids(self, namespace: str, ids: Sequence[str]) -> None:
        self._check("delete")
        stored = self.namespaces.get(namespace, {})
        for record_id in ids:
            stored.pop(record_id, None)

    async def update_metadata(
        self, namespace: str, record_id: str, metadata: dict[str, Any]
    ) -> None:
        self._check("update")
        stored = self.namespaces.get(namespace, {})
        if record_id in stored:  # Pinecone ignores updates of unknown ids
            old = stored[record_id]
            stored[record_id] = VectorRecord(old.id, old.values, dict(metadata))

    async def delete_prefix(self, namespace: str, prefix: str) -> int:
        ids = [i for i in self.namespaces.get(namespace, {}) if i.startswith(prefix)]
        await self.delete_ids(namespace, ids)
        return len(ids)

    def ids(self, namespace: str) -> list[str]:
        return sorted(self.namespaces.get(namespace, {}))

    async def query(
        self,
        scope: RetrievalScope,
        vector: Sequence[float],
        *,
        top_k: int,
        filters: SearchFilters | None = None,
    ) -> list[VectorMatch]:
        if not isinstance(scope, RetrievalScope):
            raise TypeError("VectorIndex.query needs a RetrievalScope")
        flt = scope.pinecone_filter(filters)
        self.queries.append(Query(scope.namespace, top_k, flt))
        if scope.namespace is None:
            return []
        records = [
            r for r in self.namespaces.get(scope.namespace, {}).values() if matches(r.metadata, flt)
        ]
        ranked = sorted(records, key=lambda r: (-_dot(vector, r.values), r.id))[:top_k]
        return [VectorMatch(r.id, _dot(vector, r.values), dict(r.metadata)) for r in ranked]


@dataclass(frozen=True)
class Query:
    namespace: str | None
    top_k: int
    filter: dict[str, Any] | None


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def _compare(op: str, value: Any, arg: Any) -> bool:
    if op == "$eq":
        return bool(value == arg)
    if op == "$in":
        return value in arg
    if op == "$nin":
        return value not in arg
    if op == "$gte":
        return bool(value >= arg)
    if op == "$gt":
        return bool(value > arg)
    if op == "$lte":
        return bool(value <= arg)
    if op == "$lt":
        return bool(value < arg)
    raise ValueError(f"the fake does not support {op}")


def matches(metadata: dict[str, Any], flt: dict[str, Any] | None) -> bool:
    """Pinecone filter semantics for the operators we use; a missing field never matches."""
    if flt is None:
        return True
    if "$and" in flt:
        return all(matches(metadata, clause) for clause in flt["$and"])
    for field, condition in flt.items():
        value = metadata.get(field)
        if value is None:
            return False
        conditions = condition if isinstance(condition, dict) else {"$eq": condition}
        if not all(_compare(op, value, arg) for op, arg in conditions.items()):
            return False
    return True


class MemoryStore:
    """Files by key; ``broken`` makes every read fail like unreachable storage."""

    def __init__(self, files: dict[str, bytes] | None = None, *, broken: bool = False) -> None:
        self.files = files or {}
        self.broken = broken

    async def get(self, key: str) -> bytes:
        if self.broken:
            raise StorageUnavailableError
        if key not in self.files:
            raise ObjectNotFoundError(key)
        return self.files[key]
