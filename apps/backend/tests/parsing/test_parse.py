"""The ``parse()`` entry point: type dispatch, empty documents, limits, error contract."""

from __future__ import annotations

import pytest

from officemates import parsing
from officemates.ingestion.errors import PermanentIngestionError
from officemates.parsing import SUPPORTED_MIME_TYPES, BlockType, parse
from officemates.parsing.errors import (
    FileTooLargeError,
    NoTextFoundError,
    UnsupportedFileTypeError,
)


def test_supported_types() -> None:
    assert {
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "text/markdown",
        "text/plain",
    } <= SUPPORTED_MIME_TYPES


def test_mime_parameters_and_case_are_ignored() -> None:
    parsed = parse(b"Hello there.", "Text/Plain; charset=utf-8")
    assert [b.text for b in parsed.blocks] == ["Hello there."]


@pytest.mark.parametrize("mime", ["application/msword", "text/html", "image/png", ""])
def test_unsupported_types(mime: str) -> None:
    with pytest.raises(UnsupportedFileTypeError):
        parse(b"x", mime)


@pytest.mark.parametrize(
    ("data", "mime"),
    [
        (b"", "text/plain"),
        (b"   \n\n\t ", "text/plain"),
        (b"<!-- only a comment -->", "text/markdown"),
        (b"![a photo](p.png)", "text/markdown"),  # a figure alone is not searchable text
    ],
)
def test_documents_without_text(data: bytes, mime: str) -> None:
    with pytest.raises(NoTextFoundError):
        parse(data, mime)


def test_text_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parsing, "MAX_TEXT_CHARS", 50)
    with pytest.raises(FileTooLargeError):
        parse(("word " * 30).encode(), "text/plain")


def test_parser_version_is_recorded() -> None:
    assert parse(b"Hi.", "text/plain").parser_version == parsing.PARSER_VERSION


def test_every_parse_error_is_permanent_with_a_ui_safe_code() -> None:
    """The ingestion job fails at once (no retries) and shows the code in the UI."""
    errors = [
        cls
        for cls in vars(parsing.errors).values()
        if isinstance(cls, type)
        and issubclass(cls, PermanentIngestionError)
        and cls is not PermanentIngestionError
    ]
    assert len(errors) == 7
    for cls in errors:
        err = cls()
        assert err.transient is False
        assert 0 < len(err.code) <= 64
        assert 0 < len(err.detail) <= 500


def test_block_types_cover_the_blueprint_model() -> None:
    assert {t.value for t in BlockType} == {"heading", "paragraph", "list", "table", "figure"}
