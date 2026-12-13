"""WO-B01-S02 U2.1 — session attachment registry and lifecycle (Contract Lock §3, §16.1, §16.5, §16.7).

AGTools is a stateful in-process fake speaking the legacy ``/documents`` contract, including the
FIX-01 ``DELETE`` responses. No model or provider is called.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from app.config import settings
from app.main import app as fastapi_app

SERVICE = "hd2ai-beta"
PROXY_SECRET = "s02-u21-proxy-secret"


def _headers(owner: str = "u21-owner", tenant: str = "u21-tenant", service: str = SERVICE) -> dict:
    return {
        "X-HD2Lab-User": owner, "X-HD2Lab-Service": service, "X-HD2Lab-Tenant": tenant,
        "X-HD2Lab-Role": "user", "X-Trusted-Proxy-Secret": PROXY_SECRET,
    }


class FakeAgtools:
    """Legacy AGTools document API: tenant-isolated, with upload, status/text/outline and DELETE."""

    def __init__(self) -> None:
        self.docs: dict[str, dict] = {}
        self.counter = 0
        self.delete_mode = "ok"  # ok | pending | fail | busy
        self.upload_mode = "ok"  # ok | reject | busy | down
        self.calls: list[tuple[str, str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        tenant = request.headers.get("X-Tenant-Id")
        self.calls.append((request.method, path))
        if request.method == "POST" and path.endswith("/documents"):
            if self.upload_mode == "reject":
                return httpx.Response(400, json={"detail": "unsupported"})
            if self.upload_mode == "busy":
                return httpx.Response(429, headers={"Retry-After": "7"}, json={"detail": "busy"})
            if self.upload_mode == "down":
                raise httpx.ConnectError("refused")
            self.counter += 1
            doc_id = f"doc_u21_{self.counter:03d}"
            self.docs[doc_id] = {"tenant": tenant, "status": "queued", "deleted": False}
            return httpx.Response(202, json={"document_id": doc_id, "status": "queued", "message": "enqueued"})
        parts = path.split("/documents/", 1)[1].split("/")
        doc_id, view = parts[0], (parts[1] if len(parts) > 1 else "")
        doc = self.docs.get(doc_id)
        if doc is None or doc["tenant"] != tenant:
            return httpx.Response(404, json={"detail": "Document not found"})
        if request.method == "DELETE":
            if self.delete_mode == "pending":
                return httpx.Response(202, json={"status": "delete_pending", "retryable": True,
                                                 "reason": "parse_in_progress", "verification": {"complete": False}})
            if self.delete_mode == "fail":
                return httpx.Response(500, json={"status": "delete_failed", "retryable": True,
                                                 "reason": "storage_error", "verification": {"complete": False}})
            if self.delete_mode == "busy":
                return httpx.Response(429, json={"detail": "busy"})
            doc["deleted"] = True
            return httpx.Response(200, json={"document_id": doc_id, "status": "deleted",
                                             "verification": {"complete": True, "directory_removed": True}})
        if doc["deleted"]:
            return httpx.Response(404, json={"detail": "Document not found"})
        if view == "status":
            return httpx.Response(200, json={"status": doc["status"], "page_count": 1, "section_count": 1,
                                             "filename": "legacy.pdf"})
        if doc["status"] != "completed":
            return httpx.Response(404, json={"detail": "Document text not parsed yet"})
        if view == "text":
            return httpx.Response(200, json={"text": "attachment body"})
        return httpx.Response(200, json={"sections": [{"section_id": "s1", "title": "One"}]})


@pytest.fixture
def agtools(monkeypatch, tmp_path):
    from app.adapters import document
    from app.workspace.runtime import WorkspaceRuntime, reset_runtime, set_runtime
    from app.workspace.config import WorkspaceSettings

    monkeypatch.setattr(settings, "TRUSTED_PROXY_SECRET", PROXY_SECRET)
    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "127.0.0.1,::1,testclient")
    monkeypatch.setattr(settings, "CREDENTIAL_SCOPES_JSON", "")
    monkeypatch.setattr(settings, "AGTOOLS_TOKEN", "sandbox-parser-token-u21")
    monkeypatch.setattr(settings, "AGTOOLS_ENABLED", True)
    monkeypatch.setenv("AGCORE_SESSION_ATTACHMENT_SERVICES", SERVICE)
    monkeypatch.setenv("AGCORE_WORKSPACE_ENABLED", "true")
    monkeypatch.setenv("AGCORE_CONVERSATION_ARCHIVE_DB", str(tmp_path / "archive.sqlite3"))
    set_runtime(WorkspaceRuntime.build(WorkspaceSettings.for_testing(tmp_path / "ws", enabled=True)))
    fake = FakeAgtools()
    transport = httpx.MockTransport(fake.handler)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(document, "httpx", SimpleNamespace(
        AsyncClient=lambda **kwargs: real_client(transport=transport, **kwargs),
        Response=httpx.Response,
    ))
    yield fake
    reset_runtime()


async def _client():
    return AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://testclient")


async def _bind(client, conversation="conv-u21", headers=None):
    response = await client.put(f"/api/v1/conversations/{conversation}/workspace",
                                headers=headers or _headers(), json={"workspace_id": None})
    assert response.status_code == 200, response.text


async def _upload(client, conversation="conv-u21", name="report.pdf", data=b"%PDF-1.7 u21", headers=None):
    return await client.post(f"/api/v1/conversations/{conversation}/attachments", headers=headers or _headers(),
                             files={"file": (name, data, "application/pdf")})


def _listing(response):
    assert response.status_code == 200, response.text
    return {item["attachment_id"]: item for item in response.json()["attachments"]}


@pytest.mark.asyncio
async def test_upload_registers_row_and_list_refreshes_parse_status(agtools):
    async with await _client() as client:
        await _bind(client)
        uploaded = await _upload(client)
        assert uploaded.status_code == 202, uploaded.text
        att = uploaded.json()["document_id"]
        row = uploaded.json()["attachment"]
        assert att.startswith("att-") and row["upload_state"] == "stored" and row["parse_status"] == "queued"
        assert row["lifecycle"] == "active" and row["physical_delete"] == "not_requested"
        assert len(row["sha256"]) == 64 and row["size_bytes"] == len(b"%PDF-1.7 u21")

        agtools.docs[att.removeprefix("att-")]["status"] = "processing"
        assert _listing(await client.get("/api/v1/conversations/conv-u21/attachments", headers=_headers()))[att]["parse_status"] == "processing"
        agtools.docs[att.removeprefix("att-")]["status"] = "completed"
        item = _listing(await client.get("/api/v1/conversations/conv-u21/attachments", headers=_headers()))[att]
        assert item["parse_status"] == "completed" and item["readable"] is True
        text = await client.get(f"/api/v1/conversations/conv-u21/attachments/{att}/text", headers=_headers())
        assert text.status_code == 200 and text.json()["text"] == "attachment body"


@pytest.mark.asyncio
async def test_read_before_parse_is_index_not_ready_not_gone(agtools):
    async with await _client() as client:
        await _bind(client)
        att = (await _upload(client)).json()["document_id"]
        response = await client.get(f"/api/v1/conversations/conv-u21/attachments/{att}/text", headers=_headers())
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "index_not_ready" and response.json()["detail"]["retryable"] is True
        agtools.docs[att.removeprefix("att-")]["status"] = "failed"
        failed = await client.get(f"/api/v1/conversations/conv-u21/attachments/{att}/text", headers=_headers())
        assert failed.status_code == 502 and failed.json()["detail"]["retryable"] is False


@pytest.mark.asyncio
async def test_detach_blocks_reads_and_reactivation_restores_them(agtools):
    async with await _client() as client:
        await _bind(client)
        att = (await _upload(client)).json()["document_id"]
        agtools.docs[att.removeprefix("att-")]["status"] = "completed"
        detached = await client.patch(f"/api/v1/conversations/conv-u21/attachments/{att}", headers=_headers(),
                                      json={"lifecycle": "detached"})
        assert detached.status_code == 200 and detached.json()["attachment"]["lifecycle"] == "detached"
        blocked = await client.get(f"/api/v1/conversations/conv-u21/attachments/{att}/text", headers=_headers())
        assert blocked.status_code == 409
        assert blocked.json()["detail"]["code"] == "stale_reference"
        assert blocked.json()["detail"]["context"]["reason"] == "attachment_detached"
        # the management list still shows it
        assert _listing(await client.get("/api/v1/conversations/conv-u21/attachments", headers=_headers()))[att]["lifecycle"] == "detached"
        back = await client.patch(f"/api/v1/conversations/conv-u21/attachments/{att}", headers=_headers(),
                                  json={"lifecycle": "active"})
        assert back.status_code == 200
        assert (await client.get(f"/api/v1/conversations/conv-u21/attachments/{att}/text", headers=_headers())).status_code == 200


@pytest.mark.asyncio
async def test_delete_revokes_then_records_verified_physical_delete(agtools):
    async with await _client() as client:
        await _bind(client)
        att = (await _upload(client)).json()["document_id"]
        agtools.docs[att.removeprefix("att-")]["status"] = "completed"
        deleted = await client.delete(f"/api/v1/conversations/conv-u21/attachments/{att}", headers=_headers())
        assert deleted.status_code == 200, deleted.text
        row = deleted.json()["attachment"]
        assert row["lifecycle"] == "deleted" and row["physical_delete"] == "completed"
        assert row["physical_delete_detail"]["verification"]["complete"] is True
        assert agtools.docs[att.removeprefix("att-")]["deleted"] is True
        read = await client.get(f"/api/v1/conversations/conv-u21/attachments/{att}/text", headers=_headers())
        assert read.status_code == 409 and read.json()["detail"]["context"]["reason"] == "attachment_deleted"
        # gone from the default list, kept as a tombstone for audit
        assert att not in _listing(await client.get("/api/v1/conversations/conv-u21/attachments", headers=_headers()))
        assert att in _listing(await client.get("/api/v1/conversations/conv-u21/attachments?include_deleted=true", headers=_headers()))
        # a deleted attachment can never be reactivated
        again = await client.patch(f"/api/v1/conversations/conv-u21/attachments/{att}", headers=_headers(),
                                   json={"lifecycle": "active"})
        assert again.status_code == 409 and again.json()["detail"]["context"]["reason"] == "attachment_deleted"
        # repeating DELETE is idempotent
        repeat = await client.delete(f"/api/v1/conversations/conv-u21/attachments/{att}", headers=_headers())
        assert repeat.status_code == 200 and repeat.json()["attachment"]["physical_delete"] == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,expected", [("pending", "pending"), ("fail", "failed"), ("busy", "failed")])
async def test_unverified_delete_stays_retryable_and_retry_completes(agtools, mode, expected):
    async with await _client() as client:
        await _bind(client)
        att = (await _upload(client)).json()["document_id"]
        agtools.delete_mode = mode
        first = await client.delete(f"/api/v1/conversations/conv-u21/attachments/{att}", headers=_headers())
        assert first.status_code == 202 and first.json()["retryable"] is True
        assert first.json()["attachment"]["lifecycle"] == "deleted"  # revoked immediately
        assert first.json()["attachment"]["physical_delete"] == expected
        agtools.delete_mode = "ok"
        retry = await client.delete(f"/api/v1/conversations/conv-u21/attachments/{att}", headers=_headers())
        assert retry.status_code == 200 and retry.json()["attachment"]["physical_delete"] == "completed"


@pytest.mark.asyncio
async def test_upload_failures_use_the_error_contract_and_leave_traceable_rows(agtools):
    async with await _client() as client:
        await _bind(client)
        agtools.upload_mode = "reject"
        rejected = await _upload(client, name="bad.pdf")
        # U2.4 (§7.3): an AGTools 400 refusal is invalid_request (415 stays unsupported_media_type).
        assert rejected.status_code == 400 and rejected.json()["detail"]["code"] == "invalid_request"
        assert rejected.json()["detail"]["context"] == {"reason": "upstream_rejected", "upstream_status": 400}
        assert rejected.json()["detail"]["retryable"] is False
        agtools.upload_mode = "busy"
        busy = await _upload(client, name="busy.pdf")
        assert busy.status_code == 502 and busy.json()["detail"]["retryable"] is True
        assert busy.json()["detail"]["context"] == {"reason": "upstream_busy", "retry_after": 7}
        agtools.upload_mode = "down"
        down = await _upload(client, name="down.pdf")
        assert down.status_code == 502 and down.json()["detail"]["context"]["reason"] == "parser_unavailable"
        rows = (await client.get("/api/v1/conversations/conv-u21/attachments", headers=_headers())).json()["attachments"]
        states = sorted((row["display_name"], row["upload_state"], row["orphan_untracked"]) for row in rows)
        assert states == [("bad.pdf", "rejected", False), ("busy.pdf", "rejected", False),
                          ("down.pdf", "interrupted", True)]


@pytest.mark.asyncio
async def test_attachment_above_the_global_2mib_body_limit_is_accepted(agtools):
    """The global JSON body limit (2 MiB default) must not cap the 20 MiB attachment contract."""
    assert settings.MAX_REQUEST_BODY_BYTES < 5 * 1024 * 1024
    async with await _client() as client:
        await _bind(client)
        response = await _upload(client, data=b"%PDF" + b"1" * (5 * 1024 * 1024))
        assert response.status_code == 202, response.text[:200]
        assert response.json()["attachment"]["size_bytes"] == 5 * 1024 * 1024 + 4


@pytest.mark.asyncio
async def test_oversized_body_is_refused_while_streaming(agtools):
    from app.api import conversations

    async with await _client() as client:
        await _bind(client)
        big = b"%PDF" + b"0" * (conversations.MAX_ATTACHMENT_BYTES + 1)
        response = await _upload(client, data=big)
        assert response.status_code == 413
        assert not [call for call in agtools.calls if call[0] == "POST"]


@pytest.mark.asyncio
async def test_list_never_fails_an_upload_in_progress_but_reports_a_dead_one(agtools):
    from app.core import attachment_registry as reg
    from app.core.auth import ExecutionScope

    async with await _client() as client:
        await _bind(client)
        scope = ExecutionScope("u21-tenant", "u21-owner", SERVICE, "user", True, "trusted_proxy")
        store = reg.registry()
        live = store.begin_upload(scope, "conv-u21", display_name="live.pdf", size_bytes=1, detected_type="application/pdf", sha256="")
        dead = store.begin_upload(scope, "conv-u21", display_name="dead.pdf", size_bytes=1, detected_type="application/pdf", sha256="")
        with store._connect() as conn:
            conn.execute("UPDATE session_attachment SET boot_id='earlier-process' WHERE row_id=?", (dead,))
        rows = {row["display_name"]: row for row in
                (await client.get("/api/v1/conversations/conv-u21/attachments", headers=_headers())).json()["attachments"]}
        assert rows["live.pdf"]["upload_state"] == "uploading" and rows["live.pdf"]["orphan_untracked"] is False
        assert rows["dead.pdf"]["upload_state"] == "interrupted" and rows["dead.pdf"]["orphan_untracked"] is True
        assert live != dead


@pytest.mark.asyncio
async def test_legacy_upload_is_adopted_once_and_a_tombstone_blocks_readoption(agtools):
    async with await _client() as client:
        await _bind(client)
        # a pre-registry upload: AGTools has it under this conversation's derived tenant, no row
        att = (await _upload(client)).json()["document_id"]
        from app.core.attachment_registry import registry

        with registry()._connect() as conn:
            conn.execute("DELETE FROM session_attachment")
        agtools.docs[att.removeprefix("att-")]["status"] = "completed"
        for _ in range(2):
            assert (await client.get(f"/api/v1/conversations/conv-u21/attachments/{att}/text", headers=_headers())).status_code == 200
        with registry()._connect() as conn:
            assert conn.execute("SELECT COUNT(*) FROM session_attachment WHERE attachment_id=?", (att,)).fetchone()[0] == 1
            assert conn.execute("SELECT origin FROM session_attachment").fetchone()[0] == "legacy"
        assert (await client.delete(f"/api/v1/conversations/conv-u21/attachments/{att}", headers=_headers())).status_code == 200
        # even if AGTools still had the document, the tombstone wins
        agtools.docs[att.removeprefix("att-")]["deleted"] = False
        read = await client.get(f"/api/v1/conversations/conv-u21/attachments/{att}/text", headers=_headers())
        assert read.status_code == 409
        with registry()._connect() as conn:
            assert conn.execute("SELECT COUNT(*) FROM session_attachment WHERE attachment_id=?", (att,)).fetchone()[0] == 1


@pytest.mark.asyncio
async def test_other_scope_cannot_see_adopt_or_delete(agtools):
    async with await _client() as client:
        await _bind(client)
        att = (await _upload(client)).json()["document_id"]
        other = _headers(owner="someone-else")
        await _bind(client, headers=other)
        assert (await client.get("/api/v1/conversations/conv-u21/attachments", headers=other)).json()["attachments"] == []
        for response in (
            await client.get(f"/api/v1/conversations/conv-u21/attachments/{att}/status", headers=other),
            await client.delete(f"/api/v1/conversations/conv-u21/attachments/{att}", headers=other),
            await client.patch(f"/api/v1/conversations/conv-u21/attachments/{att}", headers=other, json={"lifecycle": "detached"}),
        ):
            assert response.status_code == 404 and response.json()["detail"]["code"] == "file_not_found"
        assert agtools.docs[att.removeprefix("att-")]["deleted"] is False


@pytest.mark.asyncio
async def test_run_admission_refuses_revoked_attachments(agtools):
    async with await _client() as client:
        await _bind(client)
        att = (await _upload(client)).json()["document_id"]
        await client.patch(f"/api/v1/conversations/conv-u21/attachments/{att}", headers=_headers(),
                           json={"lifecycle": "detached"})
        response = await client.post("/api/v1/agent/runs", headers=_headers(), json={
            "message": "summarise", "conversation_id": "conv-u21", "bind_workspace": True,
            "source_refs": [{"id": att, "kind": "session_attachment"}],
        })
        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        assert detail["code"] == "stale_reference" and detail["context"]["attachments"] == {att: "attachment_detached"}


def test_provider_search_and_read_honour_the_registry(monkeypatch, tmp_path):
    from app.core.attachment_registry import AttachmentRegistry
    from app.core import attachment_registry as reg
    from app.core.auth import ExecutionScope
    from app.knowledge import providers
    from app.knowledge.contracts import KnowledgeError

    store = AttachmentRegistry(tmp_path / "r.sqlite3")
    monkeypatch.setattr(reg, "registry", lambda: store)
    scope = ExecutionScope("t", "o", SERVICE, "user", True, "trusted_proxy")
    row = store.begin_upload(scope, "c1", display_name="a", size_bytes=1, detected_type="", sha256="")
    store.finish_upload(row, upstream_document_id="docA", parse_status="completed")
    row = store.begin_upload(scope, "c1", display_name="b", size_bytes=1, detected_type="", sha256="")
    store.finish_upload(row, upstream_document_id="docB", parse_status="completed")
    store.set_lifecycle(scope, "c1", "att-docB", "detached")
    assert store.readable_ids(scope, "c1", ["att-docA", "att-docB", "att-legacy"]) == {"att-docB": "attachment_detached"}
    provider = providers.SessionAttachmentProvider.__new__(providers.SessionAttachmentProvider)
    with pytest.raises(KnowledgeError):
        provider.read_for_conversation(scope, "c1", SimpleNamespace(document_id="docB"))


@pytest.mark.asyncio
async def test_exact_attachment_original_remains_scoped_and_version_checked(agtools):
    import hashlib

    original = b"%PDF-1.7\r\n\x00\xff exact"
    digest = hashlib.sha256(original).hexdigest()
    async with await _client() as client:
        await _bind(client)
        uploaded = await _upload(client, data=original)
        assert uploaded.status_code == 202, uploaded.text
        att = uploaded.json()["document_id"]
        url = f"/api/v1/conversations/conv-u21/attachments/{att}/original"
        # Only the mock AGTools wire is replaced. The existing on-disk registry and HTTP admission remain real.
        previous = agtools.handler

        def response(request):
            if request.url.path.endswith("/original"):
                return httpx.Response(200, content=original, headers={
                    "X-Content-SHA256": digest, "X-Document-Revision": "1",
                })
            return previous(request)

        # MockTransport holds its handler at construction; change the server's original handler seam.
        from app import adapters
        adapter = adapters.document.AGToolsHttpAdapter
        previous_read = adapter.read_attachment

        async def read(self, attachment_id, view):
            if view == "original":
                return response(httpx.Request("GET", "http://agtools.test/original"))
            return await previous_read(self, attachment_id, view)

        from unittest.mock import patch

        with patch.object(adapter, "read_attachment", read):
            restored = await client.get(url, headers=_headers(), params={"sha256": digest, "revision": 1})
            assert restored.status_code == 200, restored.text
            assert restored.content == original
            assert restored.headers["cache-control"] == "no-store"
            assert (await client.get(url, headers=_headers(), params={"revision": 2})).status_code == 409
            assert (await client.get(url, headers=_headers(), params={"sha256": "0" * 64})).status_code == 409
            assert (await client.get(url, headers=_headers(owner="other"))).status_code == 404
            revoked = await client.patch(url.removesuffix("/original"), headers=_headers(),
                                         json={"lifecycle": "detached"})
            assert revoked.status_code == 200
            assert (await client.get(url, headers=_headers())).status_code == 409
