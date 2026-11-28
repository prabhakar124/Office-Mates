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


# Jobs that failed before indexing existed carry this code; `requeue_ingestion` finds them.
EMBEDDING_UNAVAILABLE = "embedding-unavailable"


class SupersededVersionError(PermanentIngestionError):
    """A newer version of the document exists: only the latest version is searchable."""

    code = "superseded"
    detail = "A newer version of this document was uploaded, so this one is not indexed."


class SearchNotConfiguredError(PermanentIngestionError):
    code = "search-not-configured"
    detail = "Search indexing is not set up correctly. An administrator needs to fix it."


class SearchQuotaExceededError(PermanentIngestionError):
    code = "search-quota-exceeded"
    detail = "The search service's monthly quota is used up. Retry once it resets."


class StoredFileMissingError(PermanentIngestionError):
    code = "file-missing"
    detail = "The uploaded file is missing from storage. Upload it again."
