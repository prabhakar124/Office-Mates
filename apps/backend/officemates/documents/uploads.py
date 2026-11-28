"""Upload validation (BLUEPRINT §6.1 step 1; §7 "Malicious files"). Runs before anything
is stored.

1. **Size**: read in 1 MB pieces and stop as soon as the limit is passed (the request
   body itself is also capped by ``UploadSizeLimitMiddleware``).
2. **Extension allowlist**: ``.pdf``, ``.docx``, ``.md``/``.markdown``, ``.txt``. The
   extension decides the type; the browser's Content-Type is ignored (it is just a claim).
3. **Content matches the type**: a PDF starts with ``%PDF-`` (only whitespace may come
   before it), a .docx is a zip package containing ``word/document.xml``, text decodes as
   text and is not secretly a PDF or zip. Executables are refused whatever they are named.
4. **The parser's own checks, early**: encrypted PDFs, the page limit, Word macros,
   ActiveX and zip bombs, so the uploader gets the reason now instead of a failed job.

The file name is kept only for display. It is reduced to a plain base name with control
characters removed, and never used to build a storage key.
"""

from __future__ import annotations

import hashlib
import unicodedata
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Protocol

from officemates.core.errors import AppError
from officemates.ingestion.errors import PermanentIngestionError
from officemates.parsing import DOCX_MIME, PDF_MIME
from officemates.parsing.pdf import inspect_pdf
from officemates.parsing.text import decode_text
from officemates.parsing.word import check_package

ALLOWED_EXTENSIONS: dict[str, str] = {
    ".pdf": PDF_MIME,
    ".docx": DOCX_MIME,
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".txt": "text/plain",
}
READ_CHUNK = 1024 * 1024
MAX_FILENAME = 255
_PDF = b"%PDF-"
_ZIP = b"PK\x03\x04"
# Windows PE, ELF, Mach-O (both byte orders, and fat binaries), and scripts.
_EXECUTABLES = (
    b"MZ",
    b"\x7fELF",
    b"\xca\xfe\xba\xbe",
    b"\xcf\xfa\xed\xfe",
    b"\xce\xfa\xed\xfe",
    b"#!",
)


class UploadRejectedError(AppError):
    status = 422
    code = "invalid-file"
    title = "The file was rejected"

    def __init__(self, detail: str | None = None, *, code: str | None = None) -> None:
        super().__init__(detail)
        if code is not None:
            self.code = code


class UploadTooLargeError(UploadRejectedError):
    status = 413
    code = "file-too-large"
    title = "The file is too large"


class UnsupportedUploadTypeError(UploadRejectedError):
    status = 415
    code = "unsupported-file-type"
    title = "This file type is not supported"
    detail = "Upload a PDF, Word (.docx), Markdown (.md) or text (.txt) file."


@dataclass(frozen=True, slots=True)
class ValidUpload:
    data: bytes
    filename: str
    mime_type: str
    sha256: str
    page_count: int | None  # PDFs only

    @property
    def size(self) -> int:
        return len(self.data)


class Readable(Protocol):
    async def read(self, size: int = -1) -> bytes: ...


def _limit_text(max_bytes: int) -> str:
    return f"The limit is {max_bytes / (1024 * 1024):g} MB."


async def read_limited(file: Readable, max_bytes: int) -> bytes:
    """The whole upload, or ``UploadTooLargeError`` as soon as it passes ``max_bytes``."""
    buffer = bytearray()
    while chunk := await file.read(READ_CHUNK):
        buffer += chunk
        if len(buffer) > max_bytes:
            raise UploadTooLargeError(_limit_text(max_bytes))
    return bytes(buffer)


def safe_filename(raw: str | None) -> str:
    """A display-only base name: no directories, no control or invisible characters."""
    name = (raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = unicodedata.normalize("NFC", name)
    name = "".join(ch for ch in name if unicodedata.category(ch)[0] != "C").strip(" .")
    if not name:
        return "upload"
    if len(name) > MAX_FILENAME:
        suffix = PurePosixPath(name).suffix[:16]
        name = name[: MAX_FILENAME - len(suffix)] + suffix
    return name


def _mismatch(kind: str) -> UploadRejectedError:
    return UploadRejectedError(
        f"The file's content does not match its extension: it is not a {kind} file.",
        code="file-type-mismatch",
    )


def validate_upload(
    raw_filename: str | None, data: bytes, *, max_bytes: int, max_pages: int
) -> ValidUpload:
    filename = safe_filename(raw_filename)
    mime = ALLOWED_EXTENSIONS.get(PurePosixPath(filename).suffix.lower())
    if mime is None:
        raise UnsupportedUploadTypeError
    if not data:
        raise UploadRejectedError("The file is empty.", code="empty-file")
    if len(data) > max_bytes:
        raise UploadTooLargeError(_limit_text(max_bytes))
    if data.startswith(_EXECUTABLES):
        raise UploadRejectedError(
            "Programs and scripts cannot be uploaded.", code="executable-file"
        )

    page_count: int | None = None
    try:
        if mime == PDF_MIME:
            header = data[:1024].find(_PDF)
            if header < 0 or data[:header].strip():
                raise _mismatch("PDF")
            page_count = inspect_pdf(data, max_pages=max_pages)
        elif mime == DOCX_MIME:
            if not data.startswith(_ZIP):
                raise _mismatch("Word (.docx)")
            check_package(data)
        else:
            if data.lstrip().startswith((_PDF, _ZIP)):
                raise _mismatch("text")
            decode_text(data)
    except PermanentIngestionError as exc:  # encrypted, macros, too many pages, unreadable...
        raise UploadRejectedError(exc.detail, code=exc.code) from exc

    return ValidUpload(
        data=data,
        filename=filename,
        mime_type=mime,
        sha256=hashlib.sha256(data).hexdigest(),
        page_count=page_count,
    )
