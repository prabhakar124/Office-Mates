"""Knowledge Hub endpoints: list, details, edit, delete, download and chunk preview.

Real MySQL and SeaweedFS; background tasks (ingestion, vector purge, metadata sync) are
recorded instead of sent.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from officemates.audit.models import AuditLog
from officemates.chunking import chunk_blocks
from officemates.core.tenancy import system_scope, tenant_scope
from officemates.documents.models import Chunk, DocumentVersion
from officemates.identity.models import Membership, Role
from officemates.ingestion.content import replace_chunks
from officemates.parsing import parse
from officemates.storage import S3ObjectStore
from tests.integration.conftest import DbUrls
from tests.integration.test_auth import API, csrf, db_rows, register
from tests.integration.test_documents_api import RecordingStore, _app, _upload
from tests.integration.test_tenant_isolation import run, with_session

pytestmark = pytest.mark.integration


def state(client: TestClient) -> Any:
    return client.app.state  # type: ignore[attr-defined]


@pytest.fixture
def hub(migrated_db: DbUrls, s3_store: S3ObjectStore) -> Iterator[TestClient]:
    with _app(migrated_db, RecordingStore(s3_store)) as client:
        app = state(client)
        app.purged, app.synced = [], []
        app.dispatch_vector_purge = lambda t, d: app.purged.append((t, d))
        app.dispatch_metadata_sync = lambda t, d: app.synced.append((t, d))
        yield client


def _text(name: str) -> bytes:
    return f"{name}: {uuid.uuid4()} is unique text so uploads never count as duplicates.".encode()


def _new(client: TestClient, name: str, **form: str) -> dict[str, Any]:
    resp = _upload(client, f"{name}.txt", _text(name), **form)
    assert resp.status_code == 202, resp.text
    body: dict[str, Any] = resp.json()
    return body


def _write(client: TestClient, method: str, path: str, **kwargs: Any) -> httpx.Response:
    resp: httpx.Response = client.request(method, f"{API}{path}", headers=csrf(client), **kwargs)
    return resp


# --------------------------------------------------------------------- list ----


def test_list_is_newest_first_with_latest_version_and_job(hub: TestClient) -> None:
    register(hub)
    first, second = _new(hub, "Leave policy"), _new(hub, "Travel policy")

    page = hub.get(f"{API}/documents").json()

    assert [d["id"] for d in page["items"]] == [second["document"]["id"], first["document"]["id"]]
    top = page["items"][0]
    assert top["latest_version"]["version_no"] == 1
    assert top["latest_version"]["original_filename"] == "Travel policy.txt"
    assert (top["latest_job"]["status"], top["status"]) == ("queued", "queued")
    assert page["next_cursor"] is None


def test_list_pages_with_a_cursor(hub: TestClient) -> None:
    register(hub)
    made = [_new(hub, f"Doc {n}")["document"]["id"] for n in range(5)]

    first = hub.get(f"{API}/documents", params={"limit": 2}).json()
    second = hub.get(f"{API}/documents", params={"limit": 2, "cursor": first["next_cursor"]}).json()
    third = hub.get(f"{API}/documents", params={"limit": 2, "cursor": second["next_cursor"]}).json()

    seen = [d["id"] for page in (first, second, third) for d in page["items"]]
    assert seen == list(reversed(made))
    assert third["next_cursor"] is None
    bad = hub.get(f"{API}/documents", params={"cursor": "not-a-cursor"})
    assert bad.status_code == 422
    assert bad.json()["type"].endswith("/invalid-cursor")


def test_list_filters_by_type_status_and_title(hub: TestClient) -> None:
    register(hub)
    policy = _new(hub, "Travel Policy", doc_type="policy")["document"]["id"]
    sop = _new(hub, "Expense guide", doc_type="sop")["document"]["id"]

    def ids(**params: Any) -> list[str]:
        return [d["id"] for d in hub.get(f"{API}/documents", params=params).json()["items"]]

    assert ids(doc_type="sop") == [sop]
    assert ids(q="travel") == [policy]  # case-insensitive
    assert ids(q="%") == []  # wildcards are matched literally
    assert set(ids(status="queued")) == {policy, sop}
    assert ids(status="ready") == []


# ------------------------------------------------------------------ details ----


def test_details_show_versions_with_their_latest_job(hub: TestClient) -> None:
    register(hub)
    doc = _new(hub, "Handbook")

    detail = hub.get(f"{API}/documents/{doc['document']['id']}").json()

    [version] = detail["versions"]
    assert version["latest_job"]["id"] == doc["job"]["id"]
    assert version["indexed_at"] is None  # not searchable yet


# -------------------------------------------------------------------- edits ----


def test_edit_title_and_type(migrated_db: DbUrls, hub: TestClient) -> None:
    me = register(hub)
    doc_id = _new(hub, "Old name")["document"]["id"]

    renamed = _write(hub, "PATCH", f"/documents/{doc_id}", json={"title": "  New name  "})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["title"] == "New name"
    assert state(hub).synced == []  # a title is not in the vector metadata

    retyped = _write(hub, "PATCH", f"/documents/{doc_id}", json={"doc_type": "policy"})
    assert retyped.json()["doc_type"] == "policy"
    assert state(hub).synced == [(uuid.UUID(me["tenant"]["id"]), uuid.UUID(doc_id))]

    for bad in ({"title": "   "}, {"status": "ready"}, {"doc_type": "memo"}):
        assert _write(hub, "PATCH", f"/documents/{doc_id}", json=bad).status_code == 422

    actions = [
        a.action
        for a in db_rows(
            migrated_db, select(AuditLog).where(AuditLog.target_id == uuid.UUID(doc_id))
        )
    ]
    assert actions.count("document.update") == 2


# ------------------------------------------------------------------- delete ----


def test_delete_hides_the_document_and_purges_its_vectors(
    migrated_db: DbUrls, hub: TestClient
) -> None:
    me = register(hub)
    keep, gone = _new(hub, "Keep")["document"]["id"], _new(hub, "Gone")["document"]["id"]

    resp = _write(hub, "DELETE", f"/documents/{gone}")

    assert resp.status_code == 204
    assert [d["id"] for d in hub.get(f"{API}/documents").json()["items"]] == [keep]
    assert hub.get(f"{API}/documents/{gone}").status_code == 404
    assert _write(hub, "DELETE", f"/documents/{gone}").status_code == 404
    assert state(hub).purged == [(uuid.UUID(me["tenant"]["id"]), uuid.UUID(gone))]
    [entry] = db_rows(
        migrated_db,
        select(AuditLog).where(
            AuditLog.action == "document.delete", AuditLog.target_id == uuid.UUID(gone)
        ),
    )
    assert entry.details == {"title": "Gone"}


# ----------------------------------------------------------------- download ----


def test_download_returns_the_original_as_an_attachment(hub: TestClient) -> None:
    register(hub)
    data = "Notes in Café style.".encode()
    doc = _upload(hub, "Café notes.txt", data).json()
    doc_id = doc["document"]["id"]
    v2 = "Second version of the café notes.".encode()
    hub.post(
        f"{API}/documents/{doc_id}/versions",
        files={"file": ("notes-v2.txt", v2, "text/plain")},
        headers=csrf(hub),
    )

    latest = hub.get(f"{API}/documents/{doc_id}/download")
    first = hub.get(f"{API}/documents/{doc_id}/download", params={"version": 1})

    assert (latest.status_code, latest.content) == (200, v2)
    assert first.content == data
    disposition = first.headers["content-disposition"]
    assert disposition.startswith('attachment; filename="Caf_ notes.txt"')
    assert "filename*=UTF-8''Caf%C3%A9%20notes.txt" in disposition
    assert first.headers["content-type"].startswith("text/plain")
    assert first.headers["cache-control"] == "private, no-store"
    assert hub.get(f"{API}/documents/{doc_id}/download", params={"version": 9}).status_code == 404


# ------------------------------------------------------------ upload limits ----


def test_upload_limits_follow_the_settings(migrated_db: DbUrls, s3_store: S3ObjectStore) -> None:
    with _app(migrated_db, RecordingStore(s3_store), max_upload_bytes=2048) as client:
        assert client.get(f"{API}/documents/limits").status_code == 401
        register(client)

        limits = client.get(f"{API}/documents/limits").json()

    assert limits["max_upload_bytes"] == 2048
    assert {".pdf", ".docx", ".md", ".markdown", ".txt"} == set(limits["extensions"])


# ------------------------------------------------------------- chunk preview ----


def test_chunk_preview(migrated_db: DbUrls, hub: TestClient) -> None:
    me = register(hub)
    doc = _new(hub, "Passages")
    tenant, version_id = uuid.UUID(me["tenant"]["id"]), uuid.UUID(doc["version"]["id"])

    async def store_chunks(session: AsyncSession) -> uuid.UUID:
        version = await session.get(DocumentVersion, version_id)
        assert version is not None
        blocks = parse(b"# Leave\n\nTwenty five days a year.", "text/markdown").blocks
        await replace_chunks(session, version, chunk_blocks(blocks))
        chunk = await session.scalar(select(Chunk).where(Chunk.document_version_id == version_id))
        assert chunk is not None
        return chunk.id

    with tenant_scope(tenant):
        chunk_id = run(with_session(migrated_db, store_chunks))

    resp = hub.get(f"{API}/documents/{doc['document']['id']}/chunks/{chunk_id}")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["text"] == "# Leave\n\nTwenty five days a year."
    assert (body["section_path"], body["document_version_id"]) == (["Leave"], str(version_id))
    other = _new(hub, "Other")["document"]["id"]
    assert hub.get(f"{API}/documents/{other}/chunks/{chunk_id}").status_code == 404


# ------------------------------------------------------- roles and isolation ----


def test_members_can_read_but_not_change(migrated_db: DbUrls, hub: TestClient) -> None:
    me = register(hub)
    doc_id = _new(hub, "Shared")["document"]["id"]

    async def demote(session: AsyncSession) -> None:
        await session.execute(
            update(Membership)
            .where(Membership.user_id == uuid.UUID(me["user"]["id"]))
            .values(role=Role.MEMBER)
        )

    with system_scope("test.demote"):
        run(with_session(migrated_db, demote))

    assert hub.get(f"{API}/documents").status_code == 200
    assert hub.get(f"{API}/documents/{doc_id}/download").status_code == 200
    assert _write(hub, "PATCH", f"/documents/{doc_id}", json={"title": "x"}).status_code == 403
    assert _write(hub, "DELETE", f"/documents/{doc_id}").status_code == 403


def test_another_organisation_sees_none_of_it(hub: TestClient) -> None:
    register(hub, org="Acme")
    doc = _new(hub, "Acme only")
    doc_id = doc["document"]["id"]
    register(hub, org="Globex")

    assert hub.get(f"{API}/documents").json()["items"] == []
    assert hub.get(f"{API}/documents/{doc_id}").status_code == 404
    assert hub.get(f"{API}/documents/{doc_id}/download").status_code == 404
    assert hub.get(f"{API}/documents/{doc_id}/chunks/{uuid.uuid4()}").status_code == 404
    assert _write(hub, "PATCH", f"/documents/{doc_id}", json={"title": "x"}).status_code == 404
    assert _write(hub, "DELETE", f"/documents/{doc_id}").status_code == 404
    assert state(hub).purged == []
