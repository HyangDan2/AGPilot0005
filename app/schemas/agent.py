"""Agent Execution REST API Request/Response Schemas."""
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator


class OutputFormatContract(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["json", "markdown_table", "csv"]
    required_keys: List[str] = Field(default_factory=list, max_length=32)
    required_columns: List[str] = Field(default_factory=list, max_length=32)
    required_artifacts: List[str] = Field(default_factory=list, max_length=16)

class AgentRunOptions(BaseModel):
    reasoning_effort: Optional[Literal['off', 'on', 'low', 'medium', 'high', 'default']] = None
    max_steps: Optional[int] = None
    max_tool_calls: Optional[int] = None
    temperature: Optional[float] = None
    timeout_seconds: Optional[float] = None

class DocumentExample(BaseModel):
    """WO-PRERELEASE-01 WP-12: one user document example applied to a generation request."""

    model_config = {"extra": "forbid"}

    format: Literal["docx", "xlsx", "pptx"]
    name: str = Field(default="", max_length=200)
    mode: Literal["style", "template"] = "style"
    document_id: Optional[str] = Field(default=None, pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
    outline: str = Field(default="", max_length=6000)


class SourceReference(BaseModel):
    model_config = {"extra": "forbid"}

    kind: Literal["workspace_file", "session_attachment"]
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")


class ReferencePin(BaseModel):
    """WO-B01-S02 U2.2: the revision the client saw when it chose a reference (Contract Lock §5)."""

    model_config = {"extra": "forbid"}

    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    revision: int = Field(ge=1)


class SourceResult(SourceReference):
    title: str
    status: Literal["available", "missing"]
    reason: Optional[str] = None


class RequiredArtifactSpec(BaseModel):
    """A2-04: Explicit deliverable artifact contract declared by the caller."""

    model_config = {"extra": "forbid"}

    path: Optional[str] = Field(default=None, max_length=512)
    format: Optional[str] = Field(default=None, max_length=32)
    description: Optional[str] = Field(default=None, max_length=500)


class SyncMessage(BaseModel):
    """One archived message sent by the client only when the server asked for it (backfill)."""

    client_message_id: str = Field(max_length=128)
    role: Literal["user", "assistant"]
    content: str
    client_seq: Optional[int] = None
    parent_message_id: Optional[str] = Field(default=None, max_length=128)
    status: Literal["complete", "failed"] = "complete"


class ConversationSync(BaseModel):
    """WO-R34 WP-01 ``agcore.conversation-sync/1``: one new turn plus the client's cursor."""

    branch_id: str = Field(default="main", max_length=128)
    parent_message_id: Optional[str] = Field(default=None, max_length=128)
    last_synced_message_id: Optional[str] = Field(default=None, max_length=128)
    client_message_id: str = Field(max_length=128)
    #: the client's id for this turn's reply placeholder; the stored reply uses it
    assistant_message_id: Optional[str] = Field(default=None, max_length=128)
    client_seq: Optional[int] = None
    backfill: List[SyncMessage] = Field(default_factory=list, max_length=64)
    migration_complete: bool = False


class AgentRunRequest(BaseModel):
    agent_id: str = "general-agent"
    message: str
    session_id: Optional[str] = None
    conversation_id: Optional[str] = Field(default=None, max_length=128)
    context_refs: List[str] = Field(default_factory=list)
    source_refs: List[SourceReference] = Field(default_factory=list, max_length=10)
    reference_pins: List[ReferencePin] = Field(default_factory=list, max_length=10)
    stream: bool = False
    options: Optional[AgentRunOptions] = None
    history: List[Dict[str, str]] = Field(default_factory=list, max_length=16)
    #: WO-R34: when present the server archive supplies the history; ``history`` is then ignored
    sync: Optional[ConversationSync] = None
    #: set by the server after the sync write, never from client input
    _archive_ref: Optional[Dict[str, Any]] = PrivateAttr(default=None)
    analysis_refs: List[str] = Field(default_factory=list, max_length=10)
    workspace_id: Optional[str] = None
    bind_workspace: bool = False
    approvals: List[str] = Field(default_factory=list, max_length=32)
    # -- FIX-04: R3 workflow capability entered through the ordinary agent endpoint
    capabilities: List[str] = Field(default_factory=list, max_length=32)
    workflow: Dict[str, Any] = Field(default_factory=dict)
    # -- WO-PRERELEASE-01 WP-12: at most one example per format, only for generation requests
    document_examples: List[DocumentExample] = Field(default_factory=list, max_length=3)
    # -- A2-04: explicit deliverable artifact contract (optional; general chat leaves empty)
    required_artifacts: List[RequiredArtifactSpec] = Field(default_factory=list, max_length=16)
    # -- WO-B01-S05-UAT-HF01 WP-G: explicit structured output format contract (optional)
    output_format: Optional[OutputFormatContract] = None
    # -- WO-B01-S05-UAT-HF03 WP-C (H05/H10): the user's persona preference. User input: it shapes tone and
    # role only, is placed below every system rule and never changes tools, scope, approval or ACL.
    persona: Optional[str] = Field(default=None, max_length=4000)

    @field_validator("document_examples")
    @classmethod
    def _one_example_per_format(cls, values: List[DocumentExample]) -> List[DocumentExample]:
        formats = [example.format for example in values]
        if len(formats) != len(set(formats)):
            raise ValueError("one document example per format")
        for example in values:
            if example.mode == "template" and not example.document_id:
                raise ValueError("a template example needs its stored document_id")
        return values

    @field_validator("approvals")
    @classmethod
    def _validate_approvals(cls, values: List[str]) -> List[str]:
        cleaned: List[str] = []
        for raw in values or []:
            if not isinstance(raw, str):
                raise ValueError("approval token must be a string")
            tok = raw.strip()
            if not tok or len(tok) > 256 or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in tok):
                raise ValueError("invalid approval token")
            if tok not in cleaned:
                cleaned.append(tok)
        return cleaned

class ToolExecutionTrace(BaseModel):
    _workspace_target: Optional[tuple[str, str]] = PrivateAttr(default=None)
    step: int
    tool_name: str
    tool_call_id: str
    arguments: Dict[str, Any]
    # CLOSE-02 A3-a: "awaiting_approval" = paused for a person's decision (resumable), never a failure
    status: Literal["running", "completed", "failed", "awaiting_approval"]
    duration_ms: Optional[int] = None
    result_size_bytes: Optional[int] = None
    tool_revision: Optional[str] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None

class ClarificationReplyRequest(BaseModel):
    """WP-H §14.2: Explicit clarification reply bound to clarification_id."""
    model_config = ConfigDict(extra="forbid")

    reply_to_clarification_id: str = Field(min_length=1, max_length=128)
    answer: str = Field(min_length=1, max_length=4000)


class QueueEnqueueRequest(BaseModel):
    """WP-C §9.3: Persistent per-session message queue enqueue request."""
    model_config = ConfigDict(extra="forbid")

    client_request_id: str = Field(min_length=1, max_length=128)
    message: str = Field(min_length=1, max_length=16000)
    workspace_id: Optional[str] = None
    context_refs: List[str] = Field(default_factory=list, max_length=16)
    workflow: Optional[Dict[str, Any]] = None
    skill_selection: Optional[Dict[str, Any]] = None
    definition_revision: Optional[str] = Field(default=None, max_length=128)
    output_format: Optional[OutputFormatContract] = None


class AgentRunResponse(BaseModel):
    root_run_id: Optional[str] = None
    parent_run_id: Optional[str] = None
    children: List[Dict[str, Any]] = Field(default_factory=list)
    workflow_status: Optional[Dict[str, Any]] = None
    learning_candidates: List[Dict[str, Any]] = Field(default_factory=list)
    learning_pending: bool = False
    model_label: Optional[str] = None
    run_id: str
    agent_id: str
    session_id: Optional[str] = None
    status: Literal["queued", "planning", "running", "verifying", "awaiting_approval", "awaiting_clarification", "completed", "needs_input", "partial", "paused", "failed", "cancelled"]
    canonical_outcome: Optional[Literal["COMPLETED", "PARTIAL", "CANCELLED", "INTERRUPTED", "FAILED"]] = None
    termination_reason: Optional[str] = None
    pending_clarification: Optional[Dict[str, Any]] = None
    pending_approval: Optional[Dict[str, Any]] = None
    #: HF03 CLOSE-01 F01: decisions applied on this run, oldest first ({approval_id, decision, decided_at}).
    approval_decisions: List[Dict[str, Any]] = Field(default_factory=list)
    format_verification: Optional[Dict[str, Any]] = None
    answer: Optional[str] = None
    sources: List[SourceResult] = Field(default_factory=list)
    traces: List[ToolExecutionTrace] = Field(default_factory=list)
    usage: Dict[str, Any] = Field(default_factory=dict)
    created_at: float
    finished_at: Optional[float] = None
    error: Optional[Dict[str, Any]] = None  # U2.6 PRE-GATE: canonical {code, message, retryable?, context?}
    # WO-R21-ADD-01: unified document references + evidence coverage travel with the run, so a
    # partial answer never arrives without the references it could not read and why.
    requested_refs: List[str] = Field(default_factory=list)
    available_refs: List[str] = Field(default_factory=list)
    unresolved_refs: List[Dict[str, Any]] = Field(default_factory=list)
    missing_references: List[str] = Field(default_factory=list)
    partial_reasons: Dict[str, str] = Field(default_factory=dict)
    evidence_coverage: Optional[Dict[str, Any]] = None
    synthesis_budget: Optional[Dict[str, Any]] = None
    model_usage: List[Dict[str, Any]] = Field(default_factory=list)
    document_coverage: List[Dict[str, Any]] = Field(default_factory=list)
    task_state: Optional[Dict[str, Any]] = None
