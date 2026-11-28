"""The ingest queue without a database: routing, backoff, and retries when MySQL is down."""

from __future__ import annotations

import subprocess
import sys
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy.exc import OperationalError

from officemates.auth.dependencies import has_role
from officemates.core.config import Settings
from officemates.core.tenancy import current_tenant_id
from officemates.documents.models import IngestionJob
from officemates.identity.models import Role
from officemates.ingestion.errors import ERROR_DETAIL_MAX, TransientIngestionError
from officemates.ingestion.jobs import Outcome, RunResult
from officemates.workers import ingest
from officemates.workers.celery_app import create_celery
from officemates.workers.runtime import set_runtime


def test_ingest_tasks_route_to_the_ingest_queue() -> None:
    app = create_celery(Settings(_env_file=None, redis_url=SecretStr("redis://x:6379/0")))
    assert app.conf.task_routes == {"ingest.*": {"queue": "ingest"}}
    assert "officemates.workers.ingest" in app.conf.include
    # A healthy task must never be re-delivered to a second worker while it runs.
    longest_task = max(app.conf.task_time_limit, ingest.TIME_LIMIT_SECONDS)
    longest_wait = longest_task + ingest.BACKOFF_MAX_SECONDS
    assert app.conf.broker_transport_options["visibility_timeout"] > longest_wait


def test_task_is_late_acked_with_bounded_retries() -> None:
    assert ingest.process_version.name == "ingest.process_version"
    assert ingest.process_version.acks_late is True
    assert ingest.process_version.max_retries == ingest.MAX_RETRIES
    assert ingest.process_version.soft_time_limit < ingest.process_version.time_limit
    assert ingest.process_version.time_limit == ingest.TIME_LIMIT_SECONDS


@pytest.mark.parametrize("retries", range(10))
def test_backoff_is_exponential_jittered_and_capped(retries: int) -> None:
    ceiling = min(ingest.BACKOFF_MAX_SECONDS, ingest.BACKOFF_BASE_SECONDS * 2**retries)
    delays = [ingest.backoff_seconds(retries) for _ in range(200)]
    assert all(ceiling / 2 <= d <= ceiling for d in delays)
    assert len(set(delays)) > 1  # jittered, not a fixed schedule


def test_dispatch_sends_ids_only_with_the_stored_task_id(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(ingest.process_version, "apply_async", lambda **kw: sent.append(kw))
    job = IngestionJob(id=uuid.uuid4(), tenant_id=uuid.uuid4(), celery_task_id="task-123")
    ingest.dispatch_ingestion(job)
    assert sent == [
        {"args": [str(job.tenant_id), str(job.id)], "task_id": "task-123", "queue": "ingest"}
    ]


def test_error_detail_is_truncated_for_the_ui() -> None:
    err = TransientIngestionError("x" * 2000, code="c" * 100)
    assert len(err.detail) == ERROR_DETAIL_MAX
    assert len(err.code) == 64


@pytest.mark.parametrize(
    ("role", "minimum", "allowed"),
    [
        (Role.OWNER, Role.EDITOR, True),
        (Role.EDITOR, Role.EDITOR, True),
        (Role.MEMBER, Role.EDITOR, False),
        (Role.VIEWER, Role.EDITOR, False),
        (Role.ADMIN, Role.OWNER, False),
    ],
)
def test_has_role(role: Role, minimum: Role, allowed: bool) -> None:
    assert has_role(role, minimum) is allowed


# ------------------------------------------------- task behaviour, fake runtime ----


class FakeRuntime:
    """Stands in for the database: each call pops the next scripted result."""

    def __init__(self, *script: RunResult | BaseException) -> None:
        self.script = list(script)
        self.calls: list[uuid.UUID | None] = []  # tenant scope seen on each call

    def run(self, _work: Any) -> RunResult:
        self.calls.append(current_tenant_id())
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step

    def close(self) -> None:
        pass


@pytest.fixture
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(ingest, "backoff_seconds", lambda _retries: 0)
    yield
    set_runtime(None)


def _apply(tenant: uuid.UUID) -> Any:
    # .apply() runs eagerly in-process; Celery runs eager retries inline too.
    return ingest.process_version.apply(args=[str(tenant), str(uuid.uuid4())])


def _db_down() -> OperationalError:
    return OperationalError("SELECT 1", {}, ConnectionError("MySQL went away"))


@pytest.mark.usefixtures("no_backoff")
def test_task_runs_in_the_messages_tenant_scope() -> None:
    tenant = uuid.uuid4()
    runtime = FakeRuntime(RunResult(Outcome.SUCCEEDED))
    set_runtime(runtime)  # type: ignore[arg-type]
    assert _apply(tenant).get() == "succeeded"
    assert runtime.calls == [tenant]
    assert current_tenant_id() is None  # and leaves it afterwards


@pytest.mark.usefixtures("no_backoff")
def test_task_reschedules_when_the_job_is_requeued() -> None:
    runtime = FakeRuntime(RunResult(Outcome.RETRY), RunResult(Outcome.SUCCEEDED))
    set_runtime(runtime)  # type: ignore[arg-type]
    assert _apply(uuid.uuid4()).get() == "succeeded"
    assert len(runtime.calls) == 2


@pytest.mark.usefixtures("no_backoff")
def test_database_outage_retries_the_whole_attempt() -> None:
    runtime = FakeRuntime(_db_down(), _db_down(), RunResult(Outcome.SUCCEEDED))
    set_runtime(runtime)  # type: ignore[arg-type]
    assert _apply(uuid.uuid4()).get() == "succeeded"
    assert len(runtime.calls) == 3


@pytest.mark.usefixtures("no_backoff")
def test_database_outage_gives_up_after_max_retries() -> None:
    runtime = FakeRuntime(*[_db_down() for _ in range(ingest.MAX_RETRIES + 1)])
    set_runtime(runtime)  # type: ignore[arg-type]
    result = _apply(uuid.uuid4())
    assert result.failed()
    assert isinstance(result.result, OperationalError)
    assert len(runtime.calls) == ingest.MAX_RETRIES + 1


def test_worker_modules_alone_resolve_every_foreign_key() -> None:
    """A worker imports only its tasks, not the API routers that pull in every model.

    Run in a fresh interpreter: this test process has imported everything already.
    """
    code = (
        "import officemates.workers.ingest\n"
        "from officemates.db.base import Base\n"
        "for table in Base.metadata.sorted_tables:\n"  # what a flush resolves
        "    for fk in table.foreign_keys:\n"
        "        fk.column\n"
    )
    argv = [sys.executable, "-c", code]
    done = subprocess.run(argv, capture_output=True, text=True, check=False)  # noqa: S603 - fixed argv
    assert done.returncode == 0, done.stderr
