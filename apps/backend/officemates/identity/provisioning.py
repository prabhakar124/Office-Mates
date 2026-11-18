"""Create accounts by hand: the way people get in while sign-up is closed.

Used by the ``create_user`` script. It creates the organisation if needed, the user and
their membership, or (with ``reset_password``) gives an existing user a new password and
signs them out everywhere.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from officemates.auth.models import RefreshToken, RevokeReason
from officemates.auth.passwords import MAX_PASSWORD_LENGTH, MIN_PASSWORD_LENGTH, hash_password
from officemates.auth.service import ClientInfo, record_audit, slugify
from officemates.core.tenancy import tenant_scope
from officemates.db.types import utcnow
from officemates.identity.models import (
    Membership,
    MembershipStatus,
    Role,
    Tenant,
    User,
    UserStatus,
)

_NO_CLIENT = ClientInfo(user_agent="officemates-cli", ip_hash=None)


class ProvisioningError(Exception):
    """The request cannot be carried out; the message says why and is safe to print."""


@dataclass(frozen=True, slots=True)
class ProvisionResult:
    tenant: Tenant
    user: User
    role: Role
    created_tenant: bool
    created_user: bool
    password_reset: bool


def check_password(password: str) -> None:
    if not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
        raise ProvisioningError(
            f"password must be {MIN_PASSWORD_LENGTH}-{MAX_PASSWORD_LENGTH} characters"
        )


async def _find_or_create_tenant(session: AsyncSession, name: str) -> tuple[Tenant, bool]:
    # tenants is platform-level, so this read needs no tenant scope.
    found = list(await session.scalars(select(Tenant).where(Tenant.name == name).limit(2)))
    if len(found) > 1:
        raise ProvisioningError(f"more than one organisation is called {name!r}")
    if found:
        return found[0], False
    tenant = Tenant(name=name, slug=slugify(name))
    session.add(tenant)
    await session.flush()
    return tenant, True


async def provision_user(
    session: AsyncSession,
    *,
    email: str,
    display_name: str | None,
    organisation: str,
    role: Role,
    password: str,
    reset_password: bool = False,
) -> ProvisionResult:
    """Create (or update) one account. The caller commits."""
    check_password(password)
    tenant, created_tenant = await _find_or_create_tenant(session, organisation)

    user = await session.scalar(select(User).where(User.email == email))
    created_user = user is None
    if user is None:
        user = User(
            email=email,
            password_hash=hash_password(password),
            display_name=display_name or email.split("@", 1)[0],
            status=UserStatus.ACTIVE,
        )
        session.add(user)
        await session.flush()
    elif reset_password:
        user.password_hash = hash_password(password)
        user.status = UserStatus.ACTIVE
        if display_name:
            user.display_name = display_name
        # A new password ends every existing login session.
        await session.execute(
            update(RefreshToken)
            .where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=utcnow(), revoke_reason=RevokeReason.LOGOUT)
        )
    else:
        raise ProvisioningError(
            f"{email} already exists; pass --reset-password to give it a new password"
        )

    with tenant_scope(tenant.id):
        membership = await session.scalar(select(Membership).where(Membership.user_id == user.id))
        if membership is None:
            session.add(Membership(user_id=user.id, role=role))
        else:
            membership.role = role
            membership.status = MembershipStatus.ACTIVE
        await session.flush()

    action = "user.created_by_cli" if created_user else "user.password_reset_by_cli"
    await record_audit(
        session,
        tenant_id=tenant.id,
        action=action,
        actor_user_id=None,
        client=_NO_CLIENT,
        target=("user", user.id),
        details={"role": role.value},
    )
    return ProvisionResult(
        tenant=tenant,
        user=user,
        role=role,
        created_tenant=created_tenant,
        created_user=created_user,
        password_reset=not created_user,
    )
