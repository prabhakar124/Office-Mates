"""PDF → blocks, with pdfplumber (characters, lines, tables) and pypdfium2 (render modes).

A PDF has no paragraphs, headings or tables, only characters and drawings at positions,
so structure is reconstructed per page:

1. **Hidden characters are dropped** before anything else reads the page: text drawn in
   white (unless it sits on a dark fill or an image, like a white header row on a blue
   table), text under 3 pt, text outside the visible page, and text in the invisible
   render modes. Invisible text over an image is kept: that is how OCR'd scans store
   their searchable text layer. Rotated text is dropped too, since it cannot be read in
   order (diagonal watermarks, vertical labels).
2. **Tables** with ruling lines become ``table`` blocks, and their text is taken out of
   the running text so it is not read twice. Borderless tables are not detected; their
   text stays as paragraphs (known limit; a layout-aware parser is a later evaluation).
3. **Charts** are found as clusters of drawn lines/rectangles/curves with mostly short or
   numeric text inside (axis ticks, legends). Their loose labels are dropped instead of
   becoming nonsense paragraphs; the chart becomes a ``figure`` block if a caption or
   title describes it. Large images are figures too.
4. **Running headers/footers** (lines in the top/bottom margin repeated on most pages,
   digits ignored) and bare page numbers are removed.
5. The remaining lines become headings (font noticeably larger than body text, or bold
   and short), list items (bullet or number first), and paragraphs (lines close together
   in the same size), in reading order top to bottom. Multi-column layouts are read row
   by row, which interleaves columns (known limit).
"""

from __future__ import annotations

import io
import re
import statistics
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

import pdfplumber
import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
import structlog
from pdfminer.pdfdocument import PDFPasswordIncorrect
from pdfplumber.page import Page
from pdfplumber.pdf import PDF
from pdfplumber.utils.exceptions import PdfminerException

from officemates.ingestion.errors import IngestionError
from officemates.parsing.blocks import Block, BlockType, ParseReport, Rows, table_block
from officemates.parsing.clean import clean, join_lines
from officemates.parsing.errors import (
    EncryptedFileError,
    TooManyPagesError,
    UnreadableFileError,
)

log = structlog.get_logger(__name__)

Box = tuple[float, float, float, float]  # x0, top, x1, bottom; points from the top-left
Obj = dict[str, Any]  # a pdfplumber char/line/rect/curve/image

MIN_FONT_SIZE = 3.0  # smaller text is treated as hidden
WHITE_LUMINANCE = 0.94  # at or above: "white" text
DARK_FILL_LUMINANCE = 0.6  # white text on a fill darker than this is visible
INVISIBLE_RENDER_MODES = frozenset({3, 7})  # "neither fill nor stroke" and "clip only"
MARGIN_ZONE = 0.1  # top/bottom share of the page where running headers/footers live
MIN_FIGURE_AREA = 2500.0  # pt² (about 1.8 x 1.8 cm); smaller images are icons/bullets
CHART_MIN_OBJECTS = 4
CHART_MERGE_GAP = 12.0
CHART_LABEL_MARGIN = 30.0  # axis labels sit just outside the plot area
CHART_LABEL_SHARE = 0.6  # this share of short/numeric words inside makes it a chart
CAPTION_DISTANCE = 40.0
HEADING_SIZE_RATIO = 1.15
MAX_HEADING_CHARS = 150

_BOLD_FONT = re.compile(r"bold|black|heavy|semibold|demi", re.IGNORECASE)
_LABEL_WORD = re.compile(r"^[\d.,%$\u20ac\u00a3\u00a5+\-\u2013\u2212:/()]+[kKmMbB%]?$")
_PAGE_NUMBER = re.compile(r"^(page\s*)?\d{1,4}(\s*(of|/)\s*\d{1,4})?$", re.IGNORECASE)
_FIGURE_CAPTION = re.compile(
    r"^(fig(ure)?|chart|graph|diagram|exhibit|image|illustration)\.?\s*\d+[a-z]?\b",
    re.IGNORECASE,
)
_BULLET = re.compile(
    r"^([\u2022\u25e6\u25aa\u25ab\u25cf\u25cb\u25a0\u25a1\u2023\u2043\u2219\u00b7\-*\u2013\u2014]"
    r"|\(?\d{1,3}[.)]|\([a-zA-Z]\))\s+"
)
_SENTENCE_END = (".", ",", ";", ":")
_CID = re.compile(r"\(cid:\d+\)")


# ----------------------------------------------------------------- geometry ----


def _box(obj: Obj) -> Box:
    return (float(obj["x0"]), float(obj["top"]), float(obj["x1"]), float(obj["bottom"]))


def _center_in(obj: Obj, box: Box, pad: float = 0.0) -> bool:
    cx = (float(obj["x0"]) + float(obj["x1"])) / 2
    cy = (float(obj["top"]) + float(obj["bottom"])) / 2
    return box[0] - pad <= cx <= box[2] + pad and box[1] - pad <= cy <= box[3] + pad


def _in_any(obj: Obj, boxes: Iterable[Box], pad: float = 0.0) -> bool:
    return any(_center_in(obj, b, pad) for b in boxes)


def _overlaps(a: Box, b: Box, gap: float = 0.0) -> bool:
    return not (a[2] + gap < b[0] or b[2] + gap < a[0] or a[3] + gap < b[1] or b[3] + gap < a[1])


def _union(a: Box, b: Box) -> Box:
    return (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))


def _area(b: Box) -> float:
    return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])


def _clamp(b: Box, page: Box) -> Box:
    return (max(b[0], page[0]), max(b[1], page[1]), min(b[2], page[2]), min(b[3], page[3]))


def _is_rotated(ch: Obj) -> bool:
    """Not drawn left-to-right on a horizontal baseline.

    pdfminer's ``upright`` only catches quarter turns, so the text matrix (a b c d) is
    checked: rotation puts a non-zero ``b``; italics only shear (``c``) and still read fine.
    """
    if not ch.get("upright", True):
        return True
    matrix = ch.get("matrix")
    if not matrix or len(matrix) < 4:
        return False
    a, b = float(matrix[0]), float(matrix[1])
    return a <= 0 or abs(b) > 0.05 * abs(a)


def _luminance(color: Any, colorspace: Any) -> float | None:
    """0 (black) to 1 (white) for device colours; ``None`` where we cannot tell."""
    space = str(colorspace or "")
    if any(s in space for s in ("Indexed", "Pattern", "Separation", "DeviceN")):
        return None  # values are indexes/tints, not colours
    if not isinstance(color, (tuple, list)) or not all(isinstance(v, (int, float)) for v in color):
        return None
    values = [float(v) for v in color]
    if len(values) == 1:
        return values[0]
    if len(values) == 3:
        r, g, b = values
        return 0.2126 * r + 0.7152 * g + 0.0722 * b
    if len(values) == 4:
        c, m, y, k = values
        return (1 - k) * (1 - (0.2126 * c + 0.7152 * m + 0.0722 * y))
    return None


# -------------------------------------------------------------- page model ----


@dataclass(slots=True)
class _Line:
    text: str
    top: float
    bottom: float
    x0: float
    x1: float
    size: float
    bold: bool

    @property
    def height(self) -> float:
        return max(self.bottom - self.top, 1.0)


@dataclass(slots=True)
class _Figure:
    box: Box  # where captions are looked for (a chart includes its labels)
    top: float  # reading-order position: the plot or image itself, not its labels
    title: str | None = None
    caption: str | None = None


@dataclass(slots=True)
class _Table:
    top: float
    rows: Rows


@dataclass(slots=True)
class _Page:
    number: int
    height: float
    lines: list[_Line] = field(default_factory=list)
    tables: list[_Table] = field(default_factory=list)
    figures: list[_Figure] = field(default_factory=list)


# ------------------------------------------------------------------ parsing ----


def _open(data: bytes) -> PDF:
    try:
        return pdfplumber.open(io.BytesIO(data))
    except PdfminerException as exc:
        if isinstance(exc.__cause__, PDFPasswordIncorrect) or "password" in str(exc).lower():
            raise EncryptedFileError from exc
        raise UnreadableFileError from exc
    except PDFPasswordIncorrect as exc:
        raise EncryptedFileError from exc


def _checked_page_count(pdf: PDF, max_pages: int) -> int:
    if pdf.doc.encryption is not None:  # also when it opens without asking for a password
        raise EncryptedFileError
    page_count = len(pdf.pages)
    if page_count > max_pages:
        raise TooManyPagesError(f"The document has {page_count} pages; the limit is {max_pages}.")
    return page_count


def inspect_pdf(data: bytes, *, max_pages: int) -> int:
    """Upload-time check, without reading any text: readable, not encrypted, within the
    page limit. Returns the page count."""
    pdf = _open(data)
    try:
        with pdf:
            return _checked_page_count(pdf, max_pages)
    except IngestionError:
        raise
    except Exception as exc:
        log.warning("parse.pdf_inspect_failed", exc_info=True)
        raise UnreadableFileError from exc


def parse_pdf(data: bytes, *, max_pages: int, report: ParseReport) -> tuple[list[Block], int]:
    """Blocks and page count. Raises a ``PermanentIngestionError`` for unusable files."""
    pdf = _open(data)
    try:
        with pdf:
            page_count = _checked_page_count(pdf, max_pages)
            invisible = _invisible_text_boxes(data, page_count)
            pages = [_read_page(page, invisible[i], report) for i, page in enumerate(pdf.pages)]
    except IngestionError:
        raise
    except Exception as exc:
        log.warning("parse.pdf_failed", exc_info=True)
        raise UnreadableFileError from exc

    _drop_running_margins(pages, report)
    return _assemble(pages, report), page_count


def _invisible_text_boxes(data: bytes, page_count: int) -> list[list[Box]]:
    """Per page, the boxes of text objects drawn in an invisible render mode."""
    boxes: list[list[Box]] = [[] for _ in range(page_count)]
    doc = pdfium.PdfDocument(data)
    try:
        for index in range(min(page_count, len(doc))):
            page = doc[index]
            height = page.get_height()
            for obj in page.get_objects(filter=(pdfium_c.FPDF_PAGEOBJ_TEXT,)):
                mode = pdfium_c.FPDFTextObj_GetTextRenderMode(obj.raw)
                if mode in INVISIBLE_RENDER_MODES:
                    left, bottom, right, top = obj.get_bounds()
                    boxes[index].append((left, height - top, right, height - bottom))
            page.close()
    finally:
        doc.close()
    return boxes


def _read_page(page: Page, invisible: list[Box], report: ParseReport) -> _Page:
    result = _Page(number=page.page_number, height=float(page.height))
    x0, top, x1, bottom = (float(v) for v in page.bbox)
    visible_area: Box = (x0, top, x1, bottom)
    images = [
        _box(img)
        for img in page.images
        if _area(_clamp(_box(img), visible_area)) >= MIN_FIGURE_AREA
    ]
    dark_fills = [
        _box(obj)
        for obj in (*page.rects, *page.curves)
        if obj.get("fill")
        and (lum := _luminance(obj.get("non_stroking_color"), None)) is not None
        and lum < DARK_FILL_LUMINANCE
    ]
    # Invisible text over an image is an OCR text layer, not a hiding place.
    hiding = [b for b in invisible if not any(_overlaps(b, img) for img in images)]

    def is_hidden(ch: Obj) -> bool:
        if float(ch.get("size") or 0) < MIN_FONT_SIZE:
            return True
        if not _center_in(ch, visible_area):
            return True
        if _in_any(ch, hiding, pad=1.0):
            return True
        lum = _luminance(ch.get("non_stroking_color"), ch.get("ncs"))
        if lum is not None and lum >= WHITE_LUMINANCE:
            return not (_in_any(ch, dark_fills) or _in_any(ch, images))
        return False

    def keep(obj: Obj) -> bool:
        if obj.get("object_type") != "char" or str(obj.get("text", "")).isspace():
            return True
        if is_hidden(obj):
            report.hidden_chars += 1
            return False
        if _is_rotated(obj):
            report.rotated_chars += 1
            return False
        return True

    visible = page.filter(keep)

    table_boxes: list[Box] = []
    for table in visible.find_tables():
        rows = _table_rows(table.extract(), report)
        if rows is not None:
            table_boxes.append(table.bbox)
            result.tables.append(_Table(top=float(table.bbox[1]), rows=rows))
            report.tables += 1

    words = visible.extract_words(extra_attrs=["size"])
    charts = _find_charts(page, words, table_boxes, visible_area)
    dropped_words = [box for chart in charts for box in chart.label_boxes]
    titles = [(chart.outer, chart.title) for chart in charts if chart.title]
    figures = [img for img in images if not _is_page_image(img, visible_area)]
    figure_boxes = _merge_boxes([*(chart.outer for chart in charts), *figures])

    def is_body_text(obj: Obj) -> bool:
        if obj.get("object_type") != "char" or str(obj.get("text", "")).isspace():
            return True
        if _in_any(obj, table_boxes, pad=1.0):
            return False
        if _in_any(obj, dropped_words, pad=0.5):
            report.chart_label_chars += 1
            return False
        return True

    text_page = visible.filter(is_body_text)
    for raw in text_page.extract_text_lines(return_chars=True, strip=True):
        line = _to_line(raw)
        if line is not None:
            result.lines.append(line)

    anchors = [*(chart.core for chart in charts), *figures]
    for box in figure_boxes:
        title = next((t for b, t in titles if _overlaps(b, box)), None)
        top = min((a[1] for a in anchors if _overlaps(a, box)), default=box[1])
        result.figures.append(_Figure(box=box, top=top, title=title))
    _attach_captions(result)

    if not result.lines and not result.tables and images:
        report.image_only_pages.append(result.number)
    return result


def _is_page_image(img: Box, page: Box) -> bool:
    """A scan or full-page background, not a figure."""
    return _area(_clamp(img, page)) >= 0.8 * _area(page)


def _table_rows(raw: list[list[str | None]], report: ParseReport) -> Rows | None:
    """Cleaned rows, or ``None`` if this is not really a table (a box around text)."""
    rows = [tuple(clean(cell or "", report) for cell in row) for row in raw]
    rows = [r for r in rows if any(r)]
    if len(rows) < 2 or max(len(r) for r in rows) < 2:
        return None
    if sum(1 for r in rows for c in r if c) < 3:
        return None
    return tuple(rows)


@dataclass(slots=True)
class _Chart:
    core: Box  # the drawn plot area
    outer: Box  # plus the margin where axis labels, legend and title sit
    title: str | None
    label_boxes: list[Box]  # words to drop from the running text


def _find_charts(page: Page, words: list[Obj], tables: Sequence[Box], area: Box) -> list[_Chart]:
    """Clusters of drawings with mostly short or numeric text around them: charts."""
    charts: list[_Chart] = []
    for core, count in _graphic_clusters(page, tables, area):
        if count < CHART_MIN_OBJECTS or core[2] - core[0] < 60 or core[3] - core[1] < 40:
            continue
        if _area(core) < MIN_FIGURE_AREA:
            continue
        m = CHART_LABEL_MARGIN
        outer = _clamp((core[0] - m, core[1] - m, core[2] + m, core[3] + m), area)
        zone = [w for w in words if _center_in(w, outer)]
        labels = [w for w in zone if _is_label(str(w["text"]))]
        if zone and len(labels) / len(zone) < CHART_LABEL_SHARE:
            continue  # a box or diagram around real text, not a chart
        # Inside the plot everything goes. Around it only loose label-like words (ticks,
        # category names) go: a word on a line with real words ("Travel spend 2025", a
        # sentence just below the chart) is part of that text and stays.
        prose_rows = {
            row
            for row, row_words in _rows(zone).items()
            if sum(1 for w in row_words if not _is_label(str(w["text"]))) >= 2
        }
        dropped = [
            _box(w)
            for w in zone
            if _center_in(w, core)
            or (_is_label(str(w["text"])) and round(float(w["top"])) not in prose_rows)
        ]
        charts.append(_Chart(core, outer, _chart_title(zone), dropped))
    return charts


def _graphic_clusters(page: Page, tables: Sequence[Box], area: Box) -> list[tuple[Box, int]]:
    """Drawn lines, rectangles and curves grouped by proximity, with object counts."""
    width, height = area[2] - area[0], area[3] - area[1]
    graphics = [
        _box(obj)
        for obj in (*page.rects, *page.lines, *page.curves)
        if not _in_any(obj, tables, pad=2.0)
        # A page border or full-page background is not a chart.
        and not (
            float(obj["x1"]) - float(obj["x0"]) > 0.9 * width
            and float(obj["bottom"]) - float(obj["top"]) > 0.9 * height
        )
    ]
    clusters: list[tuple[Box, int]] = []
    for g in sorted(graphics, key=lambda b: (b[1], b[0])):
        box, count = g, 1
        rest: list[tuple[Box, int]] = []
        for c_box, c_count in clusters:
            if _overlaps(box, c_box, CHART_MERGE_GAP):
                box, count = _union(box, c_box), count + c_count
            else:
                rest.append((c_box, c_count))
        clusters = [*rest, (box, count)]
    return _merge_clusters(clusters)


def _merge_clusters(clusters: list[tuple[Box, int]]) -> list[tuple[Box, int]]:
    merged = True
    while merged:
        merged = False
        out: list[tuple[Box, int]] = []
        for box, count in clusters:
            for i, (o_box, o_count) in enumerate(out):
                if _overlaps(box, o_box, CHART_MERGE_GAP):
                    out[i] = (_union(box, o_box), count + o_count)
                    merged = True
                    break
            else:
                out.append((box, count))
        clusters = out
    return clusters


def _merge_boxes(boxes: list[Box]) -> list[Box]:
    return [b for b, _ in _merge_clusters([(b, 1) for b in boxes])]


def _is_label(word: str) -> bool:
    return len(word) <= 3 or bool(_LABEL_WORD.match(word))


def _rows(words: list[Obj]) -> dict[int, list[Obj]]:
    """Words grouped into rows by their (rounded) top."""
    rows: dict[int, list[Obj]] = {}
    for w in words:
        rows.setdefault(round(float(w["top"])), []).append(w)
    return rows


def _chart_title(words: list[Obj]) -> str | None:
    """The biggest-type line of at least two real words, if it stands out from the labels."""
    if not words:
        return None
    median = statistics.median(float(w.get("size") or 0) for w in words)
    best: tuple[float, str] | None = None
    for row in _rows(words).values():
        size = max(float(w.get("size") or 0) for w in row)
        text = " ".join(str(w["text"]) for w in sorted(row, key=lambda w: float(w["x0"])))
        real = [w for w in row if not _is_label(str(w["text"]))]
        if size >= 1.1 * median and len(real) >= 2 and (best is None or size > best[0]):
            best = (size, text)
    return best[1] if best else None


def _to_line(raw: Obj) -> _Line | None:
    chars: list[Obj] = [c for c in raw.get("chars", []) if not str(c["text"]).isspace()]
    text = str(raw.get("text", "")).strip()
    # pdfminer writes "(cid:N)" for a glyph its font gives no character for. Opening a
    # line that is nearly always a bullet symbol; anywhere else it is unreadable noise.
    if lead := _CID.match(text):
        text = "- " + text[lead.end() :].lstrip()
    text = _CID.sub("", text).strip()
    if not chars or not text:
        return None
    bold = sum(1 for c in chars if _BOLD_FONT.search(str(c.get("fontname", "")))) / len(chars)
    return _Line(
        text=text,
        top=float(raw["top"]),
        bottom=float(raw["bottom"]),
        x0=float(raw["x0"]),
        x1=float(raw["x1"]),
        size=statistics.median(float(c.get("size") or 0) for c in chars),
        bold=bold >= 0.8,
    )


def _attach_captions(page: _Page) -> None:
    """Move "Figure 3: …" lines onto the nearest figure; a caption alone is a figure too."""
    remaining: list[_Line] = []
    for line in page.lines:
        if not _FIGURE_CAPTION.match(line.text):
            remaining.append(line)
            continue
        line_box: Box = (line.x0, line.top, line.x1, line.bottom)
        near = [
            f
            for f in page.figures
            if f.caption is None and _overlaps(line_box, f.box, CAPTION_DISTANCE)
        ]
        if near:
            near[0].caption = line.text
        else:
            page.figures.append(_Figure(box=line_box, top=line.top, caption=line.text))
    page.lines = remaining


def _drop_running_margins(pages: list[_Page], report: ParseReport) -> None:
    def in_margin(line: _Line, page: _Page) -> bool:
        return line.bottom < MARGIN_ZONE * page.height or line.top > (1 - MARGIN_ZONE) * page.height

    def key(line: _Line) -> str:
        return re.sub(r"\d+", "#", line.text.lower()).strip()

    seen: Counter[str] = Counter()
    for page in pages:
        seen.update({key(line) for line in page.lines if in_margin(line, page)})
    threshold = max(2, -(-len(pages) // 2))  # on at least half the pages
    repeated = {k for k, n in seen.items() if n >= threshold} if len(pages) >= 3 else set()

    for page in pages:
        kept: list[_Line] = []
        for line in page.lines:
            if in_margin(line, page) and (key(line) in repeated or _PAGE_NUMBER.match(line.text)):
                report.header_footer_lines += 1
            else:
                kept.append(line)
        page.lines = kept


# ----------------------------------------------------------------- assembly ----


def _round_size(size: float) -> float:
    return round(size * 2) / 2


def _assemble(pages: list[_Page], report: ParseReport) -> list[Block]:
    lines = [line for page in pages for line in page.lines]
    if not lines and not any(p.tables or p.figures for p in pages):
        return []
    weights: Counter[float] = Counter()
    for line in lines:
        weights[_round_size(line.size)] += len(line.text)
    body = weights.most_common(1)[0][0] if weights else 10.0

    def size_heading(line: _Line) -> bool:
        return (
            line.size >= body * HEADING_SIZE_RATIO
            and len(line.text) <= MAX_HEADING_CHARS
            and not _PAGE_NUMBER.match(line.text)
        )

    sizes = sorted({_round_size(line.size) for line in lines if size_heading(line)}, reverse=True)
    level_of = {size: min(i + 1, 5) for i, size in enumerate(sizes)}
    bold_level = min(len(sizes) + 1, 6)

    blocks: list[Block] = []
    for page in pages:
        width = (
            max(line.x1 for line in page.lines) - min(line.x0 for line in page.lines)
            if page.lines
            else 0.0
        )

        def heading_level(line: _Line, width: float = width) -> int | None:
            if size_heading(line):
                return level_of[_round_size(line.size)]
            if (
                line.bold
                and abs(line.size - body) <= 1.0
                and len(line.text.split()) <= 12
                and not line.text.endswith(_SENTENCE_END)
                and (line.x1 - line.x0) < 0.7 * width
            ):
                return bold_level
            return None

        blocks.extend(_page_blocks(page, heading_level, report))
    return blocks


def _page_blocks(
    page: _Page, heading_level: Callable[[_Line], int | None], report: ParseReport
) -> list[Block]:
    items: list[tuple[float, _Line | _Table | _Figure]] = [
        *((line.top, line) for line in page.lines),
        *((table.top, table) for table in page.tables),
        *((f.top, f) for f in page.figures),
    ]
    items.sort(key=lambda item: item[0])
    out = _BlockBuilder(page.number, report)
    for _, item in items:
        if isinstance(item, _Line):
            out.add_line(item, heading_level(item))
        elif isinstance(item, _Figure):
            out.add_figure(item)
        else:
            out.add_table(item.rows)
    out.flush()
    return out.blocks


class _BlockBuilder:
    """Groups consecutive lines of one page into headings, lists and paragraphs."""

    def __init__(self, page: int, report: ParseReport) -> None:
        self.page = page
        self.report = report
        self.blocks: list[Block] = []
        self.heading: list[_Line] = []
        self.heading_level: int | None = None
        self.paragraph: list[_Line] = []
        self.items: list[list[str]] = []  # list items, each a list of wrapped lines
        self.item_x0 = 0.0
        self.last: _Line | None = None

    def _close_to_last(self, line: _Line) -> bool:
        last = self.last
        return last is not None and line.top - last.bottom <= 0.9 * last.height

    def add_line(self, line: _Line, level: int | None) -> None:
        if level is not None:
            if self.heading and level == self.heading_level and self._close_to_last(line):
                self.heading.append(line)
            else:
                self.flush()
                self.heading, self.heading_level = [line], level
        elif bullet := _BULLET.match(line.text):
            if not self.items:
                self.flush()
            marker = bullet.group(1)
            prefix = marker if marker[0].isdigit() or marker.startswith("(") else "-"
            self.items.append([f"{prefix} {line.text[bullet.end() :]}"])
            self.item_x0 = line.x0
        elif self.items and line.x0 > self.item_x0 + 2 and self._close_to_last(line):
            self.items[-1].append(line.text)  # wrapped item text, indented under the marker
        elif (
            self.paragraph
            and self._close_to_last(line)
            and abs(line.size - self.paragraph[-1].size) < 1.0
        ):
            self.paragraph.append(line)
        else:
            self.flush()
            self.paragraph = [line]
        self.last = line

    def add_table(self, rows: Rows) -> None:
        self.flush()
        self.blocks.append(table_block(rows, page=self.page))
        self.last = None

    def add_figure(self, figure: _Figure) -> None:
        self.flush()
        self.report.figures += 1
        text = figure.caption or (f"Chart: {figure.title}" if figure.title else None)
        text = clean(text, self.report) if text else ""
        if text:
            self.blocks.append(Block(BlockType.FIGURE, text, page=self.page))
        else:
            self.report.figures_without_text += 1
        self.last = None

    def flush(self) -> None:
        if self.heading:
            text = clean(join_lines(line.text for line in self.heading), self.report)
            if text:
                self.blocks.append(
                    Block(BlockType.HEADING, text, page=self.page, level=self.heading_level)
                )
        if self.items:
            lines = [clean(join_lines(item), self.report) for item in self.items]
            text = "\n".join(line for line in lines if line)
            if text:
                self.blocks.append(Block(BlockType.LIST, text, page=self.page))
        if self.paragraph:
            text = clean(join_lines(line.text for line in self.paragraph), self.report)
            if text:
                self.blocks.append(Block(BlockType.PARAGRAPH, text, page=self.page))
        self.heading, self.heading_level, self.paragraph, self.items = [], None, [], []
