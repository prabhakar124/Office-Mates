"""Sentence splitting for paragraphs too long for one chunk.

Rule-based and deterministic: a sentence ends at ``.``, ``!`` or ``?`` (plus any closing
quotes or brackets) followed by whitespace and a capital letter, digit or opening quote.
Common abbreviations ("e.g.", "No. 5", "Dr. Patel") and initials ("J. Smith") do not end
a sentence. Good enough to avoid cutting mid-sentence; no model needed.
"""

from __future__ import annotations

import re

_BOUNDARY = re.compile(r"([.!?]+[\"')\]]*)\s+(?=[\"'(\[]?[A-Z0-9])")
_LAST_WORD = re.compile(r"(\S+)$")
_ABBREVIATIONS = frozenset(
    {
        "e.g", "i.e", "etc", "vs", "cf", "approx", "est", "incl", "excl",
        "mr", "mrs", "ms", "dr", "prof", "jr", "sr", "st",
        "no", "nos", "fig", "figs", "p", "pp", "vol", "ch", "sec", "art",
        "inc", "ltd", "co", "corp", "dept", "min", "max", "jan", "feb", "mar", "apr",
        "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec",
    }
)  # fmt: skip


def split_sentences(text: str) -> list[str]:
    sentences: list[str] = []
    start = 0
    for match in _BOUNDARY.finditer(text):
        end = match.end(1)
        last = _LAST_WORD.search(text[start:end])
        word = last.group(1).lower().strip("\"'()[]").rstrip(".!?") if last else ""
        if word in _ABBREVIATIONS or (len(word) == 1 and word.isalpha()):
            continue  # "e.g. The", "No. 5", "J. Smith": not a sentence end
        sentence = text[start:end].strip()
        if sentence:
            sentences.append(sentence)
        start = match.end()
    tail = text[start:].strip()
    if tail:
        sentences.append(tail)
    return sentences
