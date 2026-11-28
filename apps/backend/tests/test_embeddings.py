"""The real embedding model: BAAI/bge-small-en-v1.5 through fastembed.

The first run downloads the model (~67 MB) to ~/.cache/officemates/fastembed; after
that it loads from the cache in well under a second.
"""

from __future__ import annotations

import asyncio
import math

import pytest

from officemates.chunking import ChunkingConfig, chunk_blocks
from officemates.core.config import Settings
from officemates.embeddings import (
    Embedder,
    EmbeddingConfigError,
    create_embedder,
    model_dimension,
    supported_models,
)
from officemates.parsing import parse

pytestmark = pytest.mark.embedding_model


@pytest.fixture(scope="module")
def embedder() -> Embedder:
    return create_embedder(Settings(_env_file=None))


def _dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def test_the_model_and_its_limits(embedder: Embedder) -> None:
    assert embedder.model == "BAAI/bge-small-en-v1.5"
    assert embedder.dimension == 384
    assert embedder.max_input_tokens == 510  # 512 minus [CLS] and [SEP]


def test_token_counts_are_exact_and_uncapped(embedder: Embedder) -> None:
    assert embedder.count_tokens("") == 0
    assert embedder.count_tokens("Employees may book") == 3
    assert embedder.count_tokens("reimbursement") > 1  # word pieces
    assert embedder.count_tokens("word " * 2000) == 2000  # not cut at the model's 512


def test_vectors_are_unit_length_and_deterministic(embedder: Embedder) -> None:
    texts = ["Employees may book economy flights.", "The cafeteria opens at eight."]
    first = asyncio.run(embedder.embed_documents(texts))
    second = asyncio.run(embedder.embed_documents(texts))

    assert [len(v) for v in first] == [384, 384]
    assert all(math.isclose(math.sqrt(_dot(v, v)), 1.0, abs_tol=1e-3) for v in first)
    assert all(
        math.isclose(a, b, abs_tol=1e-6)
        for v, w in zip(first, second, strict=True)
        for a, b in zip(v, w, strict=True)
    )
    assert asyncio.run(embedder.embed_documents([])) == []


def test_a_query_is_closest_to_the_passage_that_answers_it(embedder: Embedder) -> None:
    passages = [
        "Business class needs approval from a director.",
        "The office cafeteria opens at eight in the morning.",
        "Lost laptops must be reported to IT within one day.",
    ]
    vectors = asyncio.run(embedder.embed_documents(passages))
    query = asyncio.run(embedder.embed_query("Can I fly business class?"))

    scores = [_dot(query, v) for v in vectors]
    assert scores.index(max(scores)) == 0


def test_chunks_sized_by_the_model_fit_its_input(embedder: Embedder) -> None:
    sentence = "Rule {n} says that reimbursement claims need an itemised receipt from the vendor."
    body = " ".join(sentence.format(n=n) for n in range(400))
    parsed = parse(f"# Expenses\n\n{body}\n".encode(), "text/markdown")
    config = ChunkingConfig(count_tokens=embedder.count_tokens).for_model(embedder.max_input_tokens)

    drafts = chunk_blocks(parsed.blocks, config)

    assert len(drafts) > 2
    assert config.max_tokens < embedder.max_input_tokens
    assert all(embedder.count_tokens(d.text) <= config.max_tokens for d in drafts)


def test_model_lookups() -> None:
    assert supported_models()["BAAI/bge-small-en-v1.5"] == 384
    assert model_dimension("BAAI/bge-small-en-v1.5") == 384
    with pytest.raises(EmbeddingConfigError):
        model_dimension("no-such/model")
