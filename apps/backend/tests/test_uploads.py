"""Upload validation and the upload body size limit, without a database or storage."""

from __future__ import annotations

import asyncio
import hashlib
import re
from typing import Any

import pytest
from reportlab.lib.pdfencrypt import StandardEncryption
from starlette.types import Message, Receive, Scope, Send

from officemates.core.middleware import UploadSizeLimitMiddleware
from officemates.documents.uploads import (
    UnsupportedUploadTypeError,
    UploadRejectedError,
    UploadTooLargeError,
    read_limited,
    safe_filename,
    validate_upload,
)
from tests.parsing.builders import PdfBuilder, docx_bytes, rezip

MB = 1024 * 1024


def _pdf(pages: int = 1, **kwargs: Any) -> bytes:
    b = PdfBuilder(**kwargs)
    for n in range(pages):
        if n:
            b.page()
        b.text(72, 100, f"Page {n + 1} of the travel policy.")
    return b.build()


def _docx() -> bytes:
    return docx_bytes(lambda d: d.add_paragraph("Hello."))


def _check(name: str, data: bytes, *, max_pages: int = 300) -> Any:
    return validate_upload(name, data, max_bytes=MB, max_pages=max_pages)


# ---------------------------------------------------------------- filenames ----


@pytest.mark.parametrize(
    ("raw", "safe"),
    [
        ("Travel Policy.pdf", "Travel Policy.pdf"),
        ("C:\\fakepath\\report.pdf", "report.pdf"),  # browsers on Windows
        ("../../etc/passwd.txt", "passwd.txt"),
        ("notes\x00\x1b[31m.md", "notes[31m.md"),  # control characters removed
        ("bad" + chr(0x202E) + "fdp.exe.txt", "badfdp.exe.txt"),  # bidi override removed
        ("   ", "upload"),
        (None, "upload"),
    ],
)
def test_safe_filename(raw: str | None, safe: str) -> None:
    assert safe_filename(raw) == safe


def test_long_filename_keeps_its_extension() -> None:
    name = safe_filename("x" * 400 + ".docx")
    assert len(name) == 255
    assert name.endswith(".docx")


# --------------------------------------------------------------- validation ----


@pytest.mark.parametrize(
    ("name", "data", "mime"),
    [
        ("policy.pdf", _pdf(2), "application/pdf"),
        ("policy.PDF", _pdf(), "application/pdf"),
        (
            "handbook.docx",
            _docx(),
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ),
        ("readme.md", b"# Leave\n\nTwenty days.", "text/markdown"),
        ("readme.markdown", b"# Leave", "text/markdown"),
        ("notes.txt", "Caf\u00e9 notes".encode("cp1252"), "text/plain"),
    ],
)
def test_accepted_files(name: str, data: bytes, mime: str) -> None:
    upload = _check(name, data)
    assert upload.mime_type == mime
    assert upload.sha256 == hashlib.sha256(data).hexdigest()
    assert upload.size == len(data)


def test_pdf_page_count_is_known_at_upload() -> None:
    assert _check("p.pdf", _pdf(3)).page_count == 3
    assert _check("p.txt", b"hi").page_count is None


def test_whitespace_before_the_pdf_header_is_allowed() -> None:
    assert _check("p.pdf", b"\r\n  " + _pdf()).mime_type == "application/pdf"


@pytest.mark.parametrize("name", ["setup.exe", "page.html", "sheet.xlsx", "old.doc", "noext"])
def test_types_outside_the_allowlist(name: str) -> None:
    with pytest.raises(UnsupportedUploadTypeError) as err:
        _check(name, b"anything")
    assert err.value.status == 415


@pytest.mark.parametrize(
    ("name", "data", "code"),
    [
        ("empty.pdf", b"", "empty-file"),
        ("invoice.pdf", b"MZ\x90\x00" + b"\x00" * 100, "executable-file"),  # .exe renamed
        ("notes.txt", b"#!/bin/sh\nrm -rf /\n", "executable-file"),
        ("policy.pdf", b"Just some text, not a PDF.", "file-type-mismatch"),
        ("policy.pdf", b"<html>" + _pdf(), "file-type-mismatch"),  # junk before the header
        ("notes.txt", _pdf(), "file-type-mismatch"),  # a PDF renamed .txt
        ("notes.md", _docx(), "file-type-mismatch"),  # a zip renamed .md
        ("handbook.docx", b"plain text", "file-type-mismatch"),
        ("handbook.docx", b"PK\x03\x04" + b"\x00" * 50, "unreadable-file"),
        ("notes.txt", bytes(range(32)) * 20, "unreadable-file"),  # binary named .txt
        ("policy.pdf", b"%PDF-1.7\n" + b"\x00" * 200, "unreadable-file"),
    ],
)
def test_rejected_content(name: str, data: bytes, code: str) -> None:
    with pytest.raises(UploadRejectedError) as err:
        _check(name, data)
    assert err.value.code == code
    assert err.value.status == 422


def test_parser_checks_run_at_upload_time() -> None:
    encrypted = _pdf(encrypt=StandardEncryption("", ownerPassword="owner"))
    macro = rezip(_docx(), add={"word/vbaProject.bin": b"vba"})
    for name, data, code in [
        ("e.pdf", encrypted, "encrypted-file"),
        ("m.docx", macro, "macros-not-allowed"),
    ]:
        with pytest.raises(UploadRejectedError) as err:
            _check(name, data)
        assert err.value.code == code

    with pytest.raises(UploadRejectedError) as err:
        _check("long.pdf", _pdf(3), max_pages=2)
    assert err.value.code == "too-many-pages"
    assert "3 pages" in str(err.value.detail)


def test_size_limit_in_validation() -> None:
    with pytest.raises(UploadTooLargeError) as err:
        validate_upload("a.txt", b"x" * 11, max_bytes=10, max_pages=1)
    assert err.value.status == 413


# ----------------------------------------------------------- streaming read ----


class FakeUpload:
    def __init__(self, size: int) -> None:
        self.left = size
        self.reads = 0

    async def read(self, size: int = -1) -> bytes:
        self.reads += 1
        n = min(size, self.left)
        self.left -= n
        return b"a" * n


def test_read_limited_stops_as_soon_as_the_limit_is_passed() -> None:
    upload = FakeUpload(size=50 * MB)
    with pytest.raises(UploadTooLargeError, match="1 MB"):
        asyncio.run(read_limited(upload, MB))
    assert upload.reads == 2  # never read the remaining 48 MB


def test_read_limited_returns_everything_within_the_limit() -> None:
    data = asyncio.run(read_limited(FakeUpload(size=3 * MB // 2), 2 * MB))
    assert data == b"a" * (3 * MB // 2)


# --------------------------------------------------------------- middleware ----


class Recorder:
    """A downstream ASGI app that records the body it was given."""

    def __init__(self) -> None:
        self.called = False
        self.body = b""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.called = True
        while True:
            message = await receive()
            self.body += message.get("body", b"")
            if not message.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 202, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


async def _call_async(
    path: str, chunks: list[bytes], *, length: int | None = None, method: str = "POST"
) -> tuple[Recorder, list[Message]]:
    app = Recorder()
    middleware = UploadSizeLimitMiddleware(app, max_bytes=100, paths=re.compile(r"/upload"))
    headers = [(b"content-length", str(length).encode())] if length is not None else []
    scope: Scope = {"type": "http", "method": method, "path": path, "headers": headers}
    queue: list[Message] = [
        {"type": "http.request", "body": c, "more_body": i < len(chunks) - 1}
        for i, c in enumerate(chunks)
    ]
    sent: list[Message] = []

    async def receive() -> Message:
        return queue.pop(0)

    async def send(message: Message) -> None:
        sent.append(message)

    await middleware(scope, receive, send)
    return app, sent


def _call(
    path: str, chunks: list[bytes], *, length: int | None = None, method: str = "POST"
) -> tuple[Recorder, list[Message]]:
    return asyncio.run(_call_async(path, chunks, length=length, method=method))


def test_declared_length_over_the_limit_is_refused_unread() -> None:
    app, sent = _call("/upload", [b"x" * 10], length=10_000)
    assert not app.called
    assert sent[0]["status"] == 413
    assert b"file-too-large" in sent[1]["body"]


def test_chunked_body_over_the_limit_is_refused() -> None:
    app, sent = _call("/upload", [b"x" * 60, b"x" * 60, b"x" * 60])
    assert not app.called
    assert sent[0]["status"] == 413


def test_body_within_the_limit_reaches_the_app_intact() -> None:
    app, sent = _call("/upload", [b"a" * 40, b"b" * 40], length=80)
    assert app.body == b"a" * 40 + b"b" * 40
    assert sent[0]["status"] == 202


@pytest.mark.parametrize(("path", "method"), [("/other", "POST"), ("/upload", "PUT")])
def test_other_requests_are_untouched(path: str, method: str) -> None:
    app, sent = _call(path, [b"x" * 500], length=500, method=method)
    assert app.body == b"x" * 500
    assert sent[0]["status"] == 202
