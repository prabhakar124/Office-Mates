"""search() against the real MySQL, with documents indexed by the real ingestion job.

The embedder, file store and vector index are in-memory fakes (tests/fakes.py);
test_retrieval_leakage.py runs the isolation cases against the real Pinecone service.
FakeEmbedder maps identical text to identical vectors, so searching for a chunk's exact
text gives it a score of 1.0.
"""

from __future__ import annotations

import math
import uuid
from datetime import date
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from officemates.auth.dependencies import Principal
from officemates.core.tenancy import system_scope, tenant_scope
from officemates.db.tenancy import TenantIsolationError
from officemates.documents.models import Chunk, Document, DocumentStatus, DocumentVersion
from officemates.identity.models import Role, Tenant
from officemates.retrieval import search as search_module
from officemates.retrieval.scope import RetrievalScope, SearchFilters
from officemates.retrieval.search import MAX_TOP_K, RetrievedChunk
from officemates.retrieval.search import search as run_search
from officemates.vectors import VectorIndexQuotaError, VectorRecord, tenant_namespace
from tests.fakes import FakeEmbedder
from tests.integration.conftest import DbUrls
from tests.integration.test_ingestion_jobs import (
    Ids,
    Search,
    _chunks,
    _execute,
    _new_job,
    _storage_key,
    _task,
)
from tests.integration.test_ingestion_jobs import search as search  # pytest fixture
from tests.integration.test_ingestion_jobs import worker as worker  # pytest fixture
from tests.integration.test_tenant_isolation import World, run, with_session
from tests.integration.test_tenant_isolation import world as world  # pytest fixture
from tests.parsing.builders import PdfBuilder

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("worker")]

FLIGHTS = "Employees may book economy flights for short trips."
HOTELS = "Hotel stays must stay within the nightly cap."
TAXIS = "Keep every taxi receipt for the monthly claim."


def principal(tenant: uuid.UUID) -> Principal:
    return Principal(
        user_id=uuid.uuid4(),
        tenant_id=tenant,
        session_id=uuid.uuid4(),
        role=Role.MEMBER,
        email="m@example.com",
        display_name="M",
        tenant_name="T",
        tenant_slug="t",
    )


def find(
    urls: DbUrls, fakes: Search, tenant: uuid.UUID, query: str, **kwargs: Any
) -> list[RetrievedChunk]:
    """Search as a member of ``tenant``, the way the API will."""

    async def work(session: AsyncSession) -> list[RetrievedChunk]:
        scope = await RetrievalScope.for_principal(session, principal(tenant))
        return await run_search(
            session, scope, query, embedder=fakes.embedder, index=fakes.index, **kwargs
        )

    with tenant_scope(tenant):
        return run(with_session(urls, work, commit=False))


def indexed(
    urls: DbUrls,
    fakes: Search,
    tenant: uuid.UUID,
    text: str,
    *,
    doc_type: str = "other",
    effective: date | None = None,
    document: uuid.UUID | None = None,
) -> Ids:
    """A document (or a new version of one) containing ``text``, indexed and ready."""
    ids = _new_job(urls, tenant, document=document)
    _execute(
        urls, ids, update(Document).where(Document.id == ids.document).values(doc_type=doc_type)
    )
    if effective is not None:
        _execute(
            urls,
            ids,
            update(DocumentVersion)
            .where(DocumentVersion.id == ids.version)
            .values(effective_date=effective),
        )
    fakes.store.files[_storage_key(urls, ids)] = PdfBuilder().text(72, 100, text).build()
    assert _task(ids).get() == "succeeded"
    return ids


def versions(hits: list[RetrievedChunk]) -> list[uuid.UUID]:
    return [h.document_version_id for h in hits]


# ------------------------------------------------------------------ results ----


def test_search_returns_the_tenants_chunks_with_what_citations_need(
    migrated_db: DbUrls, world: World, search: Search
) -> None:
    ids = indexed(migrated_db, search, world.tenant_a, FLIGHTS, doc_type="policy")

    [hit] = find(migrated_db, search, world.tenant_a, FLIGHTS)

    assert (hit.document_id, hit.document_version_id) == (ids.document, ids.version)
    assert (hit.title, hit.doc_type, hit.text) == ("Travel policy", "policy", FLIGHTS)
    assert (hit.page_start, hit.page_end, hit.section_path) == (1, 1, ())
    assert math.isclose(hit.score, 1.0, abs_tol=1e-6)
    [chunk] = _chunks(migrated_db, ids)
    assert hit.chunk_id == chunk.id


def test_results_come_in_score_order(migrated_db: DbUrls, world: World, search: Search) -> None:
    flights = indexed(migrated_db, search, world.tenant_a, FLIGHTS)
    hotels = indexed(migrated_db, search, world.tenant_a, HOTELS)

    hits = find(migrated_db, search, world.tenant_a, HOTELS)

    assert versions(hits) == [hotels.version, flights.version]
    assert hits[0].score > hits[1].score


def test_typed_filters(migrated_db: DbUrls, world: World, search: Search) -> None:
    policy = indexed(
        migrated_db, search, world.tenant_a, FLIGHTS, doc_type="policy", effective=date(2026, 1, 1)
    )
    sop = indexed(
        migrated_db, search, world.tenant_a, HOTELS, doc_type="sop", effective=date(2025, 6, 1)
    )
    undated = indexed(migrated_db, search, world.tenant_a, TAXIS, doc_type="policy")

    def only(**filters: Any) -> set[uuid.UUID]:
        hits = find(migrated_db, search, world.tenant_a, FLIGHTS, filters=SearchFilters(**filters))
        return set(versions(hits))

    assert only(doc_type=["sop"]) == {sop.version}
    assert only(doc_type=["policy"]) == {policy.version, undated.version}
    assert only(document_id=[policy.document]) == {policy.version}
    assert only(effective_from=date(2026, 1, 1)) == {policy.version}  # undated: no match
    assert only(effective_to=date(2025, 12, 31)) == {sop.version}


def test_limits_and_empty_queries(migrated_db: DbUrls, world: World, search: Search) -> None:
    indexed(migrated_db, search, world.tenant_a, FLIGHTS)

    find(migrated_db, search, world.tenant_a, FLIGHTS, top_k=10_000)
    find(migrated_db, search, world.tenant_a, FLIGHTS, top_k=0)
    assert [q.top_k for q in search.index.queries] == [MAX_TOP_K, 1]

    assert find(migrated_db, search, world.tenant_a, "   ") == []
    assert len(search.index.queries) == 2  # a blank query never reaches Pinecone


def test_a_tenant_with_nothing_indexed_never_queries_pinecone(
    migrated_db: DbUrls, search: Search
) -> None:
    fresh = uuid.uuid4()

    async def create(session: AsyncSession) -> None:
        session.add(Tenant(id=fresh, name="Fresh", slug=f"fresh-{fresh.hex[:8]}"))

    with system_scope("test.tenant"):
        run(with_session(migrated_db, create))

    assert find(migrated_db, search, fresh, FLIGHTS) == []
    assert search.index.queries == []


# --------------------------------------------------- what search will not serve ----


def test_deleted_documents_are_never_returned(
    migrated_db: DbUrls, world: World, search: Search
) -> None:
    ids = indexed(migrated_db, search, world.tenant_a, FLIGHTS)
    _execute(
        migrated_db,
        ids,
        update(Document).where(Document.id == ids.document).values(status=DocumentStatus.DELETED),
    )

    assert find(migrated_db, search, world.tenant_a, FLIGHTS) == []  # its vectors still exist


def test_a_failed_newer_version_leaves_the_older_one_searchable(
    migrated_db: DbUrls, world: World, search: Search
) -> None:
    v1 = indexed(migrated_db, search, world.tenant_a, FLIGHTS)
    v2 = _new_job(migrated_db, world.tenant_a, document=v1.document)
    search.store.files[_storage_key(migrated_db, v2)] = PdfBuilder().text(72, 100, HOTELS).build()
    search.index.fail_after_upsert = VectorIndexQuotaError("quota")
    assert _task(v2).get() == "failed"
    search.index.fail_after_upsert = None

    assert versions(find(migrated_db, search, world.tenant_a, FLIGHTS)) == [v1.version]
    # v2's text finds nothing of v2: its vectors were discarded and it was never indexed.
    assert versions(find(migrated_db, search, world.tenant_a, HOTELS)) == [v1.version]


def test_a_lingering_vector_of_a_replaced_version_is_dropped(
    migrated_db: DbUrls, world: World, search: Search
) -> None:
    v1 = indexed(migrated_db, search, world.tenant_a, FLIGHTS)
    [old_chunk] = _chunks(migrated_db, v1)
    v2 = indexed(migrated_db, search, world.tenant_a, HOTELS, document=v1.document)
    # Pinecone is eventually consistent: put v1's deleted record back, as if still visible.
    run(
        search.index.upsert(
            tenant_namespace(world.tenant_a),
            [
                VectorRecord(
                    old_chunk.vector_id,
                    FakeEmbedder.vector(FLIGHTS),
                    {"chunk_id": str(old_chunk.id)},
                )
            ],
        )
    )

    hits = find(migrated_db, search, world.tenant_a, FLIGHTS)

    assert v1.version not in versions(hits)
    assert versions(hits) == [v2.version]


# ----------------------------------------------------------------- isolation ----


class Recorder:
    def __init__(self) -> None:
        self.warnings: list[tuple[str, dict[str, Any]]] = []

    def warning(self, event: str, **fields: Any) -> None:
        self.warnings.append((event, fields))

    def info(self, event: str, **fields: Any) -> None:
        pass


def _chunk(urls: DbUrls, ids: Ids) -> Chunk:
    [chunk] = _chunks(urls, ids)
    return chunk


def test_a_planted_vector_pointing_at_another_tenants_chunk_loads_nothing(
    migrated_db: DbUrls, world: World, search: Search, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = indexed(migrated_db, search, world.tenant_a, FLIGHTS)
    theirs = indexed(migrated_db, search, world.tenant_b, FLIGHTS)  # the same text
    their_chunk = _chunk(migrated_db, theirs)
    planted = VectorRecord(
        their_chunk.vector_id, FakeEmbedder.vector(FLIGHTS), {"chunk_id": str(their_chunk.id)}
    )
    run(search.index.upsert(tenant_namespace(world.tenant_a), [planted]))
    recorder = Recorder()
    monkeypatch.setattr(search_module, "log", recorder)

    hits = find(migrated_db, search, world.tenant_a, FLIGHTS)

    assert versions(hits) == [mine.version]
    assert their_chunk.id not in {h.chunk_id for h in hits}
    [(event, fields)] = recorder.warnings
    assert event == "retrieval.unverified_matches"
    assert fields["reasons"] == {"not-found": 1}


def test_a_forged_record_cannot_hide_the_genuine_match(
    migrated_db: DbUrls, world: World, search: Search
) -> None:
    ids = indexed(migrated_db, search, world.tenant_a, FLIGHTS)
    chunk = _chunk(migrated_db, ids)
    # Same vector and the real chunk's id in its metadata; its id sorts first, so it
    # ranks ahead of the genuine record.
    forged = VectorRecord("!forged#0", FakeEmbedder.vector(FLIGHTS), {"chunk_id": str(chunk.id)})
    run(search.index.upsert(tenant_namespace(world.tenant_a), [forged]))

    hits = find(migrated_db, search, world.tenant_a, FLIGHTS)

    assert [h.chunk_id for h in hits] == [chunk.id]  # once, from its own record


def test_a_scope_cannot_be_used_in_another_tenants_scope(
    migrated_db: DbUrls, world: World, search: Search
) -> None:
    indexed(migrated_db, search, world.tenant_a, FLIGHTS)

    async def build(session: AsyncSession) -> RetrievalScope:
        return await RetrievalScope.for_principal(session, principal(world.tenant_a))

    with tenant_scope(world.tenant_a):
        scope = run(with_session(migrated_db, build, commit=False))

    async def use(session: AsyncSession) -> list[RetrievedChunk]:
        return await run_search(
            session, scope, FLIGHTS, embedder=search.embedder, index=search.index
        )

    with tenant_scope(world.tenant_b), pytest.raises(TenantIsolationError):
        run(with_session(migrated_db, use, commit=False))
    with pytest.raises(TenantIsolationError):  # nor outside any tenant scope
        run(with_session(migrated_db, use, commit=False))


def test_the_job_marks_versions_indexed_only_on_success(
    migrated_db: DbUrls, world: World, search: Search
) -> None:
    good = indexed(migrated_db, search, world.tenant_a, FLIGHTS)
    bad = _new_job(migrated_db, world.tenant_a)
    search.store.files[_storage_key(migrated_db, bad)] = PdfBuilder().text(72, 100, HOTELS).build()
    search.index.fail_after_upsert = VectorIndexQuotaError("quota")
    assert _task(bad).get() == "failed"

    async def indexed_at(session: AsyncSession) -> dict[uuid.UUID, Any]:
        rows = await session.execute(
            select(DocumentVersion.id, DocumentVersion.indexed_at).where(
                DocumentVersion.id.in_([good.version, bad.version])
            )
        )
        return dict(rows.all())

    with tenant_scope(world.tenant_a):
        stamps = run(with_session(migrated_db, indexed_at, commit=False))
    assert stamps[good.version] is not None
    assert stamps[bad.version] is None
