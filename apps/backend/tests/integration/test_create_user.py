"""Creating accounts by hand (the create_user script) against the real MySQL."""

from __future__ import annotations

import asyncio
import io
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from officemates.audit.models import AuditLog
from officemates.auth.models import RefreshToken
from officemates.db.session import create_engine, create_session_factory
from officemates.identity.models import Role
from officemates.identity.provisioning import ProvisioningError, ProvisionResult, provision_user
from officemates.main import create_app
from officemates.scripts import create_user
from tests.integration.conftest import DbUrls
from tests.integration.test_auth import API, _settings, db_rows

pytestmark = pytest.mark.integration

PASSWORD = "first-long-password"  # noqa: S105 - test-only password
NEW_PASSWORD = "second-long-password"  # noqa: S105 - test-only password


@pytest.fixture
def client(migrated_db: DbUrls) -> Iterator[TestClient]:
    # Registration off, as when deployed: the script is the only way in.
    with TestClient(create_app(_settings(migrated_db, allow_registration=False))) as c:
        yield c


def _email() -> str:
    return f"cli-{uuid.uuid4().hex[:10]}@example.com"


def _org() -> str:
    return f"Org {uuid.uuid4().hex[:8]}"


def provision(urls: DbUrls, **kwargs: Any) -> ProvisionResult:
    values: dict[str, Any] = {"display_name": None, "role": Role.OWNER, "password": PASSWORD}
    values.update(kwargs)

    async def run() -> ProvisionResult:
        engine = create_engine(urls.app, pool_size=1, max_overflow=0)
        try:
            async with create_session_factory(engine)() as session:
                result = await provision_user(session, **values)
                await session.commit()
                return result
        finally:
            await engine.dispose()

    return asyncio.run(run())


def login(client: TestClient, email: str, password: str) -> int:
    resp = client.post(f"{API}/auth/login", json={"email": email, "password": password})
    code: int = resp.status_code
    return code


def test_created_user_can_log_in(migrated_db: DbUrls, client: TestClient) -> None:
    email, org = _email(), _org()
    result = provision(migrated_db, email=email, organisation=org, display_name="Prab")
    assert result.created_tenant
    assert result.created_user

    assert login(client, email, PASSWORD) == 200
    me = client.get(f"{API}/me").json()
    assert me["user"]["email"] == email
    assert me["user"]["display_name"] == "Prab"
    assert me["tenant"]["name"] == org
    assert me["role"] == "owner"


def test_second_user_joins_the_existing_organisation(
    migrated_db: DbUrls, client: TestClient
) -> None:
    org = _org()
    first = provision(migrated_db, email=_email(), organisation=org)
    email = _email()
    second = provision(migrated_db, email=email, organisation=org, role=Role.MEMBER)
    assert not second.created_tenant
    assert second.tenant.id == first.tenant.id

    assert login(client, email, PASSWORD) == 200
    assert client.get(f"{API}/me").json()["role"] == "member"


def test_existing_email_needs_reset_flag(migrated_db: DbUrls) -> None:
    email, org = _email(), _org()
    provision(migrated_db, email=email, organisation=org)
    with pytest.raises(ProvisioningError, match="already exists"):
        provision(migrated_db, email=email, organisation=org, password=NEW_PASSWORD)


def test_reset_password_replaces_it_and_signs_out(migrated_db: DbUrls, client: TestClient) -> None:
    email, org = _email(), _org()
    result = provision(migrated_db, email=email, organisation=org)
    assert login(client, email, PASSWORD) == 200

    provision(
        migrated_db, email=email, organisation=org, password=NEW_PASSWORD, reset_password=True
    )

    tokens = db_rows(
        migrated_db, select(RefreshToken).where(RefreshToken.user_id == result.user.id)
    )
    assert tokens
    assert all(t.revoked_at is not None for t in tokens)
    assert login(client, email, PASSWORD) == 401
    assert login(client, email, NEW_PASSWORD) == 200


def test_short_password_is_rejected(migrated_db: DbUrls) -> None:
    with pytest.raises(ProvisioningError, match="characters"):
        provision(migrated_db, email=_email(), organisation=_org(), password="short")  # noqa: S106


def test_creation_is_audited(migrated_db: DbUrls) -> None:
    result = provision(migrated_db, email=_email(), organisation=_org())
    rows = db_rows(migrated_db, select(AuditLog).where(AuditLog.tenant_id == result.tenant.id))
    assert [(r.action, r.target_id, r.actor_user_id) for r in rows] == [
        ("user.created_by_cli", result.user.id, None)
    ]


def test_cli_end_to_end(
    migrated_db: DbUrls,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("OM_DATABASE_URL", migrated_db.app)
    monkeypatch.setattr("sys.stdin", io.StringIO(PASSWORD + "\n"))
    email = _email()

    code = create_user.main(["--email", email, "--org", _org(), "--password-stdin"])

    assert code == 0, capsys.readouterr().err
    assert f"Created {email} (owner)" in capsys.readouterr().out
    assert login(client, email, PASSWORD) == 200


def test_cli_ignores_powershell_byte_order_mark(
    migrated_db: DbUrls,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Windows PowerShell 5.1 starts piped text with a BOM; it must not become part of it.
    monkeypatch.setenv("OM_DATABASE_URL", migrated_db.app)
    monkeypatch.setattr("sys.stdin", io.StringIO("﻿" + PASSWORD + "\r\n"))
    email = _email()

    assert create_user.main(["--email", email, "--org", _org(), "--password-stdin"]) == 0
    assert login(client, email, PASSWORD) == 200


def test_cli_rejects_bad_email(capsys: pytest.CaptureFixture[str]) -> None:
    assert create_user.main(["--email", "not-an-email", "--org", "X"]) == 2
    assert "not a valid email" in capsys.readouterr().err
