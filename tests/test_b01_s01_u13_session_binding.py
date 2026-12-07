"""WO-B01-S01 U1.3 — Session-Workspace Binding, Composite Scope Isolation, NULL Binding & Scope Forgery Blocking."""
from __future__ import annotations

from pathlib import Path

import pytest

from app.config import settings
from app.core.auth import ExecutionScope
from app.workspace import binding as ws_binding
from app.workspace.binding import (
    ConversationWorkspaceError,
    bind_conversation_workspace,
    find_conversation_workspace,
)
from app.workspace.config import WorkspaceSettings
from app.workspace.runtime import WorkspaceRuntime


def _scope(
    tenant: str = "t-a",
    owner: str = "alice",
    service: str = "hd2ai-beta",
    *,
    authenticated: bool = True,
) -> ExecutionScope:
    return ExecutionScope(
        authenticated=authenticated,
        auth_source="verified_test",
        tenant_id=tenant,
        owner_id=owner,
        service_id=service,
        role="user",
    )


def _setup_runtime(tmp_path: Path, monkeypatch) -> WorkspaceRuntime:
    monkeypatch.setattr(settings, "WORKSPACE_ENABLED", True)
    monkeypatch.setattr(settings, "WORKSPACE_ALLOWED_SERVICES", "hd2ai-beta,hdai-desktop")
    rt = WorkspaceRuntime.build(WorkspaceSettings(db_path=tmp_path / "ws.db", storage_root=tmp_path / "blobs"))
    monkeypatch.setattr(ws_binding, "get_runtime", lambda: rt)
    return rt


def test_u13_normal_session_null_binding_and_immutability(tmp_path: Path, monkeypatch):
    rt = _setup_runtime(tmp_path, monkeypatch)
    alice = _scope()
    ws = rt.manager.create_workspace(alice, "Alice WS")

    # 1. Normal session binds NULL workspace_id cleanly
    null_bind = bind_conversation_workspace(alice, "conv-normal-1", None)
    assert null_bind.workspace_id is None
    assert find_conversation_workspace(alice, "conv-normal-1") == null_bind

    # 2. Attempting to silently rebind a NULL session to a workspace raises 409 conflict
    with pytest.raises(ConversationWorkspaceError) as exc:
        bind_conversation_workspace(alice, "conv-normal-1", ws.workspace_id)
    assert exc.value.status == 409 and exc.value.code == "conversation_workspace_conflict"

    # 3. Workspace session binds workspace_id, idempotent on same workspace_id, 409 on unbind/rebind
    ws_bind = bind_conversation_workspace(alice, "conv-ws-1", ws.workspace_id)
    assert ws_bind.workspace_id == ws.workspace_id
    assert bind_conversation_workspace(alice, "conv-ws-1", ws.workspace_id) == ws_bind

    with pytest.raises(ConversationWorkspaceError) as exc_unbind:
        bind_conversation_workspace(alice, "conv-ws-1", None)
    assert exc_unbind.value.status == 409


def test_u13_scope_forgery_and_cross_tenant_binding_blocked(tmp_path: Path, monkeypatch):
    rt = _setup_runtime(tmp_path, monkeypatch)
    alice = _scope(tenant="t-a", owner="alice", service="hd2ai-beta")
    bob_other_tenant = _scope(tenant="t-b", owner="bob", service="hd2ai-beta")
    alice_other_svc = _scope(tenant="t-a", owner="alice", service="hdai-desktop")

    ws_alice = rt.manager.create_workspace(alice, "Alice Secret WS")

    # 1. Cross-tenant caller cannot bind Alice's workspace_id
    with pytest.raises(ConversationWorkspaceError) as exc_tenant:
        bind_conversation_workspace(bob_other_tenant, "conv-shared-id", ws_alice.workspace_id)
    assert exc_tenant.value.status in (403, 404)

    # 2. Cross-service caller cannot bind Alice's hd2ai-beta workspace_id
    with pytest.raises(ConversationWorkspaceError) as exc_svc:
        bind_conversation_workspace(alice_other_svc, "conv-shared-id", ws_alice.workspace_id)
    assert exc_svc.value.status in (403, 404)

    # 3. Same conversation_id is isolated by Composite Scope Key (tenant, owner, service)
    ws_bob = rt.manager.create_workspace(bob_other_tenant, "Bob WS")
    b_alice = bind_conversation_workspace(alice, "conv-same", ws_alice.workspace_id)
    b_bob = bind_conversation_workspace(bob_other_tenant, "conv-same", ws_bob.workspace_id)
    assert b_alice.workspace_id == ws_alice.workspace_id
    assert b_bob.workspace_id == ws_bob.workspace_id

    # 4. Unauthenticated or incomplete ExecutionScope (no arbitrary defaults) refused with 403
    for forged in (
        _scope(authenticated=False),
        _scope(tenant="", owner="alice", service="hd2ai-beta"),
        _scope(tenant="t-a", owner="", service="hd2ai-beta"),
        _scope(tenant="t-a", owner="alice", service=""),
    ):
        with pytest.raises(ConversationWorkspaceError) as exc_forged:
            bind_conversation_workspace(forged, "conv-forged", None)
        assert exc_forged.value.status == 403
