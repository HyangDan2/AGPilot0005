"""WO-R33 WP-05: reusable workflow definitions.

A definition (``agcore.workflow/1``) is *what* to run; a run is the existing R3 workflow run
(checkpoint, approval gate, resume, recovery all unchanged).  :func:`plan_steps_for` turns a
definition plus caller inputs into the ``plan_steps`` the runtime already accepts, so a
definition adds no second execution path.

Definition fields: ``id``, ``version``, ``name``, ``description``, ``inputs`` (name, type,
required, default), ``required_capabilities``, ``steps`` (PlanStep contract), ``approval_gates``,
``verification`` (criteria), ``output`` and ``recovery``.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set

__all__ = ["validate_workflow", "plan_steps_for", "WorkflowInputError", "WORKFLOW_SCHEMA"]

WORKFLOW_SCHEMA = "agcore.workflow/1"
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9\-]{1,63}$")
_VERSION_RE = re.compile(r"^\d+(\.\d+){1,3}$")
_INPUT_TYPES = ("string", "number", "boolean", "document_id", "workspace_file_id", "path", "json")
_STEP_FIELDS = {"step_id", "name", "capability", "tool_name", "skill_name", "depends_on", "parallel_group",
                "input_bindings", "output_key", "approval_required", "max_retries", "timeout_seconds", "condition"}
_REF_RE = re.compile(r"\$(context\.inputs|outputs|steps)\.([A-Za-z0-9_\-]+)")
#: Capabilities that are not registry tools but are still served by the runtime.
VIRTUAL_CAPABILITIES = {"artifact.verify"}


class WorkflowInputError(ValueError):
    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        super().__init__(f"{code}: {detail}" if detail else code)


def _refs(value: Any) -> List[tuple]:
    found: List[tuple] = []
    if isinstance(value, str):
        found.extend(_REF_RE.findall(value))
    elif isinstance(value, Mapping):
        for item in value.values():
            found.extend(_refs(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.extend(_refs(item))
    return found


def validate_workflow(payload: Any, *, known_capabilities: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    errors: List[str] = []
    warnings: List[str] = []
    if not isinstance(payload, Mapping):
        return {"errors": ["workflow_must_be_object"], "warnings": [], "capabilities": []}
    if payload.get("schema", WORKFLOW_SCHEMA) != WORKFLOW_SCHEMA:
        errors.append(f"unsupported_schema: {payload.get('schema')}")
    if not _ID_RE.match(str(payload.get("id") or "")):
        errors.append("invalid_workflow_id")
    if not _VERSION_RE.match(str(payload.get("version") or "")):
        errors.append("invalid_workflow_version")
    if not str(payload.get("name") or "").strip():
        errors.append("workflow_name_required")
    inputs = payload.get("inputs") or []
    input_names: Set[str] = set()
    if not isinstance(inputs, list):
        errors.append("inputs_must_be_list")
        inputs = []
    for index, item in enumerate(inputs):
        if not isinstance(item, Mapping) or not re.match(r"^[a-z_][a-z0-9_]{0,63}$", str(item.get("name") or "")):
            errors.append(f"input[{index}]_invalid_name")
            continue
        if str(item.get("type") or "string") not in _INPUT_TYPES:
            errors.append(f"input_invalid_type: {item['name']}")
        if item["name"] in input_names:
            errors.append(f"duplicate_input: {item['name']}")
        input_names.add(str(item["name"]))
    steps = payload.get("steps")
    if not isinstance(steps, list) or not steps:
        errors.append("steps_required")
        steps = []
    step_ids: List[str] = []
    capabilities: List[str] = []
    from app.workflow.planner import PlanStep

    for index, step in enumerate(steps):
        if not isinstance(step, Mapping):
            errors.append(f"step[{index}]_not_object")
            continue
        unknown = set(step) - _STEP_FIELDS
        if unknown:
            errors.append(f"step_unknown_fields: {step.get('step_id')}: {sorted(unknown)}")
            continue
        try:
            parsed = PlanStep(**step)
        except Exception as exc:  # noqa: BLE001 - pydantic detail is the message
            errors.append(f"invalid_step: {step.get('step_id')}: {str(exc).splitlines()[0][:160]}")
            continue
        if parsed.step_id in step_ids:
            errors.append(f"duplicate_step_id: {parsed.step_id}")
        for dependency in parsed.depends_on:
            if dependency not in step_ids:
                errors.append(f"unknown_or_forward_dependency: {parsed.step_id} -> {dependency}")
        for root, name in _refs(parsed.input_bindings):
            if root == "context.inputs" and name not in input_names:
                errors.append(f"binding_to_undeclared_input: {parsed.step_id}: {name}")
            if root in ("outputs", "steps") and name not in step_ids:
                errors.append(f"binding_to_unknown_or_later_step: {parsed.step_id}: {name}")
            if root in ("outputs", "steps") and name in step_ids and name not in parsed.depends_on:
                errors.append(f"binding_without_dependency: {parsed.step_id}: {name}")
        if not re.match(r"^[A-Za-z][A-Za-z0-9_\-]*(\.[A-Za-z0-9_\-]+)*$", parsed.capability):
            errors.append(f"invalid_capability_name: {parsed.step_id}")
        step_ids.append(parsed.step_id)
        capabilities.append(parsed.capability)
    declared = payload.get("required_capabilities")
    if declared is not None and (
        not isinstance(declared, list) or not all(isinstance(value, str) for value in declared)
        or set(declared) != set(capabilities)
    ):
        errors.append("required_capabilities_mismatch")
    gates = payload.get("approval_gates", [])
    if not isinstance(gates, list) or not all(isinstance(value, str) for value in gates):
        errors.append("approval_gates_must_be_string_list")
        gates = []
    for gate in gates:
        if gate not in step_ids:
            errors.append(f"approval_gate_unknown_step: {gate}")
    if known_capabilities is not None:
        known = set(known_capabilities) | VIRTUAL_CAPABILITIES
        for capability in capabilities:
            if capability not in known:
                warnings.append(f"capability_unavailable: {capability}")
    verification = payload.get("verification") or {}
    criteria = verification.get("criteria", []) if isinstance(verification, Mapping) else None
    if not isinstance(criteria, list):
        errors.append("invalid_verification_criteria")
        criteria = []
    for item in criteria:
        if not isinstance(item, Mapping) or item.get("type") not in (
            "functional", "structural", "content", "numerical", "visual", "accessibility", "policy",
        ):
            errors.append("invalid_verification_criterion")
    return {"errors": errors, "warnings": warnings, "capabilities": sorted(set(capabilities))}


def _coerce(item: Mapping[str, Any], value: Any) -> Any:
    kind = str(item.get("type") or "string")
    if value is None:
        return None
    if kind == "number":
        try:
            return float(value) if "." in str(value) else int(value)
        except (TypeError, ValueError) as exc:
            raise WorkflowInputError("invalid_input", str(item.get("name"))) from exc
    if kind == "boolean":
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes", "on")
    if kind == "json":
        return value
    text = str(value)
    if len(text) > 20_000:
        raise WorkflowInputError("input_too_long", str(item.get("name")))
    return text


def resolve_inputs(definition: Mapping[str, Any], inputs: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    supplied = dict(inputs or {})
    declared = {str(item["name"]): item for item in definition.get("inputs") or []}
    unknown = sorted(set(supplied) - set(declared))
    if unknown:
        raise WorkflowInputError("unknown_input", ",".join(unknown))
    resolved: Dict[str, Any] = {}
    for name, item in declared.items():
        value = supplied.get(name, item.get("default"))
        if isinstance(value, str) and not value.strip():
            value = item.get("default")
        if value is None and item.get("required"):
            raise WorkflowInputError("missing_required_input", name)
        resolved[name] = _coerce(item, value)
    return resolved


def plan_steps_for(definition: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """The definition's steps as runtime ``plan_steps`` (approval gates applied)."""
    gates = set(definition.get("approval_gates") or [])
    steps: List[Dict[str, Any]] = []
    for step in definition.get("steps") or []:
        item = {key: value for key, value in dict(step).items() if key in _STEP_FIELDS}
        if item.get("step_id") in gates:
            item["approval_required"] = True
        steps.append(item)
    return steps
