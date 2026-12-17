"""Model-authored task progress anchored to evidence observed by AgentRunner."""
from __future__ import annotations

from contextvars import ContextVar
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from app.runtime.state import AgentState

TASK_PLAN_CAPABILITY = "system.task_plan_update"
active_task_run: ContextVar[AgentState | None] = ContextVar("active_task_run", default=None)


class Todo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=80)
    title: str = Field(min_length=1, max_length=300)
    status: Literal["pending", "in_progress", "completed", "blocked", "failed", "cancelled"]
    priority: int = Field(default=50, ge=0, le=100)
    evidence_call_ids: list[str] = Field(default_factory=list, max_length=12)


class TaskPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plan: str = Field(min_length=1, max_length=1500)
    todos: list[Todo] = Field(max_length=16)
    expected_revision: int | None = Field(default=None, ge=0)


def update_task_plan(plan: str, todos: list[dict], expected_revision: int | None = None) -> dict:
    from app.library.secret_scan import scan_values
    from app.runtime.conversation_archive import archive
    from app.workflow.omni_tools import OmniToolError

    state = active_task_run.get()
    if state is None:
        raise OmniToolError("task_run_unavailable", "An active agent run is required.")
    proposal = TaskPlan(plan=plan, todos=todos, expected_revision=expected_revision)
    current_revision = int((state.task_state or {}).get("revision", 0))
    if state.delegation_budget is not None and expected_revision is not None and expected_revision != current_revision:
        raise OmniToolError("task_revision_conflict", "Use the current task revision or 0 for a new plan.",
                            context={"current_revision": current_revision}, retryable=True)
    if scan_values([proposal.plan, *(todo.title for todo in proposal.todos)]):
        raise OmniToolError("task_state_sensitive_data", "Remove credentials from the task plan.")
    ids = [todo.id for todo in proposal.todos]
    if len(set(ids)) != len(ids):
        raise OmniToolError("duplicate_task_id", "Task IDs must be unique.")
    observed = {trace.tool_call_id for trace in state.traces
                if trace.status == "completed" and trace.tool_name != TASK_PLAN_CAPABILITY}
    previous = {todo["id"]: todo for todo in (state.task_state or {}).get("todos", [])}
    for todo in proposal.todos:
        evidence = set(todo.evidence_call_ids)
        prior = previous.get(todo.id, {})
        retained = (todo.status == prior.get("status") == "completed" and todo.title == prior.get("title")
                    and evidence == set(prior.get("evidence_call_ids", [])))
        if (evidence - observed and not retained) or (todo.status == "completed" and not evidence):
            raise OmniToolError("task_evidence_required", "Use completed tool-call IDs for task evidence.")
    projection = proposal.model_dump(mode="json", exclude={"expected_revision"})
    if state.delegation_budget is not None:
        projection["revision"] = current_revision + 1
    projection["run_id"] = state.run_id
    ref = state.archive_ref
    if ref:
        checkpoint = projection
        if state.document_coverage.documents:
            from app.runtime.document_coverage import task_projection

            checkpoint = {**task_projection(state), **projection}
        archive().save_task_state(tuple(ref["key"]), ref["branch_id"], ref["message_id"], state.workspace_id, checkpoint)
    state.task_state = projection
    return {"task_state": projection, "note": "Task progress does not determine the run or delivery outcome."}
