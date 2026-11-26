"""Test documents built in code, so every fixture is readable and reviewable in the diff.

``PdfBuilder`` draws with reportlab; positions are in points from the *top* of the page,
like pdfplumber reports them. ``docx_bytes`` and friends build Word files with python-docx.
"""

from __future__ import annotations

import io
import zipfile
from collections.abc import Callable, Sequence
from typing import Any

from docx import Document
from docx.document import Document as DocxDocument
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.opc.packuri import PackURI
from docx.opc.part import Part
from docx.oxml.ns import nsdecls
from docx.oxml.parser import parse_xml
from docx.text.run import Run
from PIL import Image
from reportlab.lib.colors import Color, black, white
from reportlab.lib.pagesizes import A4
from reportlab.lib.pdfencrypt import StandardEncryption
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

PAGE_WIDTH, PAGE_HEIGHT = A4


class PdfBuilder:
    def __init__(self, *, encrypt: StandardEncryption | None = None) -> None:
        self.buffer = io.BytesIO()
        self.canvas = canvas.Canvas(self.buffer, pagesize=A4, encrypt=encrypt)

    def text(
        self,
        x: float,
        top: float,
        text: str,
        *,
        size: float = 11,
        font: str = "Helvetica",
        color: Color = black,
        render_mode: int | None = None,
        angle: float = 0,
    ) -> PdfBuilder:
        c = self.canvas
        c.saveState()  # render mode and colour must not leak into later text
        c.setFillColor(color)
        baseline = PAGE_HEIGHT - top - size
        if angle:
            c.translate(x, baseline)
            c.rotate(angle)
            x, baseline = 0, 0
        t = c.beginText(x, baseline)
        t.setFont(font, size)
        if render_mode is not None:
            t.setTextRenderMode(render_mode)
        t.textLine(text)
        c.drawText(t)
        c.restoreState()
        return self

    def paragraph(self, x: float, top: float, lines: Sequence[str], *, size: float = 11) -> float:
        """Draw wrapped lines with normal spacing; returns the top of the next free line."""
        for line in lines:
            self.text(x, top, line, size=size)
            top += size * 1.25
        return top

    def rect(
        self, x: float, top: float, width: float, height: float, *, fill: Color | None = None
    ) -> PdfBuilder:
        c = self.canvas
        c.saveState()
        if fill is not None:
            c.setFillColor(fill)
        c.rect(x, PAGE_HEIGHT - top - height, width, height, fill=int(fill is not None))
        c.restoreState()
        return self

    def table(
        self,
        x: float,
        top: float,
        rows: Sequence[Sequence[str]],
        *,
        col_width: float = 110,
        row_height: float = 20,
        header_fill: Color | None = None,
        header_color: Color = black,
    ) -> PdfBuilder:
        c = self.canvas
        n_rows, n_cols = len(rows), max(len(r) for r in rows)
        if header_fill is not None:
            self.rect(x, top, n_cols * col_width, row_height, fill=header_fill)
        for i in range(n_rows + 1):
            y = PAGE_HEIGHT - top - i * row_height
            c.line(x, y, x + n_cols * col_width, y)
        for j in range(n_cols + 1):
            c.line(
                x + j * col_width,
                PAGE_HEIGHT - top,
                x + j * col_width,
                PAGE_HEIGHT - top - n_rows * row_height,
            )
        for i, row in enumerate(rows):
            for j, cell in enumerate(row):
                color = header_color if i == 0 else black
                self.text(
                    x + j * col_width + 5, top + i * row_height + 5, cell, size=10, color=color
                )
        return self

    def bar_chart(
        self,
        x: float,
        top: float,
        values: Sequence[float],
        labels: Sequence[str],
        *,
        title: str | None = None,
        legend: Sequence[str] = (),
    ) -> PdfBuilder:
        """Axes, bars, numeric y ticks and short x labels: the loose text real charts have."""
        c = self.canvas
        plot_top = top + (30 if title else 0)
        height, width = 160.0, 60.0 * len(values) + 20
        origin_y = PAGE_HEIGHT - plot_top - height
        if title:
            self.text(x + 20, top, title, size=13)
        c.line(x, origin_y, x + width, origin_y)
        c.line(x, origin_y, x, origin_y + height)
        peak = max(values)
        for k, (value, label) in enumerate(zip(values, labels, strict=True)):
            bar_h = value / peak * (height - 10)
            c.rect(x + 20 + k * 60, origin_y, 35, bar_h, fill=1)
            self.text(x + 25 + k * 60, plot_top + height + 4, label, size=8)
        for tick in range(0, 5):
            self.text(x - 22, plot_top + height - tick * 37 - 4, str(tick * 50), size=8)
        for n, name in enumerate(legend):
            self.text(x + width - 60, plot_top + 5 + n * 12, name, size=8)
        return self

    def image(self, x: float, top: float, width: float, height: float) -> PdfBuilder:
        picture = Image.new("RGB", (120, 90), (120, 140, 160))
        self.canvas.drawImage(ImageReader(picture), x, PAGE_HEIGHT - top - height, width, height)
        return self

    def page(self) -> PdfBuilder:
        self.canvas.showPage()
        return self

    def build(self) -> bytes:
        self.canvas.showPage()
        self.canvas.save()
        return self.buffer.getvalue()


# --------------------------------------------------------------------- docx ----


def docx_bytes(build: Callable[[DocxDocument], Any]) -> bytes:
    doc = Document()
    build(doc)
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def png_stream() -> io.BytesIO:
    out = io.BytesIO()
    Image.new("RGB", (60, 40), (200, 80, 80)).save(out, format="PNG")
    out.seek(0)
    return out


def add_picture(doc: DocxDocument, *, alt: str | None) -> Run:
    run = doc.add_paragraph().add_run()
    run.add_picture(png_stream())
    if alt is not None:
        run._r.xpath(".//wp:docPr")[0].set("descr", alt)
    return run


def add_chart(doc: DocxDocument, *, title: str, series: Sequence[str]) -> None:
    """A minimal embedded Word chart part: title and series names, as Word stores them."""
    points = "".join(
        f'<c:ser><c:idx val="{i}"/><c:tx><c:strRef><c:f>Sheet1!$B${i}</c:f><c:strCache>'
        f'<c:pt idx="0"><c:v>{name}</c:v></c:pt></c:strCache></c:strRef></c:tx></c:ser>'
        for i, name in enumerate(series)
    )
    chart_xml = (
        f"<c:chartSpace {nsdecls('c', 'a')}><c:chart><c:title><c:tx><c:rich><a:p><a:r>"
        f"<a:t>{title}</a:t></a:r></a:p></c:rich></c:tx></c:title><c:plotArea><c:barChart>"
        f"{points}</c:barChart></c:plotArea></c:chart></c:chartSpace>"
    )
    part = Part(
        PackURI("/word/charts/chart1.xml"),
        "application/vnd.openxmlformats-officedocument.drawingml.chart+xml",
        chart_xml.encode(),
        doc.part.package,
    )
    rid = doc.part.relate_to(part, RT.CHART)
    drawing = parse_xml(
        f"<w:drawing {nsdecls('w', 'wp', 'a', 'c', 'r')}><wp:inline>"
        '<wp:extent cx="4000000" cy="3000000"/><wp:docPr id="99" name="Chart 1"/>'
        '<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/chart">'
        f'<c:chart r:id="{rid}"/></a:graphicData></a:graphic></wp:inline></w:drawing>'
    )
    doc.add_paragraph().add_run()._r.append(drawing)


def rezip(
    data: bytes,
    *,
    add: dict[str, bytes] | None = None,
    replace: dict[str, Callable[[bytes], bytes]] | None = None,
) -> bytes:
    """Copy a .docx package, adding or rewriting entries."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(out, "w") as dst:
        for item in src.infolist():
            body = src.read(item)
            if replace and item.filename in replace:
                body = replace[item.filename](body)
            dst.writestr(item, body, compress_type=zipfile.ZIP_DEFLATED)
        for name, body in (add or {}).items():
            dst.writestr(name, body, compress_type=zipfile.ZIP_DEFLATED)
    return out.getvalue()


__all__ = [
    "PAGE_HEIGHT",
    "PAGE_WIDTH",
    "PdfBuilder",
    "add_chart",
    "add_picture",
    "black",
    "docx_bytes",
    "rezip",
    "white",
]
