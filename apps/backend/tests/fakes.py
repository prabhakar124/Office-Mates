"""In-process stand-ins for the embedding model, the vector index and file storage.

ADR 003: anything a fake does must also be covered against the real service. The
operations ``MemoryVectorIndex`` offers (upsert, list by id prefix, delete) are exactly
the ones ``test_pinecone_contract.py`` and ``test_search_index.py`` check on Pinecone, and
``FakeEmbedder`` is 8-dimensional to fit the small ``om-contract-test`` index.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Sequence

from officemates.chunking import estimate_tokens
from officemates.storage import ObjectNotFoundError, StorageUnavailableError
from officemates.vectors import VectorRecord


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

    async def delete_prefix(self, namespace: str, prefix: str) -> int:
        ids = [i for i in self.namespaces.get(namespace, {}) if i.startswith(prefix)]
        await self.delete_ids(namespace, ids)
        return len(ids)

    def ids(self, namespace: str) -> list[str]:
        return sorted(self.namespaces.get(namespace, {}))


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
