"""The Pinecone wrapper without the network: names, metadata, batching, error sorting."""

from __future__ import annotations

import asyncio
import uuid
from datetime import date
from types import SimpleNamespace
from typing import Any

import pinecone
import pytest
from pydantic import SecretStr

from officemates import vectors
from officemates.core.config import Settings
from officemates.scripts import pinecone_index
from officemates.vectors import (
    DELETE_BATCH,
    UPSERT_BATCH,
    VectorIndex,
    VectorIndexConfigError,
    VectorIndexError,
    VectorIndexQuotaError,
    VectorIndexUnavailableError,
    VectorRecord,
    chunk_metadata,
    classify,
    tenant_namespace,
    version_prefix,
)

VERSION = uuid.UUID("01a2213a-0691-72a6-ba92-7185b2946ca4")


def test_names() -> None:
    tenant = uuid.UUID("12345678-1234-5678-1234-567812345678")
    assert tenant_namespace(tenant) == "t_12345678-1234-5678-1234-567812345678"
    assert version_prefix(VERSION) == f"{VERSION}#"
    assert len(tenant_namespace(tenant)) <= 64  # fits tenants.pinecone_namespace


def test_metadata_is_small_and_filter_only() -> None:
    ids = {"document_id": uuid.uuid4(), "document_version_id": VERSION, "chunk_id": uuid.uuid4()}

    full = chunk_metadata(**ids, doc_type="policy", effective_date=date(2026, 1, 1), page_start=3)
    bare = chunk_metadata(**ids, doc_type="other", effective_date=None, page_start=None)

    assert full == {
        "document_id": str(ids["document_id"]),
        "document_version_id": str(VERSION),
        "chunk_id": str(ids["chunk_id"]),
        "doc_type": "policy",
        "effective_date": 20260101,  # an integer, so range filters work
        "page_start": 3,
    }
    assert set(bare) == {"document_id", "document_version_id", "chunk_id", "doc_type"}


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (pinecone.RateLimitError(), VectorIndexUnavailableError),
        (pinecone.ServiceError(), VectorIndexUnavailableError),
        (pinecone.ApiError("unavailable", 503), VectorIndexUnavailableError),
        (pinecone.PineconeTimeoutError("slow"), VectorIndexUnavailableError),
        (pinecone.PineconeConnectionError("refused"), VectorIndexUnavailableError),
        (ConnectionResetError("reset"), VectorIndexUnavailableError),
        (RuntimeError("something new"), VectorIndexUnavailableError),
        (
            pinecone.ForbiddenError("over", body={"error": {"code": "QUOTA_EXCEEDED"}}),
            VectorIndexQuotaError,
        ),
        (pinecone.PaymentRequiredError(), VectorIndexQuotaError),
        (pinecone.ForbiddenError("no access to this project"), VectorIndexConfigError),
        (pinecone.UnauthorizedError(), VectorIndexConfigError),
        (pinecone.NotFoundError(), VectorIndexConfigError),
        (pinecone.ApiError("dimension mismatch", 400), VectorIndexConfigError),
        (pinecone.PineconeError("bad config"), VectorIndexConfigError),
    ],
)
def test_errors_are_sorted_into_retry_or_stop(
    error: BaseException, kind: type[VectorIndexError]
) -> None:
    assert type(classify(error)) is kind


# ------------------------------------------------------------- batching ----


class SdkIndex:
    """Records the calls the wrapper makes on the SDK's index object."""

    def __init__(self, ids: list[str] | None = None, *, raise_on: str = "") -> None:
        self.upserts: list[dict[str, Any]] = []
        self.deletes: list[list[str]] = []
        self.ids = ids or []
        self.raise_on = raise_on

    def upsert(self, *, vectors: list[dict[str, Any]], namespace: str, show_progress: bool) -> None:
        if self.raise_on == "upsert":
            raise pinecone.RateLimitError()
        self.upserts.append({"n": len(vectors), "namespace": namespace, "progress": show_progress})

    def delete(self, *, ids: list[str], namespace: str) -> None:
        if self.raise_on == "delete":
            raise pinecone.NotFoundError()  # the namespace does not exist
        self.deletes.append(ids)

    def list(self, *, prefix: str, namespace: str) -> list[Any]:
        if self.raise_on == "list":
            raise pinecone.NotFoundError()
        matching = [i for i in self.ids if i.startswith(prefix)]
        pages = [matching[i : i + 2] for i in range(0, len(matching), 2)]  # pages of 2
        return [SimpleNamespace(vectors=[SimpleNamespace(id=i) for i in page]) for page in pages]


def _records(n: int) -> list[VectorRecord]:
    return [VectorRecord(f"{VERSION}#{i}", [0.0] * 8, {"doc_type": "x"}) for i in range(n)]


def test_upserts_go_in_batches_without_progress_bars() -> None:
    sdk = SdkIndex()
    asyncio.run(
        VectorIndex(sdk, name="i", dimension=8).upsert("ns", _records(UPSERT_BATCH * 2 + 50))
    )
    assert [(u["n"], u["namespace"], u["progress"]) for u in sdk.upserts] == [
        (UPSERT_BATCH, "ns", False),
        (UPSERT_BATCH, "ns", False),
        (50, "ns", False),
    ]


def test_deletes_go_in_batches_of_pineconess_limit() -> None:
    sdk = SdkIndex()
    ids = [f"{VERSION}#{i}" for i in range(DELETE_BATCH * 2 + 500)]
    asyncio.run(VectorIndex(sdk, name="i", dimension=8).delete_ids("ns", ids))
    assert [len(batch) for batch in sdk.deletes] == [DELETE_BATCH, DELETE_BATCH, 500]


def test_listing_by_prefix_reads_every_page() -> None:
    sdk = SdkIndex([f"{VERSION}#{i}" for i in range(5)] + ["other#0"])
    index = VectorIndex(sdk, name="i", dimension=8)
    assert asyncio.run(index.list_ids("ns", f"{VERSION}#")) == [f"{VERSION}#{i}" for i in range(5)]
    assert asyncio.run(index.delete_prefix("ns", f"{VERSION}#")) == 5


def test_a_missing_namespace_is_simply_empty() -> None:
    assert (
        asyncio.run(
            VectorIndex(SdkIndex(raise_on="list"), name="i", dimension=8).list_ids("ns", "x#")
        )
        == []
    )
    asyncio.run(
        VectorIndex(SdkIndex(raise_on="delete"), name="i", dimension=8).delete_ids("ns", ["x#0"])
    )


def test_sdk_errors_on_calls_are_classified() -> None:
    index = VectorIndex(SdkIndex(raise_on="upsert"), name="i", dimension=8)
    with pytest.raises(VectorIndexUnavailableError):
        asyncio.run(index.upsert("ns", _records(1)))


# ------------------------------------------------------------- connecting ----


class Client:
    """Stands in for ``pinecone.Pinecone``: one described index, or an error."""

    description: Any = SimpleNamespace(dimension=8, metric="cosine", host="h.pinecone.io")
    error: BaseException | None = None

    def __init__(self, api_key: str) -> None:
        self.api_key = api_key

    def describe_index(self, name: str) -> Any:
        if Client.error is not None:
            raise Client.error
        return Client.description

    def Index(self, host: str) -> Any:
        return SimpleNamespace(host=host)


def _settings(key: str | None = "pc-test", index: str | None = "om-chunks-test-v1") -> Settings:
    return Settings(
        _env_file=None,
        pinecone_api_key=SecretStr(key) if key is not None else None,
        pinecone_index=index,
    )


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> type[Client]:
    monkeypatch.setattr(vectors, "Pinecone", Client)
    Client.description = SimpleNamespace(dimension=8, metric="cosine", host="h.pinecone.io")
    Client.error = None
    return Client


@pytest.mark.parametrize(
    "settings", [_settings(key=None), _settings(key=""), _settings(index=None)]
)
def test_connecting_needs_a_key_and_an_index_name(client: type[Client], settings: Settings) -> None:
    with pytest.raises(VectorIndexConfigError, match="not configured"):
        VectorIndex.connect(settings, dimension=8)


def test_connecting_checks_the_index_fits_the_model(client: type[Client]) -> None:
    index = VectorIndex.connect(_settings(), dimension=8)
    assert (index.name, index.dimension) == ("om-chunks-test-v1", 8)

    with pytest.raises(VectorIndexConfigError, match=r"8-d cosine.*needs 384-d"):
        VectorIndex.connect(_settings(), dimension=384)

    client.description = SimpleNamespace(dimension=8, metric="dotproduct", host="h")
    with pytest.raises(VectorIndexConfigError, match="dotproduct"):
        VectorIndex.connect(_settings(), dimension=8)


@pytest.mark.parametrize(
    ("error", "kind", "message"),
    [
        (pinecone.NotFoundError(), VectorIndexConfigError, "pinecone_index ensure"),
        (pinecone.UnauthorizedError(), VectorIndexConfigError, "key was rejected"),
        (pinecone.ServiceError(), VectorIndexUnavailableError, None),
    ],
)
def test_connection_failures(
    client: type[Client],
    error: BaseException,
    kind: type[VectorIndexError],
    message: str | None,
) -> None:
    client.error = error
    with pytest.raises(kind, match=message):
        VectorIndex.connect(_settings(), dimension=8)


def test_setup_script_needs_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pinecone_index, "get_settings", lambda: _settings(key=None))
    assert pinecone_index.main(["check"]) == 2

    unknown = _settings()
    unknown.embedding_model = "no-such/model"
    monkeypatch.setattr(pinecone_index, "get_settings", lambda: unknown)
    assert pinecone_index.main(["ensure"]) == 2
