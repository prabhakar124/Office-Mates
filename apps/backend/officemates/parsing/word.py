"""Word (.docx) → blocks, with python-docx.

Word stores structure explicitly, so this is more exact than PDF:

* **Before opening**, the zip package is checked: too many entries, too much unpacked
  data or an extreme compression ratio (a zip bomb) → ``file-too-large``; VBA macros,
  a macro-enabled content type or ActiveX controls → ``macros-not-allowed``.
* **Headings** come from the paragraph style ("Title", "Heading 1"…) or its outline
  level; **lists** from Word numbering (bullet vs. numbered, nesting level); **tables**
  are read cell by cell (a cell merged across columns appears once, a one-column table
  used for layout is read as ordinary paragraphs).
* **Hidden text is skipped**: runs formatted as hidden (``w:vanish``), white text (unless
  on dark shading or highlight), and text under 3 pt, following run, character-style and
  paragraph-style formatting. Field instructions and deleted (tracked) text are never
  read.
* **Figures**: images give their alt text, charts their title and series names, and a
  "Caption"-style paragraph right after a figure is attached to it.

Not read: headers, footers, footnotes, comments and SmartArt text.
"""

from __future__ import annotations

import io
import re
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import structlog
from docx import Document
from docx.document import Document as DocxDocument
from docx.enum.dml import MSO_THEME_COLOR
from docx.oxml.ns import nsmap, qn
from docx.oxml.parser import parse_xml
from docx.table import Table
from docx.text.font import Font
from docx.text.paragraph import Paragraph
from docx.text.run import Run

from officemates.ingestion.errors import IngestionError
from officemates.parsing.blocks import Block, BlockType, ParseReport, table_block
from officemates.parsing.clean import clean
from officemates.parsing.errors import (
    FileTooLargeError,
    MacrosNotAllowedError,
    UnreadableFileError,
)

log = structlog.get_logger(__name__)

MAX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024
MAX_ZIP_ENTRIES = 5000
MAX_COMPRESSION_RATIO = 100
RATIO_CHECK_MIN_BYTES = 10 * 1024 * 1024  # small, highly compressible XML parts are normal
MIN_FONT_PT = 3.0
DARK_LUMINANCE = 0.6
_DARK_HIGHLIGHTS = frozenset(
    {
        "black",
        "darkBlue",
        "darkCyan",
        "darkGreen",
        "darkMagenta",
        "darkRed",
        "darkGray",
        "blue",
        "red",
        "green",
        "magenta",
    }
)
_HEADING_STYLE = re.compile(r"^heading\s*(\d)$", re.IGNORECASE)
_RUNS = (
    "./w:r | ./w:hyperlink/w:r | ./w:ins/w:r | ./w:smartTag/w:r | ./w:fldSimple/w:r"
    " | ./w:customXml/w:r | ./w:sdt/w:sdtContent/w:r | ./w:hyperlink/w:ins/w:r"
)
# mc:AlternateContent stores the same drawing twice (modern + fallback); read it once.
_NOT_FALLBACK = "[not(ancestor::*[local-name()='Fallback'])]"
_FILL_PATHS = (
    "./w:rPr/w:shd/@w:fill | ancestor::w:p[1]/w:pPr/w:shd/@w:fill"
    " | ancestor::w:tc[1]/w:tcPr/w:shd/@w:fill"
)


# ------------------------------------------------------------ package checks ----


def check_package(data: bytes, *, max_uncompressed: int = MAX_UNCOMPRESSED_BYTES) -> None:
    try:
        package = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise UnreadableFileError from exc
    with package:
        entries = package.infolist()
        if len(entries) > MAX_ZIP_ENTRIES:
            raise FileTooLargeError
        if sum(e.file_size for e in entries) > max_uncompressed:
            raise FileTooLargeError
        for e in entries:
            ratio = e.file_size / max(e.compress_size, 1)
            if e.file_size >= RATIO_CHECK_MIN_BYTES and ratio > MAX_COMPRESSION_RATIO:
                raise FileTooLargeError
        names = {e.filename.lower() for e in entries}
        if "word/document.xml" not in names:
            raise UnreadableFileError
        if any(n.endswith(("vbaproject.bin", "vbadata.xml")) or "/activex/" in n for n in names):
            raise MacrosNotAllowedError
        content_types = (
            package.read("[Content_Types].xml") if "[content_types].xml" in names else b""
        )
        if b"macroEnabled" in content_types:
            raise MacrosNotAllowedError


# ------------------------------------------------------------------- parsing ----


def parse_docx(data: bytes, *, report: ParseReport) -> list[Block]:
    check_package(data)
    try:
        doc = Document(io.BytesIO(data))
        reader = _Reader(doc, report)
        reader.read(doc.element.body)
    except IngestionError:
        raise
    except Exception as exc:
        log.warning("parse.docx_failed", exc_info=True)
        raise UnreadableFileError from exc
    reader.flush_list()
    return reader.blocks


@dataclass(slots=True)
class _Reader:
    doc: DocxDocument
    report: ParseReport
    blocks: list[Block] = field(default_factory=list)
    list_lines: list[str] = field(default_factory=list)
    counters: dict[tuple[str, int], int] = field(default_factory=dict)
    list_id: str | None = None  # Word numbering id of the list being collected
    pending_textless_figure: bool = False

    # -- walking -------------------------------------------------------------

    def read(self, container: Any) -> None:
        for child in container.iterchildren():
            if child.tag == qn("w:p"):
                self.paragraph(Paragraph(child, self.doc._body))
            elif child.tag == qn("w:tbl"):
                self.flush_list()
                self.table(Table(child, self.doc._body))
            elif child.tag == qn("w:sdt"):
                for content in child.iterchildren(qn("w:sdtContent")):
                    self.read(content)

    def emit(self, block: Block) -> None:
        self.flush_list()
        self.blocks.append(block)
        self.pending_textless_figure = False

    def flush_list(self) -> None:
        if self.list_lines:
            self.blocks.append(Block(BlockType.LIST, "\n".join(self.list_lines)))
            self.list_lines = []
            self.counters.clear()
        self.list_id = None

    # -- paragraphs ----------------------------------------------------------

    def paragraph(self, para: Paragraph) -> None:
        text, figures, textboxes = self.visible_text(para)
        style = _style_names(para)
        if text:
            if style and style[0] == "caption":
                self.caption(text)
            elif (level := _heading_level(para, style)) is not None:
                self.emit(Block(BlockType.HEADING, text, level=level))
            elif (marker := self.list_marker(para, style)) is not None:
                self.pending_textless_figure = False
                self.list_lines.append(f"{marker} {text}")
            else:
                self.emit(Block(BlockType.PARAGRAPH, text))
        for figure in figures:
            self.figure(figure)
        for box in textboxes:
            self.paragraph(Paragraph(box, self.doc._body))

    def visible_text(self, para: Paragraph) -> tuple[str, list[str | None], list[Any]]:
        """Visible text, figure descriptions (None = no text) and text-box paragraphs."""
        parts: list[str] = []
        figures: list[str | None] = []
        textboxes: list[Any] = []
        for r in para._p.xpath(_RUNS):
            run = Run(r, para)
            if self.is_hidden(run, para):
                self.report.hidden_chars += sum(1 for ch in run.text if not ch.isspace())
                continue
            parts.append(run.text)
            for drawing in r.xpath(f".//w:drawing{_NOT_FALLBACK} | .//w:pict{_NOT_FALLBACK}"):
                figures.append(self.describe_figure(drawing))
                textboxes.extend(drawing.xpath(f".//w:txbxContent{_NOT_FALLBACK}/w:p"))
        return clean("".join(parts), self.report), figures, textboxes

    def is_hidden(self, run: Run, para: Paragraph) -> bool:
        if _effective(run, para, lambda f: f.hidden):
            return True
        size = _effective(run, para, lambda f: f.size)
        if size is not None and size.pt < MIN_FONT_PT:
            return True
        color = _effective(run, para, lambda f: f.color if f.color.type is not None else None)
        return color is not None and _is_white(color) and not _on_dark_background(run)

    def list_marker(self, para: Paragraph, style: list[str]) -> str | None:
        num_id, level = _numbering(para)
        if num_id is None:
            if any(s.startswith("list bullet") for s in style):
                num_id, level = "style:bullet", 0
            elif any(s.startswith("list number") for s in style):
                num_id, level = "style:" + style[0], 0
            else:
                return None
        if level == 0 and self.list_lines and num_id != self.list_id:
            self.flush_list()  # a different top-level list starts: a separate block
        self.list_id = num_id
        if num_id == "style:bullet":
            return "-"
        fmt = self.number_format(num_id, level)
        indent = "  " * level
        if fmt in {"bullet", "none"}:
            return f"{indent}-"
        for key in [k for k in self.counters if k[0] == num_id and k[1] > level]:
            del self.counters[key]  # a new parent item restarts its sub-list
        n = self.counters.get((num_id, level), 0) + 1
        self.counters[(num_id, level)] = n
        return f"{indent}{n}."

    def number_format(self, num_id: str, level: int) -> str:
        if num_id.startswith("style:"):
            return "decimal"
        if not num_id.isdigit():  # ids come from the file and go into an XPath query
            return "bullet"
        try:
            numbering = self.doc.part.numbering_part.element
        except (KeyError, NotImplementedError):
            return "bullet"
        abstract = numbering.xpath(f"./w:num[@w:numId='{num_id}']/w:abstractNumId/@w:val")
        if not abstract or not str(abstract[0]).isdigit():
            return "bullet"
        fmt = numbering.xpath(
            f"./w:abstractNum[@w:abstractNumId='{abstract[0]}']"
            f"/w:lvl[@w:ilvl='{level}']/w:numFmt/@w:val"
        )
        return str(fmt[0]) if fmt else "decimal"

    # -- figures and captions -----------------------------------------------

    def describe_figure(self, drawing: Any) -> str | None:
        for rid in drawing.xpath(".//c:chart/@r:id"):
            chart = self.chart_text(str(rid))
            if chart:
                return chart
        for attr in ("descr", "title"):
            values = drawing.xpath(f".//wp:docPr/@{attr}")
            if values and str(values[0]).strip():
                return f"Image: {values[0]}"
        alt = drawing.xpath(".//*[local-name()='shape']/@alt")  # legacy VML images
        if alt and str(alt[0]).strip():
            return f"Image: {alt[0]}"
        return None

    def chart_text(self, rid: str) -> str | None:
        part = self.doc.part.related_parts.get(rid)
        if part is None:
            return None
        # python-docx's parser (no entity expansion, no network). A chart root is a plain
        # lxml element at runtime, so its XPath needs the namespace map passed in.
        root: Any = parse_xml(part.blob)
        titles = root.xpath("./c:chart/c:title//a:t/text()", namespaces=nsmap)
        title = " ".join(str(t) for t in titles).strip()
        values = root.xpath(".//c:ser/c:tx//c:v/text()", namespaces=nsmap)
        series = [str(v).strip() for v in values]
        series = [s for s in dict.fromkeys(series) if s]
        if not title and not series:
            return None
        text = f"Chart: {title}" if title else "Chart"
        return f"{text}. Series: {', '.join(series)}" if series else text

    def figure(self, description: str | None) -> None:
        self.report.figures += 1
        text = clean(description, self.report) if description else ""
        if text:
            self.emit(Block(BlockType.FIGURE, text))
        else:
            self.report.figures_without_text += 1
            self.flush_list()
            self.pending_textless_figure = True

    def caption(self, text: str) -> None:
        if text.lower().startswith("table"):
            self.emit(Block(BlockType.PARAGRAPH, text))  # describes the table next to it
            return
        last = self.blocks[-1] if self.blocks and not self.list_lines else None
        if self.pending_textless_figure:
            self.report.figures_without_text -= 1
            self.emit(Block(BlockType.FIGURE, text))
        elif last is not None and last.type == BlockType.FIGURE:
            self.blocks[-1] = Block(BlockType.FIGURE, f"{text} ({last.text})")
        else:
            self.report.figures += 1
            self.emit(Block(BlockType.FIGURE, text))

    # -- tables --------------------------------------------------------------

    def table(self, table: Table) -> None:
        grid: list[list[Any]] = []
        for row in table.rows:
            cells: list[Any] = []
            previous: Any = None
            for cell in row.cells:
                # A cell merged across columns is returned once per column: keep the first.
                cells.append(None if cell._tc is previous else cell._tc)
                previous = cell._tc
            grid.append(cells)
        width = max((len(r) for r in grid), default=0)
        if width <= 1:  # a layout table: read its content as ordinary paragraphs
            for row in grid:
                for tc in row:
                    if tc is not None:
                        self.read(tc)
            return
        rows = tuple(tuple("" if tc is None else self.cell_text(tc) for tc in row) for row in grid)
        rows = tuple(r for r in rows if any(r))
        if len(rows) < 2:
            for row in rows:
                self.emit(Block(BlockType.PARAGRAPH, " ".join(c for c in row if c)))
            return
        self.report.tables += 1
        self.emit(table_block(rows))

    def cell_text(self, tc: Any) -> str:
        texts: list[str] = []
        for p in tc.xpath(".//w:p"):
            text, figures, _ = self.visible_text(Paragraph(p, self.doc._body))
            texts.append(text)
            texts.extend(f for f in figures if f)
        return clean(" ".join(t for t in texts if t), self.report)


# ------------------------------------------------------------------ helpers ----


def _style_chain(style: Any) -> Iterator[Any]:
    seen = 0
    while style is not None and seen < 20:  # guard against a style cycle
        yield style
        style, seen = style.base_style, seen + 1


def _style_names(para: Paragraph) -> list[str]:
    return [str(s.name or "").lower() for s in _style_chain(para.style)]


def _effective(run: Run, para: Paragraph, get: Callable[[Font], Any]) -> Any:
    """A run's formatting as Word resolves it: run, character style, paragraph style."""
    value = get(run.font)
    if value is not None:
        return value
    for style in (*_style_chain(run.style), *_style_chain(para.style)):
        font = getattr(style, "font", None)
        if font is not None and (value := get(font)) is not None:
            return value
    return None


def _is_white(color: Any) -> bool:
    if color.theme_color in (MSO_THEME_COLOR.BACKGROUND_1, MSO_THEME_COLOR.LIGHT_1):
        return True
    rgb = color.rgb
    return rgb is not None and min(rgb[0], rgb[1], rgb[2]) >= 0xF0


def _on_dark_background(run: Run) -> bool:
    r = run._r
    highlight = r.xpath("./w:rPr/w:highlight/@w:val")
    if highlight and str(highlight[0]) in _DARK_HIGHLIGHTS:
        return True
    for fill in r.xpath(_FILL_PATHS):
        value = str(fill)
        if re.fullmatch(r"[0-9A-Fa-f]{6}", value):
            red, green, blue = (int(value[i : i + 2], 16) / 255 for i in (0, 2, 4))
            if 0.2126 * red + 0.7152 * green + 0.0722 * blue < DARK_LUMINANCE:
                return True
    return False


def _heading_level(para: Paragraph, style: list[str]) -> int | None:
    for name in style:
        if name == "title":
            return 1
        if match := _HEADING_STYLE.match(name):
            return min(max(int(match.group(1)), 1), 6)
    outline = para._p.xpath("./w:pPr/w:outlineLvl/@w:val")
    if not outline:
        for s in _style_chain(para.style):
            outline = s.element.xpath("./w:pPr/w:outlineLvl/@w:val")
            if outline:
                break
    if outline and str(outline[0]).isdigit() and int(str(outline[0])) < 9:
        return min(int(str(outline[0])) + 1, 6)
    return None


def _numbering(para: Paragraph) -> tuple[str | None, int]:
    """Word numbering of a paragraph, from its own properties or its style's."""
    for element in (para._p, *(s.element for s in _style_chain(para.style))):
        num_id = element.xpath("./w:pPr/w:numPr/w:numId/@w:val")
        if num_id:
            if str(num_id[0]) == "0":  # numId 0 explicitly switches numbering off
                return None, 0
            level = element.xpath("./w:pPr/w:numPr/w:ilvl/@w:val")
            return str(num_id[0]), min(int(str(level[0])) if level else 0, 8)
    return None, 0
