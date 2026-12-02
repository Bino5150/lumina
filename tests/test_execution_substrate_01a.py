"""SUBAGENT-AND-SCHEDULED-EXECUTION-RESTORATION-01, Slice A -- the execution
substrate. Five repairs, each pinned here at the real seam and with a negative
control that fails when the repair is removed (see the mutation receipt):

  A1  a failed child is never reported as a successful completion
  A2  the subagent depth limit is monotonic on every dispatch path
  A3  an unexpected wrapper fault settles the task truthfully, releases its
      execution lease, and cannot take the scheduler down with it
  A4  a delegated background child stays inside its parent's Pulse mission
  A5  a foreground /stop reaches the stopped turn's running children -- and
      only them (not earlier turns' tasks, scheduled work, /btw or the global
      emergency stop's own mechanism)

Synthetic only: stub child agents, a real (temporary) ledger, no provider, no
network, no paid inference. No PySide6 needed.
"""
import ast
import inspect
import sqlite3
import threading
import time
import types
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import config
from core import dispatch_ledger as dl
from core import emergency_stop, suspension_runtime, task_queue
from core.agent import (FAILURE_CLASSES, LuminaAgent, NO_PROGRESS_NOTICE, TOOL_BATCH_LIMIT_NOTICE,
                        TOOL_CALL_BUDGET_NOTICE, TURN_TIME_BUDGET_NOTICE,
                        TurnCancelled, _provider_chat_or_error, _set_turn_failure, _set_turn_outcome)
from core.cancel_scope import ChildCancel, child_of
import tools.subagent as subagent_mod
import tools.tasks as tasks_mod
from tools.subagent import spawn_subagent

from test_background_task_notify import _fake_agent, _fake_result


@pytest.fixture(autouse=True)
def _clean_emergency_state():
    emergency_stop._reset_for_tests()
    yield
    emergency_stop._reset_for_tests()


def _wait(task_id, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = task_queue.get_task_result(task_id)
        if r and r["status"] not in ("running", "scheduled"):
            return r
        time.sleep(0.005)
    raise AssertionError(f"task never settled: {task_queue.get_task_result(task_id)}")


def _depths(child, task):
    """Depths of the children that ran THIS test's task. Keyed by task text, never
    by position: the shared executor may also run stray tasks from other tests."""
    return [d for t, d, _ in child.calls if t == task]


def _events(child, task):
    return [e for t, _, e in child.calls if t == task]


@pytest.fixture
def child(monkeypatch):
    """Replace the child LuminaAgent with a recording stub. `behavior(task,
    cancel_event)` is what the child's turn returns (or raises)."""
    rec = types.SimpleNamespace(built=[], calls=[], current=threading.local(),
                                behavior=lambda task, cancel_event: "ok", outcome=None,
                                failure_class=None)

    class _Stub:
        def __init__(self, **kw):
            rec.built.append(kw)
            self._depth = kw.get("depth")
            self.registry = type("R", (), {})()
            self.on_tool_call = None
            self._turn_outcome = None

        def apply_persona(self, persona):
            pass

        def chat(self, task, cancel_event=None, **kw):
            rec.calls.append((task, self._depth, cancel_event))
            rec.current.depth = self._depth
            out = rec.behavior(task, cancel_event)
            self._turn_outcome = rec.outcome
            self._turn_failure_class = rec.failure_class
            return out

    monkeypatch.setattr(subagent_mod, "LuminaAgent", _Stub)
    monkeypatch.setattr(subagent_mod, "apply_tool_profile", lambda *a, **k: None)
    monkeypatch.setattr(config, "MAX_SUBAGENT_DEPTH", 2)
    return rec


# ════════════════════════════════════════════════════════════════════════════
# A1 (R1-F1) -- failed child execution is never a successful completion, and
# status is a STRUCTURED runtime fact, never an interpretation of model prose
# ════════════════════════════════════════════════════════════════════════════

# Emperor's reproduction: genuine, COMPLETED answers that quote the four phrases a
# text classifier once treated as failure. They are ordinary debugging vocabulary.
GENUINE_ANSWERS = [
    "Root cause found: the CI job timed out waiting for a response from the registry mirror. "
    "I pinned the mirror URL in ci.yml; the job now passes.",
    "The webhook failed because the TLS handshake dropped before a response was received. "
    "Fixed by raising the keepalive; verified with three deliveries.",
    "Summary: upstream rejected the continuation token because it expired after 60s. "
    "I added a refresh step and the paginator now completes all 14 pages.",
    "The client logged 'failed before a response was confirmed' on retries only; the first "
    "attempt always succeeded. No change needed.",
]

# Text shaped like every sentinel the runtime can return. With NO structured stamp
# none of it is a failure: the text is evidence, not status.
SENTINEL_SHAPED_TEXTS = [
    "[Lumina error: OpenRouter not reachable (SSLError: EOF)]",
    "[Stream error: connection reset]",
    TOOL_CALL_BUDGET_NOTICE,
    TURN_TIME_BUDGET_NOTICE,
    TOOL_BATCH_LIMIT_NOTICE,
    NO_PROGRESS_NOTICE,
    "[Lumina error: Tool `read_file` completed, but the next request was refused. "
    "This mission's uncached-token allowance is used up.]",
]


@pytest.mark.parametrize("answer", GENUINE_ANSWERS)
def test_a_genuine_answer_quoting_failure_phrases_is_a_success_synchronously(child, answer):
    child.behavior = lambda task, ev: answer
    assert spawn_subagent("debug it") == {"success": True, "result": answer,
                                          "tool_calls_made": 0, "error": None}


@pytest.mark.parametrize("answer", GENUINE_ANSWERS)
def test_a_genuine_answer_quoting_failure_phrases_is_a_success_in_the_background(child, answer):
    child.behavior = lambda task, ev: answer
    r = _wait(task_queue.submit_task(spawn_subagent, "debug it"))
    assert r["status"] == "success" and r["result"]["result"] == answer


@pytest.mark.parametrize("answer", GENUINE_ANSWERS)
def test_a_genuine_answer_quoting_failure_phrases_is_a_success_when_scheduled(child, answer):
    child.behavior = lambda task, ev: answer
    out = tasks_mod.schedule_background_subagent("debug it", time.time() - 1)
    r = _wait(out["task_id"])
    assert r["status"] == "success" and r["result"]["result"] == answer


def test_a_long_genuine_answer_reaches_the_owner_note_whole_with_its_conclusion(child, monkeypatch):
    """The reviewer's background reproduction: the note the parent turn reads used
    to be 'FAILED: <first 300 chars>' and lose the conclusion."""
    long_answer = GENUINE_ANSWERS[0] + " " + ("Detail line. " * 60) + "FINAL-RECOMMENDATION: ship it."
    child.behavior = lambda task, ev: long_answer
    tid = task_queue.submit_task(spawn_subagent, "debug it")
    r = _wait(tid)
    assert r["status"] == "success"
    monkeypatch.setattr(task_queue, "get_task_result", lambda t: dict(r))
    fake_self = _fake_agent(response_text="unrelated", background_task_ids={tid})
    notes = []
    fake_self.ctx.push_ephemeral = notes.append
    LuminaAgent.chat(fake_self, "hello")
    joined = "\n".join(map(str, notes))
    assert "FINAL-RECOMMENDATION: ship it." in joined
    assert "FAILED" not in joined and fake_self._background_task_notifications[tid]["state"] == "completed"


@pytest.mark.parametrize("text", SENTINEL_SHAPED_TEXTS + GENUINE_ANSWERS)
def test_status_is_never_inferred_from_the_returned_text(child, text):
    """The textual classifier is gone: with no structured stamp, NO text -- not even
    a perfect copy of a runtime failure notice -- turns a child into a failure."""
    child.behavior = lambda task, ev: text
    r = spawn_subagent("t")
    assert r["success"] is True and r["error"] is None and r["result"] == text


@pytest.mark.parametrize("failure_class", FAILURE_CLASSES)
def test_a_child_whose_runtime_stamped_a_failure_is_not_a_success(child, failure_class):
    child.behavior = lambda task, ev: "any text at all"
    child.outcome, child.failure_class = "error", failure_class
    r = spawn_subagent("t")
    assert r["success"] is False and r["outcome"] == "error"
    assert r["failure_class"] == failure_class
    assert r["result"] == "any text at all", "the child's own text is kept as evidence"
    assert r["error"].startswith(f"subagent failed ({failure_class}):")


def test_an_unclassified_stamp_still_fails_truthfully(child):
    child.behavior = lambda task, ev: "x"
    child.outcome, child.failure_class = "error", None
    r = spawn_subagent("t")
    assert r["success"] is False and r["failure_class"] == "unclassified"


@pytest.mark.parametrize("path", ["background", "scheduled"])
def test_a_stamped_failure_is_filed_as_error_on_every_dispatch_path(child, path):
    child.behavior = lambda task, ev: "[text is not what decides this]"
    child.outcome, child.failure_class = "error", "provider"
    if path == "background":
        tid = task_queue.submit_task(spawn_subagent, "t")
    else:
        tid = tasks_mod.schedule_background_subagent("t", time.time() - 1)["task_id"]
    r = _wait(tid)
    assert r["status"] == "error"
    assert r["result"]["success"] is False and r["result"]["failure_class"] == "provider"


def test_existing_stop_outcomes_are_unchanged(child):
    child.behavior = lambda task, ev: "partial"
    child.outcome = "breaker_tripped"
    r = spawn_subagent("t")
    assert r["success"] is False and r["outcome"] == "breaker_tripped"


def test_a_successful_child_is_still_filed_as_success(child):
    child.behavior = lambda task, ev: "42"
    r = _wait(task_queue.submit_task(spawn_subagent, "t"))
    assert r["status"] == "success" and r["result"]["result"] == "42"


def test_plain_return_values_keep_their_old_classification():
    assert task_queue._classify_outcome("text") == ("success", "text", None)
    assert task_queue._classify_outcome({"answer": 1}) == ("success", {"answer": 1}, None)
    assert task_queue._classify_outcome({"success": True}) == ("success", {"success": True}, None)


# -- the structured-outcome mechanics themselves ------------------------------

def test_a_failure_stamp_records_outcome_and_bounded_class():
    agent = types.SimpleNamespace()
    _set_turn_failure(agent, "provider")
    assert (agent._turn_outcome, agent._turn_failure_class) == ("error", "provider")


def test_the_first_terminal_outcome_wins():
    agent = types.SimpleNamespace()
    _set_turn_outcome(agent, "suspended")
    _set_turn_failure(agent, "provider")                  # a later, vaguer failure never replaces it
    assert (agent._turn_outcome, agent._turn_failure_class) == ("suspended", None)
    other = types.SimpleNamespace()
    _set_turn_failure(other, "lane_refusal")
    _set_turn_failure(other, "stream")                    # the first class stays
    assert other._turn_failure_class == "lane_refusal"


def test_the_per_turn_reset_clears_both_outcome_and_class():
    agent = types.SimpleNamespace()
    _set_turn_failure(agent, "budget")
    _set_turn_outcome(agent, None)                        # exactly what chat() does first
    assert (agent._turn_outcome, agent._turn_failure_class) == (None, None)


def _repo_file(*parts):
    return Path(__file__).resolve().parent.parent.joinpath(*parts)


def test_every_stamped_class_is_in_the_bounded_vocabulary_and_every_class_is_stamped():
    tree = ast.parse(_repo_file("core", "agent.py").read_text())
    stamped = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "_set_turn_failure" and len(node.args) == 2):
            arg = node.args[1]
            if isinstance(arg, ast.Constant):
                stamped.append(arg.value)
            elif isinstance(arg, ast.IfExp):
                stamped += [arg.body.value, arg.orelse.value]
            else:
                pytest.fail(f"a failure class must be a literal: line {node.lineno}")
    assert stamped and set(stamped) <= set(FAILURE_CLASSES)
    assert set(FAILURE_CLASSES) <= set(stamped), "a class nobody stamps is dead vocabulary"


@pytest.mark.parametrize("module", [("tools", "subagent.py"), ("tools", "tasks.py"), ("core", "task_queue.py")])
def test_no_child_status_code_reads_the_text_classifier(module):
    """Tripwire against reintroducing the textual classifier: the delegation layer
    must not import or call it (the recorder / UI / Wire keep theirs; out of scope)."""
    tree = ast.parse(_repo_file(*module).read_text())
    banned = {"is_error_response", "ERROR_RESPONSE_PREFIXES", "ERROR_RESPONSE_SUBSTRINGS",
              "ERROR_RESPONSE_EXACT"}
    seen = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            seen.add(node.id)
        elif isinstance(node, ast.Attribute):
            seen.add(node.attr)
        elif isinstance(node, ast.ImportFrom):
            seen.update(alias.name for alias in node.names)
    assert not (seen & banned), sorted(seen & banned)


def test_the_child_verdict_is_read_from_the_runtime_outcome():
    source = inspect.getsource(spawn_subagent)
    assert "_turn_outcome" in source and "_turn_failure_class" in source


def test_the_owner_note_for_a_failed_child_says_failed_not_completed(monkeypatch):
    failed = {"success": False, "outcome": "error", "result": "[Lumina error: x]",
              "error": "subagent failed: [Lumina error: x]"}
    monkeypatch.setattr(task_queue, "get_task_result",
                        lambda tid: _fake_result(status="error", result=failed))
    fake_self = _fake_agent(response_text="unrelated", background_task_ids={"tid1"})
    notes = []
    fake_self.ctx.push_ephemeral = notes.append

    LuminaAgent.chat(fake_self, "hello")

    entry = fake_self._background_task_notifications["tid1"]
    assert entry["state"] == "failed" and "subagent failed" in entry["summary"]
    joined = "\n".join(map(str, notes))
    assert "FAILED" in joined and "tid1 completed" not in joined


def test_the_owner_note_for_a_stopped_child_says_stopped(monkeypatch):
    stopped = {"status": "cancelled", "result": None, "completed_at": time.time(), "reason": "stopped"}
    monkeypatch.setattr(task_queue, "get_task_result", lambda tid: dict(stopped))
    fake_self = _fake_agent(response_text="unrelated", background_task_ids={"tid1"})
    notes = []
    fake_self.ctx.push_ephemeral = notes.append

    LuminaAgent.chat(fake_self, "hello")

    assert fake_self._background_task_notifications["tid1"]["state"] == "stopped"
    assert "was stopped" in "\n".join(map(str, notes))


# ════════════════════════════════════════════════════════════════════════════
# A2 -- depth is monotonic on every path
# ════════════════════════════════════════════════════════════════════════════

def test_a_background_child_is_built_one_level_below_its_dispatcher(child):
    out = tasks_mod.run_background_subagent("t-dep-bg", _parent_depth=1)
    _wait(out["task_id"])
    assert _depths(child, "t-dep-bg") == [2]


def test_a_background_child_of_the_owner_is_depth_one(child):
    _wait(tasks_mod.run_background_subagent("t-dep-owner")["task_id"])
    assert _depths(child, "t-dep-owner") == [1]


def test_a_scheduled_child_fires_one_level_below_its_scheduler(child):
    out = tasks_mod.schedule_background_subagent("t-dep-sched", time.time() - 1, _parent_depth=1)
    _wait(out["task_id"])
    assert _depths(child, "t-dep-sched") == [2]


@pytest.mark.parametrize("dispatch", ["run", "schedule"])
def test_a_dispatcher_at_the_limit_is_refused_before_anything_is_queued(child, dispatch):
    before = set(task_queue.list_all_tasks())
    if dispatch == "run":
        out = tasks_mod.run_background_subagent("t-refused", _parent_depth=2)
    else:
        out = tasks_mod.schedule_background_subagent("t-refused", time.time() + 60, _parent_depth=2)
    assert out["task_id"] is None and "Max subagent depth (2) reached" in out["error"]
    assert set(task_queue.list_all_tasks()) == before and _depths(child, "t-refused") == []


def test_depth_stays_monotonic_through_a_background_chain(child):
    """owner(0) -> background child(1) -> its background child(2) -> a third is refused."""
    attempts = {}                                   # keyed: gen2 may run before gen1 records its dispatch

    def behavior(task, ev):
        if task == "gen1":
            out = tasks_mod.run_background_subagent("gen2", _parent_depth=child.current.depth)
            attempts["gen2"] = out
            _wait(out["task_id"])
        elif task == "gen2":
            attempts["gen3"] = tasks_mod.run_background_subagent("gen3", _parent_depth=child.current.depth)
        return "done"

    child.behavior = behavior
    _wait(tasks_mod.run_background_subagent("gen1")["task_id"])
    assert [_depths(child, t) for t in ("gen1", "gen2", "gen3")] == [[1], [2], []]
    assert attempts["gen2"]["task_id"] and attempts["gen3"]["task_id"] is None
    assert "Max subagent depth" in attempts["gen3"]["error"]


class _Registry:
    def __init__(self):
        self.tools = {}

    def register(self, name, fn, **kw):
        self.tools[name] = fn


def _owner(depth, cancel_holder=None):
    return types.SimpleNamespace(
        _subagent_depth=depth, _background_task_ids=set(),
        project_context=types.SimpleNamespace(snapshot=lambda: None),
        turn_cancellation=cancel_holder)


def test_the_registered_task_tools_use_the_owning_agents_depth(child):
    reg = _Registry()
    tasks_mod.register_task_tools(reg, _owner(1))
    _wait(reg.tools["run_background_subagent"]("t-reg-depth")["task_id"])
    assert _depths(child, "t-reg-depth") == [2]


def test_an_agent_at_the_limit_is_never_given_the_dispatch_tools(child):
    at_limit, below = _Registry(), _Registry()
    tasks_mod.register_task_tools(at_limit, _owner(2))
    tasks_mod.register_task_tools(below, _owner(1))
    assert set(at_limit.tools) == {"check_background_task"}
    assert set(below.tools) == {"run_background_subagent", "check_background_task",
                                "schedule_background_subagent"}


# ════════════════════════════════════════════════════════════════════════════
# A3 -- wrapper faults settle truthfully and release their resources
# ════════════════════════════════════════════════════════════════════════════

def _assert_settled_as_wrapper_fault(tid, needle):
    r = _wait(tid)
    assert r["status"] == "error" and r["reason"] == "wrapper_fault"
    assert needle in r["result"]["error"] and r["completed_at"] is not None
    assert tid not in task_queue.list_active_tasks()
    return r


def test_a_fault_before_fn_settles_the_task_instead_of_stranding_it_running(monkeypatch):
    def broken_scope(**kw):
        raise RuntimeError("scope exploded")
    monkeypatch.setattr(emergency_stop, "execution_scope", broken_scope)
    ran = []
    _assert_settled_as_wrapper_fault(task_queue.submit_task(lambda: ran.append(1)), "RuntimeError")
    assert ran == []


def test_a_fault_after_the_lease_was_taken_still_releases_the_lease(monkeypatch):
    class _Boom:
        def __enter__(self):
            raise RuntimeError("carry exploded")

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(suspension_runtime, "carrying", lambda token: _Boom())
    _assert_settled_as_wrapper_fault(task_queue.submit_task(lambda: 1), "carry exploded")
    snap = emergency_stop.snapshot()
    assert snap["active_execution_count"] == 0, "the task's execution lease leaked"


def test_a_fault_while_verifying_lineage_settles_too(monkeypatch):
    calls = []
    real = suspension_runtime.verify

    def verify(token):
        calls.append(1)
        if len(calls) == 2:           # the first call is _capture_lineage's; the 2nd is the worker's
            raise OSError("store unreadable")
        return real(token)

    monkeypatch.setattr(suspension_runtime, "verify", verify)
    _assert_settled_as_wrapper_fault(task_queue.submit_task(lambda: 1), "OSError")


def test_a_system_exit_in_the_worker_still_leaves_a_terminal_entry(monkeypatch):
    def broken_scope(**kw):
        raise SystemExit(3)
    monkeypatch.setattr(emergency_stop, "execution_scope", broken_scope)
    r = _wait(task_queue.submit_task(lambda: 1))
    assert r["status"] == "error" and r["reason"] == "wrapper_fault"


def test_a_failed_executor_submit_settles_the_task(monkeypatch):
    class _DeadExecutor:
        def submit(self, fn):
            raise RuntimeError("cannot schedule new futures after shutdown")

    monkeypatch.setattr(task_queue, "_executor", _DeadExecutor())
    tid = task_queue.submit_task(lambda: 1)
    r = task_queue.get_task_result(tid)
    assert r["status"] == "error" and r["reason"] == "wrapper_fault"
    assert tid not in task_queue.list_active_tasks()


def test_a_terminal_result_is_never_overwritten_by_a_later_fault():
    tid = "t-terminal"
    task_queue._results[tid] = {"status": "success", "result": "kept", "completed_at": time.time()}
    task_queue._settle_fault(tid, RuntimeError("late"))
    assert task_queue._results[tid]["result"] == "kept"
    task_queue._results.pop(tid)


def test_a_fault_description_is_bounded():
    tid = "t-bounded"
    task_queue._results[tid] = {"status": "running", "result": None, "completed_at": None}
    task_queue._settle_fault(tid, RuntimeError("x" * 5000))
    assert len(task_queue._results[tid]["result"]["error"]) < 600
    task_queue._results.pop(tid)


def test_one_poisoned_due_item_does_not_stop_the_scheduler_for_the_others(monkeypatch):
    real = task_queue._dispatch_with_epoch
    bad = {}

    def dispatch(task_id, *a, **kw):
        if task_id == bad.get("id"):
            raise RuntimeError("dispatch exploded")
        return real(task_id, *a, **kw)

    monkeypatch.setattr(task_queue, "_dispatch_with_epoch", dispatch)
    ran = []
    bad["id"] = task_queue.schedule_task(time.time() + 0.15, lambda: ran.append("bad"))
    good = task_queue.schedule_task(time.time() + 0.15, lambda: ran.append("good"))
    _assert_settled_as_wrapper_fault(bad["id"], "dispatch exploded")
    assert _wait(good)["status"] == "success" and ran == ["good"]
    assert task_queue._scheduler_thread.is_alive()


def test_a_malformed_popped_entry_never_strands_the_entries_popped_after_it():
    """R1 / review N4: unpacking happens inside the per-item guard. A malformed heap
    entry (only schedule_task() pushes today, so latent) is settled or dropped, and
    the well-formed entries popped in the same pass still run."""
    ran = []
    bad_id = "malformed-entry"
    with task_queue._scheduled_lock:
        task_queue._scheduled.append((0.0, bad_id, 0))                      # too short to unpack
    good = task_queue.schedule_task(time.time() - 1, lambda: ran.append("good"))
    task_queue._scheduler_wake.set()
    assert _wait(good)["status"] == "success" and ran == ["good"]
    with task_queue._scheduled_lock:
        assert not any(isinstance(i, tuple) and i[1] == bad_id for i in task_queue._scheduled)


def test_the_scheduler_loop_survives_a_failed_pass(monkeypatch):
    class _Stop(BaseException):
        pass

    real_pass = task_queue._scheduler_pass
    mine, passes, outcome = {}, [], []

    def flaky_pass():
        if threading.current_thread() is not mine.get("thread"):
            return real_pass()                    # the process's real scheduler thread, if one is alive
        passes.append(1)
        if len(passes) == 1:
            raise RuntimeError("pass exploded")
        if len(passes) >= 4:
            raise _Stop()
        return 0.01

    monkeypatch.setattr(task_queue, "_scheduler_pass", flaky_pass)

    def run():
        try:
            task_queue._scheduler_loop()
        except _Stop:
            outcome.append("stopped-by-test")

    mine["thread"] = threading.Thread(target=run, daemon=True)
    mine["thread"].start()
    mine["thread"].join(timeout=10)
    assert outcome == ["stopped-by-test"] and len(passes) == 4


@pytest.mark.parametrize("bad", ["tomorrow", None, float("nan"), float("inf"), True, [1], "1767225600"])
def test_a_run_at_that_is_not_a_finite_number_is_refused_without_touching_state(bad):
    before_heap, before_ids = list(task_queue._scheduled), set(task_queue.list_all_tasks())
    with pytest.raises(ValueError):
        task_queue.schedule_task(bad, lambda: 1)
    assert task_queue._scheduled == before_heap and set(task_queue.list_all_tasks()) == before_ids


def test_the_schedule_tool_turns_a_bad_run_at_into_a_structured_error(child):
    out = tasks_mod.schedule_background_subagent("t", "tomorrow")
    assert out["task_id"] is None and "run_at" in out["error"]


def test_a_past_run_at_is_still_valid_and_fires_immediately(child):
    out = tasks_mod.schedule_background_subagent("t", time.time() - 3600)
    assert _wait(out["task_id"])["status"] == "success"


# ════════════════════════════════════════════════════════════════════════════
# A4 -- a delegated background child stays inside its parent's Pulse mission
# ════════════════════════════════════════════════════════════════════════════

def _child_turn_mission():
    """What a child's own chat() does first: begin a chat-less attribution."""
    with dl.attribution(chat_id=None, channel_id="subagent-x"):
        return dl.current_attribution().mission_key


def test_an_immediate_background_child_inherits_its_parents_mission():
    with dl.attribution(chat_id=7, root_turn_id="root"):
        tid = task_queue.submit_task(_child_turn_mission)
    assert _wait(tid)["result"] == "chat:7"


def test_a_scheduled_child_inherits_the_mission_it_was_scheduled_from():
    with dl.attribution(chat_id=7, root_turn_id="root"):
        tid = task_queue.schedule_task(time.time() + 0.05, _child_turn_mission)
    assert _wait(tid)["result"] == "chat:7"


def test_work_created_outside_any_mission_keeps_its_private_channel_mission():
    tid = task_queue.submit_task(_child_turn_mission)
    assert _wait(tid)["result"] == "channel:subagent-x"


def test_a_workers_borrowed_mission_never_leaks_to_the_next_task():
    with dl.attribution(chat_id=7):
        first = [task_queue.submit_task(lambda: dl.current_attribution()) for _ in range(4)]
    seen_inside = [_wait(t)["result"] for t in first]
    assert all(a is not None and a.mission_key == "chat:7" for a in seen_inside)
    later = [task_queue.submit_task(lambda: dl.current_attribution()) for _ in range(8)]
    assert [_wait(t)["result"] for t in later] == [None] * 8


def test_carrying_attribution_rejects_junk_and_none_is_a_noop():
    with dl.carrying_attribution(None):
        assert dl.current_attribution() is None
    with pytest.raises(TypeError):
        with dl.carrying_attribution("chat:7"):
            pass


class _LLM:
    name = "openrouter"
    display_name = "OpenRouter"
    base_url = "https://openrouter.ai/api/v1"

    def __init__(self):
        self.calls = 0

    def configured_model(self):
        return "z-ai/glm-5.3-flash"

    def chat(self, **kw):
        self.calls += 1
        return {"usage": {"prompt_tokens": 120, "completion_tokens": 8, "total_tokens": 128}}

    def extract_response_telemetry(self, response):
        return {"usage": response.get("usage")}


def _dispatch(llm):
    agent = types.SimpleNamespace(llm=llm, on_response_token=lambda t: None, ctx=None)
    kwargs = {"messages": [{"role": "user", "content": "x" * 300}], "tools": [], "max_tokens": 50}
    return _provider_chat_or_error(agent, kwargs, None, set())


def _ledger_missions():
    import sqlite3
    conn = sqlite3.connect(dl.ledger_path())
    try:
        return {r[0] for r in conn.execute("SELECT DISTINCT mission_key FROM dispatch")}
    finally:
        conn.close()


def test_delegation_cannot_bypass_an_exhausted_mission(monkeypatch):
    """The point of A4, end to end against the real ledger: once the chat's
    mission has no allowance left, a background child it delegates to is refused
    by the SAME mission instead of getting a fresh private budget."""
    monkeypatch.setattr(config, "PULSE_MISSION_UNCACHED_TOKENS", 500, raising=False)
    child_calls = []

    def child_turn():
        with dl.attribution(chat_id=None, channel_id="subagent-bypass"):
            llm = _LLM()
            response, err = _dispatch(llm)
            child_calls.append((llm.calls, err))
            return err

    with dl.attribution(chat_id=7, root_turn_id="root"):
        exhausted = None
        for _ in range(10):
            response, exhausted = _dispatch(_LLM())
            if exhausted:
                break
        assert exhausted, "the parent mission never ran out; the fixture is wrong"
        tid = task_queue.submit_task(child_turn)

    r = _wait(tid)
    assert r["status"] == "success"
    calls, err = child_calls[0]
    assert calls == 0 and err, "the delegated child was admitted past an exhausted mission"
    assert _ledger_missions() == {"chat:7"}, "the child opened a mission of its own"


# ════════════════════════════════════════════════════════════════════════════
# A5 -- /stop reaches the stopped turn's running children, and only them
# ════════════════════════════════════════════════════════════════════════════

def test_a_child_cancel_node_reports_set_for_itself_or_any_ancestor():
    root = threading.Event()
    mid = ChildCancel(root)
    leaf = ChildCancel(mid)
    assert not leaf.is_set()
    root.set()
    assert mid.is_set() and leaf.is_set()


def test_setting_a_child_never_sets_its_parent():
    root = ChildCancel()
    a, b = ChildCancel(root), ChildCancel(root)
    a.set()
    assert a.is_set() and not b.is_set() and not root.is_set()


def test_child_of_nothing_is_nothing():
    assert child_of(None) is None
    assert isinstance(child_of(threading.Event()), ChildCancel)


def _stoppable_child(started):
    def behavior(task, ev):
        started.set()
        while not ev.is_set():
            time.sleep(0.002)
        raise TurnCancelled()
    return behavior


def test_stop_of_the_originating_turn_reaches_a_running_synchronous_child(child):
    turn = threading.Event()
    started = threading.Event()
    child.behavior = _stoppable_child(started)
    box = {}
    t = threading.Thread(target=lambda: box.update(r=spawn_subagent("t-sync-stop", _cancel_event=turn)))
    t.start()
    assert started.wait(5)
    turn.set()
    t.join(5)
    assert box["r"]["success"] is False and box["r"]["outcome"] == "cancelled"
    assert _events(child, "t-sync-stop") == [turn], "the child must receive the turn's own cancel signal"


def test_a_real_child_agent_honours_the_turn_cancel_signal_before_any_provider_call(monkeypatch):
    """Not a stub: the real LuminaAgent.chat() honours the signal spawn_subagent
    hands it, and the result is a structured stop. A signal that is already set
    ends the turn at its first safe boundary, so no provider is ever reached."""
    monkeypatch.setattr(config, "MAX_SUBAGENT_DEPTH", 2)
    turn = threading.Event()
    turn.set()
    result = spawn_subagent("t-real-child", backend="llamacpp", _cancel_event=turn)
    assert result["success"] is False and result["outcome"] == "cancelled", result
    assert result["tool_calls_made"] == 0


def test_a_real_agent_wires_its_turn_signal_and_depth_into_every_delegation_tool(monkeypatch):
    """Registration parity at the real seam: LuminaAgent.__init__ hands the
    delegation tools the agent's own per-turn cancel holder and subagent depth,
    so what the tools read at call time is the turn actually running them."""
    monkeypatch.setattr(config, "SUBAGENTS_ENABLED", True)
    monkeypatch.setattr(config, "BACKGROUND_TASKS_ENABLED", True)
    monkeypatch.setattr(config, "MAX_SUBAGENT_DEPTH", 3)
    from core.agent import LuminaAgent
    agent = LuminaAgent(owner=True, channel_id="slice-a-wiring", backend="llamacpp", depth=1)
    seen = {}
    monkeypatch.setattr(subagent_mod, "spawn_subagent",
                        lambda task, **kw: seen.__setitem__("sync", kw) or {"success": True})
    monkeypatch.setattr(tasks_mod, "run_background_subagent",
                        lambda task, **kw: seen.__setitem__("bg", kw) or {"task_id": None})
    monkeypatch.setattr(tasks_mod, "schedule_background_subagent",
                        lambda task, run_at, **kw: seen.__setitem__("sched", kw) or {"task_id": None})

    turn = threading.Event()
    agent.turn_cancellation._set(turn)
    agent.registry.enable("spawn_subagent")
    for name in ("run_background_subagent", "schedule_background_subagent"):
        agent.registry.enable(name)
    agent.registry.call("spawn_subagent", {"task": "x"})
    agent.registry.call("run_background_subagent", {"task": "x"})
    agent.registry.call("schedule_background_subagent", {"task": "x", "run_at": 1})

    assert seen["sync"]["_cancel_event"] is turn and seen["sync"]["_parent_depth"] == 1
    assert seen["bg"]["_cancel_event"] is turn and seen["bg"]["_parent_depth"] == 1
    assert seen["sched"]["_parent_depth"] == 1 and "_cancel_event" not in seen["sched"]
    agent.turn_cancellation._set(None)
    agent.registry.call("run_background_subagent", {"task": "x"})
    assert seen["bg"]["_cancel_event"] is None, "the holder must be read at call time, not cached"


def test_a_child_with_no_originating_turn_is_called_without_a_cancel_link(child):
    spawn_subagent("t-nolink")
    assert _events(child, "t-nolink") == [None]


def test_the_spawn_tool_links_the_child_to_the_turn_actually_dispatching_it(child):
    holder = types.SimpleNamespace(get=lambda: current["ev"])
    current = {"ev": threading.Event()}
    reg = _Registry()
    subagent_mod.register_subagent_tools(reg, 0, cancel_state=holder)
    first = current["ev"]
    reg.tools["spawn_subagent"]("t-turn-a")
    second = current["ev"] = threading.Event()              # the next turn has a new signal
    reg.tools["spawn_subagent"]("t-turn-b")
    assert _events(child, "t-turn-a") == [first] and _events(child, "t-turn-b") == [second]
    assert first is not second


def test_stop_reaches_a_background_child_dispatched_during_that_turn(child):
    turn = threading.Event()
    started = threading.Event()
    child.behavior = _stoppable_child(started)
    tid = tasks_mod.run_background_subagent("t", _cancel_event=turn)["task_id"]
    assert started.wait(5)
    turn.set()
    r = _wait(tid)
    assert r["status"] == "cancelled" and r["reason"] == "stopped" and r["result"] is None


def test_the_registered_background_tool_links_to_the_dispatching_turn(child):
    current = {"ev": threading.Event()}
    holder = types.SimpleNamespace(get=lambda: current["ev"])
    reg = _Registry()
    tasks_mod.register_task_tools(reg, _owner(0, cancel_holder=holder))
    started = threading.Event()
    child.behavior = _stoppable_child(started)
    tid = reg.tools["run_background_subagent"]("t")["task_id"]
    assert started.wait(5)
    current["ev"].set()
    assert _wait(tid)["reason"] == "stopped"


def test_a_stop_does_not_touch_work_that_is_not_descended_from_the_stopped_turn(child, monkeypatch):
    """Earlier turn's still-running task, a scheduled task, and a /btw-style
    unlinked task all survive a foreground stop of a LATER turn."""
    from concurrent.futures import ThreadPoolExecutor
    pool = ThreadPoolExecutor(max_workers=4)          # production's pool is 2; this needs three live children
    monkeypatch.setattr(task_queue, "_executor", pool)
    earlier_turn, later_turn = threading.Event(), threading.Event()
    gate = threading.Event()
    started = {"earlier": threading.Event(), "later": threading.Event(), "btw": threading.Event()}

    def behavior(task, ev):
        started[task].set()
        while not (gate.is_set() or ev is not None and ev.is_set()):
            time.sleep(0.002)
        if ev is not None and ev.is_set():
            raise TurnCancelled()
        return f"{task}-done"

    child.behavior = behavior
    earlier = tasks_mod.run_background_subagent("earlier", _cancel_event=earlier_turn)["task_id"]
    later = tasks_mod.run_background_subagent("later", _cancel_event=later_turn)["task_id"]
    btw = tasks_mod.run_background_subagent("btw")["task_id"]               # UI-owned: no link
    scheduled = tasks_mod.schedule_background_subagent("sched", time.time() + 3600)["task_id"]
    assert all(e.wait(5) for e in started.values())

    later_turn.set()                                                         # /stop the later turn
    assert _wait(later)["reason"] == "stopped"
    assert task_queue.get_task_result(earlier)["status"] == "running"
    assert task_queue.get_task_result(btw)["status"] == "running"
    assert task_queue.get_task_result(scheduled)["status"] == "scheduled"

    gate.set()                                                               # let the survivors finish
    assert _wait(earlier)["result"]["result"] == "earlier-done"
    assert _wait(btw)["result"]["result"] == "btw-done"
    assert task_queue.cancel_task(scheduled) is True                         # targeted cancel still works
    pool.shutdown(wait=True)


def test_a_scheduled_child_is_never_linked_to_the_turn_that_created_it(child):
    """Scheduled work is independent of its creating turn: even through the
    registered tool, with a live turn signal available, the child that fires
    later is handed no cancel link, so a foreground stop can never reach it."""
    turn = threading.Event()
    reg = _Registry()
    tasks_mod.register_task_tools(reg, _owner(0, cancel_holder=types.SimpleNamespace(get=lambda: turn)))
    tid = reg.tools["schedule_background_subagent"]("t-sched-nolink", time.time() - 1)["task_id"]
    _wait(tid)
    turn.set()                                    # the creating turn is stopped (after the fact)
    assert _events(child, "t-sched-nolink") == [None]
    assert task_queue.get_task_result(tid)["status"] == "success"


def test_the_global_emergency_stop_still_drains_scheduled_work_through_its_own_path(child):
    tid = tasks_mod.schedule_background_subagent("t", time.time() + 3600)["task_id"]
    assert tid in task_queue.cancel_all_scheduled()
    assert task_queue.get_task_result(tid)["status"] == "cancelled"


def test_a_grandchild_is_stopped_by_the_root_turn_through_the_chain(child):
    root = threading.Event()
    node = child_of(root)                 # background child's node
    grand = child_of(node)                # its own child
    assert not grand.is_set()
    root.set()
    assert node.is_set() and grand.is_set()


# ════════════════════════════════════════════════════════════════════════════
# A4 (R1-F2) -- concurrent delegated children share ONE parent mission
# ════════════════════════════════════════════════════════════════════════════
#
# The accounting invariant is the ledger's own single BEGIN IMMEDIATE admit. What
# Slice A contributes -- and what these tests make load-bearing -- is that every
# delegated child is admitted under the PARENT's mission key after crossing the
# executor-thread boundary, so the children and the parent draw on one allowance.
#
# No timing assumption: the allowance is sized so the count is the same whatever
# the interleaving. With S = a settled dispatch's exposure and R = its reservation
# (a dispatch is charged R while in flight, S once settled, S <= R):
#     cap = S_calibration + K*R
#   * the K-th admission fits even if every earlier one is still in flight at R;
#   * the (K+1)-th is refused even if every earlier one has already settled at S,
#     provided (K-1)*R < K*S -- asserted below, so the sizing proves itself.

def _calibrate_single_dispatch():
    with dl.attribution(chat_id=900):
        _, err = _dispatch(_LLM())
    assert err is None, err
    conn = sqlite3.connect(dl.ledger_path())
    try:
        return conn.execute("SELECT reserve_u, expo_u FROM dispatch WHERE mission_key='chat:900'").fetchone()
    finally:
        conn.close()


def _ledger_rows():
    conn = sqlite3.connect(dl.ledger_path())
    try:
        return conn.execute("SELECT mission_key, state, count(*) FROM dispatch GROUP BY 1, 2").fetchall()
    finally:
        conn.close()


def _race(monkeypatch, *, n, fit, workers, barrier, parent_dispatches=0):
    reserve, settled = _calibrate_single_dispatch()
    assert (fit - 1) * reserve < fit * settled, "sizing would make the admitted count timing-dependent"
    monkeypatch.setattr(config, "PULSE_MISSION_UNCACHED_TOKENS", settled + fit * reserve, raising=False)
    pool = None
    if workers is not None:
        pool = ThreadPoolExecutor(max_workers=workers)
        monkeypatch.setattr(task_queue, "_executor", pool)
    parties = n + (1 if parent_dispatches else 0)
    gate = threading.Barrier(parties) if barrier else None
    children, parent, lock = [], [], threading.Lock()

    def child_turn():
        # What a real nested turn does first: a chat-less attribution on its own
        # channel. It inherits the parent's mission only if that crossed the thread.
        with dl.attribution(chat_id=None, channel_id=f"subagent-{uuid.uuid4().hex[:10]}"):
            observed = dl.current_attribution().mission_key
            llm = _LLM()
            if gate is not None:
                gate.wait(30)
            _, err = _dispatch(llm)
            with lock:
                children.append((observed, llm.calls, err))

    def parent_turn():
        with dl.attribution(chat_id=900):
            if gate is not None:
                gate.wait(30)
            for _ in range(parent_dispatches):
                llm = _LLM()
                _, err = _dispatch(llm)
                parent.append((llm.calls, err))

    with dl.attribution(chat_id=900):
        ids = [task_queue.submit_task(child_turn) for _ in range(n)]
    thread = None
    if parent_dispatches:
        thread = threading.Thread(target=parent_turn)
        thread.start()
    for tid in ids:
        assert _wait(tid, timeout=60)["status"] == "success"
    if thread is not None:
        thread.join(30)
        assert not thread.is_alive()
    if pool is not None:
        pool.shutdown(wait=True)
    return children, parent


def _assert_one_shared_allowance(children, parent, *, total_sent, n_children):
    sent = [c for c in children if c[1] == 1 and c[2] is None]
    refused = [c for c in children if c[2] is not None]
    parent_sent = [p for p in parent if p[0] == 1 and p[1] is None]
    assert len(children) == n_children and len(sent) + len(refused) == n_children
    # Parent mission identity survived the executor-thread handoff in EVERY child.
    assert {c[0] for c in children} == {"chat:900"}
    # Exactly what the allowance fits was admitted -- children and parent together.
    assert len(sent) + len(parent_sent) == total_sent
    # A refused child sent nothing and was told why; it did not get a budget of its own.
    assert all(c[1] == 0 and c[2] for c in refused)
    rows = _ledger_rows()
    assert {r[0] for r in rows} == {"chat:900"}, rows                      # no private mission rows
    assert {r[1] for r in rows} == {"settled_complete"}, rows              # nothing left admitted/sent
    assert sum(r[2] for r in rows) == 1 + total_sent                       # calibration + admissions


def test_twelve_delegated_children_share_a_budget_sized_for_three_on_the_production_pool(monkeypatch):
    children, parent = _race(monkeypatch, n=12, fit=3, workers=None, barrier=False)
    _assert_one_shared_allowance(children, parent, total_sent=3, n_children=12)


def test_twelve_delegated_children_share_a_budget_sized_for_three_under_real_contention(monkeypatch):
    children, parent = _race(monkeypatch, n=12, fit=3, workers=12, barrier=True)
    _assert_one_shared_allowance(children, parent, total_sent=3, n_children=12)


def test_a_parent_turn_and_its_delegated_children_draw_on_one_allowance(monkeypatch):
    children, parent = _race(monkeypatch, n=8, fit=4, workers=8, barrier=True, parent_dispatches=4)
    _assert_one_shared_allowance(children, parent, total_sent=4, n_children=8)


def test_without_the_attribution_handoff_every_child_escapes_into_a_private_mission(monkeypatch):
    """Negative control: proves the three tests above DISCRIMINATE. With the
    hand-off removed each child mints its own channel mission and all twelve are
    admitted -- exactly the bypass the hand-off exists to close."""
    monkeypatch.setattr(dl, "carrying_attribution", lambda captured: __import__("contextlib").nullcontext())
    children, parent = _race(monkeypatch, n=12, fit=3, workers=12, barrier=True)
    assert sum(1 for c in children if c[1] == 1 and c[2] is None) == 12
    assert all(c[0].startswith("channel:subagent-") for c in children)
    assert sum(1 for r in _ledger_rows() if r[0].startswith("channel:subagent-")) == 12
    with pytest.raises(AssertionError):
        _assert_one_shared_allowance(children, parent, total_sent=3, n_children=12)
