"""Shared Model and Tool Execution Nodes for AGCore LangGraph R1 Runtime."""
import asyncio
import json
import os
from typing import Any, Dict, Optional
from app.gateway.client import AIGatewayClient, GatewayStreamError, gateway_client, gateway_for_service
from app.runtime.context import BudgetFocus, context_manager, is_context_overflow_error
from app.runtime.state import AgentState
from app.gateway.wire import ToolNameCodec
from app.runtime import tool_evidence
from app.schemas.gateway import GatewayMessage, ToolDefinition, ToolFunctionDefinition
from app.tools.dispatcher import dispatcher
from app.schemas.agent import ToolExecutionTrace
from app.adapters.document import document_owner_id, tool_token_budget
from app.core.auth import current_run_workspace_binding
from app.core.session_attachments import is_session_attachment
from app.config import settings
from app.knowledge.references import EvidenceTracker, SynthesisBudget, is_workspace_reference_id


OUTPUT_LIMIT_REASONS = frozenset({"length", "max_tokens", "output_limit"})
COMPLETE_FINISH_REASONS = frozenset({"stop", "end_turn", "tool_calls", "function_call"})
RATE_LIMIT_CODES = frozenset({"rate_limited", "provider_rate_limited", "rate_limit_exceeded",
                              "http_429", "qa_gateway_slot_busy"})


def incomplete_completion(reason, *, stream_incomplete=False):
    if reason in OUTPUT_LIMIT_REASONS:
        return "output_truncated"
    if stream_incomplete or reason not in COMPLETE_FINISH_REASONS:
        return "provider_interrupted"
    return None


def _budget_focus(state: AgentState) -> Optional[BudgetFocus]:
    if os.environ.get("AGCORE_ADAPTIVE_CONTEXT_BUDGET_ENABLED", "").lower() not in ("1", "true", "yes"):
        return None
    if state.context_refs or (state.references and state.references.has_requested):
        return "grounded"
    if state.pending_tool_calls or state.tool_call_count:
        return "tool"
    from app.runtime.conversation_archive import asks_for_history

    if state.archive_ref and asks_for_history(state.request_message):
        return "recall"
    return None


def attachment_refs(state: AgentState) -> list[str]:
    """Conversation-scoped attachment ids (``att-...``): explicit ones, then the registry inventory."""

    explicit = [ref for ref in (state.context_refs or []) if is_session_attachment(ref)]
    return list(dict.fromkeys([*explicit, *(state.available_attachment_ids or [])]))


def document_tool_refs(state: AgentState) -> list[str]:
    """Ids that ``document.*`` tools may use: attachments and legacy AGTools document ids.

    A Workspace file id is a different namespace — its bytes are read with ``workspace_*`` tools,
    so it never becomes a ``document.*`` argument.
    """

    explicit = [ref for ref in (state.context_refs or []) if not is_workspace_reference_id(ref)]
    return list(dict.fromkeys([*explicit, *(state.available_attachment_ids or [])]))


def explicit_document_refs(state: AgentState) -> list[str]:
    """Only the ids the client selected for this turn (never the registry inventory)."""

    return [ref for ref in (state.context_refs or []) if not is_workspace_reference_id(ref)]


def _attachment_tool_definitions(tools: list[ToolDefinition], refs: list[str]) -> list[ToolDefinition]:
    """Use the run's authorized attachment references in model-facing schemas.

    WO-B01-S02 U2.6-HF01 FIX-03: ``doc_id`` stays in the schema and stays required for one attachment
    as for many; the in-scope ids are offered as its allowed values and the model picks one. The system
    never fills, replaces or drops an argument (the legacy singleton binding is removed); a missing or
    unknown argument is refused by the existing validator with a canonical error the model can act on.
    """

    definitions = []
    for tool in tools:
        function = tool.function
        properties = function.parameters.get("properties", {})
        if not function.name.startswith("document.") or "doc_id" not in properties:
            definitions.append(tool)
            continue
        properties = dict(properties)
        properties["doc_id"] = {**properties["doc_id"], "enum": list(refs),
                                "description": "Document id from this run's attachment list (or a referenced AGTools "
                                               "document). A workspace file id (wf_...) is read with workspace_* tools."}
        required = [key for key in function.parameters.get("required", []) if key != "doc_id"]
        parameters = {**function.parameters, "properties": properties, "required": ["doc_id", *required],
                      "additionalProperties": False}
        definitions.append(tool.model_copy(update={"function": function.model_copy(update={"parameters": parameters})}))
    return definitions


def document_scoped_tools(tools: list[ToolDefinition], state: AgentState) -> tuple[list[ToolDefinition], Optional[str]]:
    """CLOSE-02 U02-a/b: ``document.*`` tools are offered only with a document this run may read.

    The dispatcher accepts only ``document_tool_refs`` ids, so with none every ``document.*`` call would be
    refused: the tools are not offered and the reason is reported (catalogue may differ from per-turn
    exposure, F02). With some, ``doc_id`` is limited to exactly those ids, with or without a Workspace."""

    refs = document_tool_refs(state)
    if not refs:
        kept = [tool for tool in tools if not tool.function.name.startswith("document.")]
        return kept, ("no_document_reference" if len(kept) != len(tools) else None)
    return _attachment_tool_definitions(tools, refs), None


def _request_text(state: AgentState) -> str:
    if state.request_message:
        return state.request_message
    for message in reversed(state.messages):
        if message.role == "user" and (message.content or "").strip():
            return message.content or ""
    return ""


def _unread_reference_note(state: AgentState) -> tuple[Optional[GatewayMessage], list[str]]:
    """WO-B01-S02 U2.4 (F01, P-4): a model-facing note naming explicit references still unread.

    The system builds no tool call. The model decides whether and how to read; a reference left
    unread is reported through the existing coverage (``missing_references``, run ``partial``).
    """

    if state.evidence is None or not state.evidence.incomplete:
        return None, []
    tracker = EvidenceTracker.from_coverage(state.evidence)
    missing = tracker.missing_references()
    if not missing:
        return None, []
    lines = ["사용자가 지정한 자료 중 아직 읽지 않은 자료가 있습니다. 답변 전에 읽을지, 어떤 도구로 읽을지 판단하세요."]
    for ref in missing:
        where = "워크스페이스 파일" if ref.source_type.value == "workspace_file" else "세션 첨부"
        lines.append(f"- [{where}] {ref.name or ref.document_id} (id={ref.document_id})")
    lines.append("읽지 않고 답한다면 어떤 자료를 왜 읽지 않았는지 답변에 밝히세요.")
    return GatewayMessage(role="system", content="\n".join(lines)), [ref.document_key for ref in missing]


def structured_reply_options(client) -> dict:
    import inspect

    parameters = inspect.signature(client.execute).parameters
    for name in ("_structured", "return_reply"):
        if name in parameters:
            return {name: True}
    return {}


async def dispatch_run_model(
    state, client, msgs, *, route_budget, contract, calibration_key=None,
    tools_arg=None, choice_arg="none", stream=False, effective_effort=None,
    on_reasoning_delta=None, delta_cb=None, options=None, purpose="agent",
):
    """Dispatch through the current run, including metering and the shared provider boundary."""
    import math
    from app.core.runtime_config import get_runtime_config, resolve_route_budget
    from app.schemas.gateway import ModelReply

    kw = dict(options or {})
    response_format = kw.get("response_format")
    if state.context_report is None:
        state.context_report = {}
    budget = state.delegation_budget
    if state.provider_rate_limited:
        raise GatewayStreamError("http_429")
    reservation = 0
    message_tokens = context_manager.estimate_messages_tokens(msgs, route=calibration_key)
    schema_tokens = (context_manager.estimate_tokens(json.dumps([tool.model_dump(mode="json") for tool in tools_arg],
                                                                 ensure_ascii=False), route=calibration_key)
                     if tools_arg else 0)

    async def invoke():
        state.usage["model_dispatches"] = state.usage.get("model_dispatches", 0) + 1
        codec = ToolNameCodec(tools_arg)
        prompt = {"messages": codec.messages(msgs)}
        if tools_arg:
            prompt["tools"] = codec.tools(tools_arg)
        if response_format:
            prompt["response_format"] = response_format
        wire_bytes = len(json.dumps(prompt, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        model_usage = {
            "step": state.step_count,
            "purpose": purpose,
            "dispatch": state.usage["model_dispatches"],
            "estimated_input_tokens": (wire_bytes + 2) // 3,
            "provider_prompt_tokens": None,
            "provider_completion_tokens": None,
            "finish_reason": None,
            "reserved_tokens": reservation or None,
            "requested_max_tokens": kw.get("max_tokens"),
        }
        state.context_report.setdefault("model_usage", []).append(model_usage)
        from app.runtime.fence import current_tool_window

        if (window := current_tool_window.get()) is not None:
            remaining = window.remaining_seconds()
            if not remaining:
                raise TimeoutError("tool_timeout")
            kw["timeout_seconds"] = remaining
        started = asyncio.get_running_loop().time()
        try:
            result = await client.execute(
                messages=msgs,
                tools=tools_arg,
                tool_choice=choice_arg,
                stream=stream,
                reasoning_effort=effective_effort,
                on_reasoning_delta=on_reasoning_delta,
                on_content_delta=delta_cb,
                **kw,
            )
        except Exception as exc:
            upstream_status = getattr(getattr(exc, "response", None), "status_code", None)
            code = getattr(exc, "code", None)
            model_usage.update(http_status=upstream_status, error=code)
            if code == "output_limit":
                model_usage["finish_reason"] = code
            if upstream_status == 429 or code in RATE_LIMIT_CODES:
                state.provider_rate_limited = True
                if budget is not None:
                    budget.model_boundary.throttled = True
                raise GatewayStreamError("http_429") from exc
            raise
        finally:
            model_usage["duration_ms"] = round((asyncio.get_running_loop().time() - started) * 1000, 2)
        original_calls = tool_evidence.document_calls_in_prompt(msgs, state.durable_evidence)
        state.consumed_document_calls.update(original_calls)
        if isinstance(result, ModelReply):
            model_usage.update(finish_reason=result.finish_reason, provider=result.provider_id,
                               model=result.model_label, gateway_prompt_estimate=result.prompt_estimate)
            if result.usage is not None:
                model_usage.update(provider_prompt_tokens=result.usage.prompt_tokens,
                                   provider_completion_tokens=result.usage.completion_tokens)
        elif isinstance(result, tuple) and len(result) == 3:
            model_usage["finish_reason"] = result[2]
        return result

    if budget is None:
        raw = await invoke()
    else:
        from app.runtime.delegation import BudgetRefused, require_provider_result

        boundary = budget.model_boundary
        async with boundary.capacity:
            if boundary.throttled:
                raise GatewayStreamError("http_429")
            input_tokens = message_tokens + schema_tokens
            active_budget = route_budget or resolve_route_budget(state.service_id)
            output_ceiling = active_budget.output_ceiling_tokens
            if contract is not None:
                reserve = math.ceil(contract.context_tokens * get_runtime_config().compaction_policy.safety_margin_ratio)
                output_ceiling = min(output_ceiling, contract.max_output_tokens,
                                     contract.context_tokens - reserve - input_tokens)
            output_limit = min(kw.get("max_tokens") or output_ceiling, output_ceiling, budget.tokens - input_tokens)
            if output_limit <= 0:
                raise BudgetRefused("The remaining run budget cannot accommodate this model request.", kind="tokens")
            reservation = input_tokens + output_limit
            budget.consume(model_calls=1, tokens=reservation)
            kw["max_tokens"] = output_limit
            fallback_token = require_provider_result.set(True)
            try:
                raw = await invoke()
            finally:
                require_provider_result.reset(fallback_token)
    if isinstance(raw, ModelReply):
        if budget is not None:
            if raw.usage is not None:
                actual = raw.usage.prompt_tokens + raw.usage.completion_tokens
                if actual <= reservation:
                    budget.tokens += reservation - actual
                else:
                    try:
                        budget.consume(tokens=actual - reservation)
                    except BudgetRefused:
                        budget.model_boundary.throttled = True
                        raise
            else:
                # FIX-03: Provider omitted usage; charge a conservative estimate rather than refunding 100%
                # so budget enforcement cannot be defeated while avoiding premature reservation leaks.
                # FIX-09: the estimate covers input messages, tool schemas and output, and is
                # recorded as an estimate (never reported as provider usage).
                output_est = (len(str(raw.content or "")) + len(json.dumps(
                    [c.model_dump(mode="json") for c in (raw.tool_calls or [])], ensure_ascii=False))) // 3 + 128
                est_actual = max(64, min(reservation, message_tokens + schema_tokens + output_est))
                if est_actual < reservation:
                    budget.tokens += reservation - est_actual
                state.usage["usage_estimated_dispatches"] = state.usage.get("usage_estimated_dispatches", 0) + 1
                state.usage["usage_estimated_tokens"] = state.usage.get("usage_estimated_tokens", 0) + est_actual
    return raw


async def model_node(
    state: AgentState,
    on_delta=None,
    on_reasoning_delta=None,
    *,
    context_budget_override=None,
    reasoning_effort_override=None,
    disable_tools: bool = False,
    evidence_strategy_override: Optional[str] = None,
    allowed_tools_override: Optional[frozenset[str]] = None,
) -> Dict[str, Any]:
    """Invokes AI Gateway with current messages and tools."""
    state.step_count += 1
    # WO-R36-PRE STEP 1 (FIX-03): Forced document tool selection (public_outline_calls /
    # public_section_calls / public_chunk_calls) is removed; the Autonomous Harness decides
    # tool calls autonomously from the exposed OmniToolRuntime catalogue.

    # 1. Dynamic budget resolution and 3-stage compaction
    from app.core.runtime_config import gateway_contract_for, get_effective_route_budget
    client = state.custom_client or gateway_for_service(state.service_id, gateway_client)
    route_budget, has_contract = await get_effective_route_budget(client, state.service_id)
    contract = gateway_contract_for(client, state.service_id) if has_contract else None
    calibration_key = (contract.provider_id, contract.model_label) if (
        contract and contract.provider_id and contract.model_label
    ) else None
    effective_input_budget = route_budget.input_budget_tokens if has_contract else None
    if context_budget_override is not None:
        effective_input_budget = (
            min(effective_input_budget, int(context_budget_override))
            if effective_input_budget is not None
            else int(context_budget_override)
        )
    from app.runtime.grounded_synthesis import (GROUNDED_DISPATCH_ALLOWED, RESPONSE_FORMAT, deduplicate_grounding,
                                                packet_for, policy_evidence_features, verify_draft)
    from app.runtime.policy.ag_policy import EvidenceStrategy, adaptive_evidence_policy_enabled

    selected = evidence_strategy_override
    dedup_config = os.environ.get("AGCORE_CONTEXT_DEDUP_ENABLED")
    dedup = str(dedup_config).lower() in {"1", "true", "yes"}
    protected = bool(state.evidence and state.evidence.incomplete)
    if not protected and selected is None and adaptive_evidence_policy_enabled() and policy_evidence_features(state)["verification_required"]:
        selected = EvidenceStrategy.SELECTIVE_VERIFICATION
    packet = None if protected else packet_for(state.messages, state.request_message, inspect_only=selected is not None or dedup)
    projected = False
    if selected in (EvidenceStrategy.MINIMAL_EVIDENCE, EvidenceStrategy.MULTI_DOCUMENT) and packet and packet.passages:
        # Recheck at execution as well as in ActionValidator. A policy cannot relax verification.
        if not policy_evidence_features(state)["verification_required"]:
            projected = True
        else:
            selected = EvidenceStrategy.SELECTIVE_VERIFICATION
    synthesis_enabled = os.environ.get("AGCORE_GROUNDED_SYNTHESIS_ENABLED", "").lower() in {"1", "true", "yes"}
    strict = bool(packet and ((selected is None and synthesis_enabled) or selected in (EvidenceStrategy.GROUNDED_SYNTHESIS,
                                                                                       EvidenceStrategy.SELECTIVE_VERIFICATION)))
    if selected == EvidenceStrategy.ABSTAIN and packet and packet.retrieval_complete and not packet.passages:
        strict = True
    focus = _budget_focus(state)
    compaction_started = asyncio.get_running_loop().time()
    # FIX-08: offload durable evidence only under real context pressure; restored slices survive
    # later tool calls while the prompt still fits.
    if not state.context_report:
        state.context_report = {}
    evidence_allocation = context_manager.allocate_budget(state.messages, budget_tokens=effective_input_budget,
                                                          route=calibration_key, focus=focus)
    evidence_prompt: dict = {}
    prompt_history = tool_evidence.project(
        state.messages, state.durable_evidence, report=evidence_prompt,
        consumed_calls=state.consumed_document_calls,
        fits=lambda candidate: context_manager.estimate_messages_tokens(
            candidate, route=calibration_key) <= evidence_allocation.soft_threshold,
    )
    state.context_report["evidence_prompt"] = {
        "step": state.step_count,
        "offloaded_references": evidence_prompt["offloaded_references"],
        "offloaded_restore_calls": evidence_prompt["offloaded_restore_calls"],
    }
    receipt_before_tokens = context_manager.estimate_messages_tokens(state.messages, route=calibration_key)
    receipt_after_tokens = context_manager.estimate_messages_tokens(prompt_history, route=calibration_key)
    if packet and dedup:
        prompt_history = deduplicate_grounding(prompt_history, packet)
    elif projected:
        prompt_history = packet.project(prompt_history)
    # Offload pinned file reads before rolling compaction. Durable result receipts
    # are projected above and retain their independent exact-byte contract.
    if not state.context_report:
        state.context_report = {}
    allocation = context_manager.allocate_budget(prompt_history, budget_tokens=effective_input_budget,
                                                 route=calibration_key, focus=focus)
    prompt_tokens = context_manager.estimate_messages_tokens(prompt_history, route=calibration_key)
    offloaded = []
    if prompt_tokens > allocation.soft_threshold:
        from app.runtime.context import project_pinned_results

        prompt_history, offloaded = project_pinned_results(
            prompt_history, state, allocation.tool_stub_budget,
            lambda message: context_manager.estimate_message_tokens(message, route=calibration_key),
        )
        if offloaded:
            state.context_report.setdefault("context_offloading", []).append({
                "step": state.step_count, "references": offloaded,
                "estimated_tokens_removed": prompt_tokens - context_manager.estimate_messages_tokens(
                    prompt_history, route=calibration_key),
            })
    # Apply the structured snapshot to the active user message so it remains a data payload,
    # legal provider tool pairs stay together, and system-level authority does not change.
    current_index = next((index for index in reversed(range(len(prompt_history)))
                          if prompt_history[index].role == "user"), None)
    if current_index is not None and (offloaded or state.document_coverage.documents
                                      or (prompt_tokens > allocation.soft_threshold and state.task_state is not None)):
        from app.runtime.context import execution_snapshot

        current = prompt_history[current_index]
        user_text = current.content or ""
        snapshot = execution_snapshot(state, user_text, offloaded)
        prompt_history = list(prompt_history)
        prompt_history[current_index] = current.model_copy(update={"content": user_text +
            "\n\n[Execution state data. Plan claims do not prove completion.]\n" +
            json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))})
        state.context_report["structured_snapshot_step"] = state.step_count
    selection_mode = os.environ.get('AGCORE_CONTEXT_SELECTION','').lower()
    if not protected and selection_mode in ('priority','relevance','utility'):
        from app.runtime.context_selection import select_context

        selection_budget = effective_input_budget or context_manager.budget_tokens
        selection = select_context(prompt_history,selection_budget,
                                   lambda m: context_manager.estimate_message_tokens(m, route=calibration_key), selection_mode)
        prompt_history = selection.messages
        if state.context_report is not None:
            state.context_report['context_selection'] = {'strategy':selection_mode,'used_tokens':selection.used_tokens,
                'mandatory_tokens':selection.mandatory_tokens,'dropped_turns':selection.dropped_turns}
    pruned_msgs, _report = context_manager.compact_with_report(
        prompt_history,
        budget_tokens=effective_input_budget,
        route=calibration_key,
        focus=focus,
        preserve_mandatory=True,
    )
    hidden_receipts = evidence_prompt["hidden_receipts"]
    if hidden_receipts:
        present = tool_evidence.receipts_in_prompt(pruned_msgs)
        progress = (state.context_report or {}).get("evidence_restores") or {}
        # A tool result carrying its own receipt already gives the model the restore key.
        # Reintroduce only keys that were removed by rolling compaction.
        listed = [{**receipt, **({"next_offset": progress[receipt["reference"]].get("next_offset")}
                                  if receipt["reference"] in progress else {})}
                  for receipt in hidden_receipts[-12:] if receipt["reference"] not in present]
        current_index = next((i for i in reversed(range(len(pruned_msgs))) if pruned_msgs[i].role == "user"), None)
        if current_index is not None:
            current = pruned_msgs[current_index]
            note = ("\n\n[Original tool evidence is available through system.evidence_restore. Use the earlier "
                    "receipt's reference, revision and sha256. Continue from next_offset when present.]")
            if listed:
                note += "\n" + json.dumps(listed, ensure_ascii=False, separators=(",", ":"))
            pruned_msgs = list(pruned_msgs)
            pruned_msgs[current_index] = current.model_copy(update={"content": (current.content or "") + note})
            _report.after_tokens = context_manager.estimate_messages_tokens(pruned_msgs, route=calibration_key)
    _report.before_receipt_projection_tokens = receipt_before_tokens
    _report.after_receipt_projection_tokens = receipt_after_tokens
    _report.elapsed_ms = round((asyncio.get_running_loop().time() - compaction_started) * 1000, 2)
    from dataclasses import asdict

    state.context_report.setdefault("compaction", []).append({"step": state.step_count, **asdict(_report)})
    # CLOSE-02 R1: what this step leaves for tool results sizes the next read page.
    record_tool_read_budget(state, input_budget=_report.input_budget if effective_input_budget is not None else None,
                            prompt_tokens=_report.after_tokens)
    if focus and state.context_report is not None:
        budget = state.context_report.setdefault("adaptive_context_budget", [])
        budget.append({"focus": focus, "before_tokens": _report.before_tokens, "after_tokens": _report.after_tokens,
                       "input_budget": _report.input_budget, "compaction_stage": _report.stage_reached})
    if selected is not None and state.context_report is not None:
        state.context_report.setdefault("evidence_strategy", []).append({"chosen": evidence_strategy_override, "effective": selected,
            "execution": "validated_synthesis" if strict else "projected_context" if projected else "existing_runtime",
            "prompt_tokens_estimate": _report.after_tokens, "budget_tokens": _report.input_budget})
    if dedup and prompt_history is not state.messages and state.context_report is not None:
        state.context_report['context_dedup'] = {
            'before': context_manager.estimate_messages_tokens(state.messages, route=calibration_key),
            'after': context_manager.estimate_messages_tokens(prompt_history, route=calibration_key),
            'retained_sources': len(packet.passages),
        }
    
    # 2. Get tool definitions strictly from OmniToolRuntime (WO-R36-PRE STEP 1: FIX-04).
    # Legacy ToolRegistry definitions are NEVER exposed to the LLM (exclusive_definitions=True).
    shared_runtime = getattr(state, "shared_runtime", None)
    tools: List[ToolDefinition] = []
    if shared_runtime is not None and callable(getattr(shared_runtime, "plan_exposure", None)):
        # FIX-09: decide Direct Exposure vs discovery against the real provider contract before the call.
        try:
            exposure = shared_runtime.plan_exposure(
                estimate_tokens=lambda text: context_manager.estimate_tokens(text, route=calibration_key),
                context_window_tokens=getattr(contract, "context_tokens", None) if contract else None,
                input_budget_tokens=effective_input_budget,
                prompt_tokens=context_manager.estimate_messages_tokens(pruned_msgs, route=calibration_key),
                max_tools=getattr(contract, "max_tools", None) if contract else None,
            )
        except Exception:  # noqa: BLE001 - keep the current exposure when the estimate fails
            exposure = None
        if exposure is not None and state.context_report is not None:
            state.context_report["tool_exposure"] = {**exposure, "step": state.step_count}
    if shared_runtime is not None:
        try:
            shared_definitions = shared_runtime.definitions()
        except Exception:  # noqa: BLE001 - a broken catalogue must not break chat
            shared_definitions = []
        known: set[str] = set()
        for item in shared_definitions:
            function = item.get("function") if isinstance(item, dict) else None
            name = (function or {}).get("name")
            if not name or name in known:
                continue
            tools.append(
                ToolDefinition(
                    function=ToolFunctionDefinition(
                        name=str(name),
                        description=str(function.get("description") or ""),
                        parameters=function.get("parameters") or {"type": "object", "properties": {}},
                    )
                )
            )
            known.add(str(name))
    # WO-R36-PRE STEP 1 (FIX-03): Do not force document.get_outline or tool_choice="required"
    # based on document references; let the Autonomous Harness choose tools freely.
    if allowed_tools_override is not None:
        tools = [tool for tool in tools if tool.function.name in allowed_tools_override]
    tools, document_hidden = document_scoped_tools(tools, state)
    if document_hidden and state.context_report is not None:
        exposure = dict(state.context_report.get("tool_exposure") or {})
        reasons = dict(exposure.get("hidden_reasons") or {})
        reasons["document.*"] = document_hidden
        state.context_report["tool_exposure"] = {**exposure, "hidden_reasons": reasons}

    # WO-R21-ADD-01: a draft answer produced before the requested references were read is not
    # streamed — bounded enrichment reads the missing references and the grounded answer follows.
    pending_enrichment = False
    if (
        not disable_tools
        and state.references is not None
        and state.references.has_requested
        and state.evidence is not None
        and state.evidence.incomplete
        and int(state.enrichment_attempts or 0) < int(settings.EVIDENCE_ENRICHMENT_LIMIT)
    ):
        pending_enrichment = True

    
    # 3. Retry only this model step; never replay tools or the whole agent run.
    model_label = None

    def capture_label(label):
        nonlocal model_label
        model_label = label

    label_options = {'on_model_label': capture_label} if isinstance(client, AIGatewayClient) else {}
    minimal_synthesis = projected and selected == EvidenceStrategy.MINIMAL_EVIDENCE
    allow_tools = (not disable_tools and not minimal_synthesis
                   and state.tool_call_count < state.max_tool_calls)
    call_tools = tools if allow_tools else None
    # A continuation the user accepted is answered from a fresh read, never from memory: a live model
    # otherwise wrote the "next page" from its earlier answers (WO-UAT-01 live UAT-02).
    first_continuation_step = bool(state.continuation_required) and state.tool_call_count == 0
    call_choice = ("required" if first_continuation_step else "auto") if allow_tools else "none"
    provider_max_tools = getattr(contract, "max_tools", None) if contract else None
    if call_tools and provider_max_tools and len(call_tools) > int(provider_max_tools):
        # CLOSE-04 F02: a provider-declared hard tool-count limit wins (never invented when undeclared).
        from app.core.runtime_config import ProviderContractUnavailableError
        raise ProviderContractUnavailableError(
            "provider_contract_unsatisfiable",
            f"{len(call_tools)} model-visible tools exceed the provider tool-count limit of "
            f"{int(provider_max_tools)}; the request was not sent.")
    if call_tools and has_contract and effective_input_budget:
        # CLOSE-04 F02: verify the final request (prompt + every model-visible schema, including schemas
        # loaded during discovery) against the confirmed provider input contract. Messages are compacted to
        # make room (the same compaction used on provider overflow); tools are never dropped silently. When
        # the contract cannot be met the run stops with an exact diagnostic instead of sending the request.
        schema_tokens = context_manager.estimate_tokens(
            json.dumps([t.model_dump(mode="json") for t in call_tools], ensure_ascii=False), route=calibration_key)
        request_prompt_tokens = context_manager.estimate_messages_tokens(pruned_msgs, route=calibration_key)
        if request_prompt_tokens + schema_tokens > int(effective_input_budget):
            room = int(effective_input_budget) - schema_tokens
            fitted = None
            if room > 0:
                keep_system = [m for m in pruned_msgs if m.role == 'system' and m._conversation_state_records is None]
                keep_current = next((m for m in reversed(pruned_msgs) if m.role == 'user'), None)
                candidate, _fit_report = context_manager.compact_with_report(
                    pruned_msgs, budget_tokens=room, route=calibration_key, force_ratio=0.95, focus=focus,
                    preserve_mandatory=True)
                if (context_manager.estimate_messages_tokens(candidate, route=calibration_key) + schema_tokens
                        <= int(effective_input_budget)
                        and [m for m in candidate if m.role == 'system' and m._conversation_state_records is None]
                        == keep_system and (keep_current is None or keep_current in candidate)):
                    fitted = candidate
            exposure_report = state.context_report.get("tool_exposure") if state.context_report is not None else None
            diagnostic = {"step": state.step_count, "input_budget_tokens": int(effective_input_budget),
                          "prompt_tokens": request_prompt_tokens, "tool_schema_tokens": schema_tokens,
                          "model_visible_tools": len(call_tools),
                          "exposure_mode": (exposure_report or {}).get("mode"),
                          "prompt_compacted_to_fit": fitted is not None}
            if state.context_report is not None:
                state.context_report.setdefault("provider_contract_checks", []).append(diagnostic)
            if fitted is None:
                from app.core.runtime_config import ProviderContractUnavailableError
                raise ProviderContractUnavailableError(
                    "provider_contract_unsatisfiable",
                    f"{len(call_tools)} model-visible tool schemas ({schema_tokens} tokens, "
                    f"{diagnostic['exposure_mode'] or 'direct'} exposure) and the prompt ({request_prompt_tokens} "
                    f"tokens, which cannot be compacted into the remaining {max(0, room)} tokens without losing "
                    f"mandatory content) exceed the provider input contract of {int(effective_input_budget)} "
                    f"tokens; the request was not sent.")
            pruned_msgs = fitted
    effective_effort = reasoning_effort_override if reasoning_effort_override is not None else state.reasoning_effort

    import inspect
    from app.schemas.gateway import ModelReply

    reply_options = structured_reply_options(client)
    accumulated_usage: Dict[str, int] = {}
    streamed_any_delta = False
    visible_deltas: list[str] = []

    async def _guarded_on_delta(chunk: str):
        nonlocal streamed_any_delta
        streamed_any_delta = True
        visible_deltas.append(chunk)
        if on_delta is not None:
            await on_delta(chunk)

    def _merge_usage(raw_u: Any) -> None:
        if raw_u is None:
            return
        if hasattr(raw_u, "model_dump"):
            raw_u = raw_u.model_dump()
        if not isinstance(raw_u, dict):
            return
        in_tok = raw_u.get("input_tokens") if raw_u.get("input_tokens") is not None else raw_u.get("prompt_tokens")
        out_tok = raw_u.get("output_tokens") if raw_u.get("output_tokens") is not None else raw_u.get("completion_tokens")
        tot_tok = raw_u.get("total_tokens")
        for key, val in (("input_tokens", in_tok), ("output_tokens", out_tok), ("total_tokens", tot_tok)):
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                accumulated_usage[key] = accumulated_usage.get(key, 0) + val

    async def _invoke_client(msgs, *, tools_arg, choice_arg, delta_cb, response_format=None):
        state.usage["estimated_message_tokens"] = state.usage.get("estimated_message_tokens", 0) + (
            context_manager.estimate_messages_tokens(msgs, route=calibration_key))
        if tools_arg:
            schema_text = json.dumps([tool.model_dump(mode="json") for tool in tools_arg], ensure_ascii=False)
            state.usage["estimated_tool_schema_tokens"] = state.usage.get("estimated_tool_schema_tokens", 0) + (
                context_manager.estimate_tokens(schema_text, route=calibration_key))
        kw = {**label_options, **reply_options}
        if response_format:
            kw['response_format'] = response_format
        raw = await dispatch_run_model(
            state, client, msgs, route_budget=route_budget, contract=contract, calibration_key=calibration_key,
            tools_arg=tools_arg, choice_arg=choice_arg, stream=state.stream, effective_effort=effective_effort,
            on_reasoning_delta=on_reasoning_delta, delta_cb=delta_cb, options=kw,
        )
        if isinstance(raw, ModelReply):
            _merge_usage(raw.usage)
            if raw.model_label:
                capture_label(raw.model_label)
            if raw.provider_id and raw.model_label and raw.prompt_estimate and raw.usage and not raw.stream_incomplete:
                actual_key = (raw.provider_id, raw.model_label)
                factor = context_manager.record_observed_usage(
                    actual_key, raw.prompt_estimate, raw.usage.prompt_tokens,
                )
                if state.context_report is not None:
                    state.context_report["model_usage"][-1]["calibration"] = factor
            reason = "stream_interrupted" if raw.stream_incomplete and raw.finish_reason not in OUTPUT_LIMIT_REASONS else raw.finish_reason
            return raw.content, raw.tool_calls, reason
        return raw

    # WO-B01-S03 C-4: no grounded-synthesis dispatch, no system answer — the model's own call runs.
    strict = strict and not pending_enrichment and GROUNDED_DISPATCH_ALLOWED
    synthesis_calls = 0

    async def _grounded_step(messages):
        nonlocal synthesis_calls
        if not GROUNDED_DISPATCH_ALLOWED:  # unreachable; a second fence for the C-4 contract
            raise RuntimeError("grounded synthesis dispatch is disabled (WO-B01-S03 C-4)")
        answer = None
        citations = []
        verdict = "no_evidence"
        if packet.passages:
            verdict = "missing_tool_pair"
            if any(m.role == 'tool' and m.tool_call_id == packet.call_id for m in messages):
                for _ in range(2 - synthesis_calls):
                    candidate = packet.messages(messages, verdict if synthesis_calls else "", project_tool=dedup or dedup_config is None)
                    cap = effective_input_budget or context_manager.budget_tokens
                    if context_manager.estimate_messages_tokens(candidate, route=calibration_key) > cap:
                        verdict = "budget"
                        break
                    synthesis_calls += 1
                    drafted, _, _ = await _invoke_client(candidate, tools_arg=None, choice_arg="none", delta_cb=None,
                                                          response_format=RESPONSE_FORMAT)
                    answer, citations, verdict = verify_draft(drafted, packet)
                    if answer is not None:
                        break
        if state.context_report is not None:
            state.context_report['grounded_synthesis'] = {'verdict': verdict, 'citations': citations,
                'abstain': verdict != 'supported', 'model_calls': synthesis_calls}
        final = answer or packet.abstention()
        if on_delta is not None:
            await _guarded_on_delta(final)
        return final, [], 'stop'

    for context_attempt in range(3):
        try:
            content, tool_calls, finish_reason = await _grounded_step(pruned_msgs) if strict else await _invoke_client(
                pruned_msgs,
                tools_arg=call_tools,
                choice_arg=call_choice,
                delta_cb=(_guarded_on_delta if on_delta is not None else None) if not pending_enrichment else None,
            )
            break
        except GatewayStreamError as exc:
            if exc.code != "output_limit":
                raise
            content, tool_calls, finish_reason = "".join(visible_deltas), [], "output_limit"
            break
        except Exception as exc:
            if context_attempt >= 2 or streamed_any_delta or not is_context_overflow_error(exc):
                raise
            if calibration_key is not None:
                context_manager.bump_calibration_on_overflow(calibration_key)
            details = getattr(exc, 'details', {})
            retry_budget = effective_input_budget
            reported_budget = details.get('max_input_tokens')
            if type(reported_budget) is int and reported_budget > 0:
                retry_budget = min(retry_budget, reported_budget) if retry_budget else reported_budget
            original_current = next((m for m in reversed(pruned_msgs) if m.role == 'user'), None)
            original_system = [m for m in pruned_msgs if m.role == 'system' and m._conversation_state_records is None]
            candidate, retry_report = context_manager.compact_with_report(
                pruned_msgs, budget_tokens=retry_budget, route=calibration_key, force_ratio=0.72, focus=focus,
                preserve_mandatory=True,
            )
            # Critical caller instructions and the current request cannot be clipped for a retry.
            if [m for m in candidate if m.role == 'system' and m._conversation_state_records is None] != original_system or (
                original_current is not None and original_current not in candidate
            ):
                raise
            pruned_msgs = candidate
            if state.context_report is not None:
                state.context_report['context_retry_count'] = context_attempt + 1
            model_label = None

    if state.context_report is not None:
        # CLOSE-04 F01: record which restored slices the provider actually received, after every
        # projection/compaction/overflow-retry stage, so the restore guard judges the real prompt.
        state.context_report.setdefault("evidence_prompt", {})["restore_calls_in_prompt"] = \
            tool_evidence.restore_calls_with_text(pruned_msgs)
    enrichment_keys: list[str] = []
    note_attempts = int(state.enrichment_attempts or 0)
    note_limit = int(settings.EVIDENCE_ENRICHMENT_LIMIT)
    while (
        pending_enrichment and allow_tools and not tool_calls and not strict
        and incomplete_completion(finish_reason) is None
        and state.references is not None and state.references.has_requested
        and note_attempts < note_limit
    ):
        # F01 (P-4): no system-built read — tell the model what is unread and let it decide.
        note, keys = _unread_reference_note(state)
        if note is None:
            break
        note_attempts += 1
        enrichment_keys.extend(keys)
        pruned_msgs = [*pruned_msgs, GatewayMessage(role="assistant", content=content or ""), note]
        try:
            content, tool_calls, finish_reason = await _invoke_client(
                pruned_msgs,
                tools_arg=call_tools,
                choice_arg=call_choice,
                delta_cb=(_guarded_on_delta if on_delta is not None else None) if note_attempts >= note_limit else None,
            )
        except GatewayStreamError as exc:
            if exc.code != "output_limit":
                raise
            content, tool_calls, finish_reason = "".join(visible_deltas), [], "output_limit"
    if pending_enrichment and not tool_calls and content and on_delta is not None and note_attempts < note_limit:
        # The model answered without reading and no note was left to send: stream the answer now.
        await _guarded_on_delta(content)
    
    new_messages = list(state.messages)
    assistant_msg = GatewayMessage(
        role="assistant",
        content=content,
        tool_calls=tool_calls if tool_calls else None,
    )
    new_messages.append(assistant_msg)
    
    updates: Dict[str, Any] = {
        "messages": new_messages,
        "step_count": state.step_count,
        "pending_tool_calls": tool_calls or [],
        "usage": accumulated_usage,
    }
    if enrichment_keys:
        updates["enrichment_attempts"] = note_attempts
        updates["enrichment_attempted_keys"] = list(dict.fromkeys(list(state.enrichment_attempted_keys or []) + enrichment_keys))
    
    if reason := incomplete_completion(finish_reason):
        detail = ("The model reached its output token limit." if reason == "output_truncated"
                  else "The model response was interrupted.")
        state.runtime_partial_reasons[reason] = detail
        # The provider may return unfinished arguments alongside a truncated answer.
        assistant_msg.tool_calls = None
        updates["pending_tool_calls"] = []
        updates["status"] = "partial"
        updates["final_answer"] = content or detail
        updates["model_label"] = model_label
    elif tool_calls:
        updates["status"] = "running"
    else:
        updates["status"] = "completed"
        updates["final_answer"] = content or ""
        updates["model_label"] = model_label

    # U2.6-HF01 FIX-03: the model's tool calls stay exactly as proposed (no rewrite of the assistant
    # message or of the pending calls; the legacy attachment argument binding is removed).
    return updates

async def tool_node(
    state: AgentState,
    on_tool_event=None,
    *,
    validated_calls=None,
    constraints=None,
    timeout_override=None,
    approved_context_budget=None,
) -> Dict[str, Any]:
    """Executes pending (or strictly ValidatedAction-approved) tool calls and updates message state."""
    calls = list(validated_calls) if validated_calls is not None else list(state.pending_tool_calls)
    approved_ids = {c.id for c in calls}
    unapproved_calls = [c for c in state.pending_tool_calls if c.id not in approved_ids] if validated_calls is not None else []
    new_traces = list(state.traces)
    new_messages = list(state.messages)
    citations = list(state.citations)
    attachment_ids = attachment_refs(state)
    document_ids = document_tool_refs(state)
    # WO-B01-S02 U2.4 (F01 §9.3): the step-0 ``document.get_outline`` doc_id overwrite is removed.
    # The model's arguments are executed as given; an id outside the run is refused and it replans.
    tracker = EvidenceTracker.from_coverage(state.evidence) if state.evidence is not None else None
    
    if on_tool_event:
        for call in calls:
            await on_tool_event("started", call, state.step_count)

    # Execute batch of calls concurrently with dynamic per-tool token_budget
    from app.core.runtime_config import resolve_route_budget
    active_budget = resolve_route_budget(state.service_id)
    route_input_budget = active_budget.input_budget_tokens if active_budget else context_manager.budget_tokens
    if approved_context_budget is not None:
        route_input_budget = min(route_input_budget, int(approved_context_budget))
    elif constraints is not None:
        route_input_budget = min(route_input_budget, int(constraints.context_budget_tokens))
    focus = _budget_focus(state)
    est_used_tokens = (context_manager.estimate_messages_tokens(state.messages, route=state.service_id) if focus
                       else max(0, sum(len((m.content or "")) for m in state.messages) // 4))
    # WO-R21-ADD-01: reserve the final synthesis budget before handing tokens to tool results.
    synthesis_reserve = max(0, int(state.synthesis_reserve_tokens or 0))
    evidence_budget = route_input_budget
    if synthesis_reserve:
        evidence_budget = max(512, route_input_budget - min(synthesis_reserve, max(0, route_input_budget - 512)))
    if tracker is not None:
        tracker.set_budget(
            SynthesisBudget(
                reserved_tokens=synthesis_reserve,
                evidence_tokens=max(0, evidence_budget),
                total_input_budget_tokens=max(0, route_input_budget),
            )
        )
    remaining_input_tokens = max(0, evidence_budget - est_used_tokens)
    # HF-03: Compute Document Tool's own tool_token_budget from the clamped route_input_budget!
    per_tool_budget = context_manager.compute_tool_token_budget(
        state.messages,
        budget_tokens=evidence_budget,
        route=state.service_id,
        tool_count=max(1, len(calls)),
        focus=focus,
    )
    if per_tool_budget is not None:
        per_tool_budget = min(int(per_tool_budget), remaining_input_tokens // max(1, len(calls)))
    from app.core.auth import current_execution_scope, current_run_approvals, current_run_conversation_id

    owner_token = document_owner_id.set(state.owner_id)
    budget_token = tool_token_budget.set(per_tool_budget)
    # CR-02, R2-INT-FIX-03-BE & R2-BETA-HOTFIX-02-BE: Propagate verified scope, approvals & conversation_id
    scope_token = current_execution_scope.set(state.execution_scope) if state.execution_scope is not None else None
    approvals_token = current_run_approvals.set(frozenset(state.approvals or ()))
    conv_token = current_run_conversation_id.set(state.conversation_id)
    workspace_token = current_run_workspace_binding.set(state.workspace_binding)
    from app.workspace.pins import Pin, current_delegated_files, current_run_reference_pins

    delegated_token = current_delegated_files.set(state.delegated_reference_ids)
    pins_token = current_run_reference_pins.set({
        file_id: Pin(int(pin["revision"]), str(pin.get("content_hash") or ""), str(pin.get("origin") or "resolution"))
        for file_id, pin in (state.reference_pins or {}).items()
    } or None)
    # WO-UAT-01 WP-05: no identical retry of a failed call, no detour around a denial.
    from app.runtime.recovery import screen as _screen_calls
    identities = {}
    evidence_before = await asyncio.to_thread(tool_evidence.snapshot, state, attachment_ids) if calls else None
    receipts = list(state.durable_evidence)
    try:
        calls, refused_calls = await asyncio.to_thread(
            _screen_calls, state.traces, calls, scope=state.execution_scope, identities=identities,
        )
        if any(item.get("terminal") for item in refused_calls):
            # FIX-02 §2.3: once a request's recovery limit is spent, nothing else in the batch is dispatched.
            refused_calls.extend({"call": c, "code": "run_stopped", "payload": {
                "error": True, "code": "run_stopped",
                "message": "not executed: the run stopped after a repeated failure"}} for c in calls)
            calls = []
        results = await dispatcher.execute_batch(
            calls=calls,
            step=state.step_count,
            service=state.service_id,
            timeout=timeout_override,
            allowed_document_ids=document_ids,
            input_budget_tokens=evidence_budget,
            remaining_input_tokens=remaining_input_tokens,
            constraints=constraints,
            shared=getattr(state, "shared_runtime", None),
        )
    finally:
        current_run_reference_pins.reset(pins_token)
        current_delegated_files.reset(delegated_token)
        current_run_workspace_binding.reset(workspace_token)
        current_run_conversation_id.reset(conv_token)
        current_run_approvals.reset(approvals_token)
        if scope_token is not None:
            current_execution_scope.reset(scope_token)
        tool_token_budget.reset(budget_token)
        document_owner_id.reset(owner_token)
    
    from app.runtime.recovery import failure_counts as _failure_counts, fingerprint as _fingerprint, \
        recovery_block as _recovery_block, recovery_suggestion as _recovery_suggestion
    prior_failures = _failure_counts(state.traces)
    document_coverage_changed = False
    approval_pause_codes = {"awaiting_approval", "approval_required"}
    attempted_ids = {result.tool_call_id for result in results if result.trace.error_code not in approval_pause_codes}
    state.usage["tool_dispatch_attempts"] = state.usage.get("tool_dispatch_attempts", 0) + len(attempted_ids)
    runtime = getattr(state, "shared_runtime", None)
    state.usage["tool_dispatches"] = len(getattr(runtime, "dispatched_calls", ()))
    visible_tools: list[str] = []
    if getattr(state, "shared_runtime", None) is not None:
        try:  # U2.6-HF01: a recovery hint names only tools the model is offered
            visible_tools = [str((item.get("function") or {}).get("name") or "")
                             for item in state.shared_runtime.definitions() if isinstance(item, dict)]
        except Exception:  # noqa: BLE001 - no catalogue: suggest no tool
            visible_tools = []
    for res in results:
        res.trace._workspace_target = identities.get(res.trace.tool_call_id)
        if res.is_error and res.trace.status == "failed":
            # FIX-02: a failure reaches the model with its cause and a bounded recovery hint (attempt n of 2).
            count = prior_failures.get(_fingerprint(res.trace.tool_name, res.trace.arguments or {}), (0, None))[0] + 1
            try:
                payload = json.loads(res.content)
            except (TypeError, ValueError):
                payload = None
            if isinstance(payload, dict):
                context = payload.get("context") if isinstance(payload.get("context"), dict) else None
                payload["recovery"] = _recovery_block(res.trace.error_code, count,
                                                      _recovery_suggestion(res.trace, context, visible_tools))
                res.content = json.dumps(payload, ensure_ascii=False)
        new_traces.append(res.trace)
        if not res.is_error:
            changed = state.document_coverage.record(res.name, res.content)
            document_coverage_changed = document_coverage_changed or changed
            if changed and res.name in {"workspace.read_file", "workspace_read_file"}:
                payload = json.loads(res.content)
                reading = payload.get("result", payload)
                if reason := reading.get("partial_reason"):
                    state.runtime_partial_reasons[reason] = "A source segment could not be summarized in full."
                    if reason == "tool_timeout":
                        res.trace.error_code = "tool_timeout"
                        state.summary_deadline_reached = True
                        state.summary_partial_text = "\n\n".join(
                            item["summary"] for item in reading.get("summaries", []) if item.get("summary")
                        )
        if tracker is not None and res.trace.status != "awaiting_approval":  # CLOSE-02 A3-a: not evidence
            try:
                spec_obj = (
                    state.shared_runtime.registry.get(res.name)
                    if getattr(state, "shared_runtime", None) is not None
                    and getattr(state.shared_runtime, "registry", None) is not None
                    else None
                )
                # HF02 FIX-03: evidence is keyed by the builtin capability, not the qualified name.
                if spec_obj is not None and spec_obj.source == "builtin" and spec_obj.capability:
                    evidence_name = spec_obj.capability
                else:
                    evidence_name = res.name[len("builtin."):] if res.name.startswith("builtin.") else res.name
                tracker.record_tool_result(
                    evidence_name,
                    dict(res.trace.arguments or {}),
                    res.content,
                    is_error=res.is_error,
                    evidence_contract=getattr(spec_obj, "evidence", None) if spec_obj is not None else None,
                    side_effect=getattr(spec_obj, "side_effect", None) if spec_obj is not None else None,
                )
            except (ValueError, TypeError, AttributeError):
                pass
        if res.name in ('document.read_section','document.read_chunk') and not res.is_error:
            try:
                data = json.loads(res.content);doc_id=data.get('doc_id') or data.get('document_id')
                chunk_id=data.get('chunk_id') or data.get('section_id')
                if doc_id in document_ids and chunk_id:
                    key=doc_id+'/'+chunk_id
                    if not any(c['key']==key for c in citations):
                        fallback_title = state.document_titles.get(doc_id)
                        if not fallback_title and state.references is not None:
                            for avail in state.references.available_refs:
                                if avail.document_id == doc_id and avail.name:
                                    fallback_title = avail.name
                                    break
                        citations.append({'key':key,'doc_id':doc_id,'chunk_id':chunk_id,
                                          'title':fallback_title or '첨부 문서',
                                          # U2.6 FC-04: an XLSX source's page is the sheet index, not a page
                                          'page':(data.get('source') or {}).get('page')
                                          if (data.get('source') or {}).get('type') != 'xlsx' else None,
                                          **({'sheet': data['source']['sheet']} if (data.get('source') or {}).get('type') == 'xlsx'
                                             and data['source'].get('sheet') else {})})
            except (ValueError,TypeError,AttributeError):
                pass
        if not res.is_error and (len(res.content) >= tool_evidence.OFFLOAD_BYTES // 4
                                 or tool_evidence.document_receipt(res.name, res.content) is not None):
            receipt = await asyncio.to_thread(tool_evidence.persist, state, res, evidence_before)
            if receipt:
                receipts.append(receipt)
                if state.context_report is not None:
                    state.context_report.setdefault("durable_evidence", []).append(receipt)
        # Append tool message response
        new_messages.append(
            GatewayMessage(
                role="tool",
                content=res.content,
                tool_call_id=res.tool_call_id,
                name=res.name,
            )
        )
        if on_tool_event:
            await on_tool_event("completed", res, state.step_count)

    if document_coverage_changed and state.archive_ref:
        from app.runtime.conversation_archive import archive
        from app.runtime.document_coverage import task_projection

        ref = state.archive_ref
        await asyncio.to_thread(archive().save_task_state, tuple(ref["key"]), ref["branch_id"],
                                ref["message_id"], state.workspace_id, task_projection(state))

    for refused in refused_calls:
        call = refused["call"]
        try:
            refused_args = json.loads(call.function.arguments) if isinstance(call.function.arguments, str) else dict(call.function.arguments or {})
        except (TypeError, ValueError):
            refused_args = {}
        new_traces.append(ToolExecutionTrace(
            step=state.step_count, tool_name=call.function.name, tool_call_id=call.id, arguments=refused_args,
            status="failed", duration_ms=0, error_code=refused["code"], error_message=refused["payload"]["message"],
        ))
        new_messages.append(GatewayMessage(
            role="tool", content=json.dumps(refused["payload"], ensure_ascii=False),
            tool_call_id=call.id, name=call.function.name,
        ))

    # R1-FIX-01.12: Record explicit rejected tool messages for any pending calls excluded from ValidatedAction
    for rej in unapproved_calls:
        new_messages.append(
            GatewayMessage(
                role="tool",
                content=json.dumps({"error": True, "code": "tool_call_not_approved"}, ensure_ascii=False),
                tool_call_id=rej.id,
                name=rej.function.name,
            )
        )

    updates = {
        "messages": new_messages,
        "durable_evidence": receipts,
        "tool_call_count": state.tool_call_count + len(attempted_ids) + len(refused_calls),
        'citations': citations,
        "pending_tool_calls": [],
        "traces": new_traces,
        "status": "running",
        "approval_batch_remaining": [call for call in calls if call.id not in attempted_ids]
        if getattr(runtime, "pending_approval", None) is not None else [],
    }
    if tracker is not None:
        for coverage in state.delegated_coverage.values():
            tracker.merge_delegated_coverage(coverage)
        updates["evidence"] = tracker.coverage()
    return updates

def record_tool_read_budget(state, *, input_budget, prompt_tokens) -> None:
    """CLOSE-02 R1: remaining input tokens after this step's prompt; None when no provider contract is known."""
    if input_budget is None:
        state.tool_read_budget_tokens = None
        return
    state.tool_read_budget_tokens = max(0, int(input_budget) - int(prompt_tokens or 0))
