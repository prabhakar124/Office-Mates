"""Structure-aware chunking (BLUEPRINT §6.1 step 4): parser blocks → chunks.

1. **Sections.** Headings split the document into sections; each carries its heading
   path (``section_path``), e.g. ``("Travel Policy", "Hotels")``. A chunk never spans two
   unrelated sections, so a citation never mixes topics.
2. **Tiny sections merge.** A section under ``min_tokens`` joins its neighbour when both
   are siblings (or parent and child) and the result fits ``target_tokens``. The merged
   chunk gets their common parent path; the sub-headings stay in the text. A heading
   with no text of its own travels with its first sub-section (under that sub-section's
   path), and a heading is never separated from the sub-sections it introduces.
3. **Oversized blocks split at natural boundaries**, into pieces of at most
   ``target_tokens``: paragraphs between sentences, lists between items, tables between
   rows (**header row repeated in every piece**), code between lines. Only a single
   sentence, row or word longer than that is cut between words or characters.
4. **Packing.** Whole pieces are added to a chunk until the next would pass
   ``target_tokens``. A heading never ends a chunk; it moves to the next one.
5. **Overlap.** A chunk continuing the same section starts with the last sentence(s) of
   the previous chunk (up to ``overlap_tokens``), if that ended in running text. None
   after a heading, and none inside tables or lists.
6. **Small tails** (under ``min_tokens``) are folded into the previous chunk of the
   same section when that stays within ``max_tokens``.
7. **Hard ceiling.** No chunk exceeds ``max_tokens``. Set it below the embedding
   model's input limit (``ChunkingConfig.for_model``): models silently ignore the rest.

Headings are written as Markdown (``## Hotels``), so a chunk's text is valid Markdown
together with the parser's lists (``- item``) and tables. Everything is deterministic:
the same blocks always give the same chunks, which keeps re-ingestion idempotent.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import StrEnum

from officemates.chunking.sentences import split_sentences
from officemates.chunking.tokens import TokenCounter, estimate_tokens
from officemates.parsing.blocks import Block, BlockType, table_markdown


@dataclass(frozen=True, slots=True)
class ChunkingConfig:
    target_tokens: int = 500
    max_tokens: int = 700
    min_tokens: int = 100
    overlap_tokens: int = 60
    count_tokens: TokenCounter = estimate_tokens

    def __post_init__(self) -> None:
        if not 0 < self.min_tokens < self.target_tokens <= self.max_tokens:
            raise ValueError("need 0 < min_tokens < target_tokens <= max_tokens")
        if not 0 <= self.overlap_tokens < self.target_tokens // 2:
            raise ValueError("overlap_tokens must be under half of target_tokens")

    def for_model(self, max_input_tokens: int) -> ChunkingConfig:
        """These sizes, capped for a model reading at most ``max_input_tokens``.

        10% headroom covers counting differences; the packing target leaves room for
        headings and overlap below the ceiling.
        """
        ceiling = max_input_tokens * 9 // 10
        if self.max_tokens <= ceiling:
            return self
        target = min(self.target_tokens, ceiling * 3 // 4)
        return replace(
            self,
            max_tokens=ceiling,
            target_tokens=target,
            min_tokens=min(self.min_tokens, target // 4),
            overlap_tokens=min(self.overlap_tokens, target // 8),
        )


DEFAULT_CONFIG = ChunkingConfig()


@dataclass(frozen=True, slots=True)
class ChunkDraft:
    """A chunk ready to store: ``index`` is its ``chunk_index`` within the version."""

    index: int
    text: str
    token_count: int
    section_path: tuple[str, ...]
    page_start: int | None
    page_end: int | None
    content_hash: str  # sha256 of text, hex


# ------------------------------------------------------------ internal model ----


class _Kind(StrEnum):
    HEADING = "heading"  # never ends a chunk
    TEXT = "text"  # running text: may be repeated as overlap
    OTHER = "other"  # lists, tables, figures, code


@dataclass(frozen=True, slots=True)
class _Unit:
    """An unsplittable piece of a chunk."""

    text: str
    tokens: int
    kind: _Kind
    page: int | None
    joiner: str = "\n\n"  # how it attaches to the piece before it in the same chunk


@dataclass(slots=True)
class _Section:
    path: tuple[str, ...]
    units: list[_Unit]

    @property
    def tokens(self) -> int:
        return sum(u.tokens for u in self.units)


@dataclass(slots=True)
class _Chunk:
    units: list[_Unit]
    overlap: int = 0  # how many leading units repeat the previous chunk

    @property
    def tokens(self) -> int:
        return sum(u.tokens for u in self.units)

    @property
    def own(self) -> list[_Unit]:
        return self.units[self.overlap :]

    def content_tokens(self) -> int:
        return sum(u.tokens for u in self.own if u.kind != _Kind.HEADING)


# ------------------------------------------------------------------ chunking ----


def chunk_blocks(
    blocks: Sequence[Block], config: ChunkingConfig = DEFAULT_CONFIG
) -> list[ChunkDraft]:
    drafts: list[ChunkDraft] = []
    for group in _merge_small(_sections(blocks, config), config):
        for chunk in _pack(group.units, config):
            if chunk.content_tokens() > 0:  # headings alone are no search result
                drafts.extend(_finish(chunk, group.path, config, first_index=len(drafts)))
    return drafts


def _sections(blocks: Sequence[Block], config: ChunkingConfig) -> list[_Section]:
    stack: list[tuple[int, str]] = []
    sections = [_Section((), [])]  # text before the first heading
    for block in blocks:
        if block.type == BlockType.HEADING:
            level = min(max(block.level or 1, 1), 6)
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, block.text))
            heading = f"{'#' * level} {block.text}"
            unit = _Unit(heading, config.count_tokens(heading), _Kind.HEADING, block.page)
            sections.append(_Section(tuple(text for _, text in stack), [unit]))
        else:
            sections[-1].units.extend(_split_block(block, config))
    return [s for s in sections if s.units]


def _related(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    """Siblings, or parent and child: their paths differ only in the last heading."""
    return len(_common(a, b)) >= max(len(a), len(b)) - 1


def _common(a: tuple[str, ...], b: tuple[str, ...]) -> tuple[str, ...]:
    n = 0
    while n < min(len(a), len(b)) and a[n] == b[n]:
        n += 1
    return a[:n]


def _content_tokens(units: list[_Unit]) -> int:
    return sum(u.tokens for u in units if u.kind != _Kind.HEADING)


def _has_children(sections: list[_Section], i: int) -> bool:
    if i + 1 >= len(sections):
        return False
    path, following = sections[i].path, sections[i + 1].path
    return len(following) > len(path) and following[: len(path)] == path


def _merge_small(sections: list[_Section], config: ChunkingConfig) -> list[_Section]:
    """Group sections into chunking units; see rule 2 in the module docstring.

    * A heading with nothing under it, and no sub-sections, is dropped.
    * A heading with no text of its own introduces its first sub-section: they go
      together, under the sub-section's (more precise) path.
    * A section that has sub-sections never joins the section *before* it, so a heading
      is never cut off from the sub-sections it introduces.
    """
    groups: list[_Section] = []
    for i, section in enumerate(sections):
        has_children = _has_children(sections, i)
        if _content_tokens(section.units) == 0 and not has_children:
            continue
        if groups:
            group = groups[-1]
            if _content_tokens(group.units) == 0:  # only headings so far
                group.units.extend(section.units)
                group.path = section.path
                continue
            small = group.tokens < config.min_tokens or section.tokens < config.min_tokens
            fits = group.tokens + section.tokens <= config.target_tokens
            if small and fits and not has_children and _related(group.path, section.path):
                group.units.extend(section.units)
                group.path = _common(group.path, section.path)
                continue
        groups.append(_Section(section.path, list(section.units)))
    return groups


# ----------------------------------------------------------------- splitting ----


def _split_block(block: Block, config: ChunkingConfig) -> list[_Unit]:
    count, limit = config.count_tokens, config.target_tokens
    if block.type == BlockType.TABLE:
        return _split_table(block, config)
    prose = block.type == BlockType.PARAGRAPH and "\n" not in block.text
    kind = _Kind.TEXT if prose else _Kind.OTHER
    tokens = count(block.text)
    if tokens <= limit:
        return [_Unit(block.text, tokens, kind, block.page)]
    if prose:
        return _units(split_sentences(block.text), " ", kind, block.page, config)
    if block.type == BlockType.LIST:
        pieces: list[str] = []
        for item in _list_items(block.text):  # an item with its nested sub-items
            pieces.extend([item] if count(item) <= limit else item.split("\n"))
        return _units(pieces, "\n", kind, block.page, config)
    return _units(block.text.split("\n"), "\n", kind, block.page, config)  # code, figure


def _list_items(text: str) -> list[str]:
    items: list[str] = []
    for line in text.split("\n"):
        if items and line.startswith(" "):
            items[-1] += "\n" + line
        else:
            items.append(line)
    return items


def _units(
    pieces: list[str], joiner: str, kind: _Kind, page: int | None, config: ChunkingConfig
) -> list[_Unit]:
    """Units from consecutive pieces of one block; pieces still too long are cut by words."""
    units: list[_Unit] = []
    for piece in pieces:
        if not piece.strip():
            continue
        parts = _split_words(piece, config.target_tokens, config.count_tokens)
        for i, part in enumerate(parts):
            join = (joiner if i == 0 else " ") if units else "\n\n"
            units.append(_Unit(part, config.count_tokens(part), kind, page, join))
    return units


def _split_words(text: str, limit: int, count: TokenCounter) -> list[str]:
    if count(text) <= limit:
        return [text]
    parts: list[str] = []
    current: list[str] = []
    current_tokens = 0
    for word in text.split(" "):
        tokens = count(word)
        if tokens > limit:  # one enormous "word" (a URL, an encoded blob): cut by characters
            if current:
                parts.append(" ".join(current))
                current, current_tokens = [], 0
            step = max(1, len(word) * limit // tokens)
            parts.extend(word[i : i + step] for i in range(0, len(word), step))
            continue
        if current and current_tokens + tokens > limit:
            parts.append(" ".join(current))
            current, current_tokens = [], 0
        current.append(word)
        current_tokens += tokens
    if current:
        parts.append(" ".join(current))
    return parts


def _split_table(block: Block, config: ChunkingConfig) -> list[_Unit]:
    count, limit = config.count_tokens, config.target_tokens
    tokens = count(block.text)
    if tokens <= limit or len(block.rows) < 3:
        if tokens <= limit:
            return [_Unit(block.text, tokens, _Kind.OTHER, block.page)]
        return _units(block.text.split("\n"), "\n", _Kind.OTHER, block.page, config)
    header, *body = block.rows
    pieces: list[str] = []
    rows: list[tuple[str, ...]] = []
    for row in body:
        if rows and count(table_markdown((header, *rows, row))) > limit:
            pieces.append(table_markdown((header, *rows)))
            rows = []
        rows.append(row)
    if rows:
        pieces.append(table_markdown((header, *rows)))
    # Every piece is a complete table with its header, so each stands on its own.
    return [_Unit(p, count(p), _Kind.OTHER, block.page) for p in pieces]


# ------------------------------------------------------------------- packing ----


def _pack(units: list[_Unit], config: ChunkingConfig) -> list[_Chunk]:
    chunks: list[_Chunk] = []
    current = _Chunk([])
    for unit in units:
        if current.content_tokens() > 0 and current.tokens + unit.tokens > config.target_tokens:
            carried: list[_Unit] = []
            while current.units and current.units[-1].kind == _Kind.HEADING:
                carried.insert(0, current.units.pop())  # a heading starts the next chunk
            chunks.append(current)
            current = _Chunk(carried)
            if not carried:
                overlap = _overlap(chunks[-1], config)
                if overlap is not None and overlap.tokens + unit.tokens <= config.max_tokens:
                    current = _Chunk([overlap], overlap=1)
        current.units.append(unit)
    if current.units:
        chunks.append(current)

    if len(chunks) >= 2:  # fold a small tail into the chunk before it
        last, previous = chunks[-1], chunks[-2]
        own_tokens = sum(u.tokens for u in last.own)
        if own_tokens < config.min_tokens and previous.tokens + own_tokens <= config.max_tokens:
            previous.units.extend(last.own)
            chunks.pop()
    return chunks


def _overlap(chunk: _Chunk, config: ChunkingConfig) -> _Unit | None:
    """The previous chunk's closing sentence(s), if it ended in running text."""
    last = chunk.units[-1]
    if last.kind != _Kind.TEXT or config.overlap_tokens == 0:
        return None
    picked: list[str] = []
    total = 0
    for sentence in reversed(split_sentences(last.text)):
        tokens = config.count_tokens(sentence)
        if total + tokens > config.overlap_tokens:
            break
        picked.insert(0, sentence)
        total += tokens
    if not picked:
        return None
    return _Unit(" ".join(picked), total, _Kind.TEXT, last.page)


def _finish(
    chunk: _Chunk, path: tuple[str, ...], config: ChunkingConfig, *, first_index: int
) -> list[ChunkDraft]:
    units = chunk.units
    text = units[0].text + "".join(u.joiner + u.text for u in units[1:])
    pages = [u.page for u in units if u.page is not None]
    texts = [text]
    if config.count_tokens(text) > config.max_tokens:  # the hard ceiling, whatever happened
        texts = _split_words(text, config.max_tokens, config.count_tokens)
    return [
        ChunkDraft(
            index=first_index + i,
            text=part,
            token_count=config.count_tokens(part),
            section_path=path,
            page_start=min(pages) if pages else None,
            page_end=max(pages) if pages else None,
            content_hash=hashlib.sha256(part.encode("utf-8")).hexdigest(),
        )
        for i, part in enumerate(texts)
    ]
