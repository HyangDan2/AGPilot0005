"""WO-R35-FIX002-A — Thin Facade & Harness Prompt Assembly.

All execution authority lives in ``app/workflow/omni_tools.py::OmniToolRuntime`` (A-06),
all artifact/delivery verification lives in ``app/runtime/delivery_gate.py`` (A-05),
all dynamic discovery lives in ``app/tools/dynamic_discovery.py`` (A-02 / A-03),
and all runtime orchestration lives in ``app/runtime/runner.py::AgentRunner``
(``create_run -> start_run -> _run_loop``, A-01 / A-04).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from app.gateway.client import AIGatewayClient
from app.runtime.delivery_gate import DeliveryVerdict, verify_actual_delivery
from app.schemas.agent import ToolExecutionTrace
from app.workflow.hooks import HookRegistry
from app.workflow.ledger import ExecutionLedger
from app.workflow.omni_tools import ApprovalPause, OmniToolRuntime
from app.workflow.safety import ApprovalAuthority, ExecutionContext

__all__ = [
    "ApprovalPause",
    "DeliveryVerdict",
    "AutonomousRunResult",
    "build_harness_system_prompt",
    "verify_actual_delivery",
    "run_autonomous_agent",
    "OmniToolRuntime",
]


def build_harness_system_prompt(
    *,
    workspace_id: Optional[str] = None,
    skills: Optional[Sequence[Mapping[str, Any]]] = None,
    rules_effective: Optional[Mapping[str, Any]] = None,
    memory_snippets: Optional[Sequence[str]] = None,
    tool_contracts: Optional[Sequence[str]] = None,
    extra_instructions: Optional[str] = None,
) -> str:
    """Compose the model-agnostic Autonomous Agent system prompt (zero hardcoded tool catalogue)."""
    sections: List[str] = [
        "You are an autonomous HDAI agent executing user goals with verified tool observations.",
        "Core operating rules:",
        "1. Understand the user's intent, required outputs, and explicit prohibitions BEFORE calling any tool.",
        "2. NEVER call a tool the user explicitly forbade (e.g. if the user says not to write files or not to make slides, do not call write/deck tools).",
        "3. Always inspect/read/search source data first before summarizing or writing derived artifacts. Quote exact retrieved values/snippets when requested.",
        "4. If a search returns 0 hits or no matching evidence, do NOT fabricate information and do NOT claim task completion; clearly report insufficient evidence.",
        "5. Interpret tool errors autonomously: if a read-only tool returns a retryable transient error (e.g. transient_backend), retry the same call once; if a tool returns an unavailable/template error and an allowed fallback tool can satisfy the user's fallback instruction, invoke that fallback tool. Never blindly retry ambiguous write/side-effect failures.",
        "6. When finished, provide a concise, grounded final answer containing the actual observed facts, numbers, or saved artifact paths.",
        "7. When the user explicitly requests creating a deliverable file in natural language (e.g. a report, spreadsheet, or slide deck), you may declare the required deliverable in structured JSON as `<delivery_contract>{\"required_artifacts\":[{\"path\":\"...\",\"format\":\"...\"}]}</delivery_contract>` and must actually create and verify it; for general Q&A or read-only queries, do NOT create unnecessary files.",
    ]
    if workspace_id:
        sections.append(f"Active workspace_id: `{workspace_id}`. Always pass this exact workspace_id when a tool requires it.")
    if skills:
        skill_lines = ["Available Skills (lazy-loaded via skill.load on demand):"]
        for sk in skills:
            caps = ", ".join(sk.get("allowed_capabilities") or ())
            skill_lines.append(f"- {sk.get('name')}: {sk.get('description', '')}" + (f" [capabilities: {caps}]" if caps else ""))
        sections.append("\n".join(skill_lines))
    if tool_contracts:
        sections.append("Tool output & error contracts:\n" + "\n".join(f"- {c}" for c in tool_contracts))
    if rules_effective:
        denied = rules_effective.get("tools.deny") or rules_effective.get("deny_tools") or []
        if denied:
            sections.append(f"Policy-denied tools (enforced by system): {', '.join(str(x) for x in denied)}")
    if memory_snippets:
        mem_lines = ["Relevant persistent memory:"] + [f"- {m}" for m in memory_snippets if m]
        sections.append("\n".join(mem_lines))
    if extra_instructions:
        sections.append(extra_instructions.strip())
    return "\n\n".join(sections)


@dataclass
class AutonomousRunResult:
    run_id: str
    status: str
    partial: bool
    outcome: Optional[str]
    final_answer: Optional[str]
    traces: List[ToolExecutionTrace]
    verified_artifacts: List[Dict[str, Any]]
    pending_approval: Optional[ApprovalPause]
    hook_events: List[str]
    step_count: int
    tool_call_count: int
    elapsed_ms: float
    usage: Dict[str, int] = field(default_factory=dict)
    context_report: Dict[str, Any] = field(default_factory=dict)
    error: Optional[Dict[str, Any]] = None


async def run_autonomous_agent(
    *,
    query: str,
    context: ExecutionContext,
    allowed_capabilities: Sequence[str],
    client: AIGatewayClient,
    authenticated: bool = False,
    check_live_tool_policy: bool = True,
    require_provider_contract: bool = True,
    caller_permission: str = "write",
    office: Any = None,
    mcp: Any = None,
    unified_registry: Any = None,
    skills: Optional[Sequence[Mapping[str, Any]]] = None,
    rules_effective: Optional[Mapping[str, Any]] = None,
    hooks: Optional[HookRegistry] = None,
    execution_ledger: Optional[ExecutionLedger] = None,
    approval_authority: Optional[ApprovalAuthority] = None,
    approval_required_tools: Sequence[str] = (),
    approval_tokens: Optional[Mapping[str, Any]] = None,
    memory_snippets: Optional[Sequence[str]] = None,
    max_steps: int = 8,
    max_tool_calls: int = 8,
    context_budget_tokens: Optional[int] = None,
    reasoning_effort: str = "off",
    run_id: Optional[str] = None,
    is_cancelled: Optional[Callable[[], bool]] = None,
    backing_store: Any = None,
    required_artifacts: Optional[Sequence[Mapping[str, Any]]] = None,
) -> AutonomousRunResult:
    """Thin facade delegating directly to AgentRunner (create_run -> start_run -> _run_loop)."""
    from app.runtime.runner import runner

    return await runner.run_autonomous(
        query=query,
        context=context,
        allowed_capabilities=allowed_capabilities,
        client=client,
        authenticated=authenticated,
        check_live_tool_policy=check_live_tool_policy,
        require_provider_contract=require_provider_contract,
        caller_permission=caller_permission,
        office=office,
        mcp=mcp,
        unified_registry=unified_registry,
        skills=skills,
        rules_effective=rules_effective,
        hooks=hooks,
        execution_ledger=execution_ledger,
        approval_authority=approval_authority,
        approval_required_tools=approval_required_tools,
        approval_tokens=approval_tokens,
        memory_snippets=memory_snippets,
        max_steps=max_steps,
        max_tool_calls=max_tool_calls,
        context_budget_tokens=context_budget_tokens,
        reasoning_effort=reasoning_effort,
        run_id=run_id,
        is_cancelled=is_cancelled,
        backing_store=backing_store,
        required_artifacts=required_artifacts,
    )
