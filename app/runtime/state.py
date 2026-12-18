"""Agent Runtime State Definition for LangGraph."""
import asyncio
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field
from app.core.auth import ConversationWorkspace
from app.schemas.agent import SourceResult, ToolExecutionTrace
from app.schemas.gateway import GatewayMessage, ToolCall
from app.knowledge.references import EvidenceCoverage, ReferenceResolution
from app.runtime.document_coverage import DocumentCoverage

class AgentState(BaseModel):
    run_id: str
    root_run_id: Optional[str] = None
    parent_run_id: Optional[str] = None
    delegation_budget: Optional[Any] = Field(default=None, exclude=True)
    delegate: Optional[Any] = Field(default=None, exclude=True)
    delegated_reference_ids: Optional[frozenset[str]] = Field(default=None, exclude=True)
    delegated_coverage: Dict[str, EvidenceCoverage] = Field(default_factory=dict, exclude=True)
    output_format: Optional[Any] = Field(default=None, exclude=True)
    format_correction_attempts: int = 0
    format_verification: Optional[Dict[str, Any]] = None
    pending_clarification: Optional[Dict[str, Any]] = None
    termination_reason: Optional[str] = None
    provider_rate_limited: bool = False
    summary_deadline_reached: bool = False
    summary_partial_text: str | None = Field(default=None, exclude=True)
    runtime_partial_reasons: Dict[str, str] = Field(default_factory=dict)
    session_id: Optional[str] = None
    conversation_id: Optional[str] = None
    #: WO-R34 WP-01: archive position of this run's user turn ``{"key", "branch_id", "message_id"}``
    archive_ref: Optional[Dict[str, Any]] = None
    #: WO-R34 WP-05: context report (per-component tokens, archive/summary state, stage latencies)
    context_report: Optional[Dict[str, Any]] = None
    durable_evidence: List[Dict[str, Any]] = Field(default_factory=list)
    consumed_document_calls: set[str] = Field(default_factory=set)
    service_id: Optional[str] = None
    owner_id: str = "default_user"
    tenant_id: str = "default_tenant"
    authenticated: bool = False
    execution_scope: Optional[Any] = None
    context_refs: List[str] = Field(default_factory=list)
    #: HOTFIX-08B compatibility view of the unified references (projected in the REST response).
    sources: List[SourceResult] = Field(default_factory=list)
    workspace_id: Optional[str] = None
    workspace_bound: bool = False
    approvals: List[str] = Field(default_factory=list)
    document_titles: Dict[str,str] = Field(default_factory=dict)
    # WO-B01-S02 U2.3: active registry attachments of the conversation (not resent by the client).
    available_attachment_ids: List[str] = Field(default_factory=list)
    # CLOSE-02 U05: the one Workspace file the user named in this message (default retrieval scope).
    named_file_scope: List[str] = Field(default_factory=list)
    #: CLOSE-02 R1: input tokens the last model step left for tool results (None: no provider contract).
    tool_read_budget_tokens: Optional[int] = None
    citations: List[Dict[str,Any]] = Field(default_factory=list)

    # WO-R21-ADD-01: unified document references + evidence coverage (None when nothing was requested)
    references: Optional[ReferenceResolution] = None
    #: WO-B01-S02 U2.2: ``{file_id: {revision, content_hash, origin}}`` fixed at reference resolution.
    reference_pins: Dict[str, Dict[str, Any]] = Field(default_factory=dict)
    evidence: Optional[EvidenceCoverage] = None
    document_coverage: DocumentCoverage = Field(default_factory=DocumentCoverage)
    document_summary_lock: Any = Field(default_factory=asyncio.Lock, exclude=True)
    workspace_page_lock: Any = Field(default_factory=asyncio.Lock, exclude=True)
    document_summary_cache: Dict[tuple, str] = Field(default_factory=dict, exclude=True)
    enrichment_attempts: int = 0
    recovery_planned: bool = False
    semantic_memory_checked: bool = False
    enrichment_attempted_keys: List[str] = Field(default_factory=list)
    synthesis_reserve_tokens: int = 0
    request_message: str = ""
    current_user_instruction: Optional[str] = None
    steering_queue: List[Dict[str, str]] = Field(default_factory=list)
    task_state: Optional[Dict[str, Any]] = None
    
    # Message history
    messages: List[GatewayMessage] = Field(default_factory=list)
    
    # Step & Budget counters
    step_count: int = 0
    tool_call_count: int = 0
    max_steps: int = 20
    max_tool_calls: int = 16
    
    # State tracking (G-03: awaiting_approval is a resumable non-terminal state)
    status: Literal["queued", "running", "awaiting_approval", "completed", "partial", "failed", "cancelled"] = "queued"
    pending_tool_calls: List[ToolCall] = Field(default_factory=list)
    paused_tool_calls: List[ToolCall] = Field(default_factory=list)
    final_answer: Optional[str] = None
    model_label: Optional[str] = None
    error: Optional[Dict[str, Any]] = None  # U2.6 PRE-GATE: canonical {code, message, retryable?, context?}
    
    # Traces & Events
    traces: List[ToolExecutionTrace] = Field(default_factory=list)
    usage: Dict[str, int] = Field(default_factory=dict)
    
    # Stream flag
    stream: bool = False
    reasoning_effort: Optional[str] = None
    #: WO-PRERELEASE-01 WP-12: document examples applied to this run (format, mode, document_id, outline).
    document_examples: List[Dict[str, Any]] = Field(default_factory=list)
    # WO-UAT-01 WP-04: the user accepted an offered continuation; the first model call must use a tool.
    continuation_required: bool = False
    # WO-R3.1 WO-03: runtime claim checks on the final answer (e.g. unverified_save_claim).
    claim_checks: List[Dict[str, Any]] = Field(default_factory=list)
    
    # Custom client for Direct Demo Adapter
    custom_client: Optional[Any] = None

    # FIX-02 P1: common R3 stack exposed to this run (capabilities / skills / rules / MCP).
    shared_context: Dict[str, Any] = Field(default_factory=dict)
    # FIX-05 / A-06: single executable shared tool runtime (OmniToolRuntime).
    shared_runtime: Optional[Any] = None
    # G-02 / G-04: fail-closed provider contract default & generic required artifacts contract
    require_provider_contract: bool = True
    context_budget_override: Optional[int] = None
    check_live_tool_policy: bool = True
    backing_store: Optional[Any] = None
    required_artifacts: List[Dict[str, Any]] = Field(default_factory=list)
    inferred_required_artifacts: List[Dict[str, Any]] = Field(default_factory=list)
    delivery_verdict: Optional[Dict[str, Any]] = None

    model_config = {"arbitrary_types_allowed": True}

    @property
    def verification_partial_reasons(self) -> Dict[str, str]:
        """Expose outstanding verification failures from the canonical write paths."""
        failures = set()
        for trace in self.traces:
            args = trace.arguments
            target = args.get("output_path") or args.get("path") or args.get("file_id")
            key = (trace.tool_name, str(args.get("workspace_id") or ""), str(target or trace.tool_call_id))
            if trace.error_code == "artifact_verification_required":
                failures.add(key)
            elif trace.status == "completed":
                failures.discard(key)
        if failures:
            return {**self.runtime_partial_reasons,
                    "artifact_verification_required": "a candidate could not pass verification and was not saved"}
        return dict(self.runtime_partial_reasons)

    def record_document_completeness(self) -> None:
        incomplete = list(self.document_coverage.unverified_full_reads())
        if incomplete:
            self.runtime_partial_reasons["incomplete_read"] = ", ".join(incomplete)
        else:
            self.runtime_partial_reasons.pop("incomplete_read", None)

    def partial_reason_report(self) -> dict[str, str]:
        return {
            **(self.evidence.reasons() if self.evidence is not None else {}),
            **self.verification_partial_reasons,
            **{finding["code"]: "the answer claimed a result this run did not verify" for finding in self.claim_checks},
        }

    @property
    def workspace_binding(self) -> Optional[ConversationWorkspace]:
        if not self.workspace_bound or self.conversation_id is None:
            return None
        return ConversationWorkspace(self.conversation_id, self.workspace_id)
