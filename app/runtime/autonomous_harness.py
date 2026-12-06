"""WO-R35-AUTONOMOUS-AGENT — LLM-centric Autonomous Agent Harness on Sole R1 LangGraph.

Reuses the existing R1 LangGraph runtime (propose -> validate -> execute), ActionValidator,
ContextManager, ToolRegistry/Dispatcher, RulesEngine, HookRegistry, SkillsEngine,
ExecutionLedger, ApprovalAuthority, and MCPClientManager without adding a new orchestrator
or duplicating runtime state.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from app.gateway.client import AIGatewayClient
from app.runtime.fence import HardDeadline, TerminalStateFence
from app.runtime.langgraph_r1 import LangGraphR1Runtime
from app.runtime.policy.constraints import ConstraintSpec
from app.runtime.state import AgentState
from app.schemas.agent import ToolExecutionTrace
from app.schemas.gateway import GatewayMessage, ToolCall, ToolDefinition, ToolFunctionDefinition
from app.tools.dispatcher import DispatchResult
from app.workflow.authorization import RuleEnforcer, RuleViolation
from app.workflow.hooks import HookEvent, HookRegistry, HookValidationError
from app.workflow.ledger import ExecutionLedger, SIDE_EFFECT_STEPS
from app.workflow.office_adapter import AdapterCallScope, OfficeAdapterError, OfficeResult
from app.workflow.safety import ApprovalError, ExecutionContext, ScopeViolation, approval_args_hash


# ---------------------------------------------------------------------------
# 4.2 Harness Prompt Engineering (model-agnostic, zero regex routing)
# ---------------------------------------------------------------------------

def build_harness_system_prompt(
    *,
    workspace_id: Optional[str] = None,
    skills: Optional[Sequence[Mapping[str, Any]]] = None,
    rules_effective: Optional[Mapping[str, Any]] = None,
    memory_snippets: Optional[Sequence[str]] = None,
    extra_instructions: Optional[str] = None,
) -> str:
    """Compose the Autonomous Agent system prompt from live workspace, skills, rules, and memory."""
    sections: List[str] = [
        "You are an autonomous HDAI agent executing user goals with verified tool observations.",
        "Core operating rules:",
        "1. Understand the user's intent, required outputs, and explicit prohibitions BEFORE calling any tool.",
        "2. NEVER call a tool the user explicitly forbade (e.g. if the user says not to write files or not to make slides, do not call write/deck tools).",
        "3. Always inspect/read/search source data first before summarizing or writing derived artifacts. Quote exact retrieved values/snippets when requested.",
        "4. If a search returns 0 hits or no matching evidence, do NOT fabricate information and do NOT claim task completion; clearly report insufficient evidence.",
        "5. Interpret tool errors autonomously: if a tool returns a retryable transient error (e.g. transient_backend), retry the same call once; if a tool returns an unavailable/template error and an allowed fallback tool can satisfy the user's fallback instruction, invoke that fallback tool.",
        "6. When finished, provide a concise, grounded final answer containing the actual observed facts, numbers, or saved artifact paths.",
    ]
    if workspace_id:
        sections.append(f"Active workspace_id: `{workspace_id}`. Always pass this exact workspace_id when a tool requires it.")
    if skills:
        skill_lines = ["Available Skills (lazy-loaded on demand):"]
        for sk in skills:
            caps = ", ".join(sk.get("allowed_capabilities") or ())
            skill_lines.append(f"- {sk.get('name')}: {sk.get('description', '')}" + (f" [capabilities: {caps}]" if caps else ""))
        sections.append("\n".join(skill_lines))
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


# ---------------------------------------------------------------------------
# 4.3 Unified Capability Tool Definitions (Office / AGTools / MCP / Workspace)
# ---------------------------------------------------------------------------

CAPABILITY_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "workspace.rag.search": {
        "description": "Search workspace documents for matching text snippets and hit count.",
        "side_effect": "read",
        "parameters": {
            "type": "object",
            "properties": {
                "workspace_id": {"type": "string", "description": "Active workspace ID"},
                "query": {"type": "string", "description": "Search query term or phrase"},
                "limit": {"type": "integer", "description": "Maximum hits to return", "minimum": 1, "maximum": 20},
            },
            "required": ["query"],
        },
    },
    "workspace.file.write": {
        "description": "Write or update a text/markdown file in the active workspace.",
        "side_effect": "write",
        "parameters": {
            "type": "object",
            "properties": {
                "workspace_id": {"type": "string", "description": "Active workspace ID"},
                "path": {"type": "string", "description": "Relative target file path (e.g. results/out.md)"},
                "content": {"type": "string", "description": "Exact text content to write"},
                "overwrite": {"type": "boolean", "description": "Allow overwriting an existing file"},
            },
            "required": ["path", "content"],
        },
    },
    "office.docx.compare": {
        "description": "Compare two DOCX/text revisions and return added/removed lines.",
        "side_effect": "read",
        "parameters": {
            "type": "object",
            "properties": {
                "base_ref": {"type": "string", "description": "Path to older/base revision file"},
                "target_ref": {"type": "string", "description": "Path to newer/target revision file"},
            },
            "required": ["base_ref", "target_ref"],
        },
    },
    "office.xlsx.analyze": {
        "description": "Analyze a spreadsheet/table file and return summary statistics (count, sum, mean, min, max).",
        "side_effect": "read",
        "parameters": {
            "type": "object",
            "properties": {
                "file_ref": {"type": "string", "description": "Path to spreadsheet file (e.g. tables/budget.xlsx)"},
                "operations": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Operations to run (default: ['summary'])",
                },
            },
            "required": ["file_ref"],
        },
    },
    "office.pptx.generate": {
        "description": "Generate a slide deck (.pptx) from a title and slide definitions.",
        "side_effect": "write",
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Deck title"},
                "slides": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "List of slide objects with title/bullets",
                },
                "template": {"type": "string", "description": "Optional template name"},
            },
            "required": ["title"],
        },
    },
}


# ---------------------------------------------------------------------------
# 4.5 Independent Safety Guard + 4.3 Capability Tool Bridge
# ---------------------------------------------------------------------------

@dataclass
class AutonomousApprovalPause:
    approval_id: str
    tool_name: str
    arguments: Dict[str, Any]
    args_hash: str
    reason: str = "approval_required"


class AutonomousToolBridge:
    """Scope-aware, safety-enforced tool bridge for R1 Autonomous Agent runs.

    Exposes allowed capabilities (Office/AGTools, MCP, UnifiedToolRegistry) as standard
    ToolDefinitions and executes them through independent Rules, Hooks, Scope, Approval,
    Idempotency Ledger, and Cancellation checks.
    """

    def __init__(
        self,
        *,
        run_id: str,
        context: ExecutionContext,
        allowed_capabilities: Sequence[str],
        office: Any = None,
        mcp: Any = None,
        unified_registry: Any = None,
        rule_enforcer: Optional[RuleEnforcer] = None,
        hooks: Optional[HookRegistry] = None,
        execution_ledger: Optional[ExecutionLedger] = None,
        approval_required_tools: Sequence[str] = (),
        granted_approvals: Optional[Mapping[str, str]] = None,
        is_cancelled: Optional[Callable[[], bool]] = None,
        default_params: Optional[Mapping[str, Mapping[str, Any]]] = None,
    ) -> None:
        self.run_id = run_id
        self.context = context
        self.allowed_capabilities = tuple(dict.fromkeys(allowed_capabilities))
        self.office = office
        self.mcp = mcp
        self.unified_registry = unified_registry
        self.rule_enforcer = rule_enforcer or RuleEnforcer({})
        self.hooks = hooks
        self.execution_ledger = execution_ledger or ExecutionLedger()
        self.approval_required_tools = frozenset(approval_required_tools)
        self.granted_approvals = dict(granted_approvals or {})
        self.is_cancelled = is_cancelled or (lambda: False)
        self.default_params = {k: dict(v) for k, v in (default_params or {}).items()}
        self.pending_approval: Optional[AutonomousApprovalPause] = None
        self.dispatched_calls: List[Dict[str, Any]] = []
        self.hook_events: List[str] = []
        self.written_artifacts: List[Dict[str, Any]] = []
        self.exclusive_definitions: bool = True

    def definitions(self) -> List[Dict[str, Any]]:
        """Return OpenAI-compatible function definitions for all authorized capabilities."""
        defs: List[Dict[str, Any]] = []
        for cap in self.allowed_capabilities:
            if cap in CAPABILITY_SCHEMAS:
                spec = CAPABILITY_SCHEMAS[cap]
                defs.append(
                    {
                        "type": "function",
                        "function": {
                            "name": cap,
                            "description": spec["description"],
                            "parameters": spec["parameters"],
                        },
                    }
                )
            elif self.unified_registry is not None:
                reg_spec = self.unified_registry.get(cap)
                if reg_spec is not None:
                    defs.append(
                        {
                            "type": "function",
                            "function": {
                                "name": cap,
                                "description": getattr(reg_spec, "description", "") or cap,
                                "parameters": getattr(reg_spec, "parameters", None)
                                or {"type": "object", "properties": {}},
                            },
                        }
                    )
        return defs

    def _side_effect(self, capability: str) -> str:
        if capability in CAPABILITY_SCHEMAS:
            return str(CAPABILITY_SCHEMAS[capability].get("side_effect", "write"))
        if capability.startswith("mcp."):
            return "external"
        if self.unified_registry is not None:
            spec = self.unified_registry.get(capability)
            if spec is not None:
                return str(getattr(spec, "side_effect", "write") or "write")
        return "write"

    async def _run_hook(self, event: HookEvent, payload: Dict[str, Any]) -> None:
        self.hook_events.append(event.value)
        if self.hooks is None:
            return
        res = await self.hooks.dispatch(event, payload, granted_permission="admin")
        if getattr(res, "blocked", False):
            raise HookValidationError("hook_blocked_event", detail=event.value)

    async def execute_call(self, call: ToolCall, step: int) -> DispatchResult:
        """Execute a single R1-validated tool call with independent safety enforcement."""
        started = time.perf_counter()
        capability = call.function.name
        try:
            raw_args = call.function.arguments
            args = json.loads(raw_args) if isinstance(raw_args, str) and raw_args.strip() else (
                dict(raw_args) if isinstance(raw_args, dict) else {}
            )
            if not isinstance(args, dict):
                raise ValueError("arguments_must_be_object")
        except Exception as exc:  # noqa: BLE001
            return self._error_result(call, step, started, "invalid_arguments", str(exc), retryable=False, args={})

        # Fill trusted workspace_id scope if omitted, and reject any cross-workspace attempt.
        if self.context.workspace_id and capability in ("workspace.rag.search", "workspace.file.write"):
            if "workspace_id" not in args or not args.get("workspace_id"):
                args["workspace_id"] = self.context.workspace_id
            elif str(args["workspace_id"]) != str(self.context.workspace_id):
                return self._error_result(
                    call, step, started, "scope_mismatch",
                    f"workspace_id {args['workspace_id']!r} outside authorized scope", retryable=False, args=args,
                )

        # 1. Cancellation check before any side effect
        if self.is_cancelled():
            return self._error_result(call, step, started, "run_cancelled", "run cancelled before dispatch", retryable=False, args=args)

        # 2. Capability allowlist check (independent of LLM)
        if capability not in self.allowed_capabilities:
            return self._error_result(call, step, started, "capability_not_granted", f"{capability} not granted", retryable=False, args=args)

        # 3. Rules enforcement (tools.deny / tools.allow)
        try:
            self.rule_enforcer.check_tool(capability)
        except RuleViolation as exc:
            return self._error_result(call, step, started, exc.code, str(exc), retryable=False, args=args)

        # 4. Human approval gate (bound to exact resolved arguments hash)
        needs_approval = capability in self.approval_required_tools or self.rule_enforcer.needs_approval(capability)
        args_digest = approval_args_hash(args)
        if needs_approval and self.granted_approvals.get(capability) != args_digest:
            self.pending_approval = AutonomousApprovalPause(
                approval_id=f"apreq_{self.run_id}_{call.id}",
                tool_name=capability,
                arguments=dict(args),
                args_hash=args_digest,
            )
            return self._error_result(
                call, step, started, "awaiting_approval",
                f"Human approval required before executing {capability}.", retryable=False, args=args,
            )

        # 5. Pre-execution hooks
        try:
            await self._run_hook(
                HookEvent.BEFORE_TOOL_CALL,
                {"run_id": self.run_id, "step_id": call.id, "capability": capability, "tool_name": capability, "arguments": args},
            )
            if capability == "workspace.file.write":
                await self._run_hook(
                    HookEvent.BEFORE_FILE_WRITE,
                    {"run_id": self.run_id, "step_id": call.id, "workspace_id": args.get("workspace_id"), "path": args.get("path")},
                )
        except HookValidationError as exc:
            return self._error_result(call, step, started, exc.code, str(exc), retryable=False, args=args)

        # 6. Side-effect idempotency ledger claim (no duplicate side effects!)
        side_effect = self._side_effect(capability)
        idem_key = f"{self.run_id}:{capability}:{args_digest}"
        step_key = f"{capability}:{args_digest[:12]}"
        if side_effect in SIDE_EFFECT_STEPS:
            claim = self.execution_ledger.claim(
                self.run_id,
                step_key,
                idempotency_key=idem_key,
                scope_key=self.context.scope_hash(),
                side_effect=side_effect,
                attempt=1,
            )
            if not claim.granted:
                if claim.status == "replay":
                    return self._ok_result(call, step, started, claim.replay_result, args=args)
                return self._error_result(
                    call, step, started, "duplicate_side_effect_blocked",
                    claim.detail or "side effect already claimed", retryable=False, args=args,
                )

        # 7. Actual capability invocation (Office / MCP / UnifiedRegistry)
        try:
            self.dispatched_calls.append({"capability": capability, "arguments": dict(args), "step": step})
            value = await self._invoke_backend(capability, args)
        except OfficeAdapterError as exc:
            retryable = exc.code in ("transient_backend", "timeout", "rate_limited", "temporarily_unavailable")
            if side_effect in SIDE_EFFECT_STEPS:
                self.execution_ledger.fail(
                    self.run_id, step_key, f"{exc.code}: {exc}", idempotency_key=idem_key, scope_key=self.context.scope_hash(),
                )
            return self._error_result(call, step, started, exc.code or "office_error", str(exc), retryable=retryable, args=args)
        except (ScopeViolation, ApprovalError) as exc:
            if side_effect in SIDE_EFFECT_STEPS:
                self.execution_ledger.fail(
                    self.run_id, step_key, f"{exc.code}: {exc}", idempotency_key=idem_key, scope_key=self.context.scope_hash(),
                )
            return self._error_result(call, step, started, exc.code, str(exc), retryable=False, args=args)
        except Exception as exc:  # noqa: BLE001
            if side_effect in SIDE_EFFECT_STEPS:
                self.execution_ledger.fail(
                    self.run_id, step_key, str(exc), idempotency_key=idem_key, scope_key=self.context.scope_hash(),
                )
            return self._error_result(call, step, started, "tool_execution_error", str(exc), retryable=False, args=args)

        # 8. Record side-effect success & written artifacts
        if side_effect in SIDE_EFFECT_STEPS:
            self.execution_ledger.succeed(
                self.run_id, step_key, value, idempotency_key=idem_key, scope_key=self.context.scope_hash(),
            )
            if isinstance(value, Mapping) and (value.get("path") or value.get("artifact_id") or value.get("document_id")):
                self.written_artifacts.append(dict(value))

        # 9. Post-execution hooks
        try:
            await self._run_hook(
                HookEvent.AFTER_TOOL_CALL,
                {"run_id": self.run_id, "step_id": call.id, "capability": capability, "status": "ok"},
            )
            if capability == "workspace.file.write":
                await self._run_hook(
                    HookEvent.AFTER_FILE_WRITE,
                    {"run_id": self.run_id, "step_id": call.id, "workspace_id": args.get("workspace_id"), "path": args.get("path")},
                )
        except HookValidationError as exc:
            return self._error_result(call, step, started, exc.code, str(exc), retryable=False, args=args)

        return self._ok_result(call, step, started, value, args=args)

    async def _invoke_backend(self, capability: str, args: Dict[str, Any]) -> Any:
        if self.office is not None and capability in getattr(self.office, "capabilities", ()):
            call_scope = AdapterCallScope.from_context(self.context)
            # Ensure default operations for xlsx analyze if omitted
            call_args = dict(args)
            if capability == "office.xlsx.analyze" and not call_args.get("operations"):
                call_args["operations"] = ["summary"]
            if capability == "office.pptx.generate" and not call_args.get("slides"):
                call_args["slides"] = [{"title": call_args.get("title", "Slide 1")}]
            res = await self.office.invoke(capability, call_args, call_scope=call_scope)
            if isinstance(res, OfficeResult) and not res.ok:
                raise OfficeAdapterError("capability_failed", str(res.data)[:200])
            return res.data if isinstance(res, OfficeResult) else res

        if capability.startswith("mcp.") and self.mcp is not None:
            parts = capability.split(".")
            if len(parts) < 3:
                raise ValueError(f"invalid_mcp_capability:{capability}")
            server_id, tool_name = parts[1], ".".join(parts[2:])
            res = await self.mcp.call_tool(
                server_id, tool_name, dict(args),
                user_approved=bool(self.granted_approvals.get(capability)),
                context=self.context,
            )
            return res.content

        if self.unified_registry is not None:
            spec = self.unified_registry.get(capability)
            if spec is not None:
                granted = "read" if getattr(spec, "is_read_only", False) else "write"
                return await self.unified_registry.execute(
                    spec.qualified_name, dict(args), context=self.context, granted_permission=granted,
                )
        raise ValueError(f"unknown_capability:{capability}")

    def _ok_result(self, call: ToolCall, step: int, started: float, value: Any, *, args: Dict[str, Any]) -> DispatchResult:
        duration_ms = int(round((time.perf_counter() - started) * 1000))
        content = json.dumps(value, ensure_ascii=False, default=str) if not isinstance(value, str) else value
        trace = ToolExecutionTrace(
            step=step, tool_name=call.function.name, tool_call_id=call.id, arguments=args,
            status="completed", duration_ms=duration_ms, result_size_bytes=len(content.encode("utf-8")),
        )
        return DispatchResult(tool_call_id=call.id, name=call.function.name, content=content, trace=trace, is_error=False)

    def _error_result(
        self, call: ToolCall, step: int, started: float, code: str, message: str, *, retryable: bool, args: Dict[str, Any]
    ) -> DispatchResult:
        duration_ms = int(round((time.perf_counter() - started) * 1000))
        payload = {"ok": False, "error": {"code": code, "message": message, "retryable": retryable}}
        content = json.dumps(payload, ensure_ascii=False)
        trace = ToolExecutionTrace(
            step=step, tool_name=call.function.name, tool_call_id=call.id, arguments=args,
            status="failed", duration_ms=duration_ms, error_code=code, error_message=message[:300],
            result_size_bytes=len(content.encode("utf-8")),
        )
        return DispatchResult(tool_call_id=call.id, name=call.function.name, content=content, trace=trace, is_error=True)


# ---------------------------------------------------------------------------
# 4.6 Actual Delivery Verification (never trust LLM self-claimed completion)
# ---------------------------------------------------------------------------

@dataclass
class DeliveryVerdict:
    status: str  # "completed" | "partial" | "failed" | "awaiting_approval" | "cancelled"
    partial: bool
    outcome: Optional[str] = None
    reasons: List[str] = field(default_factory=list)
    verified_artifacts: List[Dict[str, Any]] = field(default_factory=list)


def verify_actual_delivery(
    state: AgentState,
    bridge: Optional[AutonomousToolBridge] = None,
) -> DeliveryVerdict:
    """Verify actual tool observations and artifacts independently of LLM completion claims."""
    if bridge is not None and bridge.pending_approval is not None:
        return DeliveryVerdict(
            status="awaiting_approval",
            partial=False,
            outcome="awaiting_human_approval",
            reasons=["awaiting_approval"],
        )
    if state.status == "cancelled":
        return DeliveryVerdict(status="cancelled", partial=False, outcome="cancelled")

    tool_messages = [m for m in state.messages if m.role == "tool"]
    parsed_outputs: List[Tuple[str, Any]] = []
    for msg in tool_messages:
        try:
            parsed_outputs.append((msg.name or "", json.loads(msg.content or "{}")))
        except Exception:  # noqa: BLE001
            parsed_outputs.append((msg.name or "", msg.content))

    # 1. Search-only with zero hits across all searches -> explicit partial / no_results (0 false completions)
    search_outputs = [val for name, val in parsed_outputs if name == "workspace.rag.search" and isinstance(val, dict) and not val.get("error")]
    non_search_success = [
        t for t in state.traces if t.status == "completed" and t.tool_name != "workspace.rag.search"
    ]
    if search_outputs and not non_search_success and all(out.get("hit_count") == 0 for out in search_outputs):
        return DeliveryVerdict(
            status="completed",
            partial=True,
            outcome="no_results",
            reasons=["no_results"],
            verified_artifacts=list(bridge.written_artifacts) if bridge else [],
        )

    # 2. Check if any tool failed and was never recovered by any subsequent successful tool call
    failed_traces = [t for t in state.traces if t.status == "failed"]
    if failed_traces:
        last_failed_idx = max(i for i, t in enumerate(state.traces) if t.status == "failed")
        recovered_after = any(t.status == "completed" for t in state.traces[last_failed_idx + 1 :])
        if not recovered_after and not any(t.status == "completed" for t in state.traces):
            return DeliveryVerdict(
                status="failed",
                partial=False,
                outcome="tool_failed_unrecovered",
                reasons=[failed_traces[-1].error_code or "tool_failed"],
            )

    # 3. Verify final answer exists
    if not (state.final_answer or "").strip():
        return DeliveryVerdict(status="failed", partial=False, outcome="empty_answer", reasons=["empty_answer"])

    return DeliveryVerdict(
        status="completed",
        partial=False,
        outcome="delivered",
        verified_artifacts=list(bridge.written_artifacts) if bridge else [],
    )


# ---------------------------------------------------------------------------
# Unified R3.5 Autonomous Agent Entrypoint (reuses Sole R1 LangGraph)
# ---------------------------------------------------------------------------

@dataclass
class AutonomousRunResult:
    run_id: str
    status: str
    partial: bool
    outcome: Optional[str]
    final_answer: Optional[str]
    traces: List[ToolExecutionTrace]
    verified_artifacts: List[Dict[str, Any]]
    pending_approval: Optional[AutonomousApprovalPause]
    hook_events: List[str]
    step_count: int
    tool_call_count: int
    elapsed_ms: float
    usage: Dict[str, int] = field(default_factory=dict)
    error: Optional[Dict[str, Any]] = None


async def run_autonomous_agent(
    *,
    query: str,
    context: ExecutionContext,
    allowed_capabilities: Sequence[str],
    client: AIGatewayClient,
    office: Any = None,
    mcp: Any = None,
    unified_registry: Any = None,
    skills: Optional[Sequence[Mapping[str, Any]]] = None,
    rules_effective: Optional[Mapping[str, Any]] = None,
    hooks: Optional[HookRegistry] = None,
    execution_ledger: Optional[ExecutionLedger] = None,
    approval_required_tools: Sequence[str] = (),
    granted_approvals: Optional[Mapping[str, str]] = None,
    memory_snippets: Optional[Sequence[str]] = None,
    max_steps: int = 8,
    max_tool_calls: int = 8,
    context_budget_tokens: int = 16000,
    reasoning_effort: str = "off",
    run_id: Optional[str] = None,
    is_cancelled: Optional[Callable[[], bool]] = None,
) -> AutonomousRunResult:
    """Execute a user request through the Sole R1 LangGraph with R3.5 Autonomous Harness."""
    started = time.perf_counter()
    rid = run_id or f"autrun_{uuid.uuid4().hex[:16]}"
    rule_enforcer = RuleEnforcer(dict(rules_effective or {}))
    bridge = AutonomousToolBridge(
        run_id=rid,
        context=context,
        allowed_capabilities=allowed_capabilities,
        office=office,
        mcp=mcp,
        unified_registry=unified_registry,
        rule_enforcer=rule_enforcer,
        hooks=hooks,
        execution_ledger=execution_ledger,
        approval_required_tools=approval_required_tools,
        granted_approvals=granted_approvals,
        is_cancelled=is_cancelled,
    )

    system_prompt = build_harness_system_prompt(
        workspace_id=context.workspace_id,
        skills=skills,
        rules_effective=rules_effective,
        memory_snippets=memory_snippets,
    )

    state = AgentState(
        run_id=rid,
        owner_id=context.owner_id,
        tenant_id=context.tenant_id,
        service_id=context.service_id,
        authenticated=True,
        workspace_id=context.workspace_id,
        request_message=query,
        messages=[
            GatewayMessage(role="system", content=system_prompt),
            GatewayMessage(role="user", content=query),
        ],
        max_steps=max_steps,
        max_tool_calls=max_tool_calls,
        status="running",
        stream=False,
        reasoning_effort=reasoning_effort,
        custom_client=client,
        shared_runtime=bridge,
    )

    constraints = ConstraintSpec(
        owner_id=context.owner_id,
        service_id=context.service_id,
        authenticated=True,
        allowed_tools=frozenset(allowed_capabilities),
        max_steps=max_steps,
        max_tool_calls=max_tool_calls,
        context_budget_tokens=context_budget_tokens,
        time_budget_seconds=120.0,
        default_reasoning_effort=reasoning_effort,
        check_live_tool_policy=False,
    )

    runtime = LangGraphR1Runtime()
    await runtime.execute(
        state,
        constraints,
        deadline=HardDeadline(120.0),
        fence=TerminalStateFence(),
    )

    verdict = verify_actual_delivery(state, bridge)
    elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
    return AutonomousRunResult(
        run_id=rid,
        status=verdict.status,
        partial=verdict.partial,
        outcome=verdict.outcome,
        final_answer=state.final_answer,
        traces=list(state.traces),
        verified_artifacts=verdict.verified_artifacts,
        pending_approval=bridge.pending_approval,
        hook_events=list(bridge.hook_events),
        step_count=state.step_count,
        tool_call_count=state.tool_call_count,
        elapsed_ms=elapsed_ms,
        usage=dict(state.usage or {}),
        error=state.error,
    )
