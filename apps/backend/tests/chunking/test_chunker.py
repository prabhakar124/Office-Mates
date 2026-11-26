"""Structure-aware chunking.

Most tests count tokens as whitespace-separated words, so expected chunks can be worked
out by hand; the last ones use the real default configuration.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

import pytest

from officemates.chunking import DEFAULT_CONFIG, ChunkDraft, ChunkingConfig, chunk_blocks
from officemates.parsing import parse
from officemates.parsing.blocks import Block, BlockType, table_block


def words(text: str) -> int:
    return len(text.split())


def config(target: int = 20, *, max_: int = 40, min_: int = 3, overlap: int = 6) -> ChunkingConfig:
    return ChunkingConfig(
        target_tokens=target,
        max_tokens=max_,
        min_tokens=min_,
        overlap_tokens=overlap,
        count_tokens=words,
    )


def H(text: str, level: int = 1, page: int | None = None) -> Block:
    return Block(BlockType.HEADING, text, page=page, level=level)


def P(text: str, page: int | None = None) -> Block:
    return Block(BlockType.PARAGRAPH, text, page=page)


NUMBERS = [
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
]


def rule(n: int) -> str:
    """A five-word sentence."""
    return f"Rule {NUMBERS[n - 1]} applies to everyone."


def texts(drafts: list[ChunkDraft]) -> list[str]:
    return [d.text for d in drafts]


# ----------------------------------------------------------------- sections ----


def test_section_paths_follow_the_heading_tree() -> None:
    long = " ".join(rule(n) for n in range(1, 4))  # 15 words: big enough to stand alone
    blocks = [
        P(f"Preface. {long}"),
        H("Travel Policy", 1),
        P(long),
        H("Flights", 2),
        P(long),
        H("Hotels", 2),
        P(long),
        H("Leave Policy", 1),
        P(long),
    ]

    drafts = chunk_blocks(blocks, config(min_=10))

    assert [d.section_path for d in drafts] == [
        (),
        ("Travel Policy",),
        ("Travel Policy", "Flights"),
        ("Travel Policy", "Hotels"),
        ("Leave Policy",),
    ]
    assert drafts[2].text.startswith("## Flights\n\n")  # headings as Markdown
    assert [d.index for d in drafts] == [0, 1, 2, 3, 4]


def test_small_sibling_sections_merge_under_their_parent() -> None:
    blocks = [
        H("Facilities", 1),
        H("Parking", 2),
        P("See the facilities page."),
        H("Contacts", 2),
        P("Email the travel desk."),
    ]

    [draft] = chunk_blocks(blocks, config(min_=10))  # both sections are "small"

    assert draft.section_path == ("Facilities",)
    assert draft.text == (
        "# Facilities\n\n## Parking\n\nSee the facilities page.\n\n"
        "## Contacts\n\nEmail the travel desk."
    )


def test_small_sections_with_different_parents_stay_apart() -> None:
    blocks = [
        H("Travel", 1),
        H("Taxis", 2),
        P("Keep receipts."),
        H("Leave", 1),
        H("Sick days", 2),
        P("Call your manager."),
    ]

    drafts = chunk_blocks(blocks, config(min_=10))  # small, but cousins: no merge

    assert [(d.section_path, d.text) for d in drafts] == [
        (("Travel", "Taxis"), "# Travel\n\n## Taxis\n\nKeep receipts."),
        (("Leave", "Sick days"), "# Leave\n\n## Sick days\n\nCall your manager."),
    ]


def test_a_heading_without_text_introduces_its_big_sub_section() -> None:
    long = " ".join(rule(n) for n in range(1, 4))
    blocks = [H("Policies", 1), H("Expenses", 2), P(long)]

    [draft] = chunk_blocks(blocks, config())

    assert draft.section_path == ("Policies", "Expenses")
    assert draft.text == f"# Policies\n\n## Expenses\n\n{long}"


def test_a_heading_with_nothing_under_it_is_dropped() -> None:
    blocks = [H("Intro", 1), P("Welcome to Acme."), H("Appendix", 1)]
    assert texts(chunk_blocks(blocks, config())) == ["# Intro\n\nWelcome to Acme."]


# ------------------------------------------------------- splitting/overlap ----


def test_long_paragraph_splits_between_sentences_with_overlap() -> None:
    paragraph = " ".join(rule(n) for n in range(1, 9))  # 8 sentences, 40 words

    drafts = chunk_blocks([P(paragraph)], config(target=20, overlap=6))

    assert texts(drafts) == [
        " ".join(rule(n) for n in (1, 2, 3, 4)),
        " ".join(rule(n) for n in (4, 5, 6, 7)),  # starts with the previous last sentence
        " ".join(rule(n) for n in (7, 8)),
    ]


def test_no_overlap_when_it_would_exceed_its_budget() -> None:
    paragraph = " ".join(rule(n) for n in range(1, 9))
    drafts = chunk_blocks([P(paragraph)], config(target=20, overlap=4))  # a sentence is 5
    assert texts(drafts) == [
        " ".join(rule(n) for n in (1, 2, 3, 4)),
        " ".join(rule(n) for n in (5, 6, 7, 8)),
    ]


def test_small_tail_is_folded_into_the_previous_chunk() -> None:
    paragraph = " ".join(rule(n) for n in range(1, 6))  # 25 words

    drafts = chunk_blocks([P(paragraph)], config(target=20, min_=8))

    assert texts(drafts) == [paragraph]  # 20 + a 5-word tail, within max_tokens


def test_table_splits_between_rows_and_repeats_the_header() -> None:
    rows = (("Grade", "Meal"), *((f"G{i}", f"${i}") for i in range(1, 11)))
    drafts = chunk_blocks([table_block(rows)], config(target=20))

    header = "| Grade | Meal |\n|---|---|"
    assert len(drafts) == 5
    assert all(d.text.startswith(header + "\n") for d in drafts)
    body = [line for d in drafts for line in d.text.splitlines()[2:]]
    assert body == [f"| G{i} | ${i} |" for i in range(1, 11)]  # each row once, in order


def test_list_splits_between_items_keeping_sub_items() -> None:
    items = "\n".join(
        f"- Item {NUMBERS[n]} needs a manager's sign-off\n  - with a receipt" for n in range(6)
    )
    drafts = chunk_blocks([Block(BlockType.LIST, items)], config(target=20))

    assert len(drafts) > 1
    for draft in drafts:
        lines = draft.text.splitlines()
        assert lines[0].startswith("- Item")  # never starts with an orphaned sub-item
        assert lines[-1] == "  - with a receipt"  # never ends between item and sub-item
    assert "\n".join(texts(drafts)) == items  # no overlap inside lists


def test_figure_stays_with_its_text() -> None:
    blocks = [
        H("Offices", 1),
        P("Our head office is in Leeds."),
        Block(BlockType.FIGURE, "Figure 1: Map of office locations"),
        P("Visitors sign in at reception."),
    ]
    [draft] = chunk_blocks(blocks, config(target=40, max_=60))
    assert "Figure 1: Map of office locations" in draft.text


def test_code_splits_between_lines() -> None:
    code = "\n".join(f"step_{n} = run(step_{n - 1}) + 1" for n in range(1, 13))  # 5 words each
    drafts = chunk_blocks([P(code)], config(target=20))
    lines = code.splitlines()
    assert [len(d.text.splitlines()) for d in drafts] == [4, 4, 4]
    assert all(line in lines for d in drafts for line in d.text.splitlines())  # whole lines
    assert "\n".join(texts(drafts)) == code


# ------------------------------------------------------------ pages/limits ----


def test_page_ranges() -> None:
    sentence = "The office opens at nine every weekday morning for staff."  # 10 words
    blocks = [P(sentence, page=1), P(sentence, page=2), P(sentence, page=3)]

    drafts = chunk_blocks(blocks, config(target=25))

    assert [(d.page_start, d.page_end) for d in drafts] == [(1, 2), (3, 3)]


def test_no_pages_for_formats_without_pages() -> None:
    [draft] = chunk_blocks([P("Hello there.")], config())
    assert (draft.page_start, draft.page_end) == (None, None)


def test_hard_ceiling_holds_for_unsplittable_text() -> None:
    blob = "x" * 6000  # one enormous "word", e.g. an encoded image in a text file
    endless = " ".join(["word"] * 3000)  # one sentence with no punctuation at all
    drafts = chunk_blocks([P(blob), P(endless)])

    assert all(d.token_count <= DEFAULT_CONFIG.max_tokens for d in drafts)
    assert "".join(d.text for d in drafts if "x" in d.text) == blob


def test_heading_never_ends_a_chunk() -> None:
    blocks = [H("Handbook", 1)]
    for n, title in enumerate(["Leave", "Travel", "Expenses", "Conduct"], 1):
        blocks += [H(title, 2), P(" ".join(rule(k) for k in range(1, 2 + n)))]

    for draft in chunk_blocks(blocks, config(target=20, min_=6)):
        assert not draft.text.splitlines()[-1].startswith("#")


def test_deterministic_with_sequential_indices_and_hashes() -> None:
    blocks = [H("A", 1), P(" ".join(rule(n) for n in range(1, 9))), H("B", 1), P(rule(1))]

    first, second = chunk_blocks(blocks, config()), chunk_blocks(blocks, config())

    assert first == second
    assert [d.index for d in first] == list(range(len(first)))
    for d in first:
        assert d.content_hash == hashlib.sha256(d.text.encode()).hexdigest()
        assert d.token_count == words(d.text)


def test_empty_input() -> None:
    assert chunk_blocks([]) == []


# ------------------------------------------------------------------ config ----


def test_for_model_caps_sizes_below_the_input_limit() -> None:
    capped = DEFAULT_CONFIG.for_model(512)
    assert capped.max_tokens == 460
    assert capped.target_tokens == 345
    assert capped.overlap_tokens < capped.target_tokens // 2
    assert DEFAULT_CONFIG.for_model(8192) is DEFAULT_CONFIG  # already small enough


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"min_tokens": 600}, "min_tokens < target_tokens"),
        ({"target_tokens": 800}, "target_tokens <= max_tokens"),
        ({"min_tokens": 0}, "0 < min_tokens"),
        ({"overlap_tokens": 300}, "under half of target_tokens"),
    ],
)
def test_invalid_configs(kwargs: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=re.escape(message)):
        ChunkingConfig(**kwargs)


# ------------------------------------------------------------- end to end ----


def test_parsed_markdown_with_default_sizes() -> None:
    rows = "\n".join(f"| Grade {i} | ${40 + i} | ${150 + i} |" for i in range(1, 80))
    markdown = (
        "# Travel Policy\n\nThis policy covers all business travel.\n\n"
        "## Flights\n\n" + " ".join(rule(n % 12 + 1) for n in range(120)) + "\n\n"
        "## Hotels\n\n| Grade | Meal | Hotel |\n|---|---|---|\n" + rows + "\n"
    )
    drafts = chunk_blocks(parse(markdown.encode(), "text/markdown").blocks)

    assert all(d.token_count <= DEFAULT_CONFIG.max_tokens for d in drafts)
    flights = [d for d in drafts if d.section_path[-1:] == ("Flights",)]
    hotels = [d for d in drafts if d.section_path == ("Travel Policy", "Hotels")]
    assert len(flights) >= 2
    assert len(hotels) >= 2
    tables = [h.text.removeprefix("## Hotels\n\n") for h in hotels]
    assert all(t.startswith("| Grade | Meal | Hotel |\n|---|---|---|\n") for t in tables)
    assert all(re.search(r"[.!?]$", d.text) for d in flights)  # ends on a sentence
