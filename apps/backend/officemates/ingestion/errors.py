"""Ingestion failures, split into the two kinds the worker treats differently.

* ``TransientIngestionError``: worth another try (a timeout, a 5xx from the embedding
  provider, a dropped database connection). The job goes back to ``queued`` and is
  retried with exponential backoff until its retries run out.
* ``PermanentIngestionError``: retrying cannot help (an encrypted PDF, a file with no
  text). The job fails at once.

``code`` and ``detail`` are stored on the job and shown in the Knowledge Hub, so they must
be short and safe: no stack traces, file paths or provider responses. Those go to the logs.
"""

from __future__ import annotations

ERROR_CODE_MAX = 64
ERROR_DETAIL_MAX = 500


class IngestionError(Exception):
    code: str = "ingestion-failed"
    detail: str = "The document could not be processed."
    transient: bool = False

    def __init__(self, detail: str | None = None, *, code: str | None = None) -> None:
        self.detail = (detail or self.detail)[:ERROR_DETAIL_MAX]
        self.code = (code or self.code)[:ERROR_CODE_MAX]
        super().__init__(self.detail)


class TransientIngestionError(IngestionError):
    code = "temporarily-unavailable"
    detail = "A service needed for processing was unavailable. Retrying automatically."
    transient = True


class PermanentIngestionError(IngestionError):
    transient = False


class PipelineNotReadyError(PermanentIngestionError):
    """The parse → chunk → embed → index steps are not built yet (Phase 2, in progress)."""

    code = "pipeline-unavailable"
    detail = "Document processing is not available yet."
