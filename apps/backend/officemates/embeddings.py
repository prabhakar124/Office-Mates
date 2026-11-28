"""Embedding gateway (BLUEPRINT D4): text → vectors, behind one small interface.

The default ``FastEmbedEmbedder`` runs ``BAAI/bge-small-en-v1.5`` locally with fastembed
(ONNX on the CPU): 384 dimensions, a 512-token input, about 67 MB, MIT-licensed. It runs
inside our own processes, so chunk text never leaves the server to be embedded (ADR 003:
Pinecone only ever receives vectors and small filter metadata). Another provider (for
example Pinecone-hosted inference) can implement the same ``Embedder`` protocol later.

* ``count_tokens`` uses the model's own tokenizer, uncapped and without the two special
  tokens the model adds, so the chunker sizes chunks exactly; ``max_input_tokens`` is
  the content limit (512 minus those two).
* Vectors are unit length, so cosine similarity is a dot product.
* The model loads once per process, lazily, on the first call to ``get_embedder``; in the
  worker's prefork pool that happens in each child, never in the parent.
* Inference is CPU-bound and runs in a thread, so the event loop stays responsive.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
from typing import Protocol

import onnxruntime
import structlog
from fastembed import TextEmbedding
from tokenizers import Tokenizer

from officemates.core.config import Settings, get_settings

log = structlog.get_logger(__name__)

# ONNX Runtime (which runs the model) ships with usage telemetry. This is a private
# deployment: switch it off before any model session exists.
onnxruntime.disable_telemetry_events()

DEFAULT_CACHE_DIR = Path.home() / ".cache" / "officemates" / "fastembed"
EMBED_BATCH = 32


class EmbeddingError(Exception):
    """The model could not be loaded or produced unusable vectors."""


class EmbeddingConfigError(EmbeddingError):
    """A configuration mistake (unknown model): retrying cannot help."""


class Embedder(Protocol):
    model: str  # stored on chunks.embedding_model; part of the index's identity
    dimension: int
    max_input_tokens: int  # content tokens the model reads; the rest is ignored

    def count_tokens(self, text: str) -> int: ...
    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...
    async def embed_query(self, text: str) -> list[float]: ...


def supported_models() -> dict[str, int]:
    """fastembed's dense text models and their dimensions."""
    return {str(m["model"]): int(m["dim"]) for m in TextEmbedding.list_supported_models()}


def model_dimension(model: str) -> int:
    """Dimension of ``model`` without loading it (used to create the index)."""
    dims = supported_models()
    if model not in dims:
        raise EmbeddingConfigError(f"unknown embedding model {model!r}")
    return dims[model]


class FastEmbedEmbedder:
    def __init__(self, model: str, *, cache_dir: Path, threads: int) -> None:
        self.model = model
        self.dimension = model_dimension(model)
        try:
            self._engine = TextEmbedding(model, cache_dir=str(cache_dir), threads=threads)
        except Exception as exc:
            raise EmbeddingError(f"could not load embedding model {model!r}") from exc
        # fastembed's tokenizer truncates and pads to the model input. A copy without
        # either measures text exactly, however long it is.
        source = getattr(self._engine.model, "tokenizer", None)
        if not isinstance(source, Tokenizer):  # guards against a fastembed upgrade
            raise EmbeddingConfigError("this fastembed version does not expose its tokenizer")
        limit = int((source.truncation or {}).get("max_length", 512))
        special = len(source.encode("").ids)  # [CLS] and [SEP] for BERT-style models
        self._tokenizer = Tokenizer.from_str(source.to_str())
        self._tokenizer.no_truncation()
        self._tokenizer.no_padding()
        self.max_input_tokens = limit - special

    def count_tokens(self, text: str) -> int:
        return len(self._tokenizer.encode(text, add_special_tokens=False).ids)

    def _vectors(self, arrays: object) -> list[list[float]]:
        vectors = [[float(x) for x in array] for array in arrays]  # type: ignore[attr-defined]
        for vector in vectors:
            if len(vector) != self.dimension or not all(math.isfinite(x) for x in vector):
                raise EmbeddingError("the model returned an unusable vector")
        return vectors

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []

        def run() -> list[list[float]]:
            return self._vectors(self._engine.passage_embed(list(texts), batch_size=EMBED_BATCH))

        return await asyncio.to_thread(run)

    async def embed_query(self, text: str) -> list[float]:
        def run() -> list[list[float]]:
            return self._vectors(self._engine.query_embed(text))

        return (await asyncio.to_thread(run))[0]


def create_embedder(settings: Settings) -> Embedder:
    cache = (
        Path(settings.embedding_cache_dir) if settings.embedding_cache_dir else DEFAULT_CACHE_DIR
    )
    log.info(
        "embeddings.loading", model=settings.embedding_model, threads=settings.embedding_threads
    )
    return FastEmbedEmbedder(
        settings.embedding_model, cache_dir=cache, threads=settings.embedding_threads
    )


@lru_cache
def get_embedder() -> Embedder:
    """This process's embedder (loaded on first use, then reused)."""
    return create_embedder(get_settings())
