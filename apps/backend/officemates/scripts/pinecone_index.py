"""Create or check this environment's Pinecone index (ADR 003).

    uv run python -m officemates.scripts.pinecone_index ensure   # create if missing, check
    uv run python -m officemates.scripts.pinecone_index check    # check only

    # inside Docker Compose
    docker compose run --rm worker python -m officemates.scripts.pinecone_index ensure

The index (``OM_PINECONE_INDEX``, e.g. ``om-chunks-local-v1``) is serverless on
aws/us-east-1 (the Starter plan's only region), cosine, with the configured embedding
model's dimension. Only this script creates it, never the app: choosing an index is a
deployment decision. Deployed environments get deletion protection. Changing the model
means a new index *version* (``-v2``), rebuilt from MySQL, evaluated, then switched in
config.
"""

from __future__ import annotations

import argparse
import sys

from pinecone import Pinecone, ServerlessSpec

from officemates.core.config import get_settings
from officemates.embeddings import EmbeddingConfigError, model_dimension
from officemates.vectors import CLOUD, METRIC, REGION, VectorIndex, VectorIndexError


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pinecone_index", description="Create or check the index.")
    p.add_argument("command", choices=["ensure", "check"])
    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = get_settings()
    key = settings.pinecone_api_key.get_secret_value() if settings.pinecone_api_key else ""
    if not key or not settings.pinecone_index:
        print("Set OM_PINECONE_API_KEY and OM_PINECONE_INDEX first.", file=sys.stderr)
        return 2
    try:
        dimension = model_dimension(settings.embedding_model)
    except EmbeddingConfigError as exc:
        print(exc, file=sys.stderr)
        return 2

    name = settings.pinecone_index
    client = Pinecone(api_key=key)
    if not client.has_index(name):
        if args.command == "check":
            print(f"Index {name!r} does not exist. Run: pinecone_index ensure", file=sys.stderr)
            return 1
        print(f"Creating {name!r}: {dimension}-d {METRIC}, serverless {CLOUD}/{REGION} ...")
        client.create_index(
            name,
            dimension=dimension,
            metric=METRIC,
            spec=ServerlessSpec(cloud=CLOUD, region=REGION),
            deletion_protection="enabled" if settings.is_deployed else "disabled",
            tags={"app": "officemates", "env": settings.environment.value},
        )  # waits until the index is ready

    try:
        index = VectorIndex.connect(settings, dimension=dimension)
    except VectorIndexError as exc:
        print(f"Index check failed: {exc}", file=sys.stderr)
        return 1
    print(f"OK: {index.name} is {dimension}-d {METRIC} for {settings.embedding_model}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
