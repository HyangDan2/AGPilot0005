"""Tool Execution Dispatcher with Sandbox, Timeout, and Isolation."""
import asyncio
import json
import time
from typing import Any, Dict, List, Optional, Tuple
from app.config import settings
from app.schemas.agent import ToolExecutionTrace
from app.schemas.gateway import ToolCall
from app.tools.policy import tool_policy

import re as _re

_FILE_NAME = _re.compile(r".+\.(pdf|docx?|pptx?|xlsx?|xlsm|md|txt|csv|hwpx?|json|html?)$", _re.IGNORECASE)


def _looks_like_workspace_file(doc_id: Any) -> bool:
    """CLOSE-02 U02-c: a ``wf_`` id or a file name (not an attachment or AGTools document id)."""
    from app.knowledge.references import is_workspace_reference_id

    value = str(doc_id or "")
    if value.startswith("att-"):
        return False
    return is_workspace_reference_id(value) or bool(_FILE_NAME.fullmatch(value))

class DispatchResult:
    def __init__(
        self,
        tool_call_id: str,
        name: str,
        content: str,
        trace: ToolExecutionTrace,
        is_error: bool = False,
    ):
        self.tool_call_id = tool_call_id
        self.name = name
        self.content = content
        self.trace = trace
        self.is_error = is_error


def _truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def _validate_args_against_schema(args: Any, schema: Optional[Dict[str, Any]]) -> Optional[str]:
    """R1-FIX-12 B: JSON Schema validation for tool arguments (object, required, types, bounds, enum)."""
    if not isinstance(args, dict):
        return "Tool arguments must be a JSON object."
    if not isinstance(schema, dict):
        return None
    required = schema.get("required") or []
    for req_key in required:
        if req_key not in args or args[req_key] is None:
            return f"Missing required argument: '{req_key}'"
    props = schema.get("properties") or {}
    if schema.get("additionalProperties") is False:
        extra_keys = [k for k in args.keys() if k not in props]
        if extra_keys:
            return f"Unexpected argument(s): {', '.join(sorted(extra_keys))}"
    for k, v in args.items():
        if k not in props or v is None:
            continue
        spec = props[k] or {}
        expected = spec.get("type")
        if expected == "string" and not isinstance(v, str):
            return f"Argument '{k}' must be a string."
        if expected == "integer" and (isinstance(v, bool) or not isinstance(v, int)):
            return f"Argument '{k}' must be an integer."
        if expected == "number" and (isinstance(v, bool) or not isinstance(v, (int, float))):
            return f"Argument '{k}' must be a number."
        if expected == "boolean" and not isinstance(v, bool):
            return f"Argument '{k}' must be a boolean."
        if expected == "array" and not isinstance(v, list):
            return f"Argument '{k}' must be an array."
        if expected == "object" and not isinstance(v, dict):
            return f"Argument '{k}' must be an object."
        if "enum" in spec and v not in spec["enum"]:
            return f"Argument '{k}' must be one of {spec['enum']}."
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            if "minimum" in spec and v < spec["minimum"]:
                return f"Argument '{k}' must be >= {spec['minimum']}."
            if "maximum" in spec and v > spec["maximum"]:
                return f"Argument '{k}' must be <= {spec['maximum']}."
    return None


def _apply_dynamic_tool_budget(
    reg: Any,
    args: Dict[str, Any],
    input_budget_tokens: Optional[int],
    remaining_input_tokens: Optional[int],
    batch_size: int,
) -> Tuple[Dict[str, Any], int]:
    """R1-FIX-12 A: Schema-driven dynamic tool I/O budget using reg.parameters and strict remaining budget."""
    default_max_bytes = settings.MAX_TOOL_RESULT_TOKENS * 4
    if not input_budget_tokens or input_budget_tokens <= 0:
        return args, default_max_bytes

    # Never restore full input_budget_tokens when remaining_input_tokens == 0!
    if remaining_input_tokens is not None:
        remaining = max(0, int(remaining_input_tokens))
    else:
        remaining = int(input_budget_tokens)

    effective_batch = max(1, int(batch_size))
    if remaining <= 0:
        # FIX-206: Zero remaining budget -> allocate 0 new tool result bytes (no fixed floor!)
        return dict(args), 0

    # Strict batch bound: sum of per-tool allocations NEVER exceeds remaining budget
    per_tool_tokens = min(
        remaining // effective_batch,
        max(1, int(input_budget_tokens * 0.4)),
    )
    dynamic_max_chars = max(0, min(80000, int(per_tool_tokens * 2.0)))
    dynamic_max_bytes = per_tool_tokens * 4

    params = {}
    try:
        schema = getattr(reg, "parameters", None)
        if isinstance(schema, dict):
            params = schema.get("properties") or {}
    except Exception:
        params = {}

    if not params:
        return args, dynamic_max_bytes

    updated = dict(args)

    def _schema_bounds(prop_name: str, lo: int, hi: int) -> Tuple[int, int]:
        spec = params.get(prop_name) or {}
        s_lo = spec.get("minimum")
        s_hi = spec.get("maximum")
        return (
            max(lo, int(s_lo)) if isinstance(s_lo, (int, float)) else lo,
            min(hi, int(s_hi)) if isinstance(s_hi, (int, float)) else hi,
        )

    if "max_chars" in params:
        lo, hi = _schema_bounds("max_chars", 500, 100000)
        target = max(lo, min(hi, dynamic_max_chars))
        if updated.get("max_chars") is None:
            updated["max_chars"] = target
        else:
            try:
                updated["max_chars"] = max(lo, min(target, int(updated["max_chars"])))
            except Exception:
                updated["max_chars"] = target

    if "max_snippet_chars" in params:
        lo, hi = _schema_bounds("max_snippet_chars", 100, 4000)
        target = max(lo, min(hi, max(300, min(2000, dynamic_max_chars // 15))))
        if updated.get("max_snippet_chars") is None:
            updated["max_snippet_chars"] = target
        else:
            try:
                updated["max_snippet_chars"] = max(lo, min(target, int(updated["max_snippet_chars"])))
            except Exception:
                updated["max_snippet_chars"] = target

    for count_key in ("limit", "top_k"):
        if count_key in params and updated.get(count_key) is None:
            lo, hi = _schema_bounds(count_key, 1, 50)
            scaled = 10 if input_budget_tokens >= 64000 else (6 if input_budget_tokens >= 20000 else 4)
            updated[count_key] = max(lo, min(hi, scaled))

    return updated, dynamic_max_bytes

class ToolDispatcher:
    def __init__(self, tool_registry=None):
        self.registry = tool_registry

    async def execute_tool_call(
        self,
        call: ToolCall,
        step: int = 1,
        service: Optional[str] = None,
        timeout: Optional[float] = None,
        allowed_document_ids: Optional[List[str]] = None,
        input_budget_tokens: Optional[int] = None,
        remaining_input_tokens: Optional[int] = None,
        batch_size: int = 1,
        constraints: Optional[Any] = None,
        shared: Optional[Any] = None,
    ) -> DispatchResult:
        func_name = call.function.name
        call_id = call.id
        timeout_sec = settings.TOOL_TIMEOUT_SECONDS if timeout is None else timeout
        
        # 1. Parse arguments (must be JSON object per R1-FIX-12 B)
        try:
            raw_args = call.function.arguments
            args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args if raw_args is not None else {})
            if not isinstance(args, dict):
                raise ValueError("Tool arguments must be a JSON object.")
        except Exception as e:
            trace = ToolExecutionTrace(
                step=step,
                tool_name=func_name,
                tool_call_id=call_id,
                arguments={},
                status="failed",
                duration_ms=0,
                error_code="invalid_arguments",
                error_message=f"JSON argument parse error: {str(e)}",
            )
            error_json = json.dumps({"error": True, "code": "invalid_arguments", "message": str(e)}, ensure_ascii=False)
            return DispatchResult(call_id, func_name, error_json, trace, is_error=True)

        trace = ToolExecutionTrace(
            step=step,
            tool_name=func_name,
            tool_call_id=call_id,
            arguments=args,
            status="running",
        )

        # WO-R36-PRE STEP 1 (FIX-02 / FIX-04): Enforce document access restriction before
        # dispatching to OmniToolRuntime, and permanently disable legacy direct handler fallback.
        # U2.6-HF01 FIX-03: an omitted doc_id is a missing required argument (refused by the schema
        # validator with a canonical error), not an out-of-run document; a supplied id is scope-checked.
        if (func_name.startswith("document.") and allowed_document_ids is not None
                and args.get("doc_id") not in (None, "") and args.get("doc_id") not in allowed_document_ids
                and _looks_like_workspace_file(args.get("doc_id"))):
            # CLOSE-02 U02-c: a Workspace file id/name on a document tool is a correctable argument (read it
            # with workspace_read_file), symmetric to an attachment id on a Workspace tool.
            trace.status = "failed"
            trace.error_code = "invalid_request"
            trace.error_message = "This id is a workspace file; document tools read session attachments only."
            payload = {"error": True, "code": "invalid_request", "retryable": False,
                       "message": "this id is a workspace file, not a session attachment; read it with workspace_read_file",
                       "context": {"reason": "reference_type_mismatch", "reference_type": "workspace_file",
                                   "expected_reference_type": "session_attachment", "file_id": str(args.get("doc_id"))}}
            return DispatchResult(call_id, func_name, json.dumps(payload, ensure_ascii=False), trace, is_error=True)
        if (func_name.startswith("document.") and allowed_document_ids is not None
                and args.get("doc_id") not in (None, "") and args.get("doc_id") not in allowed_document_ids):
            trace.status = "failed"
            # WO-B01-S02 U2.4 (§7.1, §9.3): canonical ``file_not_found`` (existence not disclosed);
            # the legacy code stays as the reason so existing consumers keep their meaning.
            trace.error_code = "file_not_found"
            trace.error_message = "Document is not in this run's authorized references."
            payload = {"error": True, "code": "file_not_found", "message": "document is not available to this run",
                       "retryable": False, "context": {"reason": "document_not_referenced"}}
            return DispatchResult(call_id, func_name, json.dumps(payload, ensure_ascii=False), trace, is_error=True)

        if shared is None:
            trace.status = "failed"
            trace.error_code = "legacy_execution_disabled"
            trace.error_message = (
                f"Legacy direct tool execution is disabled for '{func_name}'; "
                "all tool invocations must pass through OmniToolRuntime."
            )
            error_json = json.dumps(
                {"error": True, "code": "legacy_execution_disabled", "message": trace.error_message},
                ensure_ascii=False,
            )
            return DispatchResult(call_id, func_name, error_json, trace, is_error=True)

        if not getattr(shared, "handles", lambda _n: False)(func_name):
            trace.status = "failed"
            trace.error_code = "tool_not_found"
            trace.error_message = f"도구 '{func_name}'을(를) 찾을 수 없습니다."
            error_json = json.dumps(
                {"error": True, "code": "tool_not_found", "message": trace.error_message},
                ensure_ascii=False,
            )
            return DispatchResult(call_id, func_name, error_json, trace, is_error=True)

        if constraints is not None:
            allowed, deny_reason = constraints.check_tool_permission(func_name)
            if not allowed:
                trace.status = "failed"
                trace.error_code = "permission_denied"
                trace.error_message = f"'{func_name}' denied ({deny_reason or 'constraint'})."
                return DispatchResult(
                    call_id, func_name,
                    json.dumps({"error": True, "code": "permission_denied"}, ensure_ascii=False),
                    trace, is_error=True,
                )
        if getattr(shared, "delegation_budget", None) is not None and getattr(shared, "registry", None) is not None:
            spec = shared.registry.get(func_name)
            if spec is not None:
                trace.tool_revision = spec.revision_digest()
        return await self._execute_shared(shared, call_id, func_name, args, trace, timeout_sec)

    async def _execute_shared(
        self,
        shared: Any,
        call_id: str,
        func_name: str,
        args: Dict[str, Any],
        trace: ToolExecutionTrace,
        timeout_sec: float,
    ) -> DispatchResult:
        """Run one shared-stack tool call (MCP / unified registry / skill.load)."""
        from app.workflow.authorization import RuleViolation
        from app.workflow.hooks import HookValidationError
        from app.workflow.omni_tools import OmniToolError

        from app.runtime.fence import ToolExecutionWindow, current_tool_window
        from app.workflow.ledger import current_operation_id

        start_time = time.monotonic()
        window = ToolExecutionWindow(asyncio.get_running_loop().time() + timeout_sec)
        try:
            async with asyncio.timeout_at(window.deadline):
                operation = current_operation_id.set(call_id)
                tool_window = current_tool_window.set(window)
                try:
                    value = await shared.execute(func_name, args, timeout=timeout_sec)
                finally:
                    current_tool_window.reset(tool_window)
                    current_operation_id.reset(operation)
        except asyncio.TimeoutError:
            if window.summary_progress is not None:
                from app.runtime.adaptive_reading import timed_out_summary

                value = {"status": "ok", "result": timed_out_summary(window.summary_progress)}
                trace.duration_ms = int((time.monotonic() - start_time) * 1000)
                trace.error_code = "tool_timeout"
                trace.status = "completed"
                content = json.dumps(value, ensure_ascii=False)
                trace.result_size_bytes = len(content.encode("utf-8"))
                return DispatchResult(call_id, func_name, content, trace)
            trace.status = "failed"
            trace.duration_ms = int((time.monotonic() - start_time) * 1000)
            trace.error_code = "tool_timeout"
            trace.error_message = f"도구 실행 제한 시간({timeout_sec}초)을 초과했습니다."
            return DispatchResult(call_id, func_name, json.dumps({"error": True, "code": "tool_timeout"}, ensure_ascii=False), trace, is_error=True)
        except (RuleViolation, HookValidationError, OmniToolError) as exc:
            trace.status = "failed"
            trace.duration_ms = int((time.monotonic() - start_time) * 1000)
            trace.error_code = str(getattr(exc, "code", "tool_denied"))
            if (trace.error_code in ("approval_required", "awaiting_approval")
                    and getattr(shared, "pending_approval", None) is not None):
                # CLOSE-02 A3-a: the runtime parked this call for approval; it waits, it did not fail
                trace.status = "awaiting_approval"
            trace.error_message = str(exc)
            payload = {"error": True, "code": trace.error_code, "message": str(exc)}
            if hasattr(exc, "retryable"):
                payload["retryable"] = bool(getattr(exc, "retryable"))
            # WO-B01-S02 U2.4 (§7.2): the canonical context (reason, document_id, ...) reaches the model.
            context = {key: value for key, value in dict(getattr(exc, "context", None) or {}).items()
                       if key != "raw_result"}
            if context:
                payload["context"] = context
            return DispatchResult(
                call_id, func_name,
                json.dumps(payload, ensure_ascii=False, default=str),
                trace, is_error=True,
            )
        except Exception as exc:  # noqa: BLE001 - classified, never escapes the dispatcher
            trace.status = "failed"
            trace.duration_ms = int((time.monotonic() - start_time) * 1000)
            code = str(getattr(exc, "code", "") or "execution_error")
            trace.error_code = code
            trace.error_message = f"{type(exc).__name__}: {exc}"
            payload = {"error": True, "code": code, "message": str(exc)}
            if hasattr(exc, "retryable"):
                payload["retryable"] = bool(getattr(exc, "retryable"))
            return DispatchResult(
                call_id, func_name,
                json.dumps(payload, ensure_ascii=False),
                trace, is_error=True,
            )
        duration_ms = int((time.monotonic() - start_time) * 1000)
        from app.workflow.omni_tools import extract_tool_failure

        failure = extract_tool_failure(value)
        res_str = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
        if failure is not None:
            err_code, err_msg = failure
            trace.status = "failed"
            trace.duration_ms = duration_ms
            trace.error_code = err_code
            trace.error_message = err_msg
            trace.result_size_bytes = len(res_str.encode("utf-8"))
            return DispatchResult(call_id, func_name, res_str, trace, is_error=True)
        if isinstance(value, dict) and isinstance(value.get("result"), dict):
            if value["result"].get("provider_dispatch_uncertain") and value["result"].get("partial_reason") == "tool_timeout":
                trace.error_code = "tool_timeout"
        trace.status = "completed"
        trace.duration_ms = duration_ms
        trace.result_size_bytes = len(res_str.encode("utf-8"))
        return DispatchResult(call_id, func_name, res_str, trace, is_error=False)

    async def execute_batch(
        self,
        calls: List[ToolCall],
        step: int = 1,
        service: Optional[str] = None,
        timeout: Optional[float] = None,
        allowed_document_ids: Optional[List[str]] = None,
        input_budget_tokens: Optional[int] = None,
        remaining_input_tokens: Optional[int] = None,
        constraints: Optional[Any] = None,
        shared: Optional[Any] = None,
    ) -> List[DispatchResult]:
        """Executes read-only tool calls concurrently and side-effect calls sequentially (R1-FIX-12 C)."""
        batch_size = max(1, len(calls))
        read_only_indices: List[int] = []
        side_effect_indices: List[int] = []
        for idx, call in enumerate(calls):
            spec = None
            if shared is not None and getattr(shared, "registry", None) is not None:
                spec = shared.registry.get(call.function.name)
            needs_approval = getattr(shared, "approval_required", None)
            if (spec is not None and spec.is_read_only and spec.source != "mcp"
                    and not (needs_approval and needs_approval(call.function.name))):
                read_only_indices.append(idx)
            else:
                side_effect_indices.append(idx)

        results: List[Optional[DispatchResult]] = [None] * len(calls)
        if read_only_indices:
            ro_tasks = [
                self.execute_tool_call(
                    calls[i],
                    step=step,
                    service=service,
                    timeout=timeout,
                    allowed_document_ids=allowed_document_ids,
                    input_budget_tokens=input_budget_tokens,
                    remaining_input_tokens=remaining_input_tokens,
                    batch_size=batch_size,
                    constraints=constraints,
                    shared=shared,
                )
                for i in read_only_indices
            ]
            ro_res = await asyncio.gather(*ro_tasks)
            for i, r in zip(read_only_indices, ro_res):
                results[i] = r

        # Side effects wait for the read batch. A terminal provider condition stops the remaining
        # operations before approval, mutation, or an additional model dispatch.
        from app.runtime.task_state import active_task_run

        state = active_task_run.get()
        if state is not None and (state.provider_rate_limited or state.summary_deadline_reached):
            return [result for result in results if result is not None]
        for i in side_effect_indices:
            results[i] = await self.execute_tool_call(
                calls[i],
                step=step,
                service=service,
                timeout=timeout,
                allowed_document_ids=allowed_document_ids,
                input_budget_tokens=input_budget_tokens,
                remaining_input_tokens=remaining_input_tokens,
                batch_size=batch_size,
                constraints=constraints,
                shared=shared,
            )
            if shared is not None and getattr(shared, "pending_approval", None) is not None:
                break

        return [r for r in results if r is not None]

dispatcher = ToolDispatcher()
