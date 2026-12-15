"""FIX-R1-01: AGPolicy — Read-only decision proposer without state mutation or execution authority."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import os
from types import MappingProxyType
from typing import Any, Dict, FrozenSet, Mapping, Optional, Protocol, Tuple

from app.runtime.policy.constraints import ActionType, ConstraintSpec


class DecisionType(str, Enum):
    """R1-FIX-06: Typed Policy Decision Contract."""

    NEXT_NODE = "NEXT_NODE"
    TOOL_SELECTION = "TOOL_SELECTION"
    CONTEXT_ALLOCATION = "CONTEXT_ALLOCATION"
    MODEL_PREFERENCE = "MODEL_PREFERENCE"
    REASONING_CONFIG = "REASONING_CONFIG"
    # Reserved contracts for follow-up phases (NOT active in Phase R1.1)
    RETRIEVAL_CONFIG = "RETRIEVAL_CONFIG"
    VERIFICATION = "VERIFICATION"
    REPLANNING = "REPLANNING"
    TERMINATION = "TERMINATION"


RESERVED_DECISION_TYPES: FrozenSet[str] = frozenset(
    {
        DecisionType.RETRIEVAL_CONFIG.value,
        DecisionType.VERIFICATION.value,
        DecisionType.REPLANNING.value,
    }
)


class EvidenceStrategy(str, Enum):
    DIRECT_ANSWER = "direct_answer"
    MINIMAL_EVIDENCE = "minimal_evidence"
    EXPANDED_EVIDENCE = "expanded_evidence"
    MULTI_DOCUMENT = "multi_document_evidence"
    GROUNDED_SYNTHESIS = "grounded_synthesis"
    SELECTIVE_VERIFICATION = "selective_verification"
    ABSTAIN = "evidence_abstention"


def adaptive_evidence_policy_enabled() -> bool:
    return os.environ.get("AGCORE_ADAPTIVE_EVIDENCE_POLICY_ENABLED", "").lower() in {"1", "true", "yes"}


def action_policy_enabled() -> bool:
    return os.environ.get('AGCORE_ACTION_POLICY_ENABLED','').lower() in {'1','true','yes'}


ACTION_PRECONDITIONS = {
    ActionType.RETRIEVE_MEMORY.value: 'can_retrieve_memory',
    ActionType.PREPARE_READ.value: 'can_prepare_read',
    ActionType.VERIFY.value: 'can_verify_packet',
    ActionType.ABSTAIN.value: 'can_abstain',
    ActionType.DIRECT_ANSWER.value: 'can_direct_answer',
}


def evidence_strategy(features: Mapping[str, Any]) -> EvidenceStrategy:
    if features.get("protected_workflow") or features.get("verification_required"):
        return EvidenceStrategy.SELECTIVE_VERIFICATION
    if features.get("evidence_incomplete") or features.get("recoverable_failure"):
        return EvidenceStrategy.EXPANDED_EVIDENCE
    count = features.get("evidence_count")
    if count == 0:
        return EvidenceStrategy.ABSTAIN if features.get("retrieval_complete") else EvidenceStrategy.EXPANDED_EVIDENCE
    if count is None:
        return EvidenceStrategy.EXPANDED_EVIDENCE if features.get("references_requested") else EvidenceStrategy.DIRECT_ANSWER
    if features.get("retrieval_complete") is False:
        return EvidenceStrategy.EXPANDED_EVIDENCE
    if features.get("multipart") and features.get("document_count", 0) > 1:
        return EvidenceStrategy.MULTI_DOCUMENT
    if features.get("multipart") or features.get("tentative"):
        return EvidenceStrategy.GROUNDED_SYNTHESIS
    return EvidenceStrategy.MINIMAL_EVIDENCE


@dataclass(frozen=True)
class StateView:
    """Immutable read-only projection of runtime state passed to AGPolicy and ActionValidator.

    Structurally prevents AGPolicy from mutating AgentState or invoking tools/clients directly (REG-POL-11).
    """

    run_id: str
    service_id: str
    step_count: int
    tool_call_count: int
    elapsed_seconds: float
    remaining_time_budget_seconds: float
    estimated_context_tokens: int
    has_pending_tool_calls: bool
    pending_tool_names: Tuple[str, ...] = ()
    pending_tool_call_ids: Tuple[str, ...] = ()
    pending_tool_count: int = 0
    has_final_answer: bool = False
    context_compacted: bool = False
    fallback_count: int = 0
    reasoning_effort: str = "default"
    rejected_signatures: FrozenSet[str] = field(default_factory=frozenset)
    last_tool_quality: Optional[str] = None
    extra_features: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def to_features_dict(self) -> Dict[str, Any]:
        """Privacy-safe numeric/categorical features for DecisionEvent/OutcomeEvent (REG-POL-20)."""
        features = {
            "service_id": self.service_id,
            "step_count": self.step_count,
            "tool_call_count": self.tool_call_count,
            "remaining_time_budget_seconds": round(self.remaining_time_budget_seconds, 4),
            "estimated_context_tokens": self.estimated_context_tokens,
            "has_pending_tool_calls": self.has_pending_tool_calls,
            "pending_tool_count": self.pending_tool_count,
            "has_final_answer": self.has_final_answer,
            "context_compacted": self.context_compacted,
            "fallback_count": self.fallback_count,
            "reasoning_effort": self.reasoning_effort,
            "last_tool_quality": self.last_tool_quality,
        }
        for key in ("references_requested", "evidence_incomplete", "protected_workflow", "verification_required",
                    "recoverable_failure", "multipart", "evidence_count", "document_count", "tentative", "retrieval_complete",
                    "last_tool_outcome"):
            if key in self.extra_features:
                features[key] = self.extra_features[key]
        for key in ACTION_PRECONDITIONS.values():
            if key in self.extra_features:
                features[key] = bool(self.extra_features[key])
        return features


@dataclass(frozen=True)
class PolicyProposal:
    """Proposal returned by AGPolicy. Treated strictly as a proposal until ActionValidator approves it."""

    decision_type: str  # "step_action" | "tool_dispatch" | "recovery"
    chosen_action: str  # ActionType value (kept as str so unsupported actions can be caught by Validator)
    proposed_parameters: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    behavior_policy_version: str = "agpolicy-r1-v1"
    action_probability: Optional[float] = None  # None when deterministic/unknown (FIX-R1-03)

    def signature(
        self,
        *,
        pending_tool_calls: Optional[Sequence[Any]] = None,
        state_view: Optional[StateView] = None,
    ) -> str:
        """FIX-06: Include canonical tool arguments and execution condition so corrected proposals do not falsely collide."""
        import hashlib
        import json as _json

        tool_names = tuple(self.proposed_parameters.get("tool_names", ()))
        base = f"{self.decision_type}:{self.chosen_action}:{','.join(tool_names)}"
        if pending_tool_calls:
            arg_parts = []
            for tc in pending_tool_calls:
                fn = getattr(tc, "function", None)
                tname = str(getattr(fn, "name", "") or "")
                raw_args = getattr(fn, "arguments", "")
                if isinstance(raw_args, dict):
                    raw_str = _json.dumps(raw_args, sort_keys=True, ensure_ascii=False)
                else:
                    raw_str = str(raw_args or "").strip()
                arg_parts.append(f"{tname}={raw_str}")
            arg_digest = hashlib.sha256("|".join(arg_parts).encode("utf-8")).hexdigest()[:16]
            return f"{base}:args={arg_digest}"
        if self.chosen_action == ActionType.CALL_MODEL.value and state_view is not None:
            return f"{base}:compacted={int(state_view.context_compacted)}:tools={state_view.tool_call_count}"
        return base


class AGPolicy(Protocol):
    version: str

    def propose(self, state_view: StateView, constraints: ConstraintSpec) -> PolicyProposal:
        """Return the next proposed action based strictly on read-only StateView and ConstraintSpec."""
        ...


class DefaultAGPolicy:
    """Deterministic baseline AGPolicy for Phase R1 parity with legacy AgentRunner."""

    version: str = "agpolicy-r1-v1"

    def propose(self, state_view: StateView, constraints: ConstraintSpec) -> PolicyProposal:
        if state_view.has_pending_tool_calls:
            return PolicyProposal(
                decision_type="tool_dispatch",
                chosen_action=ActionType.CALL_TOOLS.value,
                proposed_parameters=MappingProxyType(
                    {
                        "tool_call_ids": state_view.pending_tool_call_ids,
                        "tool_names": state_view.pending_tool_names,
                        "tool_count": state_view.pending_tool_count,
                    }
                ),
                behavior_policy_version=self.version,
                action_probability=None,
            )

        if state_view.has_final_answer:
            return PolicyProposal(
                decision_type="step_action",
                chosen_action=ActionType.TERMINATE.value,
                proposed_parameters=MappingProxyType({"terminal_status": "completed"}),
                behavior_policy_version=self.version,
                action_probability=None,
            )

        if action_policy_enabled():
            for action, feature in ACTION_PRECONDITIONS.items():
                if state_view.extra_features.get(feature) and action in constraints.allowed_actions:
                    return PolicyProposal(decision_type='step_action',chosen_action=action,
                        proposed_parameters=MappingProxyType({'reason':feature}), behavior_policy_version='agpolicy-r34-action-v1')

        parameters = {"reasoning_effort": state_view.reasoning_effort or constraints.default_reasoning_effort,
                      "context_budget_tokens": constraints.context_budget_tokens}
        policy_version = self.version
        if adaptive_evidence_policy_enabled():
            selected = evidence_strategy(state_view.extra_features)
            parameters["evidence_strategy"] = selected.value
            policy_version = "agpolicy-r34-evidence-v1"
            if selected is EvidenceStrategy.MINIMAL_EVIDENCE and state_view.estimated_context_tokens <= 2800:
                parameters["context_budget_tokens"] = min(constraints.context_budget_tokens, 4096)
        return PolicyProposal(
            decision_type="step_action",
            chosen_action=ActionType.CALL_MODEL.value,
            proposed_parameters=MappingProxyType(parameters),
            behavior_policy_version=policy_version,
            action_probability=None,
        )
