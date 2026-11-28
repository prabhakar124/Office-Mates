# Office-Mates backend

FastAPI API (and, from Phase 2, Celery workers) sharing one Python package: `officemates`.

```bash
uv sync                                          # install deps into .venv
uv run uvicorn officemates.main:app --reload     # http://localhost:8000/healthz
uv run pytest                                    # tests
uv run ruff check . && uv run ruff format --check .
uv run mypy
```

Configuration comes from environment variables prefixed `OM_` (see `.env.example`).

## Creating accounts

Sign-up is closed wherever the app is deployed, so accounts are created with a script.
It creates the organisation if it doesn't exist yet, and asks for the password at the
prompt (typed twice, never echoed or stored in shell history):

```bash
uv run python -m officemates.scripts.create_user --email you@example.com --name "Your Name" --org "Office-Mates" --role owner
# with Docker Compose
docker compose run --rm api python -m officemates.scripts.create_user --email you@example.com --org "Office-Mates"
```

- Run it again with another email and the same `--org` to add a teammate (`--role member`).
- `--reset-password` sets a new password for an existing user and signs them out everywhere.
- Roles: `owner`, `admin`, `editor`, `member`, `viewer` (default `owner`).
- Every account created or reset this way is written to the organisation's audit log.

## Search indexing (Pinecone)

Uploaded documents become searchable once the worker has embedded their chunks (local
model `BAAI/bge-small-en-v1.5`) and stored the vectors in Pinecone. Each environment has
one index, created once (it is never created by the app):

```bash
uv run python -m officemates.scripts.pinecone_index ensure    # create if missing, then check
uv run python -m officemates.scripts.pinecone_index check     # check only
# with Docker Compose (uses PINECONE_API_KEY and PINECONE_INDEX from the root .env)
docker compose run --rm worker python -m officemates.scripts.pinecone_index ensure
```

Documents uploaded before indexing existed ended with `embedding-unavailable`. Queue them
again (add `--dry-run` to only count them):

```bash
docker compose run --rm worker python -m officemates.scripts.requeue_ingestion
```

- The model downloads once (~67 MB) to `~/.cache/officemates/fastembed`; the Docker image
  has it baked in and never downloads at runtime.
- Tests that load the real model are marked `embedding_model`; tests against the real
  Pinecone service are marked `pinecone` and need `PINECONE_API_KEY`.
