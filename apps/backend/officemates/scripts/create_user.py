"""Create a user account (and its organisation) from the command line.

Sign-up is closed wherever the app is deployed, so this is how accounts are made:

    uv run python -m officemates.scripts.create_user --email you@example.com \\
        --name "Your Name" --org "Office-Mates" --role owner

    # inside Docker Compose
    docker compose run --rm api python -m officemates.scripts.create_user --email ...

The password is asked for at the prompt (typed twice, not echoed), so it never lands in
shell history. ``--password-stdin`` reads it from standard input for scripted use.
Run again with ``--reset-password`` to set a new password; that also signs the user out.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import sys

from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy.exc import IntegrityError

from officemates.core.config import Settings
from officemates.db.session import create_engine, create_session_factory
from officemates.identity.models import Role
from officemates.identity.provisioning import (
    ProvisioningError,
    check_password,
    provision_user,
)

_EMAIL = TypeAdapter(EmailStr)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="create_user", description="Create an Office-Mates account.")
    p.add_argument("--email", required=True)
    p.add_argument("--name", help="display name (default: the part of the email before @)")
    p.add_argument("--org", required=True, help="organisation name; created if it doesn't exist")
    p.add_argument(
        "--role", choices=[r.value for r in Role], default=Role.OWNER.value, help="default: owner"
    )
    p.add_argument("--reset-password", action="store_true", help="update an existing user")
    p.add_argument("--password-stdin", action="store_true", help="read the password from stdin")
    return p


def _read_password(from_stdin: bool) -> str:
    if from_stdin:
        # Windows PowerShell 5.1 prefixes piped text with a byte-order mark; drop it.
        return sys.stdin.readline().removeprefix("﻿").rstrip("\r\n")
    first = getpass.getpass("Password: ")
    check_password(first)
    if getpass.getpass("Repeat password: ") != first:
        raise ProvisioningError("passwords do not match")
    return first


async def _run(args: argparse.Namespace, password: str, database_url: str) -> str:
    engine = create_engine(database_url, pool_size=1, max_overflow=0)
    try:
        async with create_session_factory(engine)() as session:
            try:
                result = await provision_user(
                    session,
                    email=args.email,
                    display_name=args.name,
                    organisation=args.org,
                    role=Role(args.role),
                    password=password,
                    reset_password=args.reset_password,
                )
                await session.commit()
            except IntegrityError as exc:  # e.g. created concurrently by someone else
                raise ProvisioningError(f"could not save the account: {exc.orig}") from exc
    finally:
        await engine.dispose()
    verb = "Created" if result.created_user else "Updated password for"
    org = "new organisation" if result.created_tenant else "organisation"
    return (
        f"{verb} {result.user.email} ({result.role.value}) in {org} "
        f"{result.tenant.name!r} (slug {result.tenant.slug})."
    )


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        args.email = _EMAIL.validate_python(args.email)
    except ValidationError:
        print(f"error: {args.email!r} is not a valid email address", file=sys.stderr)
        return 2
    settings = Settings()
    if settings.database_url is None:
        print("error: OM_DATABASE_URL is not set", file=sys.stderr)
        return 2
    try:
        password = _read_password(args.password_stdin)
        message = asyncio.run(_run(args, password, settings.database_url.get_secret_value()))
    except ProvisioningError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
