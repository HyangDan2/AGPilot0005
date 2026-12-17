"""Schemas and shared budget for model-proposed runs on the existing AgentRunner."""
from __future__ import annotations

import asyncio
import os
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


FEATURE = "AGCORE_S05_ADAPTIVE_ENABLED"
DELEGATE = "system.delegate"
MAX_CHILDREN = 4
PARALLELISM = 2
require_provider_result: ContextVar[bool] = ContextVar("require_provider_result", default=False)


def enabled() -> bool:
    """WP-2 §6.2: Enabled by default in S05; strictly honors explicit operator disable (0/false/no/off)."""
    raw = os.getenv(FEATURE)
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() not in {"0", "false", "no", "off"}


class ChildProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=80)
    role: str = Field(min_length=1, max_length=300)
    objective: str = Field(min_length=1, max_length=4000)
    capabilities: list[str] = Field(default_factory=list, max_length=16)
    reference_ids: list[str] = Field(default_factory=list, max_length=10)
    depends_on: list[str] = Field(default_factory=list, max_length=3)
    model_calls: int = Field(default=2, ge=1, le=4)
    tool_calls: int = Field(default=2, ge=0, le=8)
    tokens: int = Field(default=8000, ge=1024, le=32_000)


class DelegationProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=80)
    mode: Literal["sequential", "parallel"]
    tasks: list[ChildProposal] = Field(min_length=1, max_length=MAX_CHILDREN)

    @model_validator(mode="after")
    def dependencies(self):
        pending = {task.id: set(task.depends_on) for task in self.tasks}
        if len(pending) != len(self.tasks):
            raise ValueError("Child task IDs must be unique")
        completed: set[str] = set()
        while pending:
            ready = {key for key, requirements in pending.items() if requirements <= completed}
            if not ready:
                raise ValueError("Child dependencies must be acyclic and refer to the same batch")
            for key in ready:
                pending.pop(key)
            completed.update(ready)
        return self


class BudgetRefused(RuntimeError):
    code = "delegation_budget_exceeded"

    def __init__(self, message: str, *, kind: str = "model_calls") -> None:
        super().__init__(message)
        self.kind = kind


@dataclass
class ModelBoundary:
    capacity: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(PARALLELISM))
    throttled: bool = False


@dataclass
class Budget:
    """An event-loop-owned budget. Reservations and refunds contain no awaits."""

    model_calls: int
    tool_calls: int
    tokens: int
    model_boundary: ModelBoundary = field(default_factory=ModelBoundary, compare=False)

    def consume(self, model_calls: int = 0, tool_calls: int = 0, tokens: int = 0) -> None:
        for kind, requested, remaining in (
            ("model_calls", model_calls, self.model_calls), ("tool_calls", tool_calls, self.tool_calls),
            ("tokens", tokens, self.tokens),
        ):
            if requested > remaining:
                raise BudgetRefused("The run does not have sufficient remaining budget.", kind=kind)
        self.model_calls -= model_calls
        self.tool_calls -= tool_calls
        self.tokens -= tokens

    def allocate(self, tasks: list[ChildProposal]) -> dict[str, Budget]:
        self.consume(
            model_calls=sum(task.model_calls for task in tasks),
            tool_calls=sum(task.tool_calls for task in tasks),
            tokens=sum(task.tokens for task in tasks),
        )
        return {task.id: Budget(task.model_calls, task.tool_calls, task.tokens, self.model_boundary) for task in tasks}

    def refund(self, allocation: Budget) -> None:
        self.model_calls += allocation.model_calls
        self.tool_calls += allocation.tool_calls
        self.tokens += allocation.tokens
        allocation.model_calls = 0
        allocation.tool_calls = 0
        allocation.tokens = 0


async def delegate(id: str, mode: str, tasks: list[dict]) -> dict:
    from app.runtime.task_state import active_task_run
    from app.workflow.omni_tools import OmniToolError

    state = active_task_run.get()
    if state is None or state.delegate is None:
        raise OmniToolError("delegation_unavailable", "Delegation requires a current root run.")
    try:
        proposal = DelegationProposal.model_validate({"id": id, "mode": mode, "tasks": tasks})
    except ValueError as exc:
        raise OmniToolError("invalid_delegation", "Verify task IDs and dependency order.") from exc
    try:
        return await state.delegate(proposal)
    except BudgetRefused as exc:
        raise OmniToolError(exc.code, str(exc)) from exc
