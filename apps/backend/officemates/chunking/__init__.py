"""Chunking: parsed blocks → search-sized chunks with section paths and page ranges.

    drafts = chunk_blocks(parsed.blocks)              # default sizes
    drafts = chunk_blocks(parsed.blocks, DEFAULT_CONFIG.for_model(512))

See ``chunker`` for the strategy. Sizes are starting points; Phase 5 tunes them by eval.
"""

from officemates.chunking.chunker import DEFAULT_CONFIG, ChunkDraft, ChunkingConfig, chunk_blocks
from officemates.chunking.tokens import TokenCounter, estimate_tokens

CHUNKER_VERSION = "chunk-2"  # bump when the same blocks would give different chunks
# chunk-2: sizes measured with the embedding model's own tokenizer (bge-small), not estimated

__all__ = [
    "CHUNKER_VERSION",
    "DEFAULT_CONFIG",
    "ChunkDraft",
    "ChunkingConfig",
    "TokenCounter",
    "chunk_blocks",
    "estimate_tokens",
]
