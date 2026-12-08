"""WO-B01-S01-HF02 FIX-03: canonical workspace tool namespace (offline contract, no provider calls).

``builtin.workspace_<op>`` became ``workspace.<op>`` (wire ``workspace_<op>``).  Source stays
``builtin``, the capability stays ``workspace_<op>``, handlers / permission / approval / evidence
are unchanged, and no alias or second registry exists.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.gateway.wire import ToolNameCodec, to_wire_name
from app.schemas.gateway import GatewayMessage, ToolCall, ToolDefinition
from app.workflow.authorization import RuleEnforcer
from app.workflow.omni_tools import _rule_names
from app.workspace.tools import READ_TOOLS, TOOL_MANIFEST, WORKSPACE_TOOL_NAMES

DESTRUCTIVE = {"workspace_delete_file"}


@pytest.fixture(scope="module")
def registry(tmp_path_factory):
    mp = pytest.MonkeyPatch()
    home = tmp_path_factory.mktemp("hf02-home")
    mp.setenv("HOME", str(home))
    mp.setenv("AGCORE_R3_LEDGER_BACKEND", "memory")
    mp.setenv("AGCORE_LIBRARY_ENABLED", "false")
    mp.setenv("AGCORE_CANVAS_TOOLS_ENABLED", "true")
    from app.workflow.omni import _SharedComponentHolder

    try:
        yield _SharedComponentHolder().registry
    finally:
        mp.undo()


def _workspace_specs(registry):
    return [spec for spec in registry.list_specs() if spec.capability.startswith("workspace_")]


def test_every_workspace_tool_is_canonical(registry):
    specs = _workspace_specs(registry)
    manifest = {entry["name"] for entry in TOOL_MANIFEST["tools"]}
    assert {spec.capability for spec in specs} == manifest
    assert set(WORKSPACE_TOOL_NAMES) <= manifest
    for spec in specs:
        op = spec.capability[len("workspace_"):]
        assert spec.qualified_name == f"workspace.{op}"
        assert spec.namespace == "workspace" and spec.name == op
        assert spec.source == "builtin"
        assert to_wire_name(spec.qualified_name) == spec.capability
        # Handler identity is unchanged: the Python handler keeps the capability name.
        assert registry._handlers[spec.qualified_name].__name__ == spec.capability
        assert spec.permission == ("read" if spec.capability in READ_TOOLS else "write")
        assert spec.approval_required is (spec.capability in DESTRUCTIVE)
        assert spec.requires_workspace_context is True
    assert registry.namespaces()["workspace"] == "builtin"


def test_no_legacy_names_and_no_duplicates(registry):
    names = [spec.qualified_name for spec in registry.list_specs()]
    assert not [n for n in names if n.startswith("builtin.workspace_")]
    assert "builtin" not in registry.namespaces()
    assert len(names) == len(set(names))
    capabilities = [spec.capability for spec in registry.list_specs()]
    assert len(capabilities) == len(set(capabilities))
    wires = [to_wire_name(n) for n in names]
    assert len(wires) == len(set(wires)), "wire-name collision"
    for spec in _workspace_specs(registry):
        assert registry.get(f"builtin.{spec.capability}") is None  # no alias entry


def test_evidence_contracts_kept(registry):
    with_evidence = {spec.capability for spec in _workspace_specs(registry) if spec.evidence}
    assert with_evidence == {"workspace_read_file", "workspace_retrieve", "workspace_search_text"}


def test_wire_round_trip(registry):
    definitions = [
        ToolDefinition(type="function", function={"name": spec.qualified_name, "description": "", "parameters": {}})
        for spec in registry.list_specs()
    ]
    codec = ToolNameCodec(definitions)
    wire = [item["function"]["name"] for item in codec.tools(definitions)]
    assert "workspace_read_file" in wire and "builtin_workspace_read_file" not in wire
    calls = [ToolCall(id=f"c{i}", function={"name": w, "arguments": "{}"}) for i, w in enumerate(wire)]
    decoded = [call.function.name for call in codec.decode_calls(calls)]
    assert decoded == [spec.qualified_name for spec in registry.list_specs()]
    # A pre-HF02 name left in a run's history is encoded as-is and never decodes to a live tool:
    # a model that repeats it gets ``tool_not_exposed`` (fail-closed), not another tool.
    legacy = GatewayMessage(role="tool", content="{}", tool_call_id="old", name="builtin.workspace_read_file")
    assert codec.messages([legacy])[0]["name"] == "builtin_workspace_read_file"
    stale = codec.decode_calls([ToolCall(id="x", function={"name": "builtin_workspace_read_file", "arguments": "{}"})])
    assert registry.get(stale[0].function.name) is None


def test_capability_rules_still_bind_renamed_tools(registry):
    spec = registry.get("workspace.delete_file")
    names = _rule_names(spec.qualified_name, spec)
    assert names == ("workspace.delete_file", "workspace_delete_file")
    with pytest.raises(Exception) as denied:
        RuleEnforcer({"tools.deny": ["workspace_delete_file"]}).check_tool(*names)
    assert getattr(denied.value, "code", "") == "rule_tool_denied"
    RuleEnforcer({"tools.allow": ["workspace_read_file", "workspace_delete_file"]}).check_tool(*names)
    assert RuleEnforcer({"tools.approval_required": ["workspace_delete_file"]}).needs_approval(*names)
    # Non-workspace builtins are matched exactly as before (capability == qualified name).
    echo = registry.get("system.echo")
    assert _rule_names(echo.qualified_name, echo) == ("system.echo",)


def test_enrichment_resolves_capability_to_qualified_name(registry, monkeypatch):
    from app.runtime import graph

    exposed = {spec.qualified_name for spec in registry.list_specs()}
    shared = SimpleNamespace(registry=registry, handles=lambda name: name in exposed)
    plan = [SimpleNamespace(tool_name="workspace_retrieve", arguments={"query": "q"}, reference_key="k1")]
    monkeypatch.setattr(graph, "plan_enrichment", lambda *a, **k: plan)
    monkeypatch.setattr(graph, "enrichment_query", lambda text: text)
    monkeypatch.setattr(graph, "_request_text", lambda state: "q")

    class _Tracker:
        @staticmethod
        def from_coverage(coverage):
            return SimpleNamespace(missing_references=lambda: [SimpleNamespace(document_key="d1")])

    monkeypatch.setattr(graph, "EvidenceTracker", _Tracker)
    monkeypatch.setattr(graph.settings, "EVIDENCE_ENRICHMENT_LIMIT", 2, raising=False)
    state = SimpleNamespace(
        evidence=SimpleNamespace(incomplete=True), enrichment_attempts=0, enrichment_attempted_keys=[],
        shared_runtime=shared, step_count=1,
    )
    calls, keys = graph._enrichment_tool_calls(state)
    assert [c.function.name for c in calls] == ["workspace.retrieve"] and keys == ["k1"]


def test_written_files_reads_canonical_names(monkeypatch):
    from app.runtime import langgraph_r1

    seen = []

    class _Manager:
        def get_file_metadata(self, workspace_id, file_id, scope):
            seen.append(file_id)
            return SimpleNamespace(
                relative_path="a.md", path="a.md", name="a.md", revision=1, file_id=file_id,
                mime_type="text/markdown", size_bytes=1, content_hash="h",
            )

    monkeypatch.setattr("app.workspace.runtime.get_runtime", lambda: SimpleNamespace(manager=_Manager()))
    st = SimpleNamespace(workspace_id="ws", execution_scope=object())
    msgs = [
        SimpleNamespace(role="tool", name="workspace.create_file", content=json.dumps({"file_id": "f1"}), tool_call_id="c1"),
        SimpleNamespace(role="tool", name="workspace.read_file", content=json.dumps({"file_id": "f2"}), tool_call_id="c2"),
    ]
    events = langgraph_r1._written_files(st, msgs)
    assert [e["tool_call_id"] for e in events] == ["c1"] and seen == ["f1"]
    assert events[0]["tool_name"] == "workspace_create_file"  # same event payload as pre-HF02
