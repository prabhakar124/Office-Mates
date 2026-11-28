"""Scoped semantic search over a tenant's documents (BLUEPRINT §6.2, MVP: dense only).

``search(session, scope, query)``:

1. embeds the query with the same model the documents were embedded with;
2. queries Pinecone through ``VectorIndex.query``, which reads only the scope's namespace
   with its mandatory clauses AND the caller's typed ``SearchFilters``;
3. **double-checks every match in MySQL** through the tenant-scoped ORM, keeping a match
   only if:

   * its chunk loads for this tenant at all (a vector that somehow came from elsewhere
     loads nothing; that is logged as a warning, because it should never happen);
   * the vector id is that chunk's own id (metadata cannot point at another chunk);
   * its document is not deleted (vectors linger until the delete flow removes them);
   * its version is the document's newest *indexed* version, so while a new version is
     processing, or if it failed, the previous one keeps answering;

4. returns the survivors in score order, with what citations need: text, title,
   section path and pages.

Thresholds, reranking and hybrid search come later (Phase 3 and 5); this returns what
the scope may see, ranked by similarity.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from officemates.documents.models import Chunk, Document, DocumentStatus, DocumentVersion
from officemates.embeddings import Embedder, get_embedder
from officemates.retrieval.scope import RetrievalScope, SearchFilters
from officemates.vectors import VectorMatch, get_vector_index

log = structlog.get_logger(__name__)

DEFAULT_TOP_K = 8  # MVP baseline (BLUEPRINT §6.2)
MAX_TOP_K = 50


class VectorReader(Protocol):
    """What search needs from the index: ``VectorIndex`` (or a test fake)."""

    async def query(
        self,
        scope: RetrievalScope,
        vector: Sequence[float],
        *,
        top_k: int,
        filters: SearchFilters | None = None,
    ) -> list[VectorMatch]: ...


@dataclass(frozen=True, slots=True)
class RetrievedChunk:
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    document_version_id: uuid.UUID
    title: str
    doc_type: str
    text: str
    section_path: tuple[str, ...]
    page_start: int | None
    page_end: int | None
    score: float  # cosine similarity of query and chunk


async def search(
    session: AsyncSession,
    scope: RetrievalScope,
    query: str,
    *,
    filters: SearchFilters | None = None,
    top_k: int = DEFAULT_TOP_K,
    embedder: Embedder | None = None,
    index: VectorReader | None = None,
) -> list[RetrievedChunk]:
    scope.ensure_current()
    text = query.strip()
    if not text or scope.namespace is None:  # nothing to ask, or nothing indexed yet
        return []
    top_k = max(1, min(int(top_k), MAX_TOP_K))
    embedder = embedder or get_embedder()
    index = index or get_vector_index(embedder.dimension)

    vector = await embedder.embed_query(text)
    matches = await index.query(scope, vector, top_k=top_k, filters=filters)
    return await _verified(session, matches)


async def _verified(session: AsyncSession, matches: Sequence[VectorMatch]) -> list[RetrievedChunk]:
    # Every match is checked on its own: a forged record claiming a real chunk's id must
    # be dropped without hiding that chunk's genuine match.
    candidates: list[tuple[VectorMatch, uuid.UUID]] = []
    dropped: Counter[str] = Counter()
    for match in matches:
        try:
            candidates.append((match, uuid.UUID(str(match.metadata.get("chunk_id")))))
        except ValueError:
            dropped["no-chunk-id"] += 1
    wanted = {chunk_id for _, chunk_id in candidates}

    rows = (
        (
            await session.execute(
                select(Chunk, DocumentVersion, Document)
                .join(DocumentVersion, DocumentVersion.id == Chunk.document_version_id)
                .join(Document, Document.id == DocumentVersion.document_id)
                .where(Chunk.id.in_(list(wanted)))
            )
        ).all()
        if wanted
        else []
    )
    found = {chunk.id: (chunk, version, document) for chunk, version, document in rows}

    document_ids = {document.id for _, _, document in found.values()}
    # Per document, the newest version whose indexing completed: the one search serves.
    searchable: dict[uuid.UUID, int] = (
        dict(
            (
                await session.execute(
                    select(DocumentVersion.document_id, func.max(DocumentVersion.version_no))
                    .where(
                        DocumentVersion.document_id.in_(list(document_ids)),
                        DocumentVersion.indexed_at.is_not(None),
                    )
                    .group_by(DocumentVersion.document_id)
                )
            ).all()
        )
        if document_ids
        else {}
    )

    results: list[RetrievedChunk] = []
    returned: set[uuid.UUID] = set()
    for match, chunk_id in candidates:
        row = found.get(chunk_id)
        if row is None:
            dropped["not-found"] += 1  # not this tenant's, or replaced by a re-ingest
            continue
        chunk, version, document = row
        if match.id != chunk.vector_id:
            dropped["id-mismatch"] += 1
        elif document.status == DocumentStatus.DELETED:
            dropped["deleted"] += 1
        elif version.indexed_at is None or searchable.get(document.id) != version.version_no:
            dropped["not-current"] += 1
        elif chunk.id in returned:
            dropped["duplicate"] += 1
        else:
            returned.add(chunk.id)
            results.append(
                RetrievedChunk(
                    chunk_id=chunk.id,
                    document_id=document.id,
                    document_version_id=version.id,
                    title=document.title,
                    doc_type=document.doc_type,
                    text=chunk.text,
                    section_path=tuple(str(s) for s in chunk.section_path),
                    page_start=chunk.page_start,
                    page_end=chunk.page_end,
                    score=match.score,
                )
            )

    suspicious = dropped["not-found"] + dropped["id-mismatch"] + dropped["no-chunk-id"]
    if suspicious:
        # Matches this tenant cannot load or that point at another record. Rare after a
        # re-ingest; anything else means an index problem worth looking at.
        log.warning("retrieval.unverified_matches", count=suspicious, reasons=dict(dropped))
    log.info("retrieval.search", matches=len(matches), returned=len(results), dropped=dict(dropped))
    return results
