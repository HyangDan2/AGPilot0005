"""Workflow guidance and effects preserve current authorization and tool dispatch."""
import pytest

from app.api import workflows_library
from app.core.auth import ExecutionScope
from app.library.workflows import WorkflowInputError
from app.workflow.ledger import ExecutionLedger, current_operation_id
from app.workflow.omni_tools import OmniToolError, OmniToolRuntime
from app.workflow.registry import UnifiedToolRegistry, UnifiedToolSpec
from app.workflow.safety import ExecutionContext


def spec(name, effect="none"):
    return UnifiedToolSpec(
        name=name, namespace="fixture", capability=f"fixture.{name}",
        permission="write" if effect != "none" else "read", side_effect=effect,
        input_schema={"type": "object", "properties": {"path": {"type": "string"}}},
    )


def test_guide_validates_current_contract_hash(monkeypatch):
    registry = UnifiedToolRegistry()
    read = spec("read")
    registry.register(read, handler=lambda path: {"path": path})
    runtime = OmniToolRuntime(registry=registry)
    definition = {
        "inputs": [{"name": "path", "type": "string"}], "steps": [{"capability": "fixture.read"}],
        "tool_revisions": {"fixture.read": read.revision_digest()},
    }
    monkeypatch.setattr(workflows_library, "_find", lambda *_: {
        "checksum": "digest", "validation": {"errors": [], "capabilities": ["fixture.read"]},
        "definition": definition,
    })
    selection = {"definition_id": "sample", "source": "project", "expected_content_hash": "digest",
                 "inputs": {"path": "notes.txt"}}
    scope = ExecutionScope("tenant", "owner", "test", "user", True, "trusted_proxy")
    guidance, reference, _ = workflows_library.workflow_guidance(selection, "test", scope, runtime=runtime)
    assert '"path": "notes.txt"' in guidance
    assert reference["checksum"] == "digest"
    assert runtime.dispatched_calls == []
    definition["tool_revisions"]["fixture.read"] = "obsolete"
    with pytest.raises(WorkflowInputError, match="workflow_tool_revision_conflict"):
        workflows_library.workflow_guidance(selection, "test", scope, runtime=runtime)


@pytest.mark.asyncio
async def test_same_arguments_can_be_distinct_but_unknown_effect_blocks_reissue():
    from app.runtime.delegation import Budget

    observed = []
    registry = UnifiedToolRegistry()

    async def append(path):
        observed.append(path)
        if path == "unconfirmed.txt":
            raise TimeoutError()
        return {"ok": True}

    registry.register(spec("append", "write"), handler=append)
    runtime = OmniToolRuntime(
        registry=registry, execution_ledger=ExecutionLedger(), execution_id="root", side_effects_require_approval=False,
        context=ExecutionContext(tenant_id="tenant", owner_id="owner", workspace_id="ws"),
    )
    runtime.delegation_budget = Budget(3, 8, 1000)

    async def execute(operation, path):
        token = current_operation_id.set(operation)
        try:
            return await runtime.execute("fixture.append", {"path": path})
        finally:
            current_operation_id.reset(token)

    await execute("one", "normal.txt")
    await execute("one", "normal.txt")
    await execute("two", "normal.txt")
    with pytest.raises(OmniToolError, match="outcome"):
        await execute("three", "unconfirmed.txt")
    with pytest.raises(OmniToolError) as unknown:
        await execute("four", "unconfirmed.txt")
    assert unknown.value.code == "side_effect_outcome_unconfirmed"
    assert observed == ["normal.txt", "normal.txt", "unconfirmed.txt"]
    records = runtime.execution_ledger.records(run_id="root")
    assert sorted(record.effect_status for record in records) == ["CONFIRMED", "CONFIRMED", "UNKNOWN"]
    assert all(record.effect.tenant_id == "tenant" and record.effect.workspace_id == "ws" for record in records)


def test_existing_effect_store_preserved_with_new_records(tmp_path):
    import sqlite3

    from app.workflow.ledger import EffectIdentity

    path = tmp_path / "ledger.db"
    baseline = ExecutionLedger(path, backend="sqlite")
    baseline.claim("old", "step", idempotency_key="old:step")
    baseline.succeed("old", "step", {"value": 17}, idempotency_key="old:step")
    baseline.close()
    with sqlite3.connect(path) as db:
        snapshot = db.execute("SELECT payload FROM workflow_step_ledger WHERE run_id='old'").fetchone()[0]
    effect = EffectIdentity(root_run_id="new", logical_operation_id="one", tenant_id="tenant",
                            workspace_id="room", tool="fixture.write", revision="revision", arguments_digest="digest")
    for _ in range(2):
        ledger = ExecutionLedger(path, backend="sqlite")
        assert ledger.lookup("old", "step", idempotency_key="old:step").result == {"value": 17}
        ledger.claim("new", "one", idempotency_key="new:one", effect=effect)
        ledger.mark_uncertain("new", "one", "interrupted", idempotency_key="new:one")
        assert ledger.lookup("new", "one", idempotency_key="new:one").effect_status == "UNKNOWN"
        ledger.close()
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT payload FROM workflow_step_ledger WHERE run_id='old'").fetchone()[0] == snapshot
        assert db.execute("SELECT COUNT(*) FROM workflow_step_ledger").fetchone()[0] == 2
