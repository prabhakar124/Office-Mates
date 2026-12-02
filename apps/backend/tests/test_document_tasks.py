"""The document upkeep tasks without a database: retries and giving up."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest

from officemates.vectors import VectorIndexConfigError, VectorIndexUnavailableError
from officemates.workers import documents, ingest
from officemates.workers.runtime import set_runtime
from tests.test_ingest_unit import FakeRuntime


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(documents, "backoff_seconds", lambda _retries: 0)
    yield
    set_runtime(None)


def _apply(task: object) -> object:
    return task.apply(args=[str(uuid.uuid4()), str(uuid.uuid4())])  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "task", [documents.purge_document_vectors_task, documents.sync_document_metadata_task]
)
def test_upkeep_retries_while_pinecone_is_unavailable(task: object) -> None:
    runtime = FakeRuntime(VectorIndexUnavailableError("503"), 4)  # type: ignore[arg-type]
    set_runtime(runtime)  # type: ignore[arg-type]
    assert _apply(task).get() == 4  # type: ignore[attr-defined]
    assert len(runtime.calls) == 2


def test_upkeep_gives_up_on_configuration_errors() -> None:
    runtime = FakeRuntime(VectorIndexConfigError("no index"))
    set_runtime(runtime)  # type: ignore[arg-type]
    assert _apply(documents.purge_document_vectors_task).get() == 0  # type: ignore[attr-defined]
    assert len(runtime.calls) == 1


def test_upkeep_stops_after_max_retries() -> None:
    runtime = FakeRuntime(*[VectorIndexUnavailableError("503")] * (ingest.MAX_RETRIES + 1))
    set_runtime(runtime)  # type: ignore[arg-type]
    result = _apply(documents.purge_document_vectors_task)
    assert result.failed()  # type: ignore[attr-defined]
    assert len(runtime.calls) == ingest.MAX_RETRIES + 1


def test_tasks_go_to_the_ingest_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, object]] = []
    for task in (documents.purge_document_vectors_task, documents.sync_document_metadata_task):
        monkeypatch.setattr(task, "apply_async", lambda **kw: sent.append(kw))
    tenant, doc = uuid.uuid4(), uuid.uuid4()
    documents.dispatch_vector_purge(tenant, doc)
    documents.dispatch_metadata_sync(tenant, doc)
    assert sent == [{"args": [str(tenant), str(doc)], "queue": "ingest"}] * 2
