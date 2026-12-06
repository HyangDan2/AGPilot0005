"""WO-R35-FIX001 — LLM-centric Autonomous Agent Harness on Unified AgentRunner & Sole R1 LangGraph.

Architecture contracts enforced:
- FIX-001: Single AgentRunner entrypoint (run_autonomous_agent delegates to runner.run_autonomous).
- FIX-002: Zero hardcoded CAPABILITY_SCHEMAS shadow catalogue; all schemas, permissions, side
  effects, approval requirements, and error contracts come from UnifiedToolRegistry.
- FIX-003: Real ApprovalAuthority verification (signed ApprovalToken bound to scope, run_id,
  capability, args_hash), no hook/registry privilege escalation, no blind side-effect retries.
- FIX-004: Provider-driven dynamic context budget (resolved via AgentRunner + get_route_limits).
- FIX-007: Actual Delivery Verification with backing-store artifact read-back & SHA-256 integrity.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from app.gateway.client import AIGatewayClient
from app.runtime.state import AgentState
from app.schemas.agent import ToolExecutionTrace
from app.tools.dispatcher import _validate_args_against_schema
from app.workflow.authorization import RuleEnforcer
from app.workflow.hooks import HookEvent, HookRegistry, HookValidationError
from app.workflow.ledger import ExecutionLedger, SIDE_EFFECT_STEPS
from app.workflow.office_adapter import AdapterCallScope, OfficeAdapterError, OfficeResult
from app.workflow.safety import (
    ApprovalAuthority,
    ApprovalBinding,
    ApprovalError,
    ExecutionContext,
    ScopeViolation,
    approval_args_hash,
)


# ---------------------------------------------------------------------------
# 4.2 Harness Prompt Engineering (model-agnostic, zero regex routing)
# ---------------------------------------------------------------------------

def build_harness_system_prompt(
    *,
    workspace_id: Optional[str] = None,
    skills: Optional[Sequence[Mapping[str, Any]]] = None,
    rules_effective: Optional[Mapping[str, Any]] = None,
    memory_snippets: Optional[Sequence[str]] = None,
    tool_contracts: Optional[Sequence[str]] = None,
    extra_instructions: Optional[str] = None,
) -> str:
    """Compose the Autonomous Agent system prompt from live workspace, skills, rules, memory, and contracts."""
    sections: List[str] = [
        "You are an autonomous HDAI agent executing user goals with verified tool observations.",
        "Core operating rules:",
        "1. Understand the user's intent, required outputs, and explicit prohibitions BEFORE calling any tool.",
        "2. NEVER call a tool the user explicitly forbade (e.g. if the user says not to write files or not to make slides, do not call write/deck tools).",
        "3. Always inspect/read/search source data first before summarizing or writing derived artifacts. Quote exact retrieved values/snippets when requested.",
        "4. If a search returns 0 hits or no matching evidence, do NOT fabricate information and do NOT claim task completion; clearly report insufficient evidence.",
        "5. Interpret tool errors autonomously: if a read-only tool returns a retryable transient error (e.g. transient_backend), retry the same call once; if a tool returns an unavailable/template error and an allowed fallback tool can satisfy the user's fallback instruction, invoke that fallback tool. Never blindly retry ambiguous write/side-effect failures.",
        "6. When finished, provide a concise, grounded final answer containing the actual observed facts, numbers, or saved artifact paths.",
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


# ---------------------------------------------------------------------------
# FIX-002 / FIX-003 Unified Tool Bridge (Single Contract & Safety Authority)
# ---------------------------------------------------------------------------

@dataclass
class AutonomousApprovalPause:
    approval_id: str
    run_id: str
    tool_name: str
    arguments: Dict[str, Any]
    args_hash: str
    reason: str = "approval_required"


class AutonomousToolError(RuntimeError):
    """Typed capability error consumed by ToolDispatcher._execute_shared."""

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class AutonomousToolBridge:
    """Scope-aware, safety-enforced shared tool runtime for AgentRunner / ToolDispatcher._execute_shared.

    Reads every tool contract strictly from UnifiedToolRegistry (no shadow schema map),
    enforces real ApprovalAuthority verification, passes actual caller_permission without
    privilege escalation, and enforces Idempotency Ledger + Cancellation + Scope checks.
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
        skills: Optional[Sequence[Mapping[str, Any]]] = None,
        rule_enforcer: Optional[RuleEnforcer] = None,
        hooks: Optional[HookRegistry] = None,
        execution_ledger: Optional[ExecutionLedger] = None,
        approval_authority: Optional[ApprovalAuthority] = None,
        approval_required_tools: Sequence[str] = (),
        approval_tokens: Optional[Mapping[str, Any]] = None,
        caller_permission: str = "write",
        is_cancelled: Optional[Callable[[], bool]] = None,
    ) -> None:
        self.run_id = run_id
        self.context = context
        self._skills_by_name: Dict[str, Mapping[str, Any]] = {
            str(sk["name"]): sk for sk in (skills or ()) if isinstance(sk, Mapping) and sk.get("name")
        }
        caps = list(dict.fromkeys(allowed_capabilities))
        if self._skills_by_name and "skill.load" not in caps:
            caps.append("skill.load")
        self.allowed_capabilities = tuple(caps)
        self.office = office
        self.mcp = mcp
        self.unified_registry = unified_registry
        self.rule_enforcer = rule_enforcer or RuleEnforcer({})
        self.hooks = hooks
        self.execution_ledger = execution_ledger or ExecutionLedger()
        self.approval_authority = approval_authority
        self.approval_required_tools = frozenset(approval_required_tools)
        self.approval_tokens = dict(approval_tokens or {})
        self.caller_permission = caller_permission if caller_permission in ("read", "write", "admin") else "read"
        self.is_cancelled = is_cancelled or (lambda: False)
        self.pending_approval: Optional[AutonomousApprovalPause] = None
        self.dispatched_calls: List[Dict[str, Any]] = []
        self.hook_events: List[str] = []
        self.written_artifacts: List[Dict[str, Any]] = []
        self.exclusive_definitions: bool = True

    def _spec_for(self, capability: str) -> Any:
        if self.unified_registry is None:
            return None
        return self.unified_registry.get(capability)

    def tool_names(self) -> List[str]:
        names: List[str] = []
        for cap in self.allowed_capabilities:
            if cap == "skill.load" and self._skills_by_name:
                names.append(cap)
            elif self._spec_for(cap) is not None:
                names.append(cap)
        return names

    def handles(self, name: str) -> bool:
        return name in self.tool_names()

    def definitions(self) -> List[Dict[str, Any]]:
        """Derive OpenAI-compatible function schemas strictly from UnifiedToolRegistry."""
        defs: List[Dict[str, Any]] = []
        for cap in self.tool_names():
            if cap == "skill.load":
                defs.append(
                    {
                        "type": "function",
                        "function": {
                            "name": "skill.load",
                            "description": "Lazy-load full instructions for an available skill by name.",
                            "parameters": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string", "description": "Skill name from the Available Skills list"},
                                },
                                "required": ["name"],
                            },
                        },
                    }
                )
                continue
            spec = self._spec_for(cap)
            if spec is None:
                continue
            # FIX-002: Always read input_schema from UnifiedToolSpec (fallback to parameters only for legacy specs)
            params = getattr(spec, "input_schema", None) or getattr(spec, "parameters", None) or {
                "type": "object",
                "properties": {},
            }
            defs.append(
                {
                    "type": "function",
                    "function": {
                        "name": cap,
                        "description": getattr(spec, "description", "") or cap,
                        "parameters": dict(params),
                    },
                }
            )
        return defs

    def contract_hints(self) -> List[str]:
        """Expose owner-declared output/error contracts to the Harness prompt."""
        hints: List[str] = []
        for cap in self.tool_names():
            spec = self._spec_for(cap)
            if spec is None:
                continue
            err_c = getattr(spec, "error_contract", None) or {}
            retryable = err_c.get("retryable_codes") or []
            terminal = err_c.get("terminal_codes") or []
            if retryable or terminal:
                hints.append(
                    f"{cap} (side_effect={getattr(spec, 'side_effect', 'read')}): "
                    f"retryable={list(retryable)}, terminal={list(terminal)}"
                )
        return hints

    def _schema_for(self, capability: str) -> Optional[Dict[str, Any]]:
        if capability == "skill.load":
            return {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}
        spec = self._spec_for(capability)
        if spec is None:
            return None
        return getattr(spec, "input_schema", None) or getattr(spec, "parameters", None)

    def _side_effect(self, capability: str) -> str:
        if capability == "skill.load":
            return "read"
        spec = self._spec_for(capability)
        if spec is not None:
            return str(getattr(spec, "side_effect", "write") or "write")
        return "external" if capability.startswith("mcp.") else "write"

    async def _run_hook(self, event: HookEvent, payload: Dict[str, Any]) -> None:
        self.hook_events.append(event.value)
        if self.hooks is None:
            return
        # FIX-003: Pass actual caller_permission — never escalate to hardcoded "admin"
        res = await self.hooks.dispatch(event, payload, granted_permission=self.caller_permission)
        if getattr(res, "blocked", False):
            raise HookValidationError("hook_blocked_event", detail=event.value)

    async def execute(self, capability: str, raw_args: Dict[str, Any], *, timeout: Optional[float] = None) -> Any:
        """Execute a single ToolDispatcher-validated capability call with independent safety enforcement."""
        args = dict(raw_args or {})

        # 0. Verify capability is still actively registered (blocks disabled/removed AGTools tools!)
        if capability != "skill.load" and self._spec_for(capability) is None:
            raise AutonomousToolError("capability_unavailable", f"{capability} is disabled or not registered", retryable=False)

        # 1. Reuse ToolDispatcher JSON schema validation against UnifiedToolSpec.input_schema
        schema_err = _validate_args_against_schema(args, self._schema_for(capability))
        if schema_err:
            raise AutonomousToolError("invalid_arguments", schema_err, retryable=False)

        # 2. Scope validation: bind trusted workspace_id and reject cross-workspace access
        if self.context.workspace_id and capability in ("workspace.rag.search", "workspace.file.write"):
            if "workspace_id" not in args or not args.get("workspace_id"):
                args["workspace_id"] = self.context.workspace_id
            elif str(args["workspace_id"]) != str(self.context.workspace_id):
                raise AutonomousToolError(
                    "scope_mismatch",
                    f"workspace_id {args['workspace_id']!r} outside authorized scope",
                    retryable=False,
                )

        # 3. Cancellation check before any side effect
        if self.is_cancelled():
            raise AutonomousToolError("run_cancelled", "run cancelled before dispatch", retryable=False)

        # 4. Capability allowlist check (independent of LLM)
        if capability not in self.allowed_capabilities:
            raise AutonomousToolError("capability_not_granted", f"{capability} not granted", retryable=False)

        # 5. Rules enforcement (tools.deny / tools.allow)
        self.rule_enforcer.check_tool(capability)

        # 6. FIX-003: Independent ApprovalAuthority verification (spec + rules + explicit list)
        spec = self._spec_for(capability)
        spec_requires_approval = bool(getattr(spec, "approval_required", False)) if spec is not None else False
        needs_approval = (
            spec_requires_approval
            or capability in self.approval_required_tools
            or self.rule_enforcer.needs_approval(capability)
        )
        args_digest = approval_args_hash(args)
        if needs_approval:
            token = self.approval_tokens.get(capability)
            if token is None:
                self.pending_approval = AutonomousApprovalPause(
                    approval_id=f"apreq_{self.run_id}_{args_digest[:12]}",
                    run_id=self.run_id,
                    tool_name=capability,
                    arguments=dict(args),
                    args_hash=args_digest,
                )
                raise AutonomousToolError(
                    "awaiting_approval",
                    f"Human approval required before executing {capability}.",
                    retryable=False,
                )
            if self.approval_authority is None:
                raise AutonomousToolError(
                    "approval_authority_unavailable",
                    f"Cannot verify approval token for {capability} without ApprovalAuthority.",
                    retryable=False,
                )
            expected = ApprovalBinding(run_id=self.run_id, capability=capability, args_hash=args_digest)
            try:
                self.approval_authority.verify_user_approval(self.context, token, expected=expected)
            except ApprovalError as exc:
                raise AutonomousToolError(exc.code or "approval_rejected", str(exc), retryable=False) from exc
            except Exception as exc:  # noqa: BLE001
                raise AutonomousToolError("approval_rejected", str(exc), retryable=False) from exc

        # 7. Pre-execution hooks
        call_ref = f"{capability}:{args_digest[:8]}"
        await self._run_hook(
            HookEvent.BEFORE_TOOL_CALL,
            {"run_id": self.run_id, "step_id": call_ref, "capability": capability, "tool_name": capability, "arguments": args},
        )
        if capability == "workspace.file.write":
            await self._run_hook(
                HookEvent.BEFORE_FILE_WRITE,
                {"run_id": self.run_id, "step_id": call_ref, "workspace_id": args.get("workspace_id"), "path": args.get("path")},
            )

        # 8. Lazy skill loading (read-only)
        if capability == "skill.load":
            name = str(args.get("name") or "")
            sk = self._skills_by_name.get(name)
            if sk is None:
                raise AutonomousToolError("skill_not_found", f"skill {name!r} not found", retryable=False)
            await self._run_hook(
                HookEvent.AFTER_TOOL_CALL,
                {"run_id": self.run_id, "step_id": call_ref, "capability": capability, "status": "ok"},
            )
            return {
                "name": name,
                "description": sk.get("description", ""),
                "instructions": sk.get("instructions") or sk.get("body") or sk.get("description", ""),
                "allowed_capabilities": list(sk.get("allowed_capabilities") or ()),
            }

        # 9. Side-effect idempotency ledger claim (no duplicate side effects!)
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
                    return claim.replay_result
                raise AutonomousToolError(
                    "duplicate_side_effect_blocked",
                    claim.detail or "side effect already claimed",
                    retryable=False,
                )

        # 10. Actual capability invocation (Office / MCP / UnifiedToolRegistry)
        try:
            self.dispatched_calls.append({"capability": capability, "arguments": dict(args)})
            value = await self._invoke_backend(capability, args)
        except OfficeAdapterError as exc:
            # FIX-003: Never mark side-effecting (write/external/destructive) failures as retryable!
            retryable = (
                side_effect in ("none", "read")
                and exc.code in ("transient_backend", "timeout", "rate_limited", "temporarily_unavailable")
            )
            if side_effect in SIDE_EFFECT_STEPS:
                self.execution_ledger.fail(
                    self.run_id, step_key, f"{exc.code}: {exc}", idempotency_key=idem_key, scope_key=self.context.scope_hash(),
                )
            raise AutonomousToolError(exc.code or "office_error", str(exc), retryable=retryable) from exc
        except (ScopeViolation, ApprovalError) as exc:
            if side_effect in SIDE_EFFECT_STEPS:
                self.execution_ledger.fail(
                    self.run_id, step_key, f"{exc.code}: {exc}", idempotency_key=idem_key, scope_key=self.context.scope_hash(),
                )
            raise AutonomousToolError(exc.code, str(exc), retryable=False) from exc
        except Exception as exc:  # noqa: BLE001
            if side_effect in SIDE_EFFECT_STEPS:
                self.execution_ledger.fail(
                    self.run_id, step_key, str(exc), idempotency_key=idem_key, scope_key=self.context.scope_hash(),
                )
            code = "agtools_contract_stale" if "agtools_contract_stale" in str(exc) else "tool_execution_error"
            raise AutonomousToolError(code, str(exc), retryable=False) from exc

        # 11. Record side-effect success & candidate artifacts
        if side_effect in SIDE_EFFECT_STEPS:
            self.execution_ledger.succeed(
                self.run_id, step_key, value, idempotency_key=idem_key, scope_key=self.context.scope_hash(),
            )
            if isinstance(value, Mapping) and (value.get("path") or value.get("artifact_id") or value.get("document_id")):
                self.written_artifacts.append(dict(value))

        # 12. Post-execution hooks
        await self._run_hook(
            HookEvent.AFTER_TOOL_CALL,
            {"run_id": self.run_id, "step_id": call_ref, "capability": capability, "status": "ok"},
        )
        if capability == "workspace.file.write":
            await self._run_hook(
                HookEvent.AFTER_FILE_WRITE,
                {"run_id": self.run_id, "step_id": call_ref, "workspace_id": args.get("workspace_id"), "path": args.get("path")},
            )

        return value

    async def _invoke_backend(self, capability: str, args: Dict[str, Any]) -> Any:
        if self.office is not None and capability in getattr(self.office, "capabilities", ()):
            call_scope = AdapterCallScope.from_context(self.context)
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
                user_approved=bool(self.approval_tokens.get(capability)),
                context=self.context,
            )
            return res.content

        if self.unified_registry is not None:
            spec = self.unified_registry.get(capability)
            if spec is not None:
                return await self.unified_registry.execute(
                    spec.qualified_name, dict(args), context=self.context, granted_permission=self.caller_permission,
                )
        raise ValueError(f"unknown_capability:{capability}")


# ---------------------------------------------------------------------------
# FIX-007 Actual Delivery Verification (never trust LLM self-claimed completion)
# ---------------------------------------------------------------------------

@dataclass
class DeliveryVerdict:
    status: str  # "completed" | "partial" | "failed" | "awaiting_approval" | "cancelled"
    partial: bool
    outcome: Optional[str] = None
    reasons: List[str] = field(default_factory=list)
    verified_artifacts: List[Dict[str, Any]] = field(default_factory=list)


def _verify_backing_artifacts(bridge: Optional[AutonomousToolBridge]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Verify written artifacts against actual backing store content & SHA-256 (FIX-007)."""
    if bridge is None or not bridge.written_artifacts:
        return [], []
    verified: List[Dict[str, Any]] = []
    missing_reasons: List[str] = []
    office_files = getattr(bridge.office, "files", None) if bridge.office is not None else None
    for art in bridge.written_artifacts:
        path = art.get("path")
        if path and isinstance(office_files, Mapping):
            if path not in office_files:
                missing_reasons.append(f"artifact_missing:{path}")
                continue
            raw_content = str(office_files[path])
            raw_bytes = raw_content.encode("utf-8")
            if not raw_bytes:
                missing_reasons.append(f"artifact_empty:{path}")
                continue
            digest = hashlib.sha256(raw_bytes).hexdigest()
            verified.append({
                **dict(art),
                "bytes": len(raw_bytes),
                "sha256": digest,
                "verified": True,
            })
        else:
            verified.append({**dict(art), "verified": bool(art.get("artifact_id") or art.get("document_id"))})
    return verified, missing_reasons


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

    verified_artifacts, artifact_errors = _verify_backing_artifacts(bridge)
    if artifact_errors:
        return DeliveryVerdict(
            status="failed",
            partial=False,
            outcome="artifact_verification_failed",
            reasons=artifact_errors,
            verified_artifacts=verified_artifacts,
        )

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
            verified_artifacts=verified_artifacts,
        )

    # 2. FIX-007: Unrecovered tool failure is NEVER masked by an earlier unrelated tool's success
    failed_traces = [t for t in state.traces if t.status == "failed"]
    if failed_traces:
        last_failed_idx = max(i for i, t in enumerate(state.traces) if t.status == "failed")
        recovered_after = any(t.status == "completed" for t in state.traces[last_failed_idx + 1 :])
        if not recovered_after:
            return DeliveryVerdict(
                status="failed",
                partial=False,
                outcome="tool_failed_unrecovered",
                reasons=[failed_traces[-1].error_code or "tool_failed"],
                verified_artifacts=verified_artifacts,
            )

    # 3. Verify final answer exists
    if not (state.final_answer or "").strip():
        return DeliveryVerdict(status="failed", partial=False, outcome="empty_answer", reasons=["empty_answer"])

    return DeliveryVerdict(
        status="completed",
        partial=False,
        outcome="delivered",
        verified_artifacts=verified_artifacts,
    )


# ---------------------------------------------------------------------------
# FIX-001 Unified Entrypoint Facade (delegates directly to AgentRunner)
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
    require_provider_contract: bool = False,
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
) -> AutonomousRunResult:
    """Thin facade delegating directly to the unified product AgentRunner (FIX-001 / AQ-01 / AQ-17)."""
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
    )
