"""CHAT-LIFECYCLE-GUARDS-01 (Q3 from REFORGE-EVIDENCE-01 E2 R1): the pending-action
approval gate refuses a live-context mutation while a main turn is running.

Logic-level tests, no Qt. tools/pending_actions.py::_apply_action is THE mutation gate
(its own docstring says so), so the guard lives there, the same way the AGENT-RUNAWAY-SUSPEND-01
refusal does ("checked here at the mutation rather than at the Settings button").

What is guarded and why (source-vetted at f1cc8926):
  reset_chat  -> agent.ctx.clear() REASSIGNS ctx.history (core/context.py clear()). A running worker's
                 next history.append() would land in the new list: the exact D4 race that
                 LuminaWindow._chat_switch_admitted() closes for new/clear/load chat.
  edit_prompt -> NOT guarded. update_system_prompt() is one string assignment: no list reassign, no lost
                 write, no wrong-chat landing. It takes effect on the next provider round. A different
                 (and owner-approved) behaviour change, not this race. test_edit_prompt_is_deliberately_not_guarded
                 pins that decision so changing it is a conscious one-token edit of LIVE_CONTEXT_ACTIONS.
  delete_knowledge / delete_memory / palace promotion: do not touch the live context.
"""
import json

import pytest

import config
import tools.knowledge as knowledge
import tools.memory as memory
import tools.meta as meta
import tools.pending_actions as pending_actions
from core.context import ContextManager


@pytest.fixture
def pending_env(tmp_path, monkeypatch):
    monkeypatch.setattr(pending_actions, "QUEUE_PATH", str(tmp_path / "pending_actions.json"))
    monkeypatch.setattr(pending_actions, "AUDIT_LOG_PATH", str(tmp_path / "pending_actions_audit.log"))
    return tmp_path


@pytest.fixture
def db_env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "test.db"))
    knowledge.init_knowledge_db()
    memory.init_memory_db()
    return tmp_path


class _FakeAgent:
    def __init__(self):
        self.ctx = ContextManager()


@pytest.fixture
def agent():
    return _FakeAgent()


def _staged_id():
    return next(iter(pending_actions._load_queue().keys()))


def _audit_events():
    with open(pending_actions.AUDIT_LOG_PATH, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def _stage_reset(agent):
    agent.ctx.add_user("hello")
    meta.reset_chat(agent.ctx)
    return _staged_id()


# ── the guard ───────────────────────────────────────────────────────────────

def test_reset_refused_while_turn_running_leaves_history_and_action_untouched(pending_env, agent):
    aid = _stage_reset(agent)
    old_history = agent.ctx.history

    result = pending_actions._apply_action(aid, agent, turn_running=lambda: True)

    assert result == pending_actions.TURN_RUNNING_REFUSAL
    assert agent.ctx.history is old_history          # never reassigned
    assert agent.ctx.history != []                   # never cleared
    assert aid in pending_actions._load_queue()      # still STAGED, not consumed
    events = _audit_events()
    assert [e["event"] for e in events] == ["staged", "refused"]
    assert events[-1]["reason"] == "turn_running" and events[-1]["kind"] == "reset_chat"


def test_refusal_text_says_why_and_that_it_stays_staged():
    text = pending_actions.TURN_RUNNING_REFUSAL
    assert "main turn is still running" in text and "stays staged" in text and "/stop" in text


def test_reset_applies_when_idle(pending_env, agent):
    aid = _stage_reset(agent)
    result = pending_actions._apply_action(aid, agent, turn_running=lambda: False)
    assert result == "Chat history cleared."
    assert agent.ctx.history == []
    assert pending_actions._load_queue() == {}
    assert [e["event"] for e in _audit_events()] == ["staged", "approved"]


def test_refused_then_idle_second_approval_succeeds(pending_env, agent):
    aid = _stage_reset(agent)
    state = {"running": True}
    first = pending_actions._apply_action(aid, agent, turn_running=lambda: state["running"])
    state["running"] = False
    second = pending_actions._apply_action(aid, agent, turn_running=lambda: state["running"])
    assert first == pending_actions.TURN_RUNNING_REFUSAL
    assert second == "Chat history cleared." and agent.ctx.history == []
    assert [e["event"] for e in _audit_events()] == ["staged", "refused", "approved"]


def test_admission_callable_that_raises_fails_closed(pending_env, agent):
    aid = _stage_reset(agent)

    def broken():
        raise RuntimeError("cannot establish whether a turn is running")

    result = pending_actions._apply_action(aid, agent, turn_running=broken)
    assert result == pending_actions.TURN_RUNNING_REFUSAL      # not idle just because it could not be read
    assert agent.ctx.history != [] and aid in pending_actions._load_queue()


def test_no_admission_callable_keeps_the_legacy_behaviour(pending_env, agent):
    """Every pre-existing caller and test passes two arguments; that must not change."""
    aid = _stage_reset(agent)
    assert pending_actions._apply_action(aid, agent) == "Chat history cleared."
    assert agent.ctx.history == []


# ── what is deliberately NOT guarded ───────────────────────────────────────────

def test_guarded_set_is_exactly_reset_chat():
    assert pending_actions.LIVE_CONTEXT_ACTIONS == frozenset({"reset_chat"})


def test_edit_prompt_is_deliberately_not_guarded(pending_env, agent):
    meta.edit_prompt(agent.ctx, "NEW PROMPT")
    aid = _staged_id()
    result = pending_actions._apply_action(aid, agent, turn_running=lambda: True)
    assert result == "System prompt updated." and agent.ctx.system_prompt == "NEW PROMPT"
    assert [e["event"] for e in _audit_events()] == ["staged", "approved"]


def test_delete_memory_and_delete_knowledge_are_not_guarded(pending_env, db_env, agent):
    pending_actions.stage_action("delete_memory", {"memory_id": 999999})
    pending_actions.stage_action("delete_knowledge", {"entry_id": 999999, "category": "x"})
    for aid in list(pending_actions._load_queue()):
        result = pending_actions._apply_action(aid, agent, turn_running=lambda: True)
        assert result != pending_actions.TURN_RUNNING_REFUSAL
    assert "refused" not in [e["event"] for e in _audit_events()]


def test_palace_promotion_request_keeps_its_own_refusal(pending_env, agent):
    """A promotion is a REQUEST that _apply_action never applies. The turn guard must not mask or
    replace that refusal: same text, entry still staged, and no turn-running audit entry."""
    aid = pending_actions.stage_palace_promotion("drawer", 1, 1)
    result = pending_actions._apply_action(aid, agent, turn_running=lambda: True)
    assert result.startswith("[Refused: a Palace promotion is approved only through the owner review")
    assert result != pending_actions.TURN_RUNNING_REFUSAL
    assert aid in pending_actions._load_queue()
    assert "turn_running" not in [e.get("reason") for e in _audit_events()]


# ── the helper ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("kind", ["edit_prompt", "delete_knowledge", "delete_memory", "unknown_kind"])
def test_helper_ignores_kinds_that_do_not_touch_live_context(kind):
    assert pending_actions.live_context_refusal(kind, lambda: True) is None


def test_helper_without_callable_is_not_enforced():
    assert pending_actions.live_context_refusal("reset_chat", None) is None


def test_helper_refuses_reset_when_running_and_allows_when_idle():
    assert pending_actions.live_context_refusal("reset_chat", lambda: True) == pending_actions.TURN_RUNNING_REFUSAL
    assert pending_actions.live_context_refusal("reset_chat", lambda: False) is None
