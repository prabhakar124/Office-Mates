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
