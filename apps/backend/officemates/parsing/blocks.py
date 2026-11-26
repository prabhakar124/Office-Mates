"""The normalised document model every parser produces (BLUEPRINT §6.1).

A parsed document is a flat, ordered list of ``Block``s. Later steps (chunking,
embedding, citations) only ever see blocks, never the original format.

* ``heading``: ``level`` 1 (top) to 6; the chunker builds ``section_path`` from these.
* ``paragraph``: running text.
* ``list``: one whole list, one item per line (``- item`` / ``1. item``, nested items
  indented by two spaces), so the chunker can split it between items.
* ``table``: ``rows`` holds the cells, header row first; ``text`` is the same table as
  Markdown, which both the embedding model and the LLM read well.
* ``figure``: a chart, image or diagram we cannot read. ``text`` is only what describes
  it (a caption, alt text or chart title), so answers can at least point to it. Figures
  with no describing text produce no block and are counted in ``ParseReport`` instead.

``page`` is 1-based and set for PDFs only (Word, Markdown and text have no fixed pages).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class BlockType(StrEnum):
    HEADING = "heading"
    PARAGRAPH = "paragraph"
    LIST = "list"
    TABLE = "table"
    FIGURE = "figure"


Rows = tuple[tuple[str, ...], ...]


@dataclass(frozen=True, slots=True)
class Block:
    type: BlockType
    text: str
    page: int | None = None
    level: int | None = None  # headings only
    rows: Rows = ()  # tables only


def table_block(rows: Rows, *, page: int | None = None) -> Block:
    width = max(len(r) for r in rows)
    padded = tuple(tuple(r) + ("",) * (width - len(r)) for r in rows)
    return Block(BlockType.TABLE, table_markdown(padded), page=page, rows=padded)


def table_markdown(rows: Rows) -> str:
    def line(cells: tuple[str, ...]) -> str:
        return "| " + " | ".join(c.replace("|", "\\|").replace("\n", " ") for c in cells) + " |"

    header, *body = rows
    return "\n".join([line(header), "|" + "---|" * len(header), *(line(r) for r in body)])


@dataclass(slots=True)
class ParseReport:
    """What the parser removed or could not read, for the UI and the injection scan.

    Hidden content is removed, never silently: these counts become a risk signal later
    (``security_events``), so a document full of hidden text stands out.
    """

    # Text a reader cannot see: white, tiny, off-page, PDF invisible render mode, Word
    # "hidden" formatting, Markdown HTML comments and front matter.
    hidden_chars: int = 0
    # Zero-width, bidi-control, Unicode tag, variation-selector and control characters.
    invisible_chars: int = 0
    # Loose axis labels and legends inside charts, dropped so they do not become text.
    chart_label_chars: int = 0
    # Rotated text (diagonal watermarks, vertical labels) that cannot be read in order.
    rotated_chars: int = 0
    # Running headers/footers and page numbers repeated across pages.
    header_footer_lines: int = 0
    tables: int = 0
    figures: int = 0
    figures_without_text: int = 0
    # Pages that are only images (scanned): their content is not searchable.
    image_only_pages: list[int] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ParsedDocument:
    blocks: tuple[Block, ...]
    page_count: int | None
    report: ParseReport
    parser_version: str

    @property
    def text_chars(self) -> int:
        return sum(len(b.text) for b in self.blocks)
