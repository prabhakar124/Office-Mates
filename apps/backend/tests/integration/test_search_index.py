"""Search indexing against the real Pinecone service.

Uses the small ``om-contract-test`` index (8 dimensions) with ``FakeEmbedder``, so no
model download and no extra index are needed. Every namespace is a throwaway
``ct_<time>_<id>_*`` one, deleted afterwards (and swept by the contract tests if a run
is interrupted). Needs ``PINECONE_API_KEY``; skipped without it, like the contract tests.

The last test is Phase 2's exit criterion: upload a PDF → the document becomes ``ready``
→ its vectors are in the tenant's namespace and its chunk text is in MySQL.
"""

from __future__ import annotations

import contextlib
import time
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from officemates.core.config import Settings
from officemates.core.tenancy import system_scope
from officemates.documents.models import Chunk
from officemates.identity.models import Tenant
from officemates.ingestion import pipeline as pipeline_module
from officemates.scripts import pinecone_index
from officemates.storage import S3ObjectStore
from officemates.vectors import VectorIndex, VectorIndexConfigError, VectorRecord
from officemates.workers import ingest
from officemates.workers.runtime import WorkerRuntime, set_runtime
from tests.fakes import FakeEmbedder
from tests.integration.conftest import DbUrls
from tests.integration.test_auth import API, db_rows, register
from tests.integration.test_documents_api import RecordingStore, _app, _upload
from tests.integration.test_tenant_isolation import run, with_session
from tests.parsing.builders import PdfBuilder

pinecone = pytest.importorskip("pinecone")
from tests.integration.test_pinecone_contract import (  # noqa: E402
    DIMENSION,
    INDEX_NAME,
    NAMESPACE_PREFIX,
    _api_key,
)

pytestmark = pytest.mark.pinecone

CONSISTENCY_TIMEOUT = 60.0


def eventually[T](read: Callable[[], T], done: Callable[[T], bool]) -> T:
    """Poll ``read`` until ``done`` holds: Pinecone serverless is eventually consistent."""
    deadline = time.monotonic() + CONSISTENCY_TIMEOUT
    value = read()
    while not done(value):
        if time.monotonic() > deadline:
            pytest.fail(f"Pinecone did not reach the expected state in time; last: {value}")
        time.sleep(1.0)
        value = read()
    return value


@pytest.fixture(scope="module")
def pinecone_settings() -> Settings:
    key = _api_key()
    if not key:
        pytest.skip("PINECONE_API_KEY not set (add it to the repository's .env)")
    client = pinecone.Pinecone(api_key=key)
    if not client.has_index(INDEX_NAME):  # same index and settings as the contract tests
        client.create_index(
            INDEX_NAME,
            dimension=DIMENSION,
            metric="cosine",
            spec=pinecone.ServerlessSpec(cloud="aws", region="us-east-1"),
        )
    return Settings(_env_file=None, pinecone_api_key=SecretStr(key), pinecone_index=INDEX_NAME)


@pytest.fixture(scope="module")
def vector_index(pinecone_settings: Settings) -> VectorIndex:
    return VectorIndex.connect(pinecone_settings, dimension=DIMENSION)


@pytest.fixture
def namespace(vector_index: VectorIndex) -> Iterator[str]:
    name = f"{NAMESPACE_PREFIX}{int(time.time())}_{uuid.uuid4().hex[:6]}_t"
    yield name
    with contextlib.suppress(pinecone.NotFoundError):
        vector_index._index.delete_namespace(name=name)


def _ids(index: VectorIndex, namespace: str, prefix: str) -> list[str]:
    return run(index.list_ids(namespace, prefix))


# ----------------------------------------------------------- the wrapper ----


def test_connect_checks_dimension_existence_and_key(pinecone_settings: Settings) -> None:
    with pytest.raises(VectorIndexConfigError, match=f"{DIMENSION}-d cosine.*needs 384-d"):
        VectorIndex.connect(pinecone_settings, dimension=384)

    missing = pinecone_settings.model_copy(
        update={"pinecone_index": f"om-missing-{uuid.uuid4().hex[:8]}"}
    )
    with pytest.raises(VectorIndexConfigError, match="does not exist"):
        VectorIndex.connect(missing, dimension=DIMENSION)

    wrong_key = pinecone_settings.model_copy(
        update={"pinecone_api_key": SecretStr("pcsk_not_a_real_key")}
    )
    with pytest.raises(VectorIndexConfigError):
        VectorIndex.connect(wrong_key, dimension=DIMENSION)


def test_upsert_list_and_delete_by_version_prefix(
    vector_index: VectorIndex, namespace: str
) -> None:
    records = [
        VectorRecord(f"v1#{i}", FakeEmbedder.vector(f"v1 {i}"), {"doc_type": "policy"})
        for i in range(3)
    ] + [VectorRecord("v2#0", FakeEmbedder.vector("v2"), {"doc_type": "sop"})]
    run(vector_index.upsert(namespace, records))
    eventually(lambda: _ids(vector_index, namespace, "v1#"), lambda ids: len(ids) == 3)

    assert run(vector_index.delete_prefix(namespace, "v1#")) == 3

    eventually(lambda: _ids(vector_index, namespace, "v1#"), lambda ids: ids == [])
    assert _ids(vector_index, namespace, "v2#") == ["v2#0"]  # other versions untouched
    assert _ids(vector_index, f"{namespace}_other", "v") == []  # unknown namespace: empty


def test_setup_script_check_never_creates_an_index(
    pinecone_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = pinecone_settings.model_copy(
        update={"pinecone_index": f"om-missing-{uuid.uuid4().hex[:8]}"}
    )
    monkeypatch.setattr(pinecone_index, "get_settings", lambda: missing)

    assert pinecone_index.main(["check"]) == 1
    assert not pinecone.Pinecone(api_key=_api_key()).has_index(missing.pinecone_index)


# ------------------------------------------- Phase 2 exit: upload to ready ----


def _pdf(text: str) -> bytes:
    b = PdfBuilder()
    b.text(72, 90, "Travel Policy", size=20, font="Helvetica-Bold")
    b.paragraph(72, 130, [text, "Receipts are required for every expense over ten pounds."])
    return b.build()


def _ingest(urls: DbUrls, tenant: str, job: str) -> Any:
    set_runtime(WorkerRuntime(urls.app, pool_size=1))
    try:
        return ingest.process_version.apply(args=[tenant, job]).get()
    finally:
        set_runtime(None)


@pytest.mark.integration
def test_uploaded_pdf_becomes_ready_with_vectors_in_its_tenant_namespace(
    migrated_db: DbUrls,
    s3_store: S3ObjectStore,
    vector_index: VectorIndex,
    namespace: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pipeline_module, "get_object_store", lambda: s3_store)
    monkeypatch.setattr(pipeline_module, "get_embedder", FakeEmbedder)
    monkeypatch.setattr(pipeline_module, "get_vector_index", lambda _dimension: vector_index)

    with _app(migrated_db, RecordingStore(s3_store)) as client:
        me = register(client)
        tenant = me["tenant"]["id"]

        async def use_test_namespace(session: AsyncSession) -> None:
            await session.execute(
                update(Tenant)
                .where(Tenant.id == uuid.UUID(tenant))
                .values(pinecone_namespace=namespace)
            )

        with system_scope("test.namespace"):
            run(with_session(migrated_db, use_test_namespace))

        v1 = _upload(client, "travel.pdf", _pdf("Employees may book economy flights.")).json()
        assert _ingest(migrated_db, tenant, v1["job"]["id"]) == "succeeded"

        detail = client.get(f"{API}/documents/{v1['document']['id']}").json()
        assert detail["status"] == "ready"
        chunks = db_rows(
            migrated_db,
            select(Chunk)
            .where(Chunk.document_version_id == uuid.UUID(v1["version"]["id"]))
            .order_by(Chunk.chunk_index),
        )
        assert chunks
        assert "Employees may book economy flights." in chunks[0].text  # text in MySQL
        v1_ids = _ids(vector_index, namespace, f"{v1['version']['id']}#")
        assert v1_ids == sorted(c.vector_id for c in chunks)  # vectors in Pinecone

        fetched = vector_index._index.fetch(ids=[chunks[0].vector_id], namespace=namespace)
        metadata = dict(fetched.vectors[chunks[0].vector_id].metadata)
        assert metadata["chunk_id"] == str(chunks[0].id)
        assert metadata["document_id"] == v1["document"]["id"]
        assert not any(chunks[0].text[:20] in str(v) for v in metadata.values())  # no text

        # A new version replaces the old one's vectors.
        v2 = client.post(
            f"{API}/documents/{v1['document']['id']}/versions",
            files={
                "file": (
                    "travel-2026.pdf",
                    _pdf("Business class needs approval."),
                    "application/pdf",
                )
            },
            headers={"X-CSRF-Token": client.cookies.get("om_csrf") or ""},
        ).json()
        assert _ingest(migrated_db, tenant, v2["job"]["id"]) == "succeeded"

        eventually(
            lambda: _ids(vector_index, namespace, f"{v1['version']['id']}#"), lambda ids: ids == []
        )
        assert _ids(vector_index, namespace, f"{v2['version']['id']}#")
        assert client.get(f"{API}/documents/{v1['document']['id']}").json()["status"] == "ready"


def test_metadata_can_be_replaced_in_place(vector_index: VectorIndex, namespace: str) -> None:
    run(
        vector_index.upsert(
            namespace, [VectorRecord("v1#0", FakeEmbedder.vector("x"), {"doc_type": "policy"})]
        )
    )
    eventually(lambda: _ids(vector_index, namespace, "v1#"), lambda ids: ids == ["v1#0"])

    run(vector_index.update_metadata(namespace, "v1#0", {"doc_type": "sop", "chunk_id": "c"}))

    def metadata() -> dict[str, Any]:
        fetched = vector_index._index.fetch(ids=["v1#0"], namespace=namespace)
        return dict(fetched.vectors["v1#0"].metadata or {})

    assert eventually(metadata, lambda m: m.get("doc_type") == "sop")["chunk_id"] == "c"
