"""SUBAGENT-AND-SCHEDULED-EXECUTION-RESTORATION-01, Slice A R1-F1 -- structured
execution outcomes at the REAL runtime branches.

Execution status is a runtime fact, not an interpretation of model prose. Every
branch of core/agent.py that decides a turn ended in failure stamps a structured
outcome ("error" + a bounded failure class, core.agent.FAILURE_CLASSES), and the
delegation layer reads only that. These tests drive the real LuminaAgent.chat() /
_provider_chat_or_error() / _stream_final() with scripted providers (no network,
no paid inference) and assert the STAMP, never the returned text:

  * one test per failure-stamp site, so removing any one stamp fails its test;
  * a real LuminaAgent child run through spawn_subagent on the synchronous,
    background and scheduled paths, for both genuine answers (that quote failure
    phrases) and real failures;
  * the per-turn reset: a failed turn can never taint the next turn.

No PySide6 needed.
"""
import sys
import time
import types

import pytest

import config
import core.agent as agent_module
from core import dispatch_ledger as dl
from core import task_queue
from core.agent import (CONTINUE_TOOL_WORK_NAME, FAILURE_CLASSES, FINISH_TOOL_WORK_NAME, LuminaAgent,
                        TurnTokenBudget, _provider_chat_or_error, _recovery_refused)
from core.backends.base import TerminationStatus
import tools.subagent as subagent_mod
import tools.tasks as tasks_mod
from tools.subagent import spawn_subagent

from test_agent_continuation_contract import _ScriptedLLM as _CLLM, _fake_agent as _cagent, _tc
from test_gatling_trigger_guard_01 import _Clock, _agent as _gagent, _tools as _gtools, _ScriptedLLM as _GLLM
from test_execution_substrate_01a import GENUINE_ANSWERS, _LLM, _wait

COMPLETE = TerminationStatus.COMPLETE
INCOMPLETE = TerminationStatus.INCOMPLETE


def _chat(llm, **chat_kw):
    fake, calls = _cagent(llm)
    result = LuminaAgent.chat(fake, "task", **chat_kw)
    return fake, result


def _assert_failure(fake, failure_class):
    assert fake._turn_outcome == "error", fake._turn_outcome
    assert fake._turn_failure_class == failure_class, fake._turn_failure_class


class _StreamBoomLLM(_CLLM):
    """The final-answer stream raises -- a real transport failure inside _stream_final()."""

    def chat_stream(self, messages, max_tokens=None, reasoning_effort=None):
        raise RuntimeError("stream boom")
        yield  # pragma: no cover  (makes this a generator like the real one)


def _called_from(name):
    """True when the function that called the patched hook was `name`
    (frame 0 = this helper, 1 = the hook lambda, 2 = the hook's caller)."""
    return sys._getframe(2).f_code.co_name == name


# ════════════════════════════════════════════════════════════════════════════
# One test per failure-stamp site (real code paths)
# ════════════════════════════════════════════════════════════════════════════

def test_site_provider_request_failure_on_the_first_request():
    fake, result = _chat(_CLLM([{"raise": RuntimeError("boom")}]))
    _assert_failure(fake, "provider")
    assert result.startswith("[Lumina error:")          # the text is evidence, kept


def test_site_provider_request_failure_after_a_tool_ran():
    fake, _ = _chat(_CLLM([{"tool_calls": [_tc("search_memory")]},
                           {"raise": ConnectionError("link down")}]))
    _assert_failure(fake, "provider")


def test_site_provider_request_failure_on_the_completion_gate_request():
    fake, _ = _chat(_CLLM([{"tool_calls": [_tc("search_memory")]},
                           {"content": "", "termination": COMPLETE},
                           {"raise": RuntimeError("gate boom")}]))
    _assert_failure(fake, "provider")


def test_site_final_stream_failure():
    llm = _StreamBoomLLM([{"tool_calls": [_tc("search_memory")]},
                          {"content": "", "termination": COMPLETE},
                          {"tool_calls": [_tc(FINISH_TOOL_WORK_NAME)]}])
    fake, result = _chat(llm)
    _assert_failure(fake, "stream")
    assert result.startswith("[Stream error:")


def test_site_pulse_refusal_on_the_work_request(monkeypatch):
    monkeypatch.setattr(config, "PULSE_MISSION_UNCACHED_TOKENS", 1, raising=False)
    llm = _CLLM([{"content": "never reached", "termination": COMPLETE}])
    fake, _ = _chat(llm, chat_id=7)
    _assert_failure(fake, "pulse_refusal")
    assert llm.call_count == 0, "a refused dispatch sends nothing"


def test_site_pulse_refusal_on_the_final_stream(monkeypatch):
    real = dl.admit_dispatch

    def selective(llm, *, operation_kind, phase, **kw):
        if phase == "final_stream":
            return None, dl.Refusal(dl.R_MISSION_U)
        return real(llm, operation_kind=operation_kind, phase=phase, **kw)

    monkeypatch.setattr(dl, "admit_dispatch", selective)
    fake, _ = _chat(_CLLM([{"tool_calls": [_tc("search_memory")]},
                           {"content": "", "termination": COMPLETE},
                           {"tool_calls": [_tc(FINISH_TOOL_WORK_NAME)]}]))
    _assert_failure(fake, "pulse_refusal")


def test_site_lane_refusal_on_a_provider_request(monkeypatch):
    monkeypatch.setattr(agent_module, "_dispatch_refusal",
                        lambda agent, kind: "this lane does not admit that" if _called_from("_provider_chat_or_error") else None)
    llm = _CLLM([{"content": "never reached", "termination": COMPLETE}])
    fake, _ = _chat(llm)
    _assert_failure(fake, "lane_refusal")
    assert llm.call_count == 0


def test_site_lane_refusal_on_the_final_stream(monkeypatch):
    monkeypatch.setattr(agent_module, "_dispatch_refusal",
                        lambda agent, kind: "no stream on this lane" if _called_from("_stream_final") else None)
    fake, _ = _chat(_CLLM([{"tool_calls": [_tc("search_memory")]},
                           {"content": "", "termination": COMPLETE},
                           {"tool_calls": [_tc(FINISH_TOOL_WORK_NAME)]}]))
    _assert_failure(fake, "lane_refusal")      # NOT "stream": the first failure keeps its class


def test_site_turn_budget_refusal_on_a_provider_request():
    fake = types.SimpleNamespace(llm=_LLM(), on_response_token=lambda t: None, ctx=None,
                                 token_budget=TurnTokenBudget(total=1, max_output=1))
    response, err = _provider_chat_or_error(
        fake, {"messages": [{"role": "user", "content": "x" * 300}], "tools": [], "max_tokens": 50},
        None, set())
    assert response is None and err
    _assert_failure(fake, "turn_budget")


def test_site_turn_budget_refusal_inside_the_final_stream():
    fake, _ = _cagent(_CLLM([]))
    fake.token_budget = TurnTokenBudget(total=1, max_output=1)
    result = fake._stream_final([{"role": "user", "content": "x" * 300}], [])
    assert result.startswith("[Stream error:")
    _assert_failure(fake, "turn_budget")        # decided by exception TYPE, not by text


def test_site_prefill_guard():
    fake = types.SimpleNamespace(llm=_LLM(), on_response_token=lambda t: None, ctx=None)
    response, err = _provider_chat_or_error(
        fake, {"messages": [{"role": "assistant", "content": "ends on assistant"}], "tools": [],
               "max_tokens": 50}, None, set())
    assert response is None and err
    _assert_failure(fake, "prefill_guard")


def test_site_recovery_refused():
    fake = types.SimpleNamespace(on_response_token=lambda t: None)
    _recovery_refused(fake, "backend_changed", turn_id="t1", chat_id=1)
    _assert_failure(fake, "recovery_refused")


def test_site_wall_clock_budget(monkeypatch):
    monkeypatch.setattr(config, "MAX_TURN_MINUTES", 10)
    clock = _Clock()
    monkeypatch.setattr(agent_module, "_budget_clock", clock)
    fake, _, executed = _gagent(_GLLM([_gtools(3)]))

    def slow_call(name, args):
        executed.append(name)
        clock.now += 11 * 60
        return "r"

    fake.registry.call = slow_call
    LuminaAgent.chat(fake, "go")
    _assert_failure(fake, "budget")


def test_site_tool_call_budget(monkeypatch):
    monkeypatch.setattr(config, "MAX_TOOL_CALLS_PER_TURN", 5)
    fake, _, _ = _gagent(_GLLM([_gtools(3), _gtools(3, name="git_status")]))
    LuminaAgent.chat(fake, "go")
    _assert_failure(fake, "budget")


def test_site_iteration_limit(monkeypatch):
    monkeypatch.setattr(config, "MAX_TOOL_ITERATIONS", 1)
    fake, result = _chat(_CLLM([{"content": "hmm", "termination": COMPLETE},
                                {"tool_calls": [_tc(CONTINUE_TOOL_WORK_NAME)]}]))
    _assert_failure(fake, "iteration_limit")
    assert "iteration limit" in result


def test_site_gate_continue_contradicted_twice():
    fake, _ = _chat(_CLLM([{"tool_calls": [_tc("search_memory")]},
                           {"content": "", "termination": COMPLETE},
                           {"tool_calls": [_tc(CONTINUE_TOOL_WORK_NAME)]},
                           {"content": "", "termination": COMPLETE},
                           {"tool_calls": [_tc(CONTINUE_TOOL_WORK_NAME)]},
                           {"content": "", "termination": COMPLETE}]))
    _assert_failure(fake, "gate")


def test_site_gate_contract_violated_with_nothing_to_recover():
    fake, _ = _chat(_CLLM([{"tool_calls": [_tc("search_memory")]},
                           {"content": "", "termination": COMPLETE},
                           {"content": "still hmm", "termination": COMPLETE},
                           {"content": "still hmm again", "termination": COMPLETE}]))
    _assert_failure(fake, "gate")


def test_site_incomplete_first_response_after_its_one_retry():
    fake, _ = _chat(_CLLM([{"content": "The an", "termination": INCOMPLETE},
                           {"content": "still cut", "termination": INCOMPLETE}]))
    _assert_failure(fake, "incomplete")


def test_site_incomplete_continuation_after_tool_work():
    fake, _ = _chat(_CLLM([{"tool_calls": [_tc("tool_a")]},
                           {"content": "partial", "termination": INCOMPLETE},
                           {"content": "still partial", "termination": INCOMPLETE}]))
    _assert_failure(fake, "incomplete")


# ════════════════════════════════════════════════════════════════════════════
# Successful turns carry no failure state, even when they say failure words
# ════════════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("answer", GENUINE_ANSWERS)
def test_a_real_successful_turn_that_quotes_failure_phrases_stamps_nothing(answer):
    fake, result = _chat(_CLLM([{"content": answer, "termination": COMPLETE},
                                {"tool_calls": [_tc(FINISH_TOOL_WORK_NAME)]}]))
    assert result == answer
    assert (fake._turn_outcome, fake._turn_failure_class) == (None, None)


def test_the_failure_class_set_is_covered_by_the_site_tests():
    """Every bounded class has at least one real-path test above; a new class with
    no test would be dead, untested vocabulary."""
    covered = {"provider", "stream", "pulse_refusal", "lane_refusal", "turn_budget", "prefill_guard",
               "budget", "iteration_limit", "gate", "incomplete", "recovery_refused"}
    assert covered == set(FAILURE_CLASSES)


# ════════════════════════════════════════════════════════════════════════════
# Stale state can never taint a later turn
# ════════════════════════════════════════════════════════════════════════════

def test_a_clean_turn_after_a_failed_turn_on_the_same_agent_is_not_a_failure():
    llm = _CLLM([{"raise": RuntimeError("boom")},
                 {"content": "all good now", "termination": COMPLETE},
                 {"tool_calls": [_tc(FINISH_TOOL_WORK_NAME)]}])
    fake, _ = _cagent(llm)
    LuminaAgent.chat(fake, "first")
    _assert_failure(fake, "provider")
    second = LuminaAgent.chat(fake, "second")
    assert second == "all good now"
    assert (fake._turn_outcome, fake._turn_failure_class) == (None, None)


def test_a_failure_after_a_clean_turn_is_reported_for_that_turn_only():
    llm = _CLLM([{"content": "fine", "termination": COMPLETE},
                 {"tool_calls": [_tc(FINISH_TOOL_WORK_NAME)]},
                 {"raise": RuntimeError("later boom")}])
    fake, _ = _cagent(llm)
    LuminaAgent.chat(fake, "first")
    assert (fake._turn_outcome, fake._turn_failure_class) == (None, None)
    LuminaAgent.chat(fake, "second")
    _assert_failure(fake, "provider")


# ════════════════════════════════════════════════════════════════════════════
# A REAL LuminaAgent child, through spawn_subagent, on all three dispatch paths
# ════════════════════════════════════════════════════════════════════════════

def _scripted_child(script):
    """The real LuminaAgent (real chat(), real stamps) with only its provider scripted."""
    class _Scripted(LuminaAgent):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.llm = _CLLM(script)
    return _Scripted


def _genuine_script(answer):
    return [{"content": answer, "termination": COMPLETE}, {"tool_calls": [_tc(FINISH_TOOL_WORK_NAME)]}]


def _dispatch(path, task):
    """The child's result as each delegation path reports it."""
    if path == "sync":
        return spawn_subagent(task, backend="llamacpp")
    if path == "background":
        r = _wait(task_queue.submit_task(spawn_subagent, task, backend="llamacpp"))
    else:
        out = tasks_mod.schedule_background_subagent(task, time.time() - 1, backend="llamacpp")
        r = _wait(out["task_id"])
    return r


@pytest.fixture
def real_child(monkeypatch):
    monkeypatch.setattr(config, "MAX_SUBAGENT_DEPTH", 2)

    def install(script):
        monkeypatch.setattr(subagent_mod, "LuminaAgent", _scripted_child(script))
    return install


@pytest.mark.parametrize("path", ["sync", "background", "scheduled"])
@pytest.mark.parametrize("answer", GENUINE_ANSWERS)
def test_a_real_child_with_a_genuine_answer_quoting_failure_phrases_succeeds(real_child, path, answer):
    real_child(_genuine_script(answer))
    out = _dispatch(path, "debug it")
    if path == "sync":
        assert out["success"] is True and out["result"] == answer and out["error"] is None
    else:
        assert out["status"] == "success"
        assert out["result"]["success"] is True and out["result"]["result"] == answer


@pytest.mark.parametrize("path", ["sync", "background", "scheduled"])
def test_a_real_child_whose_provider_fails_is_reported_failed_on_every_path(real_child, path):
    real_child([{"raise": RuntimeError("boom")}])
    out = _dispatch(path, "debug it")
    if path == "sync":
        result = out
    else:
        assert out["status"] == "error"
        result = out["result"]
    assert result["success"] is False and result["outcome"] == "error"
    assert result["failure_class"] == "provider"
    assert result["result"].startswith("[Lumina error:")           # the child's text, kept as evidence
    assert result["error"].startswith("subagent failed (provider):")


@pytest.mark.parametrize("path", ["sync", "background", "scheduled"])
def test_a_real_child_stopped_by_its_budget_is_reported_failed_on_every_path(real_child, monkeypatch, path):
    """A budget stop is a runtime fact too: no tool needs to run for it."""
    monkeypatch.setattr(agent_module, "_turn_time_limit_s", lambda: 0)     # the wall clock is already spent
    real_child([{"content": "never reached", "termination": COMPLETE}])
    out = _dispatch(path, "debug it")
    result = out if path == "sync" else out["result"]
    assert result["success"] is False and result["failure_class"] == "budget"


# ════════════════════════════════════════════════════════════════════════════
# Each producer class, end to end through spawn_subagent with a REAL child agent
# ════════════════════════════════════════════════════════════════════════════

def _child_stream_boom(script):
    class _Scripted(LuminaAgent):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.llm = _StreamBoomLLM(script)
    return _Scripted


REAL_CHILD_FAILURES = {
    # class -> (how the child's turn is driven into that branch)
    "provider": lambda mp: ("plain", [{"raise": RuntimeError("boom")}]),
    "stream": lambda mp: ("stream", [{"content": "", "termination": COMPLETE},
                                     {"tool_calls": [_tc(FINISH_TOOL_WORK_NAME)]}]),
    "pulse_refusal": lambda mp: (mp.setattr(config, "PULSE_MISSION_UNCACHED_TOKENS", 1, raising=False)
                                 or ("plain", [{"content": "never reached", "termination": COMPLETE}])),
    "gate": lambda mp: ("plain", [{"content": "", "termination": COMPLETE},
                                  {"content": "still hmm", "termination": COMPLETE},
                                  {"content": "still hmm again", "termination": COMPLETE}]),
    "incomplete": lambda mp: ("plain", [{"content": "The an", "termination": INCOMPLETE},
                                        {"content": "still cut", "termination": INCOMPLETE}]),
    "budget": lambda mp: (mp.setattr(agent_module, "_turn_time_limit_s", lambda: 0)
                          or ("plain", [{"content": "never reached", "termination": COMPLETE}])),
}


@pytest.mark.parametrize("failure_class", sorted(REAL_CHILD_FAILURES))
def test_a_real_child_failing_at_each_branch_is_reported_failed_with_that_class(monkeypatch, failure_class):
    """The whole chain, nothing stubbed but the provider: the real chat() decides
    the turn failed at a real branch, stamps it, and spawn_subagent reports exactly
    that -- not a completed answer, and with the branch's own class."""
    monkeypatch.setattr(config, "MAX_SUBAGENT_DEPTH", 2)
    kind, script = REAL_CHILD_FAILURES[failure_class](monkeypatch)
    monkeypatch.setattr(subagent_mod, "LuminaAgent",
                        _child_stream_boom(script) if kind == "stream" else _scripted_child(script))
    r = spawn_subagent("do the thing", backend="llamacpp")
    assert r["success"] is False and r["outcome"] == "error", r
    assert r["failure_class"] == failure_class, r
    assert r["error"].startswith(f"subagent failed ({failure_class}):")
    assert r["result"], "the child's own text is kept as evidence"
