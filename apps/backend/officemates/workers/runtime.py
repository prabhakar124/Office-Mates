"""Running async database code from (synchronous) Celery tasks.

The data layer is async (SQLAlchemy + asyncmy), Celery tasks are not. Calling
``asyncio.run()`` per task would make a new event loop each time, and pooled asyncmy
connections cannot move between loops. So each worker process keeps one event loop
(``asyncio.Runner``) and one engine for its whole life, and tasks run their coroutines on
that loop.

The runtime is created lazily in the process that first needs it and is keyed by pid,
so the prefork pool's children never inherit the parent's loop or connections. It is not
for use from several threads at once (Celery's default prefork pool runs one task per
process at a time).
"""

from __future__ import annotations

import asyncio
import contextvars
import os
from collections.abc import Awaitable, Callable

from celery.signals import worker_process_shutdown
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from officemates.core.config import get_settings

# Every model, so the ORM can resolve all foreign keys (e.g. documents.created_by → users).
# The API gets this through its routers; a worker imports only its tasks.
from officemates.db import models as _all_models  # noqa: F401
from officemates.db.session import create_engine, create_session_factory


class WorkerRuntime:
    def __init__(self, database_url: str, *, pool_size: int = 2) -> None:
        self._runner = asyncio.Runner()
        self._database_url = database_url
        self._pool_size = pool_size
        self._engine: AsyncEngine | None = None
        self._factory: async_sessionmaker[AsyncSession] | None = None

    def run[T](self, work: Callable[[async_sessionmaker[AsyncSession]], Awaitable[T]]) -> T:
        """Run ``work(session_factory)`` to completion on this process's event loop.

        The coroutine runs in a copy of the *caller's* context: its tenant scope and log
        fields. Without ``context=``, ``asyncio.Runner`` reuses the context it captured on
        its first run, so every later task would run as the first task's tenant.
        """
        return self._runner.run(self._call(work), context=contextvars.copy_context())

    async def _call[T](self, work: Callable[[async_sessionmaker[AsyncSession]], Awaitable[T]]) -> T:
        if self._factory is None:  # created on the runner's loop, used only there
            self._engine = create_engine(
                self._database_url, pool_size=self._pool_size, max_overflow=0
            )
            self._factory = create_session_factory(self._engine)
        return await work(self._factory)

    def close(self) -> None:
        if self._engine is not None:
            self._runner.run(self._engine.dispose())
            self._engine = self._factory = None
        self._runner.close()


class WorkerNotConfiguredError(RuntimeError):
    pass


_runtime: WorkerRuntime | None = None
_runtime_pid: int | None = None


def get_runtime() -> WorkerRuntime:
    global _runtime, _runtime_pid  # one runtime per process, by design
    if _runtime is None or _runtime_pid != os.getpid():
        url = get_settings().database_url
        if url is None:
            raise WorkerNotConfiguredError("OM_DATABASE_URL must be set for the worker")
        _runtime, _runtime_pid = WorkerRuntime(url.get_secret_value()), os.getpid()
    return _runtime


def set_runtime(runtime: WorkerRuntime | None) -> None:
    """Replace this process's runtime (tests). ``None`` closes and forgets the current one."""
    global _runtime, _runtime_pid
    if runtime is None and _runtime is not None and _runtime_pid == os.getpid():
        _runtime.close()
    _runtime, _runtime_pid = runtime, (os.getpid() if runtime else None)


@worker_process_shutdown.connect
def _close_runtime(**_: object) -> None:
    set_runtime(None)
