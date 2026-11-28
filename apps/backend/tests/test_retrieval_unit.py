"""RetrievalScope, SearchFilters and the scoped read, without a database or Pinecone."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from officemates.auth.dependencies import Principal
from officemates.core.tenancy import system_scope, tenant_scope
from officemates.db.tenancy import TenantIsolationError
from officemates.identity.models import Role
from officemates.retrieval import scope as scope_module
from officemates.retrieval.scope import RetrievalScope, SearchFilters
from officemates.vectors import VectorIndex

TENANT = uuid.UUID("11111111-1111-1111-1111-111111111111")
OTHER = uuid.UUID("22222222-2222-2222-2222-222222222222")


def principal(tenant: uuid.UUID = TENANT) -> Principal:
    return Principal(
        user_id=uuid.uuid4(),
        tenant_id=tenant,
        session_id=uuid.uuid4(),
        role=Role.MEMBER,
        email="m@example.com",
        display_name="M",
        tenant_name="Acme",
        tenant_slug="acme",
    )


class Session:
    """Just enough of AsyncSession for ``for_principal``: one tenant row."""

    def __init__(self, namespace: str | None) -> None:
        self.namespace = namespace

    async def get(self, _model: object, tenant_id: uuid.UUID) -> Any:
        return SimpleNamespace(id=tenant_id, pinecone_namespace=self.namespace)


def build(namespace: str | None = "t_acme", who: Principal | None = None) -> RetrievalScope:
    who = who or principal()
    with tenant_scope(who.tenant_id):
        return asyncio.run(RetrievalScope.for_principal(Session(namespace), who))  # type: ignore[arg-type]


# ------------------------------------------------------------------ the scope ----


def test_a_scope_cannot_be_built_directly() -> None:
    with pytest.raises(TypeError, match="for_principal"):
        RetrievalScope(tenant_id=TENANT, namespace="t_other", mandatory=())
    with pytest.raises(TypeError, match="for_principal"):
        RetrievalScope(tenant_id=TENANT, namespace="t_other", mandatory=(), _key=object())


def test_the_namespace_comes_from_the_tenant_row() -> None:
    scope = build("t_from_the_row")
    assert (scope.tenant_id, scope.namespace, scope.mandatory) == (TENANT, "t_from_the_row", ())
    assert build(None).namespace is None  # never indexed anything


@pytest.mark.parametrize("where", ["no scope", "another tenant", "system scope"])
def test_a_scope_is_only_built_inside_the_principals_own_tenant_scope(where: str) -> None:
    async def attempt() -> RetrievalScope:
        return await RetrievalScope.for_principal(Session("t_x"), principal())  # type: ignore[arg-type]

    contexts: dict[str, contextlib.AbstractContextManager[Any]] = {
        "no scope": contextlib.nullcontext(),
        "another tenant": tenant_scope(OTHER),
        "system scope": system_scope("test.retrieval"),
    }
    with contexts[where], pytest.raises(TenantIsolationError):
        asyncio.run(attempt())


def test_a_scope_does_not_travel_to_another_tenant() -> None:
    scope = build()
    with tenant_scope(TENANT):
        scope.ensure_current()
    with tenant_scope(OTHER), pytest.raises(TenantIsolationError):
        scope.ensure_current()


# ---------------------------------------------------------------- the filters ----


def test_filters_compile_to_pinecone_clauses() -> None:
    a, b = uuid.UUID(int=2), uuid.UUID(int=1)
    filters = SearchFilters(
        doc_type=["sop", "policy", "policy"],
        document_id=[a, b, a],
        effective_from=date(2026, 1, 1),
        effective_to=date(2026, 12, 31),
    )
    assert filters.clauses() == [
        {"doc_type": {"$in": ["policy", "sop"]}},
        {"document_id": {"$in": [str(b), str(a)]}},
        {"effective_date": {"$gte": 20260101}},
        {"effective_date": {"$lte": 20261231}},
    ]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"namespace": "t_other"},  # no way to name a namespace
        {"tags": ["hr"]},  # not supported yet: refused, not ignored
        {"raw": {"$or": [{"doc_type": "policy"}]}},  # no filter syntax from callers
        {"doc_type": []},
        {"doc_type": ["memo"]},
        {"document_id": ["not-a-uuid"]},
        {"document_id": [str(uuid.uuid4()) for _ in range(101)]},
        {"effective_from": "2026-02-01", "effective_to": "2026-01-01"},
    ],
)
def test_filters_refuse_anything_else(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        SearchFilters(**kwargs)


def test_no_filters_means_no_pinecone_filter() -> None:
    assert build().pinecone_filter(None) is None
    assert build().pinecone_filter(SearchFilters(doc_type=["policy"])) == {
        "doc_type": {"$in": ["policy"]}
    }


def test_mandatory_clauses_always_come_first_and_cannot_be_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acl = {"acl_principals": {"$in": ["role:member"]}}  # what Phase 8 will add
    monkeypatch.setattr(scope_module, "mandatory_clauses", lambda _principal: (acl,))
    scope = build()

    assert scope.pinecone_filter(None) == acl
    combined = scope.pinecone_filter(
        SearchFilters(doc_type=["policy"], document_id=[uuid.UUID(int=1)])
    )
    assert combined == {
        "$and": [
            acl,
            {"doc_type": {"$in": ["policy"]}},
            {"document_id": {"$in": [str(uuid.UUID(int=1))]}},
        ]
    }


# ----------------------------------------------------------- the scoped read ----


class SdkIndex:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def query(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        match = SimpleNamespace(id="v#0", score=0.9, metadata={"chunk_id": "c"})
        return SimpleNamespace(matches=[match])


def test_the_index_reads_only_through_a_scope() -> None:
    sdk = SdkIndex()
    index = VectorIndex(sdk, name="i", dimension=2)

    with pytest.raises(TypeError, match="RetrievalScope"):
        asyncio.run(index.query("t_someone_else", [0.0, 1.0], top_k=5))  # type: ignore[arg-type]
    assert sdk.calls == []

    scope = build("t_acme")
    matches = asyncio.run(
        index.query(scope, [0.0, 1.0], top_k=5, filters=SearchFilters(doc_type=["sop"]))
    )
    assert [(m.id, m.score, m.metadata) for m in matches] == [("v#0", 0.9, {"chunk_id": "c"})]
    [call] = sdk.calls
    assert call["namespace"] == "t_acme"  # from the scope, nowhere else
    assert call["filter"] == {"doc_type": {"$in": ["sop"]}}
    assert (call["include_metadata"], call["include_values"], call["top_k"]) == (True, False, 5)


def test_the_index_skips_tenants_with_nothing_indexed_and_checks_dimensions() -> None:
    sdk = SdkIndex()
    index = VectorIndex(sdk, name="i", dimension=2)
    assert asyncio.run(index.query(build(None), [0.0, 1.0], top_k=5)) == []
    assert sdk.calls == []  # never asked Pinecone
    with pytest.raises(ValueError, match="dimensions"):
        asyncio.run(index.query(build(), [0.0, 1.0, 2.0], top_k=5))
