"""Pinecone leakage tests (ADR 003): retrieval never returns another tenant's content.

Against the real Pinecone service, on the small ``om-contract-test`` index with
throwaway ``ct_<time>_<id>_*`` namespaces. Two tenants get the *same* text, indexed by
the real ingestion job, so their vectors are identical: if isolation ever failed, the
other tenant's chunk would rank exactly as high as your own. Needs ``PINECONE_API_KEY``.
"""

from __future__ import annotations

import contextlib
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from officemates.core.tenancy import system_scope, tenant_scope
from officemates.documents.models import Chunk, DocumentType
from officemates.identity.models import Tenant
from officemates.ingestion import pipeline as pipeline_module
from officemates.retrieval.scope import RetrievalScope, SearchFilters
from officemates.retrieval.search import MAX_TOP_K, RetrievedChunk
from officemates.retrieval.search import search as run_search
from officemates.vectors import VectorIndex, VectorRecord
from officemates.workers import ingest
from officemates.workers.runtime import WorkerRuntime, set_runtime
from tests.fakes import FakeEmbedder, MemoryStore
from tests.integration.conftest import DbUrls
from tests.integration.test_ingestion_jobs import Ids, _chunks, _new_job, _storage_key
from tests.integration.test_retrieval import principal
from tests.integration.test_search_index import eventually
from tests.integration.test_search_index import pinecone_settings as pinecone_settings
from tests.integration.test_search_index import vector_index as vector_index  # fixture
from tests.integration.test_tenant_isolation import World, run, with_session
from tests.integration.test_tenant_isolation import world as world  # pytest fixture
from tests.parsing.builders import PdfBuilder

pinecone = pytest.importorskip("pinecone")
from tests.integration.test_pinecone_contract import NAMESPACE_PREFIX  # noqa: E402

pytestmark = [pytest.mark.pinecone, pytest.mark.integration]

SHARED = "Employees may book economy flights for any trip under six hours."


@dataclass(frozen=True)
class Corpus:
    a: Ids
    b: Ids
    a_chunk: Chunk
    b_chunk: Chunk
    namespace_a: str
    namespace_b: str


@pytest.fixture(scope="module")
def corpus(migrated_db: DbUrls, world: World, vector_index: VectorIndex) -> Iterator[Corpus]:
    """The same document for tenants A and B, each indexed into its own namespace."""
    run_id = f"{NAMESPACE_PREFIX}{int(time.time())}_{uuid.uuid4().hex[:6]}"
    namespaces = {world.tenant_a: f"{run_id}_a", world.tenant_b: f"{run_id}_b"}

    async def assign(session: AsyncSession) -> None:
        for tenant, namespace in namespaces.items():
            await session.execute(
                update(Tenant).where(Tenant.id == tenant).values(pinecone_namespace=namespace)
            )

    with system_scope("test.namespaces"):
        run(with_session(migrated_db, assign))

    store = MemoryStore()
    indexed: dict[uuid.UUID, Ids] = {}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(pipeline_module, "get_object_store", lambda: store)
        mp.setattr(pipeline_module, "get_embedder", FakeEmbedder)
        mp.setattr(pipeline_module, "get_vector_index", lambda _dimension: vector_index)
        mp.setattr(ingest, "backoff_seconds", lambda _retries: 0)
        set_runtime(WorkerRuntime(migrated_db.app, pool_size=1))
        try:
            for tenant in namespaces:
                ids = _new_job(migrated_db, tenant)
                store.files[_storage_key(migrated_db, ids)] = (
                    PdfBuilder().text(72, 100, SHARED).build()
                )
                result = ingest.process_version.apply(args=[str(tenant), str(ids.job)])
                assert result.get() == "succeeded"
                indexed[tenant] = ids
        finally:
            set_runtime(None)

    a, b = indexed[world.tenant_a], indexed[world.tenant_b]
    [a_chunk], [b_chunk] = _chunks(migrated_db, a), _chunks(migrated_db, b)
    yield Corpus(a, b, a_chunk, b_chunk, namespaces[world.tenant_a], namespaces[world.tenant_b])

    for namespace in namespaces.values():
        with contextlib.suppress(pinecone.NotFoundError):
            vector_index._index.delete_namespace(name=namespace)


def find(
    urls: DbUrls, index: VectorIndex, tenant: uuid.UUID, query: str = SHARED, **kwargs: Any
) -> list[RetrievedChunk]:
    async def work(session: AsyncSession) -> list[RetrievedChunk]:
        scope = await RetrievalScope.for_principal(session, principal(tenant))
        return await run_search(
            session, scope, query, embedder=FakeEmbedder(), index=index, **kwargs
        )

    with tenant_scope(tenant):
        return run(with_session(urls, work, commit=False))


def chunk_ids(hits: list[RetrievedChunk]) -> set[uuid.UUID]:
    return {h.chunk_id for h in hits}


# --------------------------------------------------- at the Pinecone layer ----


def test_identical_vectors_never_cross_namespaces(
    migrated_db: DbUrls, world: World, vector_index: VectorIndex, corpus: Corpus
) -> None:
    """Before any MySQL check: Pinecone itself only answers from the scope's namespace."""

    async def scope_of(session: AsyncSession) -> RetrievalScope:
        return await RetrievalScope.for_principal(session, principal(world.tenant_a))

    with tenant_scope(world.tenant_a):
        scope = run(with_session(migrated_db, scope_of, commit=False))
    vector = FakeEmbedder.vector(SHARED)

    matches = eventually(
        lambda: run(vector_index.query(scope, vector, top_k=MAX_TOP_K)), lambda m: len(m) > 0
    )

    assert {m.id for m in matches} == {corpus.a_chunk.vector_id}
    assert all(m.metadata["document_id"] == str(corpus.a.document) for m in matches)


# ------------------------------------------------------- through search() ----


def test_each_tenant_finds_only_its_own_chunk(
    migrated_db: DbUrls, world: World, vector_index: VectorIndex, corpus: Corpus
) -> None:
    hits_a = eventually(lambda: find(migrated_db, vector_index, world.tenant_a), bool)
    hits_b = eventually(lambda: find(migrated_db, vector_index, world.tenant_b), bool)

    assert chunk_ids(hits_a) == {corpus.a_chunk.id}
    assert chunk_ids(hits_b) == {corpus.b_chunk.id}
    assert hits_a[0].score == pytest.approx(hits_b[0].score)  # same text, same score


@pytest.mark.parametrize(
    "filters",
    [
        "theirs",  # name the other tenant's document
        "both",  # mix theirs with ours
        "every type",  # widest possible type filter
    ],
)
def test_hostile_filters_cannot_reach_another_tenant(
    migrated_db: DbUrls, world: World, vector_index: VectorIndex, corpus: Corpus, filters: str
) -> None:
    chosen = {
        "theirs": SearchFilters(document_id=[corpus.b.document]),
        "both": SearchFilters(document_id=[corpus.a.document, corpus.b.document]),
        "every type": SearchFilters(doc_type=list(DocumentType)),
    }[filters]
    expected = set() if filters == "theirs" else {corpus.a_chunk.id}

    hits = find(migrated_db, vector_index, world.tenant_a, filters=chosen)

    assert chunk_ids(hits) == expected
    assert corpus.b_chunk.id not in chunk_ids(hits)


def test_an_oversized_top_k_is_capped_and_stays_in_scope(
    migrated_db: DbUrls, world: World, vector_index: VectorIndex, corpus: Corpus
) -> None:
    hits = find(migrated_db, vector_index, world.tenant_a, top_k=10_000)
    assert len(hits) <= MAX_TOP_K
    assert chunk_ids(hits) == {corpus.a_chunk.id}


def test_a_planted_vector_pointing_at_another_tenants_chunk_loads_nothing(
    migrated_db: DbUrls, world: World, vector_index: VectorIndex, corpus: Corpus
) -> None:
    """Even if a record naming B's chunk got into A's namespace, A never sees B's text."""
    planted = VectorRecord(
        id=corpus.b_chunk.vector_id,
        values=FakeEmbedder.vector(SHARED),  # ranks exactly as high as A's own chunk
        metadata={"chunk_id": str(corpus.b_chunk.id), "document_id": str(corpus.b.document)},
    )
    run(vector_index.upsert(corpus.namespace_a, [planted]))
    try:
        eventually(
            lambda: run(vector_index.list_ids(corpus.namespace_a, f"{corpus.b.version}#")),
            lambda ids: ids == [planted.id],
        )

        hits = find(migrated_db, vector_index, world.tenant_a)

        assert chunk_ids(hits) == {corpus.a_chunk.id}
        assert all(h.text == SHARED and h.document_id == corpus.a.document for h in hits)
    finally:
        run(vector_index.delete_ids(corpus.namespace_a, [planted.id]))
