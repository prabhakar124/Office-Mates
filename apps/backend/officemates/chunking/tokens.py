"""Counting tokens before an embedding model is chosen.

Chunk sizes are in tokens because embedding models limit their input in tokens and
silently ignore the rest. The exact count depends on the model's tokenizer, which the
embedding gateway (next Phase 2 item) will provide; until then ``estimate_tokens`` stands
in. It is deliberately a little *high* for English (about 1.3 tokens per word, like
common BPE tokenizers, rounded up for long words), so chunks err on the small side
rather than overrunning a model's limit.

A counter is any ``(text) -> int``. It should be roughly additive (the count of joined
texts close to the sum of their counts), because the chunker sums piece counts while
packing and only counts each finished chunk exactly.
"""

from __future__ import annotations

import re
from collections.abc import Callable

TokenCounter = Callable[[str], int]

_PIECES = re.compile(r"[A-Za-z]+|\d+|\S")


def estimate_tokens(text: str) -> int:
    total = 0
    for match in _PIECES.finditer(text):
        piece = match.group()
        if piece[0].isdigit():
            total += -(-len(piece) // 3)  # tokenizers split numbers into ~3-digit groups
        elif piece.isascii() and piece.isalpha():
            total += 1 + (len(piece) - 1) // 6  # up to 6 letters: 1, 7-12: 2, ...
        else:
            total += 1  # punctuation, symbols, and each non-ASCII character
    return total
