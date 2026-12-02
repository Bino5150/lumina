"""SUBAGENT-AND-SCHEDULED-EXECUTION-RESTORATION-01, Slice A R1-F3 -- the REAL stop
path, end to end.

`/stop` and `/stop all` are driven through the production methods
LuminaWindow._command_stop and LuminaWindow._trigger_emergency_stop (called
unbound against the established window stand-in, exactly as
test_emergency_stop_ui.py does), with a real AgentWorker.request_cancel, the
tools a real owner LuminaAgent registers (registry.call -- the production tool
dispatch path), a real /btw (LuminaWindow._command_btw), and the real
task_queue / emergency_stop modules. Only the OS-level side effects of an emergency
stop (the Telegram bridge stop, the persisted Telegram switch, killing managed
processes) are replaced, and the child agent's turn is a stub that polls the real
`_cancel_requested` predicate -- the check every real safe boundary uses.

Qt-gated like its siblings: skipped without PySide6, a hard failure under
LUMINA_REQUIRE_QT=1 (the blocking CI job).
"""
import ast
import os
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor

import pytest

if os.environ.get("LUMINA_REQUIRE_QT") == "1":
    import PySide6  # noqa: F401
else:
    pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import config
import comms.telegram_access as telegram_access
import comms.telegram_bridge as bridge
import tools.subagent as subagent_mod
from core import emergency_stop, process_manager, task_queue
from core.agent import LuminaAgent, TurnCancelled, _cancel_requested
from ui.main_window import AgentWorker, LuminaWindow, StreamSignals

from test_emergency_stop_ui import _window_fake
from test_execution_substrate_01a import _wait, child  # noqa: F401  (fixture)


@pytest.fixture(autouse=True)
def _clean_emergency_state():
    emergency_stop._reset_for_tests()
    yield
    emergency_stop._reset_for_tests()


class _RunningWorker(AgentWorker):
    """The REAL AgentWorker (real _cancel_event and request_cancel); only
    isRunning is faked so no Qt thread has to be started."""

    def isRunning(self):
        return True


def _task_id(tool_result: str) -> str:
    return ast.literal_eval(tool_result)["task_id"]


@pytest.fixture
def scene(child, monkeypatch):                                         # noqa: F811 (the fixture)
    monkeypatch.setattr(config, "SUBAGENTS_ENABLED", True)
    monkeypatch.setattr(config, "BACKGROUND_TASKS_ENABLED", True)
    # Side effects of a real emergency stop that must not touch this machine.
    monkeypatch.setattr(bridge, "request_stop_bridge", lambda: False)
    monkeypatch.setattr(bridge, "is_running", lambda: False)
    monkeypatch.setattr(telegram_access, "turn_off", lambda reason: True)
    monkeypatch.setattr(process_manager, "emergency_kill_all", lambda: None)
    pool = ThreadPoolExecutor(max_workers=6)                           # four live children + headroom
    monkeypatch.setattr(task_queue, "_executor", pool)

    gate = threading.Event()
    started = {name: threading.Event() for name in ("linked", "earlier", "btw")}

    def behavior(task, cancel_event):
        if task in started:
            started[task].set()
        while not gate.is_set():
            if _cancel_requested(cancel_event):                        # event OR emergency epoch
                raise TurnCancelled()
            time.sleep(0.002)
        return f"{task}-done"

    child.behavior = behavior

    agent = LuminaAgent(owner=True, channel_id="stop-integration", backend="llamacpp")
    holder = agent.turn_cancellation

    def dispatch_tool(name, args):
        return _task_id(agent.registry.call(name, args))

    earlier_worker = _RunningWorker(object(), "earlier", StreamSignals(), chat_id=1)
    holder._set(earlier_worker._cancel_event)                          # what chat() does at turn start
    earlier = dispatch_tool("run_background_subagent", {"task": "earlier"})
    holder._set(None)                                                  # ...and in its finally

    worker = _RunningWorker(object(), "current", StreamSignals(), chat_id=1)
    holder._set(worker._cancel_event)
    linked = dispatch_tool("run_background_subagent", {"task": "linked"})
    scheduled = dispatch_tool("schedule_background_subagent",
                              {"task": "sched", "run_at": time.time() + 3600})

    fake = _window_fake(worker=worker, _refresh_operator_telemetry=lambda *a, **k: None)
    fake.status_lbl = types.SimpleNamespace(setText=lambda text: None, text="")
    fake._trigger_emergency_stop = lambda source: LuminaWindow._trigger_emergency_stop(fake, source)
    LuminaWindow._command_btw(fake, "btw")                             # the real /btw: UI-owned, unlinked
    (btw,) = list(fake._btw_task_ids)
    assert all(started[name].wait(5) for name in ("linked", "earlier", "btw"))

    yield types.SimpleNamespace(fake=fake, worker=worker,
                                ids=dict(linked=linked, earlier=earlier, btw=btw, scheduled=scheduled))
    gate.set()
    pool.shutdown(wait=True)


def _status(task_id):
    return task_queue.get_task_result(task_id)["status"]


def test_a_plain_stop_reaches_only_the_turns_own_running_child(scene):
    ids, fake = scene.ids, scene.fake
    LuminaWindow._command_stop(fake, "")                               # the production method

    assert scene.worker.cancel_requested() is True
    linked = _wait(ids["linked"])
    assert linked["status"] == "cancelled" and linked["reason"] == "stopped"
    time.sleep(0.15)                                                   # let any wrongly-signalled task act
    assert _status(ids["earlier"]) == "running"                        # an earlier turn's task
    assert _status(ids["btw"]) == "running"                            # the real /btw sidequest
    assert _status(ids["scheduled"]) == "scheduled"                    # an unfired scheduled task
    assert not emergency_stop.is_latched()                             # no global stop


def test_the_operator_is_told_exactly_what_the_plain_stop_requested(scene):
    LuminaWindow._command_stop(scene.fake, "")
    notice = scene.fake.chat_widget.notices[-1]
    assert notice.startswith("/stop requested")
    assert "dispatched that are still running" in notice
    assert "earlier turns' tasks, scheduled tasks and /btw sidequests are not affected" in notice
    assert "completed" not in notice                                   # only a REQUEST at this point
    assert "background tasks untouched" not in notice and "foreground turn only" not in notice


def test_stop_all_keeps_its_global_emergency_behavior(scene):
    ids, fake = scene.ids, scene.fake
    LuminaWindow._command_stop(fake, "all")                            # -> real _trigger_emergency_stop

    assert emergency_stop.is_latched()
    assert scene.worker.cancel_requested() is True
    for name in ("linked", "earlier", "btw", "scheduled"):             # everything, linked or not
        assert _wait(ids[name])["status"] == "cancelled", name


def test_a_plain_stop_then_stop_all_preserves_the_first_tiers_record(scene):
    ids, fake = scene.ids, scene.fake
    LuminaWindow._command_stop(fake, "")
    assert _wait(ids["linked"])["reason"] == "stopped"
    LuminaWindow._command_stop(fake, "all")

    assert emergency_stop.is_latched()
    for name in ("earlier", "btw", "scheduled"):
        assert _wait(ids[name])["status"] == "cancelled", name
    assert task_queue.get_task_result(ids["linked"])["reason"] == "stopped"   # not rewritten by the second tier


def test_stop_all_still_drains_the_unfired_schedule_through_the_real_heap(scene):
    ids = scene.ids
    assert any(item[1] == ids["scheduled"] for item in task_queue._scheduled)
    LuminaWindow._command_stop(scene.fake, "all")
    assert not any(item[1] == ids["scheduled"] for item in task_queue._scheduled)
    assert _wait(ids["scheduled"])["status"] == "cancelled"
