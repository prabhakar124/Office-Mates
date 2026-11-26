"""Parse → chunk → store against the real MySQL: idempotent replacement, version metadata,
and tenant isolation of the chunk rows."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from officemates.chunking import ChunkingConfig, chunk_blocks
from officemates.core.tenancy import tenant_scope
from officemates.documents.models import Chunk, Document, DocumentVersion, vector_id
from officemates.ingestion.content import replace_chunks, store_content
from officemates.parsing import parse
from officemates.parsing.errors import NoTextFoundError
from tests.integration.conftest import DbUrls
from tests.integration.test_tenant_isolation import World, run, with_session
from tests.integration.test_tenant_isolation import world as world  # pytest fixture
from tests.parsing.builders import PdfBuilder

pytestmark = pytest.mark.integration
SMALL = ChunkingConfig(target_tokens=60, max_tokens=90, min_tokens=10, overlap_tokens=10)
MARKDOWN = (
    "# Travel Policy\n\nThis policy covers all business travel by Acme staff.\n\n"
    "## Flights\n\n"
    + " ".join(f"Rule {n} says economy class is the default for short trips." for n in range(12))
    + "\n\n## Hotels\n\nStay within the nightly cap for your grade.\n"
)


def _version(urls: DbUrls, tenant: uuid.UUID, mime: str = "text/markdown") -> uuid.UUID:
    async def work(session: AsyncSession) -> uuid.UUID:
        doc = Document(title="Travel policy")
        session.add(doc)
        await session.flush()
        version = DocumentVersion(
            document_id=doc.id,
            version_no=1,
            original_filename="travel.md",
            storage_key=f"tenant/{tenant}/{uuid.uuid4()}",
            mime_type=mime,
            size_bytes=1,
            sha256="e" * 64,
        )
        session.add(version)
        await session.flush()
        return version.id

    with tenant_scope(tenant):
        return run(with_session(urls, work))


def _store(urls: DbUrls, tenant: uuid.UUID, version_id: uuid.UUID, data: bytes) -> int:
    async def work(session: AsyncSession) -> int:
        version = await session.get(DocumentVersion, version_id)
        assert version is not None
        return (await store_content(session, version, data, config=SMALL)).chunks

    with tenant_scope(tenant):
        return run(with_session(urls, work))


def _chunks(urls: DbUrls, tenant: uuid.UUID, version_id: uuid.UUID) -> list[Chunk]:
    async def work(session: AsyncSession) -> list[Chunk]:
        rows = await session.scalars(
            select(Chunk).where(Chunk.document_version_id == version_id).order_by(Chunk.chunk_index)
        )
        return list(rows.all())

    with tenant_scope(tenant):
        return run(with_session(urls, work, commit=False))


def _version_row(urls: DbUrls, tenant: uuid.UUID, version_id: uuid.UUID) -> DocumentVersion:
    async def work(session: AsyncSession) -> DocumentVersion:
        version = await session.get(DocumentVersion, version_id)
        assert version is not None
        return version

    with tenant_scope(tenant):
        return run(with_session(urls, work, commit=False))


def test_chunks_are_stored_with_their_metadata(migrated_db: DbUrls, world: World) -> None:
    version = _version(migrated_db, world.tenant_a)

    stored = _store(migrated_db, world.tenant_a, version, MARKDOWN.encode())

    chunks = _chunks(migrated_db, world.tenant_a, version)
    assert len(chunks) == stored >= 3
    assert [c.chunk_index for c in chunks] == list(range(stored))
    assert [c.vector_id for c in chunks] == [vector_id(version, i) for i in range(stored)]
    assert ["Travel Policy", "Flights"] in [c.section_path for c in chunks]
    assert chunks[-1].section_path == ["Travel Policy", "Hotels"]
    assert all(c.embedding_model is None for c in chunks)  # not embedded yet
    assert all(c.token_count <= SMALL.max_tokens for c in chunks)
    row = _version_row(migrated_db, world.tenant_a, version)
    assert row.parser_version == "parse-1/chunk-1"
    assert row.page_count is None  # Markdown has no pages


def test_storing_again_replaces_instead_of_duplicating(migrated_db: DbUrls, world: World) -> None:
    version = _version(migrated_db, world.tenant_a)
    _store(migrated_db, world.tenant_a, version, MARKDOWN.encode())
    first = _chunks(migrated_db, world.tenant_a, version)

    _store(migrated_db, world.tenant_a, version, MARKDOWN.encode())  # a retried job

    second = _chunks(migrated_db, world.tenant_a, version)
    assert [(c.chunk_index, c.text, c.content_hash) for c in second] == [
        (c.chunk_index, c.text, c.content_hash) for c in first
    ]
    assert {c.id for c in second}.isdisjoint({c.id for c in first})  # rows were replaced

    _store(migrated_db, world.tenant_a, version, b"# Short\n\nNow just one line.\n")

    assert [c.text for c in _chunks(migrated_db, world.tenant_a, version)] == [
        "# Short\n\nNow just one line."
    ]  # no stale chunks from the longer version


def test_pdf_page_count_and_chunk_pages(migrated_db: DbUrls, world: World) -> None:
    b = PdfBuilder()
    for n in (1, 2, 3):
        if n > 1:
            b.page()
        lines = [
            f"Page {NUMBERS[n]} explains how expenses are approved by",
            "managers and paid at the end of each month.",
        ]
        b.paragraph(72, 100, lines)
    version = _version(migrated_db, world.tenant_a, mime="application/pdf")

    _store(migrated_db, world.tenant_a, version, b.build())

    chunks = _chunks(migrated_db, world.tenant_a, version)
    assert chunks[0].page_start == 1
    assert chunks[-1].page_end == 3
    assert _version_row(migrated_db, world.tenant_a, version).page_count == 3


NUMBERS = ["zero", "one", "two", "three"]


def test_text_free_document_stores_nothing(migrated_db: DbUrls, world: World) -> None:
    version = _version(migrated_db, world.tenant_a)
    with pytest.raises(NoTextFoundError):
        _store(migrated_db, world.tenant_a, version, b"<!-- nothing visible -->")
    assert _chunks(migrated_db, world.tenant_a, version) == []


def test_another_tenant_cannot_replace_or_attach_chunks(migrated_db: DbUrls, world: World) -> None:
    version_id = _version(migrated_db, world.tenant_a)
    _store(migrated_db, world.tenant_a, version_id, MARKDOWN.encode())
    before = len(_chunks(migrated_db, world.tenant_a, version_id))

    async def hijack(session: AsyncSession) -> None:
        # Tenant B holding tenant A's version id (never possible through the API).
        version = DocumentVersion(id=version_id)
        await replace_chunks(session, version, [])  # the delete is scoped to tenant B
        await session.commit()

    with tenant_scope(world.tenant_b):
        run(with_session(migrated_db, hijack, commit=False))
    assert len(_chunks(migrated_db, world.tenant_a, version_id)) == before

    async def attach(session: AsyncSession) -> None:
        version = DocumentVersion(id=version_id)
        drafts = chunk_blocks(parse(b"Injected text.", "text/plain").blocks)
        await replace_chunks(session, version, drafts)

    # New rows are stamped with tenant B; the composite (tenant_id, version) foreign key
    # then refuses them, because the version belongs to tenant A.
    with tenant_scope(world.tenant_b), pytest.raises(IntegrityError):
        run(with_session(migrated_db, attach))
