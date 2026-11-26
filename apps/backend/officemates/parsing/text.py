"""Plain text → blocks, and the safe text decoding Markdown shares.

Plain text has no headings or tables. Paragraphs are separated by blank lines; wrapped
lines inside a paragraph are joined. A paragraph whose every line starts with a bullet or
a number is a list.
"""

from __future__ import annotations

import codecs
import re
import unicodedata

from officemates.parsing.blocks import Block, BlockType, ParseReport
from officemates.parsing.clean import clean, join_lines
from officemates.parsing.errors import UnreadableFileError

MAX_CONTROL_SHARE = 0.01  # more control characters than this: not really a text file
_BLANK_LINE = re.compile(r"\n[ \t]*\n")
_LIST_ITEM = re.compile(r"^\s*([-*\u2022\u2013]|\d{1,3}[.)])\s+")


def decode_text(data: bytes) -> str:
    """UTF-8 (with or without BOM), UTF-16 with BOM, else Windows-1252.

    Windows-1252 maps almost every byte, so legacy files still open; bytes it does not
    define become U+FFFD rather than failing the whole document.
    """
    if data.startswith(codecs.BOM_UTF8):
        text = data[len(codecs.BOM_UTF8) :].decode("utf-8", errors="replace")
    elif data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        text = data.decode("utf-16", errors="replace")
    else:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode("cp1252", errors="replace")
    controls = sum(1 for ch in text if ch not in "\n\r\t\x0c" and unicodedata.category(ch) == "Cc")
    if text and controls / len(text) > MAX_CONTROL_SHARE:
        raise UnreadableFileError("The file does not look like text.")
    return text


def parse_text(text: str, *, report: ParseReport) -> list[Block]:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    blocks: list[Block] = []
    for chunk in _BLANK_LINE.split(text):
        lines = [line for line in chunk.split("\n") if line.strip()]
        if not lines:
            continue
        if all(_LIST_ITEM.match(line) for line in lines):
            items = [clean(_LIST_ITEM.sub(_marker, line, count=1), report) for line in lines]
            blocks.append(Block(BlockType.LIST, "\n".join(i for i in items if i)))
            continue
        paragraph = clean(join_lines(lines), report)
        if paragraph:
            blocks.append(Block(BlockType.PARAGRAPH, paragraph))
    return blocks


def _marker(match: re.Match[str]) -> str:
    marker = match.group(1)
    return f"{marker} " if marker[0].isdigit() else "- "
