"""Workflow event journal for `GET /agent/workflows/runs/{run_id}/events` (FIX-05).

The R3 stream is a one-shot SSE response: if the browser loses it before a terminal event
it has no way to learn what it missed.  HD2AI's `r3-wf/v1` contract asks for an event replay
endpoint with ``Last-Event-ID`` (and ``410 event_replay_expired`` when the journal can no
longer serve the requested position), so this module keeps a bounded, ordered record of the
nine ``workflow.*`` events per run and lets a reconnecting reader:

1. replay everything after the last event it saw, then
2. follow the live run for as long as it is running.

The journal is **per process and in-memory** on purpose: it carries no user document
content beyond what the events already publish, and a restart honestly answers
``event_replay_expired`` (the client then falls back to the run snapshot from
``GET /runs/{run_id}``) instead of inventing a history it does not have.  Retention is
bounded so a long-lived process cannot grow without limit.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

__all__ = [
    "EVENT_REPLAY_EXPIRED",
    "JournalEvent",
    "EventJournal",
    "EventReplayExpired",
    "TERMINAL_EVENTS",
]

EVENT_REPLAY_EXPIRED = "event_replay_expired"

#: Events after which a run has nothing more to say.
TERMINAL_EVENTS = frozenset({"workflow.completed", "workflow.failed", "workflow.cancelled"})


class EventReplayExpired(RuntimeError):
    """The journal cannot serve the requested position (client stops reconnecting)."""

    code = EVENT_REPLAY_EXPIRED

    def __init__(self, detail: str = "") -> None:
        self.detail = detail
        super().__init__(EVENT_REPLAY_EXPIRED if not detail else f"{EVENT_REPLAY_EXPIRED}: {detail}")


@dataclass(frozen=True)
class JournalEvent:
    """One workflow event as the journal (and the SSE frame) carries it."""

    run_id: str
    seq: int
    event_id: str
    event: str
    status: str
    data: Dict[str, Any] = field(default_factory=dict)
    timestamp: float = 0.0

    @property
    def terminal(self) -> bool:
        return self.event in TERMINAL_EVENTS

    def envelope(self) -> Dict[str, Any]:
        """The JSON payload of the SSE frame (``seq`` is the ordering key)."""
        payload = {
            "run_id": self.run_id,
            "event_id": self.event_id,
            "seq": self.seq,
            "event": self.event,
            "timestamp": self.timestamp,
            "status": self.status,
        }
        payload.update(self.data)
        return payload

    def to_sse(self) -> str:
        # ``id:`` carries the event id so a browser reconnect can send Last-Event-ID.
        return (
            f"id: {self.event_id}\n"
            f"event: {self.event}\n"
            f"data: {json.dumps(self.envelope(), ensure_ascii=False, default=str)}\n\n"
        )


class EventJournal:
    """Bounded, ordered, subscribable record of a run's workflow events."""

    def __init__(self, *, max_events_per_run: int = 2_000, max_runs: int = 512) -> None:
        self.max_events_per_run = max(1, int(max_events_per_run))
        self.max_runs = max(1, int(max_runs))
        self._runs: "OrderedDict[str, List[JournalEvent]]" = OrderedDict()
        self._subscribers: Dict[str, List[asyncio.Queue]] = {}
        self._counter: Dict[str, int] = {}
        self._lock = threading.RLock()

    # -- writing -----------------------------------------------------------------------
    def record(
        self, run_id: str, event: str, *, status: str = "running", data: Optional[Mapping[str, Any]] = None,
    ) -> JournalEvent:
        """Append one event and wake every live subscriber of this run."""
        name = str(run_id or "-")
        with self._lock:
            events = self._runs.get(name)
            if events is None:
                events = []
                self._runs[name] = events
                self._counter[name] = 0
                while len(self._runs) > self.max_runs:
                    evicted, _ = self._runs.popitem(last=False)
                    self._counter.pop(evicted, None)
                    self._subscribers.pop(evicted, None)
            self._counter[name] = self._counter.get(name, 0) + 1
            seq = self._counter[name]
            entry = JournalEvent(
                run_id=name,
                seq=seq,
                event_id=f"evt_{name}_{seq}",
                event=str(event),
                status=str(status or "running"),
                data=dict(data or {}),
                timestamp=time.time(),
            )
            events.append(entry)
            if len(events) > self.max_events_per_run:
                del events[: len(events) - self.max_events_per_run]
            subscribers = list(self._subscribers.get(name, ()))
        for queue in subscribers:
            try:
                queue.put_nowait(entry)
            except Exception:  # noqa: BLE001 - a full/slow subscriber never blocks the run
                pass
        return entry

    # -- reading -----------------------------------------------------------------------
    def has(self, run_id: str) -> bool:
        with self._lock:
            return bool(self._runs.get(str(run_id or "-")))

    def events(self, run_id: str) -> List[JournalEvent]:
        with self._lock:
            return list(self._runs.get(str(run_id or "-"), ()))

    def last(self, run_id: str) -> Optional[JournalEvent]:
        events = self.events(run_id)
        return events[-1] if events else None

    def since(self, run_id: str, last_event_id: Optional[str] = None) -> List[JournalEvent]:
        """Events after ``last_event_id`` (all of them when it is ``None``).

        Raises :class:`EventReplayExpired` when the run is unknown, the id is not one this
        journal produced, or the requested position fell out of the retention window - the
        honest answer for a process that restarted or evicted the run.
        """
        name = str(run_id or "-")
        events = self.events(name)
        if not events:
            raise EventReplayExpired(f"{name}: no events retained (restart or evicted)")
        if not last_event_id:
            return events
        wanted = str(last_event_id).strip()
        for index, entry in enumerate(events):
            if entry.event_id == wanted:
                return events[index + 1:]
        raise EventReplayExpired(f"{name}: unknown event id {wanted[:80]}")

    # -- following ---------------------------------------------------------------------
    def subscribe(self, run_id: str) -> Tuple[asyncio.Queue, Any]:
        """A queue of events recorded after this call, plus its unsubscribe function."""
        name = str(run_id or "-")
        queue: asyncio.Queue = asyncio.Queue(maxsize=1_000)
        with self._lock:
            self._subscribers.setdefault(name, []).append(queue)

        def unsubscribe() -> None:
            with self._lock:
                listeners = self._subscribers.get(name) or []
                if queue in listeners:
                    listeners.remove(queue)
                if not listeners:
                    self._subscribers.pop(name, None)

        return queue, unsubscribe

    def summary(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "runs": len(self._runs),
                "events": sum(len(items) for items in self._runs.values()),
                "subscribers": sum(len(items) for items in self._subscribers.values()),
                "max_events_per_run": self.max_events_per_run,
                "max_runs": self.max_runs,
            }
