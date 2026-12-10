"""WO-B01-S02 U2.6 PRE-GATE FIX-05: pre-dispatch call / token / cost budget for real provider calls.

Off unless ``AGCORE_DISPATCH_BUDGET_PATH`` names a ledger file (the U2.6 testbench sets it). When on,
every provider dispatch (first call, agent-loop call, call after a recovery hint or enrichment note,
context retry, transport retry, scenario rerun) is checked *before* it is sent and charged:

* input  = ``ceil(characters of the serialised request body / 2.5)`` (``estimated_chars_2_5``): no
  model tokenizer is reachable before dispatch through the frozen DTA / engine contract;
* output = the reserved output cap, which is also written into the request as ``max_tokens``.

A dispatch is allowed only if ``calls + 1``, ``input + estimate``, ``output + reserve`` and the cost of
all three stay within both the active scenario's caps and the global hard cap. After the reply the
reservation is settled with the best usage source, in order: ``provider_reported`` (reply ``usage``),
``engine_counted`` (DTA engine ``prompt_estimate``, input only), ``estimated_chars_2_5``. Output without
provider usage is the reserve when reasoning is not observable. A failed dispatch keeps its reservation.
A missing, unreadable or incomplete ledger refuses the dispatch (fail-closed): usage gaps never make a
call free. The ledger is a JSON file guarded by an exclusive ``flock``, so separate processes share it.
"""
from __future__ import annotations

import fcntl
import json
import math
import os
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Optional

ENV = "AGCORE_DISPATCH_BUDGET_PATH"
CHARS_PER_TOKEN = 2.5
_LIMIT_KEYS = ("max_calls", "max_input_tokens", "max_output_tokens")


class DispatchBudgetExceeded(RuntimeError):
    code = "dispatch_budget_exceeded"

    def __init__(self, reason: str, context: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.context = context or {}


def active() -> bool:
    return bool(os.environ.get(ENV, "").strip())


def estimate_tokens(text: str) -> int:
    """The fixed budget estimate: ``ceil(unicode characters / 2.5)``. Not a model tokenizer."""
    return math.ceil(len(text or "") / CHARS_PER_TOKEN) if text else 0


def body_chars(body: Dict[str, Any]) -> int:
    """Characters of everything sent: messages, tool schemas, arguments, results, instructions."""
    return len(json.dumps(body, ensure_ascii=False, separators=(",", ":"), default=str))


@contextmanager
def _ledger() -> Iterator[Dict[str, Any]]:
    path = os.environ.get(ENV, "").strip()
    try:
        handle = open(path, "r+", encoding="utf-8")
    except OSError:
        raise DispatchBudgetExceeded("ledger_unavailable") from None
    with handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            try:
                data = json.load(handle)
            except ValueError:
                raise DispatchBudgetExceeded("ledger_unreadable") from None
            if not isinstance(data, dict):
                raise DispatchBudgetExceeded("ledger_unreadable")
            yield data
            handle.seek(0)
            handle.truncate()
            json.dump(data, handle, ensure_ascii=False, indent=1)
            handle.flush()
            os.fsync(handle.fileno())
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _cost(rate: Dict[str, Any], input_tokens: int, output_tokens: int) -> float:
    return (input_tokens * float(rate["input_per_mtok"]) + output_tokens * float(rate["output_per_mtok"])) / 1e6


def _spent(data: Dict[str, Any], scope: str) -> Dict[str, int]:
    spent = data.setdefault("spent", {})
    entry = spent.setdefault("global", {}) if scope == "global" else spent.setdefault("scenarios", {}).setdefault(scope, {})
    for key in ("calls", "input_tokens", "output_tokens"):
        entry.setdefault(key, 0)
    return entry


def reserve(body: Dict[str, Any]) -> Dict[str, Any]:
    """Check and charge one dispatch before it is sent. Mutates ``body['max_tokens']`` to the reserve."""
    with _ledger() as data:
        scenario = data.get("active_scenario")
        caps = (data.get("scenarios") or {}).get(scenario) if isinstance(scenario, str) else None
        glob, rate = data.get("global"), data.get("rate")
        reserve_out = data.get("reserved_output_tokens")
        if not isinstance(caps, dict) or not isinstance(glob, dict) or not isinstance(rate, dict) \
                or not all(isinstance(c.get(k), int) for c in (caps, glob) for k in _LIMIT_KEYS) \
                or not isinstance(reserve_out, int) or reserve_out < 1 \
                or not isinstance(glob.get("cost_ceiling"), (int, float)) \
                or not all(isinstance(rate.get(k), (int, float)) for k in ("input_per_mtok", "output_per_mtok")):
            raise DispatchBudgetExceeded("budget_not_configured", {"scenario": scenario})
        requested = body.get("max_tokens")
        out_tokens = min(int(requested), reserve_out) if isinstance(requested, int) and requested > 0 else reserve_out
        body["max_tokens"] = out_tokens
        in_tokens = math.ceil(body_chars(body) / CHARS_PER_TOKEN)
        need = {"calls": 1, "input_tokens": in_tokens, "output_tokens": out_tokens}
        for scope, limits in ((scenario, caps), ("global", glob)):
            spent = _spent(data, scope)
            for key, limit in zip(("calls", "input_tokens", "output_tokens"), _LIMIT_KEYS):
                if spent[key] + need[key] > limits[limit]:
                    raise DispatchBudgetExceeded(f"{scope}_{key}_cap", {
                        "scenario": scenario, "scope": scope, "spent": spent[key], "need": need[key], "cap": limits[limit]})
        spent_global = _spent(data, "global")
        projected = _cost(rate, spent_global["input_tokens"] + in_tokens, spent_global["output_tokens"] + out_tokens)
        if projected > float(glob["cost_ceiling"]):
            raise DispatchBudgetExceeded("cost_ceiling", {"scenario": scenario, "projected_cost": round(projected, 6),
                                                          "cost_ceiling": glob["cost_ceiling"]})
        for scope in (scenario, "global"):
            spent = _spent(data, scope)
            for key in need:
                spent[key] += need[key]
        records = data.setdefault("dispatches", [])
        record = {"seq": len(records) + 1, "scenario": scenario, "at": time.time(), "status": "reserved",
                  "body_chars": body_chars(body), "estimated_input_tokens": in_tokens,
                  "reserved_output_tokens": out_tokens}
        records.append(record)
        return {"seq": record["seq"], "scenario": scenario, "input": in_tokens, "output": out_tokens}


def _settled(reservation: Dict[str, Any], reply: Any) -> Dict[str, Any]:
    usage = getattr(reply, "usage", None)
    if hasattr(usage, "model_dump"):
        usage = usage.model_dump()
    usage = usage if isinstance(usage, dict) else {}
    prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
    if isinstance(prompt, int) and prompt > 0:
        in_tokens, in_source = prompt, "provider_reported"
    elif isinstance(getattr(reply, "prompt_estimate", None), int) and reply.prompt_estimate > 0:
        in_tokens, in_source = int(reply.prompt_estimate), "engine_counted"
    else:
        in_tokens, in_source = reservation["input"], "estimated_chars_2_5"
    if isinstance(prompt, int) and prompt > 0 and isinstance(completion, int):
        out_tokens, out_source = completion, "provider_reported"
    elif getattr(reply, "reasoning_length", 0) or reply is None:
        out_tokens, out_source = reservation["output"], "reserved_output_cap"  # reasoning not countable
    else:
        text = (getattr(reply, "content", None) or "") + "".join(
            (tc.function.name + tc.function.arguments) for tc in (getattr(reply, "tool_calls", None) or []))
        out_tokens, out_source = estimate_tokens(text), "estimated_chars_2_5"
    return {"input_tokens": in_tokens, "input_source": in_source, "output_tokens": out_tokens, "output_source": out_source,
            "model_label": getattr(reply, "model_label", None), "provider_id": getattr(reply, "provider_id", None)}


def settle(reservation: Optional[Dict[str, Any]], reply: Any, *, failed: bool = False) -> None:
    """Replace a reservation with the measured / estimated usage. A failed dispatch stays charged in full."""
    if reservation is None:
        return
    with _ledger() as data:
        record = next((r for r in data.get("dispatches", []) if r.get("seq") == reservation["seq"]), None)
        if record is None:
            return
        if failed:
            record.update(status="failed", charged_input_tokens=reservation["input"],
                          charged_output_tokens=reservation["output"], input_source="reserved", output_source="reserved")
            return
        settled = _settled(reservation, reply)
        # a provider count can only correct the estimate; usage below the reservation is refunded
        delta_in, delta_out = settled["input_tokens"] - reservation["input"], settled["output_tokens"] - reservation["output"]
        for scope in (reservation["scenario"], "global"):
            spent = _spent(data, scope)
            spent["input_tokens"] += delta_in
            spent["output_tokens"] += delta_out
        record.update(status="settled", charged_input_tokens=settled["input_tokens"],
                      charged_output_tokens=settled["output_tokens"], input_source=settled["input_source"],
                      output_source=settled["output_source"], model_label=settled["model_label"],
                      provider_id=settled["provider_id"])


def refuse_uncovered(route: str) -> None:
    """A dispatch path the ledger does not meter (demo direct client) is refused while the budget is on."""
    if active():
        raise DispatchBudgetExceeded("route_not_metered", {"route": route})
