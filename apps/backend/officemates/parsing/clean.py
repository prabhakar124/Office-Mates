"""Text cleaning shared by every parser (BLUEPRINT §6.1 step 3).

``clean()`` removes characters a reader cannot see but a language model still reads,
which makes them a way to smuggle instructions into a document (BLUEPRINT §7):

* format characters (Unicode category ``Cf``): zero-width space/joiners, word joiner,
  byte-order marks, bidi overrides and isolates (which can make text *display* in a
  different order than it is stored), and the Unicode "tag" block U+E0000 to U+E007F, which
  can spell out a whole hidden ASCII sentence;
* variation selectors, which can also carry hidden data;
* control characters, and "blank" letters that render as nothing (Hangul fillers).

It then applies NFKC normalisation (ligatures, full-width and compatibility forms become
plain characters, so "ﬁle" and "file" match) and collapses whitespace.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

from officemates.parsing.blocks import ParseReport

SOFT_HYPHEN = "\u00ad"  # invisible by design, very common, not counted as suspicious
_BLANK_LETTERS = frozenset("\u115f\u1160\u3164\uffa0\u2800")
_LINE_SEPARATORS = {"\u2028": "\n", "\u2029": "\n", "\r\n": "\n", "\r": "\n", "\x0c": "\n"}
_SPACES = re.compile(r"[ \t]+")
_BLANK_LINES = re.compile(r"\n{3,}")


def _is_invisible(ch: str) -> bool:
    if ch in "\n\t":
        return False
    if ch in _BLANK_LETTERS:
        return True
    code = ord(ch)
    if 0xFE00 <= code <= 0xFE0F or 0xE0100 <= code <= 0xE01EF:  # variation selectors
        return True
    return unicodedata.category(ch) in {"Cf", "Cc"}


def strip_invisible(text: str, report: ParseReport) -> str:
    kept: list[str] = []
    for ch in text:
        if ch == SOFT_HYPHEN:
            continue
        if _is_invisible(ch):
            report.invisible_chars += 1
            continue
        kept.append(ch)
    return "".join(kept)


def clean(text: str, report: ParseReport, *, keep_newlines: bool = False) -> str:
    """Invisible characters out, NFKC, tidy whitespace. Newlines become spaces unless kept."""
    for old, new in _LINE_SEPARATORS.items():
        text = text.replace(old, new)
    text = strip_invisible(text, report)
    text = unicodedata.normalize("NFKC", text)
    text = strip_invisible(text, report)  # NFKC can, rarely, produce a format character
    if not keep_newlines:
        return _SPACES.sub(" ", text.replace("\n", " ")).strip()
    lines: list[str] = []
    for line in text.split("\n"):  # code: keep each line's indentation
        body = line.lstrip(" \t")
        indent = line[: len(line) - len(body)].replace("\t", "    ")
        lines.append(indent + _SPACES.sub(" ", body).rstrip() if body else "")
    return _BLANK_LINES.sub("\n\n", "\n".join(lines)).strip("\n")


def join_lines(lines: Iterable[str]) -> str:
    """Join wrapped lines into one paragraph, undoing hyphenation at line ends.

    "exam-" + "ple" becomes "example"; before a capital or a digit the hyphen is part of
    the word and stays ("Jean-" + "Paul" is "Jean-Paul", "COVID-" + "19" is "COVID-19").
    """
    out = ""
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if not out:
            out = line
        elif len(out) >= 2 and out[-1] == "-" and out[-2].isalnum():
            out = out[:-1] + line if line[0].islower() else out + line
        else:
            out = f"{out} {line}"
    return out
