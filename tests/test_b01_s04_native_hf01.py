"""WO-B01-S04-NATIVE-HF01: AGCore Regression Tests (UAT-001, 004, 006, 011, 013)."""
from __future__ import annotations

from types import MappingProxyType

from app.gateway.client import _ThinkTagStreamSplitter, _is_loopback_url
from app.runtime.policy.ag_policy import PolicyProposal, StateView
from app.runtime.policy.constraints import ActionType, ConstraintSpec
from app.runtime.policy.validator import ActionValidator, RejectionCategory
from app.workspace.tools import WorkspaceToolAdapter


def test_loopback_url_detection_for_proxy_bypass():
    assert _is_loopback_url("http://127.0.0.1:8767") is True
    assert _is_loopback_url("http://localhost:8767") is True
    assert _is_loopback_url("http://[::1]:8767") is True
    assert _is_loopback_url("https://api.openai.com/v1") is False


def test_think_tag_stream_splitter_prevents_reasoning_leakage():
    splitter = _ThinkTagStreamSplitter()
    chunks = ["<th", "ink>internal ", "monologue</th", "ink>Visible ", "answer."]
    vis_all, reas_all = [], []
    for ch in chunks:
        v, r = splitter.feed(ch)
        vis_all.append(v)
        reas_all.append(r)
    v, r = splitter.flush()
    vis_all.append(v)
    reas_all.append(r)
    assert "".join(vis_all) == "Visible answer."
    assert "".join(reas_all) == "internal monologue"

    # Unclosed <think> block must never leak into visible content on flush
    splitter2 = _ThinkTagStreamSplitter()
    v1, r1 = splitter2.feed("<think>truncated reasoning without closing tag")
    v2, r2 = splitter2.flush()
    assert (v1 + v2) == ""
    assert "truncated reasoning" in (r1 + r2)


def test_validator_winds_down_call_tools_to_safe_respond_before_timeout():
    validator = ActionValidator()
    constraints = ConstraintSpec(
        service_id="hdai-desktop",
        owner_id="local-user",
        authenticated=True,
        max_steps=20,
        max_tool_calls=16,
        time_budget_seconds=180.0,
        max_fallback_depth=2,
        allowed_tools=frozenset({"workspace_read_file"}),
    )
    state_view = StateView(
        run_id="run-hf01-1",
        service_id="hdai-desktop",
        step_count=5,
        tool_call_count=4,
        estimated_context_tokens=1000,
        elapsed_seconds=165.0,
        remaining_time_budget_seconds=15.0,  # inside wind-down reserve (<= 25s)
        fallback_count=0,
        has_pending_tool_calls=True,
    )
    proposal = PolicyProposal(
        decision_type="tool_execution",
        chosen_action=ActionType.CALL_TOOLS.value,
        proposed_parameters=MappingProxyType({"tool_names": ("workspace_read_file",)}),
    )
    decision = validator.validate(proposal, state_view, constraints)
    assert decision.accepted is False
    assert decision.reason_code == RejectionCategory.TIMEOUT_EXCEEDED.value
    assert decision.fallback_action is not None
    assert decision.fallback_action.action == ActionType.SAFE_RESPOND.value
    assert decision.fallback_action.parameters.get("terminal_status") == "partial"
    assert decision.fallback_action.parameters.get("reasoning_effort") == "off"


def test_validator_allows_bounded_safe_respond_on_step_budget_with_evidence():
    validator = ActionValidator()
    constraints = ConstraintSpec(
        service_id="hdai-desktop",
        owner_id="local-user",
        authenticated=True,
        max_steps=10,
        max_tool_calls=16,
        time_budget_seconds=180.0,
        max_fallback_depth=2,
    )
    state_view = StateView(
        run_id="run-hf01-2",
        service_id="hdai-desktop",
        step_count=10,
        tool_call_count=3,
        estimated_context_tokens=1000,
        elapsed_seconds=90.0,
        remaining_time_budget_seconds=90.0,
        fallback_count=0,
        has_pending_tool_calls=False,
    )
    proposal = PolicyProposal(
        decision_type="model_invocation",
        chosen_action=ActionType.CALL_MODEL.value,
        proposed_parameters=MappingProxyType({}),
    )
    decision = validator.validate(proposal, state_view, constraints)
    assert decision.accepted is False
    assert decision.fallback_action is not None
    assert decision.fallback_action.action == ActionType.SAFE_RESPOND.value
    fb_decision = validator.validate_fallback(decision.fallback_action, state_view, constraints)
    assert fb_decision.accepted is True


def test_workspace_normalize_paths_handles_root_windows_and_dots():
    class _FakeStore:
        def get_workspace(self, ws_id):
            return {"root_path": "C:\\Users\\demo\\Projects"}

    class _FakeManager:
        store = _FakeStore()

    provider = object.__new__(WorkspaceToolAdapter)
    provider.manager = _FakeManager()

    # Root paths map to "" (not "." which validate_relative_path rejects)
    for raw in ("/", ".", "C:\\Users\\demo\\Projects", "C:/Users/demo/Projects/"):
        args, _ = provider._normalize_paths({"workspace_id": "ws1", "path": raw}, None)
        assert args["path"] == "", f"expected empty root for {raw!r}, got {args['path']!r}"

    # Windows backslash, leading ./, trailing /, and workspace prefix
    for raw in ("./reports/out.md", "/reports/out.md", "reports\\out.md", "C:\\Users\\demo\\Projects\\reports\\out.md"):
        args, _ = provider._normalize_paths({"workspace_id": "ws1", "path": raw}, None)
        assert args["path"] == "reports/out.md", f"unexpected norm for {raw!r}: {args['path']!r}"

    # Foreign Windows drive path is NOT stripped (left for validate_relative_path to reject fail-closed)
    args, _ = provider._normalize_paths({"workspace_id": "ws1", "path": "D:\\outside\\secret.txt"}, None)
    assert args["path"] == "D:\\outside\\secret.txt"
