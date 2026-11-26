"""The token estimate and the sentence splitter the chunker relies on."""

from __future__ import annotations

import pytest

from officemates.chunking.sentences import split_sentences
from officemates.chunking.tokens import estimate_tokens


@pytest.mark.parametrize(
    ("text", "tokens"),
    [
        ("", 0),
        ("   \n\t", 0),
        ("the", 1),
        ("travel", 1),  # 6 letters
        ("employees", 2),  # 7-12 letters
        ("reimbursement", 3),  # 13-18 letters
        ("2026", 2),  # numbers in 3-digit groups
        ("Hello, world!", 4),
        ("caf" + chr(0xE9), 2),  # each non-ASCII character counts as one
    ],
)
def test_estimate(text: str, tokens: int) -> None:
    assert estimate_tokens(text) == tokens


def test_estimate_is_additive_over_whitespace() -> None:
    a, b = "Employees may book economy flights.", "| Grade | $50 |"
    assert estimate_tokens(f"{a}\n\n{b}") == estimate_tokens(a) + estimate_tokens(b)


def test_estimate_is_on_the_high_side_for_english() -> None:
    text = (
        "Employees may book economy flights for any trip under six hours. Business "
        "class needs approval from a director, and every booking goes through the portal."
    )
    words = len(text.split())
    assert 1.2 * words <= estimate_tokens(text) <= 1.6 * words


@pytest.mark.parametrize(
    ("text", "sentences"),
    [
        ("One rule. Two rules! Three? Four", ["One rule.", "Two rules!", "Three?", "Four"]),
        (
            "Bring ID, e.g. a passport. Then queue.",
            ["Bring ID, e.g. a passport.", "Then queue."],
        ),
        ("Ask Dr. Patel or Mr. Lee. They approve.", ["Ask Dr. Patel or Mr. Lee.", "They approve."]),
        ("See No. 5 in Fig. 2 today. Done.", ["See No. 5 in Fig. 2 today.", "Done."]),
        ("Signed by J. Smith yesterday. Filed.", ["Signed by J. Smith yesterday.", "Filed."]),
        ("It costs 3.5 days. Really.", ["It costs 3.5 days.", "Really."]),
        ('He said "Stop." Then left.', ['He said "Stop."', "Then left."]),
        ("lower case after. stays together", ["lower case after. stays together"]),
        ("2025 was busy. 2026 is busier.", ["2025 was busy.", "2026 is busier."]),
    ],
)
def test_split_sentences(text: str, sentences: list[str]) -> None:
    assert split_sentences(text) == sentences
