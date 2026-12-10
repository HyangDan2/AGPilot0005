"""WO-B01-S02-U2.6 Gate 1 — FC-01 cross-platform budget guard, FC-02 budget integrity.

FC-01 #1-#10 are the mandatory mock tests. The Windows tests run the real ``_lock_backend`` /
``_locked`` / ``reserve`` / ``settle`` code with ``sys.platform == "win32"``, a recording fake ``msvcrt``
module and ``fcntl`` made unimportable, so an ``fcntl`` access on that path would fail the dispatch.
Windows actual runtime is NOT VERIFIED by these tests.
"""
from __future__ import annotations

import asyncio
import builtins

import json
import os
import subprocess
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.gateway import dispatch_budget
from app.schemas.gateway import ModelReply, ModelUsage

ROOT = Path(__file__).resolve().parents[1]


def _ledger(tmp_path, **over):
    data = {"rate": {"input_per_mtok": 1.0, "output_per_mtok": 4.0, "currency": "USD"},
            "global": {"max_calls": 20, "max_input_tokens": 100_000, "max_output_tokens": 30_000, "cost_ceiling": 10.0},
            "reserved_output_tokens": 1000, "active_scenario": "S5",
            "scenarios": {"S5": {"max_calls": 6, "max_input_tokens": 50_000, "max_output_tokens": 6_000},
                          "S5-R": {"max_calls": 6, "max_input_tokens": 50_000, "max_output_tokens": 6_000},
                          "S6": {"max_calls": 6, "max_input_tokens": 50_000, "max_output_tokens": 6_000}}}
    data.update(over)
    path = tmp_path / "ledger.json"
    path.write_text(json.dumps(data))
    return path


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = _ledger(tmp_path)
    monkeypatch.setenv(dispatch_budget.ENV, str(path))
    return path


def _set_scenario(path, scenario):
    data = json.loads(path.read_text())
    data["active_scenario"] = scenario
    path.write_text(json.dumps(data))


class FakeMsvcrt(types.ModuleType):
    """Records ``locking`` calls; optionally fails LK_LOCK like msvcrt does after its 10 retries."""

    LK_UNLCK, LK_LOCK = 0, 1

    def __init__(self, events, fail_lock=False):
        super().__init__("msvcrt")
        self.events, self.fail_lock, self.fds = events, fail_lock, []

    def locking(self, fd, mode, nbytes):
        assert nbytes == 1
        self.fds.append(fd)
        self.events.append("LOCK" if mode == self.LK_LOCK else "UNLOCK")
        if mode == self.LK_LOCK and self.fail_lock:
            raise OSError(36, "Resource deadlock avoided")


@pytest.fixture
def windows(monkeypatch):
    """``sys.platform == 'win32'``, a fake ``msvcrt`` and ``fcntl`` unimportable."""
    events = []
    fake = FakeMsvcrt(events)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    monkeypatch.setitem(sys.modules, "fcntl", None)   # ``import fcntl`` now raises ImportError
    return fake


def _client_with(monkeypatch, replies, sent):
    import httpx

    from app.gateway.client import AIGatewayClient

    class Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            sent.append(json.loads(request.content))
            return httpx.Response(200, json=replies[min(len(sent), len(replies)) - 1])

    client = AIGatewayClient(base_url="http://gw", socket_path="/nonexistent", route="provider-adapter", token="t",
                             mock_mode=False, require_real=True)
    monkeypatch.setattr(client, "_get_transport", lambda: Transport())
    return client


def _ok(prompt=5, completion=1):
    return {"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}}


# ------------------------------------------------------------------ FC-01 mandatory mock tests

def test_fc01_1_disabled_budget_imports_no_lock_module(monkeypatch):
    """#1: the module imports with both lock modules unavailable, and a disabled run never imports one."""
    fresh = subprocess.run([sys.executable, "-c",
                            "import sys; sys.modules['fcntl'] = None; sys.modules['msvcrt'] = None\n"
                            "import app.gateway.dispatch_budget as b, app.gateway.client\nprint(b.active())"],
                           cwd=ROOT, env={k: v for k, v in os.environ.items() if k != dispatch_budget.ENV},
                           capture_output=True, text=True)
    assert fresh.returncode == 0 and fresh.stdout.strip() == "False", fresh.stderr   # top level needs neither
    monkeypatch.delenv(dispatch_budget.ENV, raising=False)

    seen, real_import = [], builtins.__import__

    def spy(name, globals=None, locals=None, fromlist=(), level=0):
        if name in ("fcntl", "msvcrt"):
            seen.append(name)
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", spy)
    sent = []
    client = _client_with(monkeypatch, [_ok()], sent)
    from app.schemas.gateway import GatewayMessage
    reply = asyncio.run(client.complete(messages=[GatewayMessage(role="user", content="hi")]))
    assert reply.content == "hi" and len(sent) == 1
    assert seen == [] and "max_tokens" not in sent[0]   # untouched ordinary request


def test_fc01_2_disabled_budget_never_touches_a_ledger(monkeypatch, tmp_path):
    """#2: with the budget off no ledger / lock file is opened or created and nothing is reserved."""
    monkeypatch.delenv(dispatch_budget.ENV, raising=False)
    opened, real_open = [], builtins.open
    monkeypatch.setattr(builtins, "open", lambda f, *a, **k: (opened.append(str(f)), real_open(f, *a, **k))[1])
    for name in ("_ledger", "_locked", "_lock_backend", "reserve", "settle"):
        monkeypatch.setattr(dispatch_budget, name, lambda *a, **k: pytest.fail("budget code ran while off"))
    sent = []
    client = _client_with(monkeypatch, [_ok()], sent)
    from app.schemas.gateway import GatewayMessage
    asyncio.run(client.complete(messages=[GatewayMessage(role="user", content="hi")]))
    assert len(sent) == 1
    assert not [f for f in opened if f.endswith((".json", ".lock"))]
    assert list(tmp_path.iterdir()) == []


def test_fc01_3_win32_selects_the_windows_lock(windows):
    """#3"""
    name, acquire, release = dispatch_budget._lock_backend()
    assert name == "msvcrt"


def test_fc01_4_windows_path_never_touches_fcntl(windows, ledger):
    """#4: a full reserve + settle on the Windows path succeeds although ``import fcntl`` would fail."""
    r = dispatch_budget.reserve({"messages": []})
    dispatch_budget.settle(r, ModelReply(content="ok", usage=ModelUsage(prompt_tokens=3, completion_tokens=1)))
    assert sys.modules["fcntl"] is None
    assert json.loads(ledger.read_text())["dispatches"][0]["status"] == "settled"


def test_fc01_5_windows_lock_acquire_and_release_calls(windows, ledger):
    """#5: one LK_LOCK and one LK_UNLCK of byte 0 of ``<ledger>.lock`` per ledger transaction."""
    r = dispatch_budget.reserve({"messages": []})
    dispatch_budget.settle(r, ModelReply(content="ok"))
    assert windows.events == ["LOCK", "UNLOCK", "LOCK", "UNLOCK"]
    assert Path(str(ledger) + ".lock").exists()


def test_fc01_6_windows_lock_failure_is_fail_closed(monkeypatch, ledger):
    """#6: msvcrt gives up (OSError) -> no dispatch, nothing charged."""
    fake = FakeMsvcrt([], fail_lock=True)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    monkeypatch.setitem(sys.modules, "fcntl", None)
    before = ledger.read_text()
    with pytest.raises(dispatch_budget.DispatchBudgetExceeded) as caught:
        dispatch_budget.reserve({"messages": []})
    assert caught.value.reason == "ledger_lock_failed" and ledger.read_text() == before
    with pytest.raises(OSError):
        os.fstat(fake.fds[0])            # the lock handle was closed


def test_fc01_6b_missing_lock_module_is_fail_closed(monkeypatch, ledger):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "msvcrt", None)
    with pytest.raises(dispatch_budget.DispatchBudgetExceeded) as caught:
        dispatch_budget.reserve({"messages": []})
    assert caught.value.reason == "ledger_lock_unavailable"


def test_fc01_7_exception_under_the_windows_lock_releases_it(windows, tmp_path, monkeypatch):
    """#7: an error raised while the lock is held (incomplete ledger) still unlocks and closes the handle."""
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({"active_scenario": "S5"}))
    monkeypatch.setenv(dispatch_budget.ENV, str(path))
    with pytest.raises(dispatch_budget.DispatchBudgetExceeded) as caught:
        dispatch_budget.reserve({"messages": []})
    assert caught.value.reason == "budget_not_configured"
    assert windows.events == ["LOCK", "UNLOCK"]
    with pytest.raises(OSError):
        os.fstat(windows.fds[0])
    assert dispatch_budget._THREAD_LOCK.acquire(blocking=False)
    dispatch_budget._THREAD_LOCK.release()


def test_fc01_8_reserve_and_settle_read_and_write_inside_the_lock(windows, ledger, monkeypatch):
    """#8: every ledger read and write happens between acquire and release."""
    real = json
    monkeypatch.setattr(dispatch_budget, "json", SimpleNamespace(
        load=lambda h: (windows.events.append("read"), real.load(h))[1],
        dump=lambda *a, **k: (windows.events.append("write"), real.dump(*a, **k))[1],
        dumps=real.dumps))
    r = dispatch_budget.reserve({"messages": []})
    dispatch_budget.settle(r, ModelReply(content="ok"))
    assert windows.events == ["LOCK", "read", "write", "UNLOCK", "LOCK", "read", "write", "UNLOCK"]


def test_fc01_9_unix_lock_path_unchanged(ledger):
    """#9: on this platform fcntl is chosen and the lock excludes another process."""
    if sys.platform == "win32":
        pytest.skip("POSIX only")
    name, _, _ = dispatch_budget._lock_backend()
    assert name == "fcntl"
    probe = ("import fcntl,sys\nh=open(sys.argv[1],'a+b')\n"
             "try:\n fcntl.flock(h.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB);print('free')\n"
             "except BlockingIOError:\n print('held')\n")
    with dispatch_budget._locked(str(ledger)):
        held = subprocess.run([sys.executable, "-c", probe, str(ledger) + ".lock"], capture_output=True, text=True)
    free = subprocess.run([sys.executable, "-c", probe, str(ledger) + ".lock"], capture_output=True, text=True)
    assert (held.stdout.strip(), free.stdout.strip()) == ("held", "free")
    r = dispatch_budget.reserve({"messages": []})
    dispatch_budget.settle(r, ModelReply(content="ok", usage=ModelUsage(prompt_tokens=3, completion_tokens=1)))
    assert json.loads(ledger.read_text())["spent"]["global"] == {"calls": 1, "input_tokens": 3, "output_tokens": 1}


def test_fc01_10_concurrent_reservations_never_double_spend(tmp_path):
    """#10: 8 processes race for a 5-call cap: exactly 5 are admitted, each charged once."""
    path = _ledger(tmp_path, scenarios={"S5": {"max_calls": 5, "max_input_tokens": 50_000, "max_output_tokens": 50_000}})
    code = ("import sys\nfrom app.gateway import dispatch_budget as b\n"
            "try:\n r=b.reserve({'messages':[{'role':'user','content':'x'*40}]});print('ok',r['seq'])\n"
            "except b.DispatchBudgetExceeded as e:\n print('refused',e.reason)\n")
    env = {**os.environ, dispatch_budget.ENV: str(path), "PYTHONPATH": str(ROOT)}
    procs = [subprocess.Popen([sys.executable, "-c", code], cwd=ROOT, env=env, stdout=subprocess.PIPE, text=True)
             for _ in range(8)]
    outs = [p.communicate(timeout=60)[0].split() for p in procs]
    ok = sorted(int(o[1]) for o in outs if o and o[0] == "ok")
    refused = [o[1] for o in outs if o and o[0] == "refused"]
    data = json.loads(path.read_text())
    assert ok == [1, 2, 3, 4, 5] and refused == ["S5_calls_cap"] * 3
    assert data["spent"]["global"]["calls"] == 5 and len(data["dispatches"]) == 5
    assert data["spent"]["global"]["input_tokens"] == sum(d["estimated_input_tokens"] for d in data["dispatches"])


# ------------------------------------------------------------------ FC-02 budget integrity

def test_fc02_dispatch_record_separates_agcore_and_provider_requests(ledger):
    r = dispatch_budget.reserve({"messages": []})
    dispatch_budget.settle(r, ModelReply(content="ok", usage=ModelUsage(prompt_tokens=3, completion_tokens=1)))
    rec = json.loads(ledger.read_text())["dispatches"][0]
    assert rec["agcore_requests"] == 1 and rec["provider_requests"] == "not_observable_by_agcore"
    assert (rec["input_source"], rec["output_source"]) == ("provider_reported", "provider_reported")


def test_fc02_post_settle_scenario_overrun_halts_the_scenario_and_its_rerun(ledger):
    r = dispatch_budget.reserve({"messages": []})
    with pytest.raises(dispatch_budget.DispatchBudgetExceeded) as caught:
        dispatch_budget.settle(r, ModelReply(content="x", usage=ModelUsage(prompt_tokens=60_000, completion_tokens=1)))
    assert caught.value.reason == "scenario_input_tokens_overrun"
    assert caught.value.context["spent"] == 60_000 and caught.value.context["cap"] == 50_000
    data = json.loads(ledger.read_text())
    assert data["dispatches"][0]["overrun"]["reason"] == "scenario_input_tokens_overrun"
    assert "S5" in data["halted_scenarios"] and "halted" not in data
    for scenario in ("S5", "S5-R"):
        _set_scenario(ledger, scenario)
        with pytest.raises(dispatch_budget.DispatchBudgetExceeded) as again:
            dispatch_budget.reserve({"messages": []})
        assert again.value.reason == "scenario_halted"
    _set_scenario(ledger, "S6")
    dispatch_budget.reserve({"messages": []})        # other scenarios continue
    assert json.loads(ledger.read_text())["spent"]["global"]["calls"] == 2


def test_fc02_post_settle_global_overrun_halts_everything(tmp_path, monkeypatch):
    path = _ledger(tmp_path, **{"global": {"max_calls": 20, "max_input_tokens": 40_000, "max_output_tokens": 30_000,
                                           "cost_ceiling": 10.0}})
    monkeypatch.setenv(dispatch_budget.ENV, str(path))
    r = dispatch_budget.reserve({"messages": []})
    with pytest.raises(dispatch_budget.DispatchBudgetExceeded) as caught:
        dispatch_budget.settle(r, ModelReply(content="x", usage=ModelUsage(prompt_tokens=45_000, completion_tokens=1)))
    assert caught.value.reason == "global_input_tokens_overrun"
    for scenario in ("S5", "S6"):
        _set_scenario(path, scenario)
        with pytest.raises(dispatch_budget.DispatchBudgetExceeded) as again:
            dispatch_budget.reserve({"messages": []})
        assert again.value.reason == "budget_halted"


def test_fc02_post_settle_cost_overrun_halts_everything(tmp_path, monkeypatch):
    path = _ledger(tmp_path, **{"global": {"max_calls": 20, "max_input_tokens": 10_000_000, "max_output_tokens": 30_000,
                                           "cost_ceiling": 0.02}})
    monkeypatch.setenv(dispatch_budget.ENV, str(path))
    path_data = json.loads(path.read_text())
    path_data["scenarios"]["S5"]["max_input_tokens"] = 10_000_000
    path.write_text(json.dumps(path_data))
    r = dispatch_budget.reserve({"messages": []})                  # projected cost passes before dispatch
    with pytest.raises(dispatch_budget.DispatchBudgetExceeded) as caught:
        dispatch_budget.settle(r, ModelReply(content="x", usage=ModelUsage(prompt_tokens=30_000, completion_tokens=10)))
    assert caught.value.reason == "cost_ceiling_overrun" and caught.value.context["spent_cost"] > 0.02
    assert json.loads(path.read_text())["halted"]["reason"] == "cost_ceiling_overrun"


def test_fc02_client_stops_after_an_overrun_with_no_further_dispatch(ledger, monkeypatch):
    from app.schemas.gateway import GatewayMessage
    sent = []
    client = _client_with(monkeypatch, [_ok(prompt=70_000)], sent)
    with pytest.raises(dispatch_budget.DispatchBudgetExceeded) as caught:
        asyncio.run(client.complete(messages=[GatewayMessage(role="user", content="hi")]))
    assert caught.value.reason == "scenario_input_tokens_overrun"
    with pytest.raises(dispatch_budget.DispatchBudgetExceeded) as again:
        asyncio.run(client.complete(messages=[GatewayMessage(role="user", content="hi")]))
    assert again.value.reason == "scenario_halted" and len(sent) == 1
    rec = json.loads(ledger.read_text())["dispatches"]
    assert len(rec) == 1 and rec[0]["status"] == "settled" and rec[0]["charged_input_tokens"] == 70_000


def test_fc02_runtime_reports_budget_exceeded_not_completed():
    """The run-level mapping already used for pre-dispatch refusals also covers a post-settle overrun."""
    src = (ROOT / "app/runtime/langgraph_r1.py").read_text()
    assert "DispatchBudgetExceeded" in src and '"dispatch_budget_exceeded"' in src
    exc = dispatch_budget.DispatchBudgetExceeded("global_input_tokens_overrun", {"scope": "global"})
    assert exc.code == "dispatch_budget_exceeded" and exc.reason.endswith("_overrun")


# ------------------------------------------------------------------ Gate 2 entry DC-01: global first

def _halted_everywhere(path):
    for scenario in ("S5", "S5-R", "S6"):
        _set_scenario(path, scenario)
        with pytest.raises(dispatch_budget.DispatchBudgetExceeded) as again:
            dispatch_budget.reserve({"messages": []})
        assert again.value.reason == "budget_halted"


def test_dc01_scenario_and_global_exceeded_together_halts_all_of_u26(tmp_path, monkeypatch):
    path = _ledger(tmp_path, **{"global": {"max_calls": 20, "max_input_tokens": 40_000, "max_output_tokens": 30_000,
                                           "cost_ceiling": 10.0}})
    monkeypatch.setenv(dispatch_budget.ENV, str(path))
    r = dispatch_budget.reserve({"messages": []})
    with pytest.raises(dispatch_budget.DispatchBudgetExceeded) as caught:    # 60k > scenario 50k AND global 40k
        dispatch_budget.settle(r, ModelReply(content="x", usage=ModelUsage(prompt_tokens=60_000, completion_tokens=1)))
    assert caught.value.reason == "global_input_tokens_overrun" and caught.value.context["scope"] == "global"
    assert caught.value.context["also"][0]["reason"] == "scenario_input_tokens_overrun"
    data = json.loads(path.read_text())
    assert data["halted"]["reason"] == "global_input_tokens_overrun" and "S5" in data["halted_scenarios"]
    calls_before = data["spent"]["global"]["calls"]
    _halted_everywhere(path)
    assert json.loads(path.read_text())["spent"]["global"]["calls"] == calls_before   # no further dispatch


def test_dc01_scenario_and_cost_ceiling_exceeded_together_halts_all_of_u26(tmp_path, monkeypatch):
    path = _ledger(tmp_path, **{"global": {"max_calls": 20, "max_input_tokens": 10_000_000, "max_output_tokens": 30_000,
                                           "cost_ceiling": 0.02}})
    monkeypatch.setenv(dispatch_budget.ENV, str(path))
    r = dispatch_budget.reserve({"messages": []})
    with pytest.raises(dispatch_budget.DispatchBudgetExceeded) as caught:    # 60k > scenario 50k AND cost > 0.02
        dispatch_budget.settle(r, ModelReply(content="x", usage=ModelUsage(prompt_tokens=60_000, completion_tokens=1)))
    assert caught.value.reason == "cost_ceiling_overrun"
    assert caught.value.context["also"][0]["reason"] == "scenario_input_tokens_overrun"
    _halted_everywhere(path)


def test_dc01_client_dispatches_nothing_after_a_combined_overrun(tmp_path, monkeypatch):
    path = _ledger(tmp_path, **{"global": {"max_calls": 20, "max_input_tokens": 40_000, "max_output_tokens": 30_000,
                                           "cost_ceiling": 10.0}})
    monkeypatch.setenv(dispatch_budget.ENV, str(path))
    from app.schemas.gateway import GatewayMessage
    sent = []
    client = _client_with(monkeypatch, [_ok(prompt=60_000), _ok()], sent)
    with pytest.raises(dispatch_budget.DispatchBudgetExceeded) as caught:
        asyncio.run(client.complete(messages=[GatewayMessage(role="user", content="hi")]))
    assert caught.value.reason == "global_input_tokens_overrun"
    with pytest.raises(dispatch_budget.DispatchBudgetExceeded) as again:
        asyncio.run(client.complete(messages=[GatewayMessage(role="user", content="hi")]))
    assert again.value.reason == "budget_halted" and len(sent) == 1
