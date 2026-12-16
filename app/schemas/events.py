"""SSE Event Schemas and Payload Definitions."""
import time
from typing import Any, Dict, Literal, Optional
from pydantic import BaseModel, Field

EventType = Literal[
    "run.started",
    "run.deferred",
    "step.started",
    "model.started",
        "model.completed",
        "reasoning.delta",
    "tool.started",
    "tool.completed",
    "step.completed",
    "answer.delta",
    "evidence.coverage",
    "run.completed",
    "run.awaiting_approval",
    "run.awaiting_clarification",
    "run.needs_input",  # CLOSE-02 A3-b: approval expired; resumable with a renewed card
    "run.steering",
    "run.task_state",
    "run.child",
    "run.workflow",
    "run.failed",
    "run.cancelled",
    # R2 Canvas artifact events (additive; WO-C06)
    "artifact.created",
    "artifact.delta",
    "artifact.updated",
    "artifact.edit.proposed",
    "artifact.edit.applied",
    "artifact.edit.rejected",
    "artifact.error",
    "artifact.file",
    # R3.4 content-first document mode (additive; WO-R34 D3)
    "artifact.draft.started",
    "artifact.candidate",
    "artifact.committed",
    "artifact.discarded",
    # R3 Workflow events (additive; WO-R3-PREDEV WP-02/WP-09)
    "workflow.started",
    "workflow.plan.created",
    "workflow.step.started",
    "workflow.step.completed",
    "workflow.approval.required",
    "workflow.checkpoint.saved",
    "workflow.completed",
    "workflow.failed",
    "workflow.cancelled",
]

class SSEEvent(BaseModel):
    run_id: str
    event_id: str
    event: EventType
    timestamp: float = Field(default_factory=time.time)
    status: str
    data: Dict[str, Any] = Field(default_factory=dict)

    def to_sse(self) -> str:
        import json
        payload = {
            "run_id": self.run_id,
            "event_id": self.event_id,
            "timestamp": self.timestamp,
            "status": self.status,
            **self.data
        }
        # FIX-07: the standard SSE ``id:`` field carries the same cursor as the JSON ``event_id``
        # so EventSource/fetch clients get Last-Event-ID for replay and approval resume.
        frame_id = str(self.event_id).replace("\r", "").replace("\n", "")
        return f"id: {frame_id}\nevent: {self.event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
