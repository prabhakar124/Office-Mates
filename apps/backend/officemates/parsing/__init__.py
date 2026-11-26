"""Document parsing: file bytes → normalised, cleaned blocks (BLUEPRINT §6.1 steps 2 and 3).

    parsed = parse(data, "application/pdf")
    parsed.blocks       # headings, paragraphs, lists, tables, figures, in reading order
    parsed.report       # what was hidden, skipped or unreadable (counts)

Parsers only read: embedded scripts, attachments, links and macros are never executed
or followed. They run in the worker under the task's time limit, and every failure is a
``PermanentIngestionError`` with a code the Knowledge Hub can show.

``PARSER_VERSION`` is stored on each document version (``parser_version``). Bump it when
a change would produce different blocks for the same file, so those versions can be found
and re-ingested.
"""

from __future__ import annotations

import structlog

from officemates.parsing.blocks import Block, BlockType, ParsedDocument, ParseReport
from officemates.parsing.errors import (
    FileTooLargeError,
    NoTextFoundError,
    UnsupportedFileTypeError,
)
from officemates.parsing.markdown import parse_markdown
from officemates.parsing.pdf import parse_pdf
from officemates.parsing.text import decode_text, parse_text
from officemates.parsing.word import parse_docx

__all__ = [
    "SUPPORTED_MIME_TYPES",
    "Block",
    "BlockType",
    "ParseReport",
    "ParsedDocument",
    "parse",
]

log = structlog.get_logger(__name__)

PARSER_VERSION = "parse-1"

PDF_MIME = "application/pdf"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
MARKDOWN_MIMES = frozenset({"text/markdown", "text/x-markdown"})
TEXT_MIME = "text/plain"
SUPPORTED_MIME_TYPES = frozenset({PDF_MIME, DOCX_MIME, TEXT_MIME, *MARKDOWN_MIMES})

DEFAULT_MAX_PAGES = 300  # BLUEPRINT §6.1; per-tenant limits come later
MAX_TEXT_CHARS = 3_000_000  # roughly 1,000 pages of dense text


def parse(data: bytes, mime_type: str, *, max_pages: int = DEFAULT_MAX_PAGES) -> ParsedDocument:
    """Parse a file whose type was already verified at upload (allowlist + magic bytes)."""
    report = ParseReport()
    mime = mime_type.split(";")[0].strip().lower()
    page_count: int | None = None

    if mime == PDF_MIME:
        blocks, page_count = parse_pdf(data, max_pages=max_pages, report=report)
    elif mime == DOCX_MIME:
        blocks = parse_docx(data, report=report)
    elif mime in MARKDOWN_MIMES or mime == TEXT_MIME:
        text = decode_text(data)
        if len(text) > 2 * MAX_TEXT_CHARS:  # don't even tokenise absurdly large text
            raise FileTooLargeError
        parser = parse_markdown if mime in MARKDOWN_MIMES else parse_text
        blocks = parser(text, report=report)
    else:
        raise UnsupportedFileTypeError

    blocks = [b for b in blocks if b.text.strip()]
    if not any(b.type != BlockType.FIGURE for b in blocks):
        raise NoTextFoundError
    parsed = ParsedDocument(tuple(blocks), page_count, report, PARSER_VERSION)
    if parsed.text_chars > MAX_TEXT_CHARS:
        raise FileTooLargeError
    log.info(
        "parse.done",
        mime_type=mime,
        blocks=len(blocks),
        pages=page_count,
        chars=parsed.text_chars,
        hidden_chars=report.hidden_chars,
        invisible_chars=report.invisible_chars,
        tables=report.tables,
        figures=report.figures,
        figures_without_text=report.figures_without_text,
        image_only_pages=len(report.image_only_pages),
    )
    return parsed
