"""Scoped, value-free learning metadata and evaluation contracts for the existing Library."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from app.library.definitions import checksum_files

PREFIX = "learned-s05-"


def identity(scope, workspace_id: str) -> dict:
    return {
        "tenant_id": scope.tenant_id, "owner": scope.owner_id,
        "service_id": scope.service_id, "workspace_id": workspace_id,
    }


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def experience(state) -> dict:
    from app.runtime.delegation import DELEGATE

    traces = [
        {"call_id": trace.tool_call_id, "tool": trace.tool_name,
         "arguments": sorted(trace.arguments), "status": trace.status, "error": trace.error_code,
         "revision": trace.tool_revision}
        for trace in state.traces if trace.tool_name != DELEGATE
    ]
    revisions = {}
    bindings = {}
    runtime = state.shared_runtime
    for row in traces:
        spec = runtime.registry.get(row["tool"]) if runtime and runtime.registry else None
        if spec is None or row["revision"] != spec.revision_digest():
            continue
        revisions[spec.qualified_name] = row["revision"]
        properties = (spec.input_schema or {}).get("properties", {})
        bindings[spec.qualified_name] = {
            key: properties.get(key, {}).get("type", "string") for key in row["arguments"]
        }
    outcome = state.status
    if outcome == "completed" and any(row["status"] == "failed" for row in traces):
        outcome = "recovered"
    return {
        "run_id": state.run_id,
        "outcome": outcome,
        "scope": identity(state.execution_scope, state.workspace_id),
        "traces": traces,
        "tool_revisions": revisions,
        "parameter_types": bindings,
        "delivery": (state.delivery_verdict or {}).get("outcome"),
        "provider_contract_revision": ((state.context_report or {}).get("provider_contract") or {}).get("contract_revision"),
        "model_label": state.model_label,
        "error": (state.error or {}).get("code"),
    }


def workflow_candidate(name: str, source: dict) -> dict:
    from app.library.workflows import WORKFLOW_SCHEMA

    steps, inputs = [], []
    revisions = source["tool_revisions"]
    parameter_types = source["parameter_types"]
    for observed in source["traces"]:
        tool = observed["tool"]
        if observed["status"] != "completed" or tool not in revisions:
            continue
        step_id = f"step-{len(steps) + 1}"
        bindings = {}
        for index, parameter in enumerate(observed["arguments"], 1):
            key = f"step_{len(steps) + 1}_arg_{index}"
            shape = parameter_types.get(tool, {}).get(parameter, "string")
            kind = {"integer": "number", "number": "number", "boolean": "boolean",
                    "array": "json", "object": "json"}.get(shape if isinstance(shape, str) else "json", "string")
            inputs.append({"name": key, "type": kind, "required": True})
            bindings[parameter] = f"$context.inputs.{key}"
        steps.append({
            "step_id": step_id, "capability": tool, "input_bindings": bindings,
            "depends_on": [steps[-1]["step_id"]] if steps else [],
        })
    return {
        "id": name, "name": name, "schema": WORKFLOW_SCHEMA, "version": "1.0.0",
        "description": "Reviewed procedure from a scoped run; validate the current task before applying.",
        "required_capabilities": sorted({step["capability"] for step in steps}),
        "inputs": inputs, "steps": steps,
        "tool_revisions": {step["capability"]: revisions[step["capability"]] for step in steps},
        "workspace_required": True, "services": [source["scope"]["service_id"]],
    }


def candidate_checksum(kind: str, item_id: str, text: str) -> str:
    filename = "SKILL.md" if kind == "skills" else f"{item_id}.json"
    return checksum_files({filename: text})


@dataclass(frozen=True)
class EvaluationCase:
    """An observation written by the engineering evaluator, never parsed from approval input."""

    task_digest: str
    evidence_sha256: str
    holdout: bool
    real_provider: bool
    success: bool
    accuracy_nonregression: bool
    candidate_contributed: bool
    security_passed: bool


def eligible_evaluation(cases: list[EvaluationCase]) -> bool:
    return (
        len(cases) >= 3
        and len({case.task_digest for case in cases}) == len(cases)
        and len({case.evidence_sha256 for case in cases}) == len(cases)
        and any(case.holdout for case in cases)
        and all(case.evidence_sha256 and case.real_provider and case.success and case.accuracy_nonregression
                and case.candidate_contributed and case.security_passed for case in cases)
    )
