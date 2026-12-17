"""R1.2 FIX-209: Compiled Reusable LangGraph StateGraph with Run-scoped RunnableConfig Context."""
from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Callable, Dict, List, Literal, Mapping, Optional, Sequence, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

from app.config import settings
from app.core.clock import Clock, system_clock
from app.gateway.client import GatewayStreamError
from app.runtime.context import context_manager
from app.runtime.fence import HardDeadline, TerminalStateFence
from app.runtime.delegation import BudgetRefused
from app.runtime.graph import model_node, tool_node
from app.runtime.policy.ag_policy import (AGPolicy, DefaultAGPolicy, EvidenceStrategy, PolicyProposal, StateView,
                                          action_policy_enabled, adaptive_evidence_policy_enabled)
from app.runtime.policy.constraints import ActionType, ConstraintSpec
from app.runtime.policy.validator import (
    ActionValidator,
    FallbackAction,
    ValidatedAction,
    ValidatedToolCall,
    ValidationResult,
)
from app.runtime.state import AgentState
from app.runtime.task_state import active_task_run
from app.schemas.gateway import FunctionCall, GatewayMessage, ToolCall
from app.tools.adapters import EscalationGate, PostCallAdapter
from app.tracing.store import TrajectoryLogger
from app.tracing.sanitizer import sanitize_value


@dataclass
class _RunContext:
    """Run-scoped execution dependencies injected via RunnableConfig['configurable']['run_ctx']."""

    agent_state: AgentState
    constraints: ConstraintSpec
    deadline: HardDeadline
    fence: TerminalStateFence
    policy: AGPolicy
    validator: ActionValidator
    trajectory_logger: Optional[TrajectoryLogger]
    clock: Clock
    emit: Optional[Callable[[str, Dict[str, Any]], Any]]
    terminal_outcome_sink: Optional[Callable[[dict], None]] = None


class R1GraphState(TypedDict, total=False):
    """Serializable per-run graph state (no closures, clients, or locks stored here)."""

    trajectory_id: str
    step_index: int
    context_compacted: bool
    fallback_count: int
    fallback_applied_any: bool
    last_fallback_reason: Optional[str]
    rejected_signatures: List[str]
    last_tool_meta: Optional[Dict[str, Any]]
    attempted_tool_sigs: List[str]
    escalations_used: int
    proposal: Optional[PolicyProposal]
    validation: Optional[ValidationResult]
    validated_action: Optional[ValidatedAction]
    decision_id: str
    terminal_status: Optional[str]
    approved_context_budget: Optional[int]
    emitted_event_count: int
    node_trace: List[str]
    decision_records: List[Dict[str, Any]]
    fallback_records: List[Dict[str, Any]]
    run_id: str
    entry: str
    stage: str
    status: str
    route: str
    reason: str
    plan_id: Optional[str]
    workflow_completed_steps: List[str]
    workflow_skipped_steps: List[str]



def _abstain_replacement_allowed() -> bool:
    """WO-B01-S03 C-4: the system-generated abstention answer is never used."""
    from app.runtime.grounded_synthesis import ABSTAIN_REPLACEMENT_ALLOWED

    return ABSTAIN_REPLACEMENT_ALLOWED

def _estimate_tokens(messages: List[GatewayMessage]) -> int:
    total_chars = 0
    for m in messages:
        if m.content:
            total_chars += len(m.content)
        if m.tool_calls:
            for tc in m.tool_calls:
                total_chars += len(tc.function.name) + len(tc.function.arguments or "")
    return max(1, total_chars // 4)


def _ctx_from_config(config: RunnableConfig) -> _RunContext:
    return config["configurable"]["run_ctx"]


def _planned_reads(state: AgentState, constraints: ConstraintSpec):
    """WO-B01-S02 U2.6 PRE-GATE FIX-02: the system builds no tool call, recovery included.

    A failed read reaches the model with its cause and a recovery hint (``recovery.recovery_block``);
    whether to recover, and with which tool, target and arguments, is the model's decision.
    PREPARE_READ therefore never has a call to run.
    """
    return [], []


def _constraint_termination_message(reason_code: Optional[str]) -> str:
    """FIX-03: Map canonical termination reason codes to accurate, user-facing Korean diagnostics."""
    code = str(reason_code or "").strip().lower()
    mapping = {
        "permission_denied": "권한 또는 접근 범위 제한으로 작업을 실행하지 못했습니다.",
        "approval_required": "사용자 승인이 필요한 작업입니다.",
        "approval_denied": "사용자가 실행 승인을 거부하여 작업을 중단했습니다.",
        "approval_expired": "실행 승인 대기 시간이 만료되어 작업을 중단했습니다.",
        "run_timeout": "실행 제한 시간에 도달하여 작업을 중단했습니다.",
        "deadline_exceeded": "실행 제한 시간에 도달하여 작업을 중단했습니다.",
        "token_budget_exhausted": "허용된 토큰 예산 한도에 도달하여 작업을 중단했습니다.",
        "model_budget_exhausted": "허용된 모델 호출 한도에 도달하여 작업을 중단했습니다.",
        "tool_budget_exhausted": "허용된 도구 호출 한도에 도달하여 작업을 중단했습니다.",
        "step_limit_exceeded": "최대 실행 단계 한도에 도달하여 작업을 중단했습니다.",
        "workspace_required": "이 작업에는 연결된 Workspace가 필요합니다.",
        "schema_validation_failed": "도구 입력 형식이 유효하지 않아 작업을 중단했습니다.",
        "invalid_tool_arguments": "도구 입력 인자 형식이 반복적으로 유효하지 않아 복구를 중단했습니다.",
        "retry_loop_prevented": "동일한 실패 요청이 반복되어 안전하게 실행을 중단했습니다.",
        "repeated_rejection": "동일한 요청이 반복 거부되어 작업을 중단했습니다.",
        "provider_error": "모델 제공자 응답 오류로 작업을 중단했습니다.",
    }
    if code in mapping:
        return mapping[code]
    for prefix, msg in (
        ("budget", "허용된 실행 예산 한도에 도달하여 작업을 중단했습니다."),
        ("timeout", "실행 제한 시간에 도달하여 작업을 중단했습니다."),
        ("deadline", "실행 제한 시간에 도달하여 작업을 중단했습니다."),
        ("approval", "사용자 승인 절차가 완료되지 않아 작업을 중단했습니다."),
        ("workspace", "필요한 Workspace가 연결되지 않았거나 접근할 수 없습니다."),
        ("permission", "권한 제한으로 작업을 실행하지 못했습니다."),
        ("schema", "입력 형식 검증 실패로 작업을 중단했습니다."),
    ):
        if prefix in code:
            return msg
    return f"실행 제약 조건({code})에 의해 중단되었습니다." if code else "실행 제약 조건에 의해 중단되었습니다."


def _build_state_view(gstate: R1GraphState, ctx: _RunContext) -> StateView:
    st = ctx.agent_state
    constraints = ctx.constraints
    deadline = ctx.deadline
    pending_names = tuple(tc.function.name for tc in (st.pending_tool_calls or []))
    pending_ids = tuple(tc.id for tc in (st.pending_tool_calls or []))
    features = {}
    if adaptive_evidence_policy_enabled() or action_policy_enabled():
        from app.runtime.grounded_synthesis import policy_evidence_features

        features = policy_evidence_features(st)
    if action_policy_enabled():
        from app.runtime.semantic_memory import approved_scope

        historical = re.search(r'\b(?:previous|remember|earlier|what did we decide)\b|이전|기억|지난|과거',st.request_message or '',re.I)
        protected=features['protected_workflow'] or features['evidence_incomplete'] or st.service_id=='hd2ai-public'
        can_fit=_estimate_tokens(st.messages)<=constraints.context_budget_tokens
        features.update(can_retrieve_memory=bool(st.archive_ref and not st.semantic_memory_checked and historical
                        and tuple(st.archive_ref['key'][:3])==approved_scope()),
                        can_prepare_read=bool(_planned_reads(st,constraints)[0]),
                        can_verify_packet=can_fit and not protected and features['verification_required'] and bool(features['evidence_count']),
                        can_abstain=_abstain_replacement_allowed() and not protected and not features['verification_required'] and
                        features['evidence_count']==0 and features['retrieval_complete'],
                        can_direct_answer=can_fit and not protected and not constraints.allowed_tools and
                        not features['references_requested'] and not features['verification_required'] and features['evidence_count'] is None)
    return StateView(
        run_id=st.run_id,
        service_id=st.service_id or constraints.service_id,
        step_count=st.step_count,
        tool_call_count=st.tool_call_count,
        elapsed_seconds=deadline.elapsed_seconds(),
        remaining_time_budget_seconds=deadline.remaining_seconds(),
        estimated_context_tokens=_estimate_tokens(st.messages),
        has_pending_tool_calls=bool(st.pending_tool_calls),
        pending_tool_names=pending_names,
        pending_tool_call_ids=pending_ids,
        pending_tool_count=len(pending_names),
        has_final_answer=bool(st.final_answer is not None and not st.pending_tool_calls),
        context_compacted=bool(gstate.get("context_compacted", False)),
        fallback_count=int(gstate.get("fallback_count", 0)),
        reasoning_effort=st.reasoning_effort or constraints.default_reasoning_effort,
        rejected_signatures=frozenset(gstate.get("rejected_signatures", [])),
        last_tool_quality=(gstate.get("last_tool_meta") or {}).get("quality"),
        extra_features=MappingProxyType(features),
    )


_FILE_WRITE_TOOLS = {"workspace_create_file", "workspace_create_document", "workspace_update_document", "workspace_patch_file"}


def _written_files(st, tool_messages):
    """artifact.file payloads for successful workspace writes in ``tool_messages`` (WP-07)."""

    events = []
    workspace_id = getattr(st, "workspace_id", None)
    scope = getattr(st, "execution_scope", None)
    if not workspace_id or scope is None:
        return events
    for message in tool_messages:
        raw_name = message.name or ""
        # HF02 FIX-03: ``workspace.<op>`` is the canonical name of capability ``workspace_<op>``;
        # ``builtin.workspace_<op>`` (pre-HF02) still resolves through the last segment.
        if raw_name.startswith("workspace."):
            name = "workspace_" + raw_name[len("workspace."):]
        else:
            name = raw_name.rsplit(".", 1)[-1]
        if name not in _FILE_WRITE_TOOLS:
            continue
        try:
            payload = json.loads(message.content or "{}")
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(payload, dict):
            continue
        result = payload.get("result") if isinstance(payload.get("result"), dict) else payload
        if result.get("error") or payload.get("error") or result.get("saved") is False or result.get("pending_client_write"):
            continue
        file_id = result.get("file_id") or ((result.get("file") or {}).get("file_id") if isinstance(result.get("file"), dict) else None)
        if not file_id:
            continue
        try:
            from app.workspace.runtime import get_runtime

            identity = get_runtime().manager.get_file_metadata(workspace_id, str(file_id), scope)
        except Exception:  # noqa: BLE001 - not readable in this scope: not announced
            continue
        events.append({
            "workspace_id": workspace_id,
            "file_id": identity.file_id,
            "name": identity.name,
            "path": identity.relative_path or identity.path.lstrip("/"),
            "revision": identity.revision,
            "mime_type": identity.mime_type,
            "size_bytes": identity.size_bytes,
            "content_hash": identity.content_hash,
            "operation": "update" if name in ("workspace_update_document", "workspace_patch_file") else "create",
            "tool_name": name,
            "tool_call_id": message.tool_call_id,
        })
    return events


async def _emit_with_fence(ctx: _RunContext, event_name: str, data: Dict[str, Any]) -> None:
    if ctx.fence.is_terminal:
        ctx.fence.record_late_result()
        return
    if ctx.emit is not None:
        res = ctx.emit(event_name, data)
        if asyncio.iscoroutine(res):
            await res


_CF_REASONS = {
    "artifact_incomplete": "본문이 끝까지 생성되지 않음", "artifact_empty": "본문이 비어 있음",
    "artifact_too_large": "본문이 너무 큼", "artifact_path_invalid": "경로가 올바르지 않음",
    "artifact_format_unsupported": "지원하지 않는 형식", "no_artifact_block": "문서 블록이 없음",
}


async def _propose_node(gstate: R1GraphState, config: RunnableConfig) -> Dict[str, Any]:
    ctx = _ctx_from_config(config)
    st = ctx.agent_state
    if st.steering_queue and not ctx.fence.is_terminal:
        queued = st.steering_queue[:]
        st.steering_queue.clear()
        superseded = {call.id for call in st.pending_tool_calls}
        if superseded:
            st.messages = [m for m in st.messages if not (m.role == "tool" and m.tool_call_id in superseded)]
            st.traces = [t for t in st.traces if not (
                t.tool_call_id in superseded and t.error_code in ("approval_required", "awaiting_approval")
            )]
            for call in st.pending_tool_calls:
                st.messages.append(GatewayMessage(
                    role="tool", name=call.function.name, tool_call_id=call.id,
                    content=json.dumps({"error": True, "code": "superseded_by_steering"}),
                ))
            st.pending_tool_calls = []
            grants = getattr(st.shared_runtime, "approval_grants", None)
            if grants is not None:
                grants.clear()
        st.final_answer = None
        for item in queued:
            st.current_user_instruction = item["instruction"]
            st.messages.append(GatewayMessage(role="user", content=item["instruction"]))
            await _emit_with_fence(ctx, "run.steering", {
                "run_id": st.run_id, "steering_id": item["steering_id"], "status": "applied",
            })
    trace = list(gstate.get("node_trace", []))
    trace.append("propose")
    sv = _build_state_view(gstate, ctx)
    proposal = ctx.policy.propose(sv, ctx.constraints)
    return {
        "node_trace": trace,
        "proposal": proposal,
        "step_index": int(gstate.get("step_index", 0)) + 1,
    }


async def _validate_node(gstate: R1GraphState, config: RunnableConfig) -> Dict[str, Any]:
    ctx = _ctx_from_config(config)
    trace = list(gstate.get("node_trace", []))
    trace.append("validate")
    st = ctx.agent_state
    constraints_spec = ctx.constraints
    proposal: PolicyProposal = gstate["proposal"]  # type: ignore[assignment]
    sv = _build_state_view(gstate, ctx)

    vres = ctx.validator.validate(
        proposal,
        sv,
        constraints_spec,
        pending_tool_calls=st.pending_tool_calls if proposal.chosen_action == ActionType.CALL_TOOLS.value else None,
        deadline_monotonic=ctx.deadline.deadline_monotonic,
    )
    rejected_sigs = list(gstate.get("rejected_signatures", []))
    last_fb_reason = gstate.get("last_fallback_reason")
    va: Optional[ValidatedAction] = vres.validated_action

    if not vres.accepted or va is None:
        fb: FallbackAction = vres.fallback_action or FallbackAction(
            action=ActionType.TERMINATE.value,
            reason_code=vres.reason_code or "validation_rejected",
        )
        fb_vres = ctx.validator.validate_fallback(
            fb,
            sv,
            constraints_spec,
            deadline_monotonic=ctx.deadline.deadline_monotonic,
        )
        if not fb_vres.accepted or fb_vres.validated_action is None:
            term_fb = fb_vres.fallback_action or FallbackAction(
                action=ActionType.TERMINATE.value,
                reason_code=fb_vres.reason_code or "fallback_rejected",
            )
            term_res = ctx.validator.validate_fallback(
                term_fb, sv, constraints_spec, deadline_monotonic=ctx.deadline.deadline_monotonic
            )
            va = term_res.validated_action
        else:
            va = fb_vres.validated_action
        # Record argument- & condition-aware rejected signature (FIX-06)
        if va is None or va.action != ActionType.COMPACT_CONTEXT.value:
            rejected_sigs.append(
                proposal.signature(
                    pending_tool_calls=st.pending_tool_calls if proposal.chosen_action == ActionType.CALL_TOOLS.value else None,
                    state_view=sv,
                )
            )
        last_fb_reason = (va.reason_code if va else None) or fb.reason_code or vres.reason_code

    assert va is not None, "ActionValidator must always produce a ValidatedAction"

    decision_id = f"{st.run_id}-dec-{gstate['step_index']}"
    dec_record = {
        "decision_id": decision_id,
        "step_index": gstate["step_index"],
        "chosen_action": proposal.chosen_action,
        "proposed_parameters": dict(proposal.proposed_parameters),
        "action_probability": proposal.action_probability,
        "validator_result": vres.to_dict(),
        "effective_action": va.action,
        "fallback_applied": va.fallback_applied,
    }
    decision_records = list(gstate.get("decision_records", []))
    decision_records.append(dec_record)

    emitted_count = int(gstate.get("emitted_event_count", 0))
    if ctx.trajectory_logger is not None:
        ctx.trajectory_logger.log_decision(
            trajectory_id=gstate["trajectory_id"],
            run_id=st.run_id,
            decision_id=decision_id,
            step_index=gstate["step_index"],
            decision_type=proposal.decision_type,
            state_features=sv.to_features_dict(),
            allowed_actions=sorted(constraints_spec.allowed_actions),
            constraints=constraints_spec.to_summary_dict(),
            chosen_action=proposal.chosen_action,
            proposed_parameters=proposal.proposed_parameters,
            behavior_policy_version=proposal.behavior_policy_version,
            config_digest=constraints_spec.digest(),
            action_probability=proposal.action_probability,
            validator_result=vres.to_dict(),
            owner_id=constraints_spec.owner_id,
            service_id=constraints_spec.service_id,
            tenant_id=st.tenant_id,
        )
        emitted_count += 1

    approved_budget = gstate.get("approved_context_budget")
    if va.action in (ActionType.CALL_MODEL.value, ActionType.DEFAULT_CONFIG.value) and "context_budget_tokens" in va.parameters:
        approved_budget = int(va.parameters["context_budget_tokens"])

    return {
        "node_trace": trace,
        "validation": vres,
        "validated_action": va,
        "approved_context_budget": approved_budget,
        "emitted_event_count": emitted_count,
        "fallback_applied_any": bool(gstate.get("fallback_applied_any", False) or va.fallback_applied),
        "last_fallback_reason": last_fb_reason,
        "rejected_signatures": rejected_sigs,
        "decision_id": decision_id,
        "decision_records": decision_records,
    }


async def _execute_node(gstate: R1GraphState, config: RunnableConfig) -> Dict[str, Any]:
    ctx = _ctx_from_config(config)
    trace = list(gstate.get("node_trace", []))
    trace.append("execute")
    st = ctx.agent_state
    constraints_spec = ctx.constraints
    run_deadline = ctx.deadline
    run_fence = ctx.fence
    va: ValidatedAction = gstate["validated_action"]  # type: ignore[assignment]
    action = va.action
    params = dict(va.parameters)
    fallback_applied = va.fallback_applied
    decision_id = gstate["decision_id"]
    action_id = f"{decision_id}-act"
    act_start = ctx.clock.monotonic()

    fallback_count = int(gstate.get("fallback_count", 0))
    if fallback_applied:
        fallback_count += 1

    if run_fence.is_terminal:
        run_fence.record_late_result()
        return {"node_trace": trace, "terminal_status": run_fence.terminal_state}
    if st.steering_queue and action == ActionType.CALL_TOOLS.value:
        # The previous safe boundary passed before the request arrived. No call in this batch started.
        return {"node_trace": trace, "terminal_status": None}

    emitted_count = int(gstate.get("emitted_event_count", 0))
    if ctx.trajectory_logger is not None:
        ctx.trajectory_logger.log_action(
            trajectory_id=gstate["trajectory_id"],
            run_id=st.run_id,
            decision_id=decision_id,
            action_id=action_id,
            executed_action=action,
            executed_parameters=params,
            fallback_applied=fallback_applied,
            owner_id=constraints_spec.owner_id,
            service_id=constraints_spec.service_id,
            tenant_id=st.tenant_id,
        )
        emitted_count += 1

    outcome = "success"
    terminal_status: Optional[str] = None
    collected_token_usage: Dict[str, int] = {}
    usage_start = len((st.context_report or {}).get("model_usage", []))

    def end_for_budget(kind, code):
        covered = [document for document in st.document_coverage.documents.values() if document.ranges]
        has_evidence = bool(covered or (st.evidence is not None and st.evidence.covered))
        if has_evidence and run_fence.try_finalize("partial"):
            st.status = "partial"
            st.runtime_partial_reasons[f"budget_exhausted:{kind}"] = _constraint_termination_message(code)
            if not st.final_answer:
                st.final_answer = (
                    "실행 한도에 도달했습니다. 확인한 자료 범위는 문서 커버리지에 표시됩니다."
                )
        elif not has_evidence and run_fence.try_finalize("failed"):
            st.status = "failed"
            st.final_answer = None
            st.error = {"code": code, "message": _constraint_termination_message(code)}
        st.pending_tool_calls = []
        if kind == "time" and st.status == "failed":
            return "timeout", "timeout"
        return st.status, st.status

    context_compacted = bool(gstate.get("context_compacted", False))
    last_tool_meta = gstate.get("last_tool_meta")
    attempted_sigs = list(gstate.get("attempted_tool_sigs", []))
    escalations_used = int(gstate.get("escalations_used", 0))
    fallback_records = list(gstate.get("fallback_records", []))

    try:
        if action in (ActionType.CALL_MODEL.value, ActionType.DEFAULT_CONFIG.value, ActionType.SAFE_RESPOND.value,
                      ActionType.VERIFY.value, ActionType.DIRECT_ANSWER.value):
            if run_deadline.is_expired():
                raise TimeoutError("run_deadline_exceeded")

            is_safe_respond = action == ActionType.SAFE_RESPOND.value
            effective_effort = (
                "off"
                if is_safe_respond
                else (
                    params.get("reasoning_effort", constraints_spec.default_reasoning_effort)
                    if action in (ActionType.DEFAULT_CONFIG.value, ActionType.CALL_MODEL.value)
                    else st.reasoning_effort
                )
            )
            effective_ctx_budget = params.get("context_budget_tokens")
            if action == ActionType.VERIFY.value:
                params['evidence_strategy'] = EvidenceStrategy.SELECTIVE_VERIFICATION.value
            if action in (ActionType.DIRECT_ANSWER.value,ActionType.VERIFY.value):
                effective_ctx_budget = constraints_spec.context_budget_tokens
            if is_safe_respond:
                # WO-B01-S04-NATIVE-HF01 (UAT-011): close any dangling assistant(tool_calls)
                # before synthesizing the Safe Response, and instruct the model to emit only
                # a clean final user answer with completed scope (zero internal reasoning monologue).
                dangling_calls = list(st.pending_tool_calls or [])
                if not dangling_calls and st.messages and getattr(st.messages[-1], "tool_calls", None):
                    dangling_calls = list(st.messages[-1].tool_calls or [])
                for pending_tc in dangling_calls:
                    tc_id = getattr(pending_tc, "id", None) or (pending_tc.get("id") if isinstance(pending_tc, dict) else None)
                    tc_fn = getattr(pending_tc, "function", None)
                    tc_name = getattr(tc_fn, "name", None) if tc_fn is not None else (
                        (pending_tc.get("function") or {}).get("name") if isinstance(pending_tc, dict) else "tool"
                    )
                    if tc_id:
                        st.messages.append(
                            GatewayMessage(
                                role="tool",
                                content=json.dumps(
                                    {"error": True, "code": gstate.get("last_fallback_reason") or "tool_budget_exhausted"},
                                    ensure_ascii=False,
                                ),
                                tool_call_id=str(tc_id),
                                name=str(tc_name or "tool"),
                            )
                        )
                st.pending_tool_calls = []
                st.messages.append(
                    GatewayMessage(
                        role="system",
                        content=(
                            "도구 호출 예산 또는 실행 시간 제한에 도달하여 추가 도구 호출이 중단되었습니다. "
                            "내부 추론이나 계획 독백 없이, 지금까지 확보한 근거만을 바탕으로 "
                            "완료된 범위와 미확인 범위를 구분하여 사용자에게 전달할 최종 답변만 간결하게 작성하세요."
                        ),
                    )
                )

            await _emit_with_fence(ctx, "step.started", {"step": st.step_count + 1})
            await _emit_with_fence(
                ctx,
                "model.started",
                {"step": st.step_count + 1, "reasoning_effort": effective_effort or "default"},
            )

            answer_parts: List[str] = []
            has_streamed_delta = False
            is_pseudo_tool = False

            async def on_delta(chunk: str):
                nonlocal has_streamed_delta, is_pseudo_tool
                answer_parts.append(chunk)
                if "<tool_call" in chunk or "<function" in chunk or re.search(r"<\s*(?:tool_call|function\b)", "".join(answer_parts), re.I):
                    is_pseudo_tool = True
                if is_pseudo_tool:
                    return
                has_streamed_delta = True
                await _emit_with_fence(ctx, "answer.delta", {"delta": chunk, "step": st.step_count})

            async def on_reasoning_delta(chunk: str):
                await _emit_with_fence(ctx, "reasoning.delta", {"delta": chunk, "step": st.step_count})

            async with asyncio.timeout(run_deadline.remaining_seconds()):
                res = await model_node(
                    st,
                    on_delta=on_delta,
                    on_reasoning_delta=on_reasoning_delta,
                    context_budget_override=effective_ctx_budget,
                    reasoning_effort_override=effective_effort,
                    disable_tools=is_safe_respond or action == ActionType.DIRECT_ANSWER.value,
                    **({"evidence_strategy_override": params["evidence_strategy"]} if "evidence_strategy" in params else {}),
                    **({'allowed_tools_override':constraints_spec.allowed_tools} if action_policy_enabled() or
                       os.environ.get('AGCORE_FILTER_SCHEMA_TO_CONSTRAINTS','').lower() in {'1','true','yes'} else {}),
                )

            raw_usage = res.get("usage") or (
                getattr(st.custom_client, "last_usage", None) if st.custom_client is not None else None
            )
            if isinstance(raw_usage, dict):
                for k in ("input_tokens", "output_tokens", "total_tokens"):
                    v = raw_usage.get(k)
                    if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                        collected_token_usage[k] = v
                        st.usage[k] = int(st.usage.get(k, 0)) + v

            if run_fence.is_terminal:
                run_fence.record_late_result()
                return {"node_trace": trace, "terminal_status": run_fence.terminal_state}

            if st.steering_queue and not res.get("pending_tool_calls"):
                st.step_count = res["step_count"]
                st.final_answer = None
                return {"node_trace": trace, "terminal_status": None}
            st.messages = res["messages"]
            st.step_count = res["step_count"]
            st.pending_tool_calls = res.get("pending_tool_calls", [])
            st.usage["tool_proposals"] = st.usage.get("tool_proposals", 0) + len(st.pending_tool_calls)
            if "enrichment_attempts" in res:
                st.enrichment_attempts = int(res["enrichment_attempts"] or 0)
            if "enrichment_attempted_keys" in res:
                st.enrichment_attempted_keys = list(res["enrichment_attempted_keys"] or [])
            if res.get("model_label"):
                st.model_label = res["model_label"]
            if "final_answer" in res:
                st.final_answer = res["final_answer"]
                incomplete = list(st.document_coverage.unverified_full_reads())
                if incomplete:
                    st.runtime_partial_reasons["incomplete_read"] = ", ".join(incomplete)

            await _emit_with_fence(
                ctx,
                "model.completed",
                {
                    "step": st.step_count,
                    "has_tool_calls": bool(st.pending_tool_calls),
                    "reasoning_effort": st.reasoning_effort or "default",
                    # FIX-09: user-visible tool exposure state for this call (mode, counts, reasons).
                    **({"tool_exposure": {key: (st.context_report or {}).get("tool_exposure", {}).get(key) for key in (
                        "mode", "authorized_tools", "model_visible_tools", "fallback_reasons",
                        "context_window_tokens", "provider_max_tools", "schema_context_ratio")}}
                       if (st.context_report or {}).get("tool_exposure") else {}),
                },
            )

            if not st.pending_tool_calls:
                escalated = False
                if action != ActionType.SAFE_RESPOND.value and not st.runtime_partial_reasons:
                    should_esc, esc_prompt = EscalationGate.evaluate(
                        last_tool_meta,
                        set(attempted_sigs),
                        set(constraints_spec.allowed_tools),
                        escalations_used,
                        budget=1,
                    )
                    if should_esc and esc_prompt and st.step_count + 1 < constraints_spec.max_steps:
                        escalations_used += 1
                        last_tool_meta = None
                        st.final_answer = None
                        st.messages.append(GatewayMessage(role="user", content=esc_prompt))
                        escalated = True
                if not escalated:
                    from app.gateway.client import _separate_think_tags
                    raw_answer = st.final_answer if st.final_answer is not None else "".join(answer_parts)
                    answer, _ = _separate_think_tags(raw_answer)
                    st.final_answer = answer if answer.strip() else ""
                    if answer and re.search(r"<\s*(?:tool_call|function\b)", answer, re.I):
                        if run_fence.try_finalize("failed"):
                            st.status = "failed"
                            st.final_answer = None
                            st.error = {
                                "code": "model_tool_syntax_in_answer",
                                "message": "도구 예산 또는 답변 검증으로 작업을 완료하지 못했습니다.",
                            }
                            terminal_status = "failed"
                            outcome = "failed"
                    else:
                        if st.citations and answer:
                            from app.runtime.tasks.presentation import legacy_citations

                            answer, _ = legacy_citations(
                                {
                                    "answer": answer,
                                    "document_titles": st.document_titles,
                                    "entries": [
                                        {"doc_id": c["doc_id"], "chunk_id": c["chunk_id"], "source": {"page": c.get("page")}}
                                        for c in st.citations
                                    ],
                                }
                            )
                            st.final_answer = answer
                        if answer:
                            if not has_streamed_delta:
                                await _emit_with_fence(ctx, "answer.delta", {"delta": answer, "step": st.step_count})
                            else:
                                citation_tail = answer[len("".join(answer_parts)):]
                                if citation_tail:
                                    await _emit_with_fence(ctx, "answer.delta", {"delta": citation_tail, "step": st.step_count})
            await _emit_with_fence(ctx, "step.completed", {"step": st.step_count})

            if action == ActionType.SAFE_RESPOND.value and terminal_status is None:
                exhausted = {"tool_call_budget_exceeded": "tool_calls", "step_budget_exceeded": "steps",
                             "timeout_exceeded": "time"}.get(gstate.get("last_fallback_reason"))
                if exhausted:
                    terminal_status, outcome = end_for_budget(exhausted, gstate["last_fallback_reason"])
                elif (st.final_answer or "").strip():
                    safe_state = (
                        "partial"
                        if (
                            params.get("terminal_status") == "partial"
                            or st.verification_partial_reasons
                            or (st.evidence is not None and st.evidence.incomplete)
                            or gstate.get("last_fallback_reason") in {
                                "tool_call_budget_exceeded",
                                "step_budget_exceeded",
                                "timeout_exceeded",
                            }
                        )
                        else "completed"
                    )
                    if run_fence.try_finalize(safe_state):
                        st.status = safe_state
                        terminal_status = safe_state
                        outcome = "partial" if safe_state == "partial" else "success"
                else:
                    if run_fence.try_finalize("failed"):
                        st.status = "failed"
                        st.error = {
                            "code": gstate.get("last_fallback_reason") or "empty_safe_response",
                            "message": "안전 응답 생성 결과가 비어 있습니다.",
                        }
                        terminal_status = "failed"
                        outcome = "failed"

        elif action == ActionType.CALL_TOOLS.value:
            if run_deadline.is_expired():
                raise TimeoutError("run_deadline_exceeded")

            validated_tc_objs = [
                ToolCall(
                    id=vtc.tool_call_id,
                    function=FunctionCall(name=vtc.tool_name, arguments=vtc.arguments_json),
                )
                for vtc in va.validated_tool_calls
            ]
            if not validated_tc_objs:
                raise RuntimeError("validated_action_missing_tool_calls")

            for tc in validated_tc_objs:
                await _emit_with_fence(
                    ctx,
                    "tool.started",
                    {
                        "step": st.step_count,
                        "tool_name": tc.function.name,
                        "tool_call_id": tc.id,
                        "arguments": sanitize_value(tc.function.arguments, key_hint="arguments"),
                    },
                )

            tool_timeout = run_deadline.cap_timeout(settings.TOOL_TIMEOUT_SECONDS)
            previous_task_state = st.task_state
            task_token = active_task_run.set(st)
            try:
                async with asyncio.timeout(run_deadline.remaining_seconds()):
                    t_res = await tool_node(
                        st,
                        validated_calls=validated_tc_objs,
                        constraints=constraints_spec,
                        timeout_override=tool_timeout,
                        approved_context_budget=gstate.get("approved_context_budget"),
                    )
            finally:
                active_task_run.reset(task_token)

            if run_fence.is_terminal:
                run_fence.record_late_result()
                return {"node_trace": trace, "terminal_status": run_fence.terminal_state}

            st.messages = t_res["messages"]
            st.durable_evidence = t_res.get("durable_evidence", st.durable_evidence)
            st.tool_call_count = t_res["tool_call_count"]
            st.traces = t_res.get("traces", st.traces)
            st.citations = t_res.get("citations", st.citations)
            if any(item.error_code in {"http_429", "gateway_http_429", "qa_gateway_slot_busy"}
                   for item in st.traces):
                raise GatewayStreamError("http_429")
            if st.task_state is not previous_task_state:
                await _emit_with_fence(ctx, "run.task_state", {"run_id": st.run_id, "task_state": st.task_state})
            if t_res.get("evidence") is not None:
                st.evidence = t_res["evidence"]
                if st.evidence.requested:
                    await _emit_with_fence(
                        ctx,
                        "evidence.coverage",
                        {
                            "step": st.step_count,
                            "status": st.evidence.status,
                            "requested": st.evidence.requested,
                            "covered": st.evidence.covered,
                            "missing": st.evidence.missing,
                            "failed": st.evidence.failed,
                            "missing_references": st.evidence.missing_references(),
                            "partial_reasons": st.evidence.reasons(),
                            "enrichment_attempts": st.evidence.enrichment.attempts,
                        },
                    )
            st.pending_tool_calls = []

            stop = next((tr for tr in st.traces[-len(validated_tc_objs):] if tr.error_code == "recovery_limit_exceeded"), None)
            if stop is not None and run_fence.try_finalize("failed"):
                # FIX-02 §2.3: Stop & Report - no further dispatch or hint, never reported as completed.
                from app.runtime.recovery import failure_counts, fingerprint

                count, cause = failure_counts(st.traces[:-len(validated_tc_objs)]).get(
                    fingerprint(stop.tool_name, stop.arguments or {}),
                    (0, None))
                st.status = "failed"
                st.final_answer = None
                st.error = {
                    "code": "recovery_limit_exceeded",
                    "message": "같은 요청이 반복해서 실패하여 실행을 중단했습니다.",
                    "retryable": False,
                    "context": {"tool": stop.tool_name, "previous_code": cause, "attempts": count + 1},
                }
                terminal_status = "failed"

            recent_traces = st.traces[-len(validated_tc_objs):]
            any_tool_err = False
            any_tool_unknown = False
            for tr in recent_traces:
                is_err = tr.status == "failed"
                if is_err:
                    any_tool_err = True
                elif tr.status != "completed":
                    any_tool_unknown = True
                sig = f"{tr.tool_name}:{json.dumps(tr.arguments or {}, sort_keys=True, ensure_ascii=False)}"
                if sig not in attempted_sigs:
                    attempted_sigs.append(sig)
                await _emit_with_fence(
                    ctx,
                    "tool.completed",
                    {
                        "step": st.step_count,
                        "tool_name": tr.tool_name,
                        "tool_call_id": tr.tool_call_id,
                        "is_error": is_err,
                        "status": tr.status,
                        "error_code": tr.error_code,
                        "duration_ms": tr.duration_ms,
                        "result_size_bytes": tr.result_size_bytes,
                    },
                )
            # CP-03 #5: Emit Canvas artifact SSE events into the unified Agent SSE stream
            recent_tool_msgs = [m for m in st.messages[-len(validated_tc_objs):] if m.role == "tool"]
            # WO-PRERELEASE-01 WP-07: register files a workspace write really produced. The file
            # is looked up in the workspace (caller scope), never taken from model text.
            for file_event in _written_files(st, recent_tool_msgs):
                await _emit_with_fence(ctx, "artifact.file", file_event)
            for tmsg in recent_tool_msgs:
                tname = tmsg.name or ""
                if not tname.startswith("canvas."):
                    continue
                try:
                    tpayload = json.loads(tmsg.content or "{}")
                except Exception:
                    tpayload = {}
                if not isinstance(tpayload, dict):
                    continue
                if tpayload.get("error"):
                    await _emit_with_fence(
                        ctx,
                        "artifact.error",
                        {
                            "tool_name": tname,
                            "tool_call_id": tmsg.tool_call_id,
                            "code": tpayload.get("code") or "canvas_tool_error",
                            "message": tpayload.get("message") or "canvas tool failed",
                        },
                    )
                    continue
                art = tpayload.get("artifact") if isinstance(tpayload.get("artifact"), dict) else {}
                art_id = art.get("artifact_id") or tpayload.get("artifact_id")
                if tname in ("canvas.create_artifact", "canvas.load_from_workspace") and art_id:
                    await _emit_with_fence(
                        ctx,
                        "artifact.created",
                        {
                            "artifact_id": art_id,
                            "title": art.get("title"),
                            "artifact_type": art.get("artifact_type"),
                            "revision": art.get("current_revision", 1),
                            "workspace_id": art.get("workspace_id") or st.workspace_id,
                            "conversation_id": art.get("conversation_id") or st.conversation_id,
                            "tool_call_id": tmsg.tool_call_id,
                        },
                    )
                elif tname == "canvas.propose_edit" and art_id:
                    prop = tpayload.get("proposal") if isinstance(tpayload.get("proposal"), dict) else {}
                    await _emit_with_fence(
                        ctx,
                        "artifact.edit.proposed",
                        {
                            "artifact_id": art_id,
                            "proposal_id": prop.get("proposal_id") or tpayload.get("proposal_id"),
                            "base_revision": prop.get("base_revision"),
                            "tool_call_id": tmsg.tool_call_id,
                        },
                    )
                elif tname == "canvas.apply_edit" and art_id:
                    await _emit_with_fence(
                        ctx,
                        "artifact.edit.applied",
                        {
                            "artifact_id": art_id,
                            "revision": art.get("current_revision"),
                            "tool_call_id": tmsg.tool_call_id,
                        },
                    )
                elif tname in ("canvas.restore_revision", "canvas.save_to_workspace") and art_id:
                    await _emit_with_fence(
                        ctx,
                        "artifact.updated",
                        {
                            "artifact_id": art_id,
                            "revision": art.get("current_revision") or tpayload.get("artifact_revision"),
                            "save_state": tpayload.get("save_state"),
                            "workspace_id": tpayload.get("workspace_id") or art.get("workspace_id") or st.workspace_id,
                            "tool_call_id": tmsg.tool_call_id,
                        },
                    )
            if getattr(st.shared_runtime, "pending_approval", None) is not None:
                remaining = t_res.get("approval_batch_remaining", validated_tc_objs)
                if st.steering_queue:
                    st.shared_runtime.pending_approval = None
                    st.pending_tool_calls = remaining
                    outcome = "steering_queued"
                else:
                    # Keep the denied call and undispatched tail, never earlier completed calls.
                    st.status = "awaiting_approval"
                    st.paused_tool_calls = remaining
                    terminal_status = "awaiting_approval"
                    outcome = "awaiting_approval"
            elif st.summary_deadline_reached:
                # A cancelled provider request may still occupy the transport. Deliver the verified
                # prefix, if any, without attempting another model call in this run.
                st.final_answer = st.summary_partial_text
                if st.final_answer and run_fence.try_finalize("partial"):
                    st.status = terminal_status = outcome = "partial"
                elif not st.final_answer and run_fence.try_finalize("failed"):
                    st.status = terminal_status = outcome = "failed"
                    st.error = {"code": "tool_timeout", "message": "The document summary reached the tool deadline."}
            elif any_tool_err:
                outcome = "failed"
            elif any_tool_unknown:
                outcome = "UNKNOWN"
            else:
                outcome = "success"
            for msg in reversed(st.messages):
                if msg.role == "tool":
                    last_tool_meta = PostCallAdapter.inspect(
                        msg.name or "", msg.content or "", is_error=any_tool_err
                    )
                    break

        elif action == ActionType.PREPARE_READ.value:
            calls, keys = _planned_reads(st, constraints_spec)
            st.recovery_planned = True
            st.step_count += 1
            if calls:
                st.pending_tool_calls = calls
                st.messages.append(GatewayMessage(role='assistant',tool_calls=calls))
                st.enrichment_attempts += len(keys)
                st.enrichment_attempted_keys.extend(keys)
            else:
                outcome = 'unavailable'

        elif action == ActionType.RETRIEVE_MEMORY.value:
            from app.runtime.conversation_archive import archive
            from app.runtime.semantic_memory import read_context

            st.semantic_memory_checked = True
            st.step_count += 1
            ref=st.archive_ref
            if ref:
                text=await asyncio.to_thread(read_context,archive(),tuple(ref['key']),ref['branch_id'],st.workspace_id,
                                             ref['message_id'],st.request_message)
                if text:
                    st.messages.append(GatewayMessage(role='system',content=text))
                else:
                    outcome='no_memory'

        elif action == ActionType.ABSTAIN.value:
            from app.runtime.grounded_synthesis import packet_for

            packet=packet_for(st.messages,st.request_message,inspect_only=True)
            if _abstain_replacement_allowed() and packet and packet.retrieval_complete and not packet.passages:
                st.final_answer=packet.abstention()
                st.messages.append(GatewayMessage(role='assistant',content=st.final_answer))
                await _emit_with_fence(ctx,'answer.delta',{'delta':st.final_answer,'step':st.step_count})
                if run_fence.try_finalize('completed'):
                    st.status='completed'
                    terminal_status='completed'
                outcome='insufficient_evidence'
            else:
                terminal_status='failed'
                outcome='state_changed'

        elif action == ActionType.COMPACT_CONTEXT.value:
            target_budget = int(params.get("target_budget_tokens", constraints_spec.context_budget_tokens))
            from app.runtime.tool_evidence import project

            compact_history = project(st.messages, st.durable_evidence, retain_latest_slice=False)
            strategy=os.environ.get('AGCORE_CONTEXT_SELECTION','').lower()
            if strategy in ('priority','relevance','utility') and not (st.evidence and st.evidence.incomplete):
                from app.runtime.context_selection import select_context

                selection=select_context(compact_history,target_budget,context_manager.estimate_message_tokens,strategy)
                st.messages, _ = context_manager.compact_with_report(
                    selection.messages, budget_tokens=target_budget, route=st.service_id, preserve_mandatory=True,
                )
                if st.context_report is not None:
                    st.context_report['fallback_context_selection']={'strategy':strategy,'used_tokens':selection.used_tokens,
                                                                    'dropped_turns':selection.dropped_turns}
            else:
                st.messages, _ = context_manager.compact_with_report(
                    compact_history,budget_tokens=target_budget,route=st.service_id,preserve_mandatory=True,
                )
            context_compacted = True

        elif action == ActionType.RECOVER_TOOL_ARGS.value:
            # FIX-06: Feed structured recoverable validation error back to LLM so existing recovery cycle can correct arguments
            rejected_by_id = {
                str(item.get("tool_call_id") or ""): item
                for item in (params.get("rejected_calls") or ())
            }
            for tc in list(st.pending_tool_calls):
                err_info = rejected_by_id.get(tc.id)
                err_msg = (
                    str(err_info.get("error") or "Invalid tool arguments JSON")
                    if err_info
                    else "Sibling tool call in batch had invalid arguments; retry with valid JSON arguments."
                )
                st.messages.append(
                    GatewayMessage(
                        role="tool",
                        tool_call_id=tc.id,
                        name=tc.function.name,
                        content=json.dumps(
                            {
                                "error": True,
                                "recoverable": True,
                                "code": "invalid_tool_arguments",
                                "message": err_msg,
                                "guidance": "Correct the tool arguments to valid JSON matching the schema and try again.",
                            },
                            ensure_ascii=False,
                        ),
                    )
                )
            st.pending_tool_calls = []
            outcome = "recovered"

        elif action == ActionType.DENY.value:
            outcome = "denied"
            terminal_status = "denied"
            if run_fence.try_finalize("failed"):
                st.status = "failed"
                st.error = {
                    "code": gstate.get("last_fallback_reason") or "permission_denied",
                    "message": "요청이 보안 및 권한 정책에 의해 차단되었습니다.",
                }
                st.final_answer = None
                st.pending_tool_calls = []

        elif action == ActionType.TERMINATE.value:
            tstat = params.get("terminal_status") or ("completed" if (st.final_answer or "").strip() else "failed")
            if tstat == "completed" and (st.pending_tool_calls or not (st.final_answer or "").strip()):
                tstat = "failed"
            # WO-R21-ADD-01: an answer with requested references still unread is `partial`, not `completed`.
            if tstat == "completed" and (
                st.verification_partial_reasons or (st.evidence is not None and st.evidence.incomplete)
            ):
                tstat = "partial"
            terminal_status = tstat
            if tstat == "completed":
                if run_fence.try_finalize("completed"):
                    st.status = "completed"
                    outcome = "success"
            elif tstat == "partial":
                if run_fence.try_finalize("partial"):
                    st.status = "partial"
                    outcome = "partial"
            elif tstat == "timeout":
                if run_fence.try_finalize("failed"):
                    st.status = "failed"
                    st.error = {"code": "run_timeout", "message": "실행 제한 시간을 초과했습니다."}
                    outcome = "timeout"
            else:
                if run_fence.try_finalize("failed"):
                    st.status = "failed"
                    reason_code = gstate.get("last_fallback_reason") or "terminated"
                    st.error = {
                        "code": reason_code,
                        "message": _constraint_termination_message(reason_code),
                    }
                    outcome = "failed"
            st.pending_tool_calls = []

    except TimeoutError:
        terminal_status, outcome = end_for_budget("time", "run_timeout")
    except BudgetRefused as refused:
        code = {"model_calls": "model_budget_exhausted", "tool_calls": "tool_budget_exhausted",
                "tokens": "token_budget_exhausted"}.get(refused.kind, refused.code)
        terminal_status, outcome = end_for_budget(refused.kind, code)
    except GatewayStreamError as gse:
        outcome = "failed"
        terminal_status = "failed"
        if run_fence.try_finalize("failed"):
            st.status = "failed"
            st.error = {
                "code": f"gateway_{gse.code}",
                "message": f"모델 게이트웨이 요청을 완료하지 못했습니다 ({gse.code}).",
            }
    except Exception as exc:
        outcome = "failed"
        terminal_status = "failed"
        from app.gateway.dispatch_budget import DispatchBudgetExceeded

        if isinstance(exc, DispatchBudgetExceeded):
            # U2.6 PRE-GATE FIX-05: no dispatch over budget; the run ends and is never reported as completed
            if run_fence.try_finalize("failed"):
                st.status = "failed"
                st.final_answer = None
                st.error = {"code": "dispatch_budget_exceeded", "message": "승인된 호출·토큰 예산을 초과하여 실행을 중단했습니다.",
                            "retryable": False, "context": {"reason": exc.reason, **exc.context}}
        elif getattr(exc, "code", None) == "provider_contract_unsatisfiable":
            # CLOSE-04 F02: exact, non-sensitive diagnostic (token counts only); nothing was sent.
            if run_fence.try_finalize("failed"):
                st.status = "failed"
                st.final_answer = None
                st.error = {"code": exc.code, "message": str(exc).split(": ", 1)[-1], "retryable": False}
        elif run_fence.try_finalize("failed"):
            st.status = "failed"
            from app.runtime.public_errors import public_error

            st.error = public_error(exc)  # never the raw exception text (internal URLs)

    if fallback_applied:
        fallback_records.append(
            {
                "decision_id": decision_id,
                "action": action,
                "reason_code": gstate.get("last_fallback_reason"),
                "outcome": outcome,
                "terminal_status": terminal_status,
            }
        )

    latency = max(0.0, ctx.clock.monotonic() - act_start)
    next_sv = _build_state_view(
        {
            **gstate,
            "context_compacted": context_compacted,
            "fallback_count": fallback_count,
            "last_tool_meta": last_tool_meta,
        },
        ctx,
    )

    if ctx.trajectory_logger is not None:
        emitted_count += 1
        out_features = next_sv.to_features_dict()
        dispatch_usage = (st.context_report or {}).get("model_usage", [])[usage_start:]
        if dispatch_usage:
            out_features["model_usage"] = dispatch_usage
        if terminal_status is not None:
            # CR-09: Record exact emitted Decision/Action/Outcome count in terminal Completion Metadata
            out_features["expected_event_count"] = emitted_count
            out_features["document_coverage"] = st.document_coverage.report()
            out_features["evidence_coverage"] = st.evidence.for_report() if st.evidence is not None else None
            out_features["partial_reasons"] = {
                **(st.evidence.reasons() if st.evidence is not None else {}),
                **st.verification_partial_reasons,
            }
        outcome_record = dict(
            trajectory_id=gstate["trajectory_id"],
            run_id=st.run_id,
            decision_id=decision_id,
            action_id=action_id,
            outcome=outcome,
            next_state_features=out_features,
            execution_latency=latency,
            token_usage=collected_token_usage,
            terminal_status=terminal_status,
            owner_id=constraints_spec.owner_id,
            service_id=constraints_spec.service_id,
            tenant_id=st.tenant_id,
        )
        if terminal_status not in {None, "awaiting_approval"} and ctx.terminal_outcome_sink is not None:
            ctx.terminal_outcome_sink(outcome_record)
        else:
            ctx.trajectory_logger.log_outcome(**outcome_record)

    decision_records=list(gstate.get('decision_records', []))
    if decision_records:
        decision_records[-1]={**decision_records[-1],'executed_action':action,'outcome':outcome,
            'next_state':next_sv.to_features_dict(),'latency_ms':round(latency*1000,2),'token_usage':collected_token_usage,
            'terminal_status':terminal_status,'allowed_actions':sorted(constraints_spec.allowed_actions)}
    return {
        "node_trace": trace,
        "decision_records": decision_records,
        "emitted_event_count": emitted_count,
        "context_compacted": context_compacted,
        "fallback_count": fallback_count,
        "last_tool_meta": last_tool_meta,
        "attempted_tool_sigs": attempted_sigs,
        "escalations_used": escalations_used,
        "fallback_records": fallback_records,
        "terminal_status": terminal_status,
    }


def _should_continue(gstate: R1GraphState, config: RunnableConfig) -> Literal["propose", "end"]:
    ctx = _ctx_from_config(config)
    if gstate.get("terminal_status") is not None or ctx.fence.is_terminal:
        return "end"
    if ctx.agent_state.status != "running":
        return "end"
    return "propose"


# Process-level compiled graph singleton (FIX-209: compile ONCE, reuse across all concurrent runs!)
_COMPILE_LOCK = threading.Lock()
_COMPILED_R1_GRAPH: Optional[Any] = None
_GRAPH_COMPILE_COUNT: int = 0


def get_graph_compile_count() -> int:
    return _GRAPH_COMPILE_COUNT



def _get_compiled_graph() -> Any:
    global _COMPILED_R1_GRAPH, _GRAPH_COMPILE_COUNT
    if _COMPILED_R1_GRAPH is not None:
        return _COMPILED_R1_GRAPH
    with _COMPILE_LOCK:
        if _COMPILED_R1_GRAPH is None:
            workflow = StateGraph(R1GraphState)
            workflow.add_node("propose", _propose_node)
            workflow.add_node("validate", _validate_node)
            workflow.add_node("execute", _execute_node)
            workflow.add_edge(START, "propose")
            workflow.add_edge("propose", "validate")
            workflow.add_edge("validate", "execute")
            workflow.add_conditional_edges("execute", _should_continue, {"propose": "propose", "end": END})
            _COMPILED_R1_GRAPH = workflow.compile()
            _GRAPH_COMPILE_COUNT += 1
        return _COMPILED_R1_GRAPH

class LangGraphR1Runtime:
    """Executes AgentState via the process-shared compiled LangGraph with Run-scoped RunnableConfig."""

    def __init__(
        self,
        *,
        policy: Optional[AGPolicy] = None,
        validator: Optional[ActionValidator] = None,
        trajectory_logger: Optional[TrajectoryLogger] = None,
        clock: Clock = system_clock,
    ):
        self.policy: AGPolicy = policy or DefaultAGPolicy()
        self.validator: ActionValidator = validator or ActionValidator()
        self.trajectory_logger: Optional[TrajectoryLogger] = trajectory_logger
        self.clock: Clock = clock

    async def execute(
        self,
        state: AgentState,
        constraints: ConstraintSpec,
        *,
        emit: Optional[Callable[[str, Dict[str, Any]], Any]] = None,
        trajectory_id: Optional[str] = None,
        deadline: Optional[HardDeadline] = None,
        fence: Optional[TerminalStateFence] = None,
        terminal_outcome_sink: Optional[Callable[[dict], None]] = None,
    ) -> R1GraphState:
        tid = trajectory_id or f"traj-{state.run_id}"
        run_deadline = deadline or HardDeadline(constraints.time_budget_seconds, clock=self.clock)
        run_fence = fence or TerminalStateFence()

        ctx = _RunContext(
            agent_state=state,
            constraints=constraints,
            deadline=run_deadline,
            fence=run_fence,
            policy=self.policy,
            validator=self.validator,
            trajectory_logger=self.trajectory_logger,
            clock=self.clock,
            emit=emit,
            terminal_outcome_sink=terminal_outcome_sink,
        )
        init: R1GraphState = {
            "trajectory_id": tid,
            "step_index": 0,
            "context_compacted": False,
            "fallback_count": 0,
            "fallback_applied_any": False,
            "last_fallback_reason": None,
            "rejected_signatures": [],
            "last_tool_meta": None,
            "attempted_tool_sigs": [],
            "escalations_used": 0,
            "node_trace": [],
            "decision_records": [],
            "fallback_records": [],
            "terminal_status": None,
            "approved_context_budget": None,
            "emitted_event_count": 0,
        }
        compiled = _get_compiled_graph()
        return await compiled.ainvoke(
            init,
            config={
                "configurable": {"run_ctx": ctx},
                "recursion_limit": max(25, constraints.max_steps * 4 + 10),
            },
        )
