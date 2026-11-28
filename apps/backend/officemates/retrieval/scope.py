"""Whose vectors a query may read (ADR 003, BLUEPRINT §6.2).

``RetrievalScope`` is the only way to read from Pinecone: ``VectorIndex.query`` takes a
scope, never a namespace string. A scope can only be built by
``RetrievalScope.for_principal`` from the signed-in principal, and only inside that
principal's own tenant scope; the namespace comes from the tenant's own row. Nothing a
caller passes, including (later) LLM-generated tool arguments, can name a namespace.

Filters come in two kinds:

* **Mandatory** clauses belong to the scope and are always applied. Today the tenant
  boundary is the namespace itself, so there are none; document ACLs (Phase 8) add
  ``visibility`` / ``acl_principals`` clauses in ``mandatory_clauses``.
* **Optional** filters are a typed ``SearchFilters``, compiled to Pinecone syntax here
  and AND-ed after the mandatory clauses. Callers never pass filter syntax themselves,
  so there is nothing to inject and nothing that could widen or replace a mandatory
  clause.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from officemates.core.tenancy import current_tenant_id
from officemates.db.tenancy import TenantIsolationError
from officemates.documents.models import DocumentType
from officemates.identity.models import Tenant

if TYPE_CHECKING:
    from officemates.auth.dependencies import Principal

Clause = dict[str, Any]
MAX_FILTER_VALUES = 100


def _yyyymmdd(value: date) -> int:
    return int(value.strftime("%Y%m%d"))  # the integer form stored in vector metadata


class SearchFilters(BaseModel):
    """Optional filters a caller may add to a search. Unknown fields are refused.

    ``effective_from`` / ``effective_to`` only match documents that have an effective
    date: a range question has no answer for undated documents.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    doc_type: list[DocumentType] | None = Field(default=None, min_length=1, max_length=20)
    document_id: list[uuid.UUID] | None = Field(
        default=None, min_length=1, max_length=MAX_FILTER_VALUES
    )
    effective_from: date | None = None
    effective_to: date | None = None

    @model_validator(mode="after")
    def _dates_in_order(self) -> SearchFilters:
        if self.effective_from and self.effective_to and self.effective_from > self.effective_to:
            raise ValueError("effective_from is after effective_to")
        return self

    def clauses(self) -> list[Clause]:
        """Pinecone filter clauses, in a stable order."""
        clauses: list[Clause] = []
        if self.doc_type:
            clauses.append({"doc_type": {"$in": sorted({t.value for t in self.doc_type})}})
        if self.document_id:
            clauses.append({"document_id": {"$in": sorted({str(d) for d in self.document_id})}})
        if self.effective_from:
            clauses.append({"effective_date": {"$gte": _yyyymmdd(self.effective_from)}})
        if self.effective_to:
            clauses.append({"effective_date": {"$lte": _yyyymmdd(self.effective_to)}})
        return clauses


def mandatory_clauses(principal: Principal) -> tuple[Clause, ...]:
    """Clauses every query of ``principal`` must carry, before any caller filter.

    None yet: the namespace is the tenant boundary. Document ACLs (Phase 8) add the
    ``visibility`` / ``acl_principals`` clauses for this principal here.
    """
    return ()


def _require_tenant_scope(tenant_id: uuid.UUID) -> None:
    if current_tenant_id() != tenant_id:
        raise TenantIsolationError("retrieval must run in the principal's own tenant scope")


_BUILT_BY_FOR_PRINCIPAL = object()


@dataclass(frozen=True, slots=True)
class RetrievalScope:
    tenant_id: uuid.UUID
    namespace: str | None  # None: the tenant has never indexed anything
    mandatory: tuple[Clause, ...]
    _key: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._key is not _BUILT_BY_FOR_PRINCIPAL:
            raise TypeError("build a RetrievalScope with RetrievalScope.for_principal()")

    @classmethod
    async def for_principal(cls, session: AsyncSession, principal: Principal) -> RetrievalScope:
        """The scope of the signed-in ``principal``, inside its own tenant scope."""
        _require_tenant_scope(principal.tenant_id)
        tenant = await session.get(Tenant, principal.tenant_id)
        if tenant is None:
            raise TenantIsolationError("the principal's tenant does not exist")
        return cls(
            tenant_id=tenant.id,
            namespace=tenant.pinecone_namespace,
            mandatory=mandatory_clauses(principal),
            _key=_BUILT_BY_FOR_PRINCIPAL,
        )

    def ensure_current(self) -> None:
        """Refuse to use this scope outside its tenant's scope (it must not travel)."""
        _require_tenant_scope(self.tenant_id)

    def pinecone_filter(self, filters: SearchFilters | None = None) -> Clause | None:
        """The mandatory clauses AND the caller's filters; ``None`` when there are none."""
        clauses = [*self.mandatory, *(filters.clauses() if filters else [])]
        if not clauses:
            return None
        return clauses[0] if len(clauses) == 1 else {"$and": clauses}
