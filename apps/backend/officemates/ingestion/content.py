"""Pipeline steps that turn a stored file into chunk rows (BLUEPRINT §6.1 steps 2-4, 7).

``store_content`` parses the file's bytes, chunks the blocks and replaces the version's
chunks in MySQL, all inside the caller's transaction and tenant scope. It is
**idempotent**: running it again for the same version (a retry, a redelivered task)
deletes the previous rows first, so a version never has two chunk 0s, and a re-parse
that yields fewer chunks leaves no stale ones behind.

Embedding and indexing (Pinecone) come next; until they exist ``embedding_model`` stays
empty on every chunk. Parsing is CPU-bound and runs on the worker's event loop; the
worker runs one task per process, so nothing else waits on it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from officemates.chunking import (
    CHUNKER_VERSION,
    DEFAULT_CONFIG,
    ChunkDraft,
    ChunkingConfig,
    chunk_blocks,
)
from officemates.documents.models import Chunk, DocumentVersion, vector_id
from officemates.parsing import DEFAULT_MAX_PAGES, ParseReport, parse
from officemates.parsing.errors import NoTextFoundError


@dataclass(frozen=True, slots=True)
class StoredContent:
    chunks: int
    report: ParseReport


async def replace_chunks(
    session: AsyncSession, version: DocumentVersion, drafts: Sequence[ChunkDraft]
) -> None:
    """Make ``drafts`` the version's only chunks. The caller commits."""
    await session.execute(delete(Chunk).where(Chunk.document_version_id == version.id))
    session.add_all(
        Chunk(
            document_version_id=version.id,
            chunk_index=draft.index,
            text=draft.text,
            token_count=draft.token_count,
            page_start=draft.page_start,
            page_end=draft.page_end,
            section_path=list(draft.section_path),
            content_hash=draft.content_hash,
            vector_id=vector_id(version.id, draft.index),
        )
        for draft in drafts
    )
    await session.flush()


async def store_content(
    session: AsyncSession,
    version: DocumentVersion,
    data: bytes,
    *,
    config: ChunkingConfig = DEFAULT_CONFIG,
    max_pages: int = DEFAULT_MAX_PAGES,
) -> StoredContent:
    """Parse ``data`` (the version's file), chunk it and store the chunks."""
    parsed = parse(data, version.mime_type, max_pages=max_pages)
    drafts = chunk_blocks(parsed.blocks, config)
    if not drafts:
        raise NoTextFoundError
    await replace_chunks(session, version, drafts)
    version.page_count = parsed.page_count
    # Both versions: a change to either means this version's chunks are out of date.
    version.parser_version = f"{parsed.parser_version}/{CHUNKER_VERSION}"
    return StoredContent(chunks=len(drafts), report=parsed.report)
