"""Markdown → blocks, with markdown-it-py (CommonMark plus tables).

A real parser, not regexes, so structure matches what a Markdown viewer shows:
``#`` headings, paragraphs, (nested) lists, tables, code blocks and blockquotes.

What a viewer does *not* show is removed and counted as hidden: raw HTML (blocks and
inline, which includes ``<!-- comments -->``) and YAML front matter. Link targets are
dropped and their text kept. Images become ``figure`` blocks from their alt text.
"""

from __future__ import annotations

import re

from markdown_it import MarkdownIt
from markdown_it.token import Token

from officemates.parsing.blocks import Block, BlockType, ParseReport, table_block
from officemates.parsing.clean import clean

_FRONT_MATTER = re.compile(r"\A---[ \t]*\n.*?\n(?:---|\.\.\.)[ \t]*(?:\n|\Z)", re.DOTALL)
_parser = MarkdownIt("commonmark", {"html": True}).enable(["table", "strikethrough"])
# An opening tag that hides its content in a browser.
_HIDING_TAG = re.compile(
    r"\bhidden\b|display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0"
    r"|opacity\s*:\s*0(\.0+)?\s*[;\"']|color\s*:\s*(white|#fff\b|#ffffff\b|transparent)",
    re.IGNORECASE,
)
# Elements that never have a closing tag.
_VOID_TAG = re.compile(r"<(br|img|hr|input|meta|link|wbr|source|area|col|embed)\b", re.IGNORECASE)


def _hidden(text: str, report: ParseReport) -> None:
    report.hidden_chars += sum(1 for ch in text if not ch.isspace())


def parse_markdown(text: str, *, report: ParseReport) -> list[Block]:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if front := _FRONT_MATTER.match(text):
        _hidden(front.group(0), report)
        text = text[front.end() :]
    tokens = _parser.parse(text)
    blocks: list[Block] = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if token.type == "heading_open":
            heading, images = _inline(tokens[i + 1], report)
            if heading:
                blocks.append(Block(BlockType.HEADING, heading, level=int(token.tag[1])))
            blocks.extend(_figures(images, report))
            i += 3
            continue
        if token.type in {"bullet_list_open", "ordered_list_open"}:
            end = _close(tokens, i)
            blocks.extend(_list(tokens[i : end + 1], report))
            i = end + 1
            continue
        if token.type == "table_open":
            end = _close(tokens, i)
            blocks.extend(_table(tokens[i : end + 1], report))
            i = end + 1
            continue
        if token.type == "inline":  # a paragraph (also inside a blockquote)
            paragraph, images = _inline(token, report)
            if paragraph:
                blocks.append(Block(BlockType.PARAGRAPH, paragraph))
            blocks.extend(_figures(images, report))
        elif token.type in {"fence", "code_block"}:
            code = clean(token.content, report, keep_newlines=True)
            if code:
                blocks.append(Block(BlockType.PARAGRAPH, code))
        elif token.type == "html_block":
            _hidden(token.content, report)
        i += 1
    return blocks


def _close(tokens: list[Token], start: int) -> int:
    """Index of the token closing ``tokens[start]``."""
    opener = tokens[start]
    closer = opener.type.replace("_open", "_close")
    for j in range(start + 1, len(tokens)):
        if tokens[j].type == closer and tokens[j].level == opener.level:
            return j
    return len(tokens) - 1


def _inline(token: Token, report: ParseReport) -> tuple[str, list[str]]:
    """Visible text of an inline token, and the alt texts of its images.

    Inline HTML tags are dropped. Text *between* tags is kept, except inside an element
    whose opening tag hides it (``<span hidden>``, ``style="display:none"``…).
    """
    parts: list[str] = []
    images: list[str] = []
    open_tags: list[bool] = []  # per open inline HTML element: does it hide its text?
    for child in token.children or []:
        hiding = any(open_tags)
        if child.type in {"text", "code_inline"}:
            if hiding:
                _hidden(child.content, report)
            else:
                parts.append(child.content)
        elif child.type in {"softbreak", "hardbreak"}:
            parts.append(" " if child.type == "softbreak" else "\n")
        elif child.type == "html_inline":
            _hidden(child.content, report)
            tag = child.content.strip()
            if tag.startswith("</"):
                if open_tags:
                    open_tags.pop()
            elif _opens_element(tag):
                open_tags.append(bool(_HIDING_TAG.search(tag)))
        elif child.type == "image" and not hiding:
            images.append(child.content)
    return clean("".join(parts), report), images


def _opens_element(tag: str) -> bool:
    """An opening tag with a matching close to come (not a comment, void or ``<x/>``)."""
    if not tag.startswith("<") or tag.startswith(("<!", "<?")) or tag.endswith("/>"):
        return False
    return not _VOID_TAG.match(tag)


def _figures(alt_texts: list[str], report: ParseReport) -> list[Block]:
    blocks: list[Block] = []
    for alt in alt_texts:
        report.figures += 1
        text = clean(alt, report)
        if text:
            blocks.append(Block(BlockType.FIGURE, f"Image: {text}"))
        else:
            report.figures_without_text += 1
    return blocks


def _list(tokens: list[Token], report: ParseReport) -> list[Block]:
    lines: list[str] = []
    figures: list[str] = []
    stack: list[list[int]] = []  # per open list: [is_ordered, next number]
    pending_marker: str | None = None
    for token in tokens:
        if token.type in {"bullet_list_open", "ordered_list_open"}:
            start = token.attrGet("start")
            is_ordered = int(token.type == "ordered_list_open")
            stack.append([is_ordered, int(start) if isinstance(start, (int, str)) else 1])
        elif token.type in {"bullet_list_close", "ordered_list_close"}:
            stack.pop()
        elif token.type == "list_item_open" and stack:
            ordered, number = stack[-1]
            indent = "  " * (len(stack) - 1)
            pending_marker = f"{indent}{number}." if ordered else f"{indent}-"
            stack[-1][1] += 1
        elif token.type == "inline":
            text, images = _inline(token, report)
            figures.extend(images)
            if not text:
                continue
            if pending_marker is not None:
                lines.append(f"{pending_marker} {text}")
                pending_marker = None
            elif lines:
                lines[-1] = f"{lines[-1]} {text}"  # a further paragraph of the same item
        elif token.type in {"fence", "code_block"} and lines:
            lines[-1] = f"{lines[-1]} {clean(token.content, report)}"
        elif token.type == "html_block":
            _hidden(token.content, report)
    blocks = [Block(BlockType.LIST, "\n".join(lines))] if lines else []
    return blocks + _figures(figures, report)


def _table(tokens: list[Token], report: ParseReport) -> list[Block]:
    rows: list[tuple[str, ...]] = []
    row: list[str] = []
    for token in tokens:
        if token.type == "tr_open":
            row = []
        elif token.type == "inline":
            row.append(_inline(token, report)[0])
        elif token.type == "tr_close":
            rows.append(tuple(row))
    rows = [r for r in rows if any(r)]
    if len(rows) < 2:
        return [Block(BlockType.PARAGRAPH, " ".join(c for c in r if c)) for r in rows]
    report.tables += 1
    return [table_block(tuple(rows))]
