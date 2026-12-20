"""CHAT-LIFECYCLE-GUARDS-01, Qt layer: _delete_chat and the Settings > Tools approval of a staged
reset_chat refuse, fail-closed, while a main turn is running.

Genuinely PySide6-dependent and offscreen (same importorskip guard as the neighbouring Qt tests, so CI
without PySide6 skips cleanly instead of failing collection).

Style follows tests/test_context_transaction_ui.py (a SimpleNamespace fake with the real, unmodified
LuminaWindow methods bound onto it, so the real _chat_switch_admitted() runs) and
tests/test_settings_pending_tools_tab.py (the real ToolsTab, dialog replaced).
"""
import ast
import os
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

import tools.meta as meta  # noqa: E402
import tools.pending_actions as pending_actions  # noqa: E402
import ui.main_window as mw  # noqa: E402
from core import persistence  # noqa: E402
from core.context import ContextManager  # noqa: E402
from tools.registry import ToolRegistry  # noqa: E402
from ui.main_window import COLORS, LuminaWindow  # noqa: E402

REPO = Path(__file__).resolve().parents[1]


class _Chat:
    def __init__(self):
        self.notices = []

    def add_operator_message(self, text):
        self.notices.append(text)

    def add_system_message(self, text):
        self.notices.append(text)


class _RunningWorker:
    def isRunning(self):
        return True


# ── _delete_chat ──────────────────────────────────────────────────────────

def _fake_window(chat_id=7, worker=None):
    fake = SimpleNamespace(_current_chat_id=chat_id, worker=worker, chat_widget=_Chat(), new_chat_calls=0)
    fake._chat_switch_admitted = types.MethodType(LuminaWindow._chat_switch_admitted, fake)

    def _new_chat():
        fake.new_chat_calls += 1
    fake._new_chat = _new_chat
    return fake


@pytest.fixture
def delete_env(monkeypatch):
    """Records delete_chat() calls and dialog openings; `answer(reply, during=None)` scripts the dialog.
    `during` runs while the dialog is 'open', modelling the nested event loop in which timers, a Wire
    Prime launch or a Telegram drain can change the world."""
    env = SimpleNamespace(deleted=[], dialogs=0)
    monkeypatch.setattr(mw, "delete_chat", lambda chat_id: env.deleted.append(chat_id))

    def answer(reply, during=None):
        def _question(*args, **kwargs):
            env.dialogs += 1
            if during is not None:
                during()
            return reply
        monkeypatch.setattr(mw.QMessageBox, "question", staticmethod(_question))
    env.answer = answer
    return env


def test_delete_refused_while_turn_running_before_the_dialog(delete_env):
    """The racy base: deleting mid-turn removed the chat under the worker, and the guarded _new_chat() then
    refused, leaving _current_chat_id on a deleted chat."""
    delete_env.answer(QMessageBox.Yes)
    fake = _fake_window(worker=_RunningWorker())

    LuminaWindow._delete_chat(fake)

    assert delete_env.dialogs == 0                 # refused before asking the owner to confirm
    assert delete_env.deleted == []                # nothing deleted
    assert fake.new_chat_calls == 0
    assert fake._current_chat_id == 7              # never left pointing at a deleted chat
    assert fake.chat_widget.notices                # operator was told why (same notice as the other three)


def test_delete_proceeds_unchanged_when_idle_and_confirmed(delete_env):
    delete_env.answer(QMessageBox.Yes)
    fake = _fake_window()
    LuminaWindow._delete_chat(fake)
    assert delete_env.dialogs == 1 and delete_env.deleted == [7] and fake.new_chat_calls == 1
    assert fake.chat_widget.notices == []


def test_delete_cancelled_by_owner_does_nothing(delete_env):
    delete_env.answer(QMessageBox.No)
    fake = _fake_window()
    LuminaWindow._delete_chat(fake)
    assert delete_env.dialogs == 1 and delete_env.deleted == [] and fake.new_chat_calls == 0


def test_delete_with_no_chat_selected_is_a_noop_before_any_check(delete_env):
    delete_env.answer(QMessageBox.Yes)
    fake = _fake_window(chat_id=None, worker=_RunningWorker())
    LuminaWindow._delete_chat(fake)
    assert delete_env.dialogs == 0 and delete_env.deleted == []
    assert fake.chat_widget.notices == []          # nothing to refuse: no spurious operator message


def test_delete_rechecks_after_the_confirmation_dialog(delete_env):
    """QMessageBox.question() spins a nested event loop; a turn can start while it is open."""
    fake = _fake_window()
    delete_env.answer(QMessageBox.Yes, during=lambda: setattr(fake, "worker", _RunningWorker()))

    LuminaWindow._delete_chat(fake)

    assert delete_env.dialogs == 1
    assert delete_env.deleted == [] and fake.new_chat_calls == 0
    assert fake.chat_widget.notices


def test_delete_aborts_if_the_active_chat_changed_while_the_dialog_was_open(delete_env):
    """Same nested-loop window: never delete a chat the owner did not confirm."""
    fake = _fake_window(chat_id=7)
    delete_env.answer(QMessageBox.Yes, during=lambda: setattr(fake, "_current_chat_id", 8))

    LuminaWindow._delete_chat(fake)

    assert delete_env.deleted == [] and fake.new_chat_calls == 0
    assert fake._current_chat_id == 8              # untouched
    assert fake.chat_widget.notices


# ── Settings > Tools: approving a staged reset_chat ─────────────────────────────

@pytest.fixture
def make_tab(tmp_path, monkeypatch):
    from ui.settings import ToolsTab
    QApplication.instance() or QApplication([])
    monkeypatch.setattr(persistence, "PREFS_PATH", str(tmp_path / "prefs.json"))
    monkeypatch.setattr(pending_actions, "QUEUE_PATH", str(tmp_path / "pending_actions.json"))
    monkeypatch.setattr(pending_actions, "AUDIT_LOG_PATH", str(tmp_path / "pending_actions_audit.log"))
    made = []

    def _make(**kwargs):
        agent = SimpleNamespace(registry=ToolRegistry(), _subagent_depth=0, _background_task_ids=set(),
                                ctx=ContextManager())
        tab = ToolsTab(agent, COLORS, **kwargs)
        made.append(tab)
        return tab, agent
    yield _make
    for tab in made:
        tab.deleteLater()


def _dialogs(monkeypatch, reply=QMessageBox.Yes, during=None):
    env = SimpleNamespace(count=0)

    def _question(*args, **kwargs):
        env.count += 1
        if during is not None:
            during()
        return reply
    monkeypatch.setattr(QMessageBox, "question", staticmethod(_question))
    return env


def _stage_and_select(tab, agent, *, kind="reset_chat"):
    agent.ctx.add_user("hello")
    if kind == "reset_chat":
        meta.reset_chat(agent.ctx)
    else:
        meta.edit_prompt(agent.ctx, "NEW PROMPT")
    tab._load_pending_actions()
    tab.pending_actions_list.selectRow(0)
    return next(iter(pending_actions._load_queue()))


def test_approving_reset_is_refused_while_a_turn_runs_and_stays_staged(make_tab, monkeypatch):
    tab, agent = make_tab(turn_running=lambda: True)
    aid = _stage_and_select(tab, agent)
    dialogs = _dialogs(monkeypatch)
    old_history = agent.ctx.history

    tab._approve_pending_action()

    assert dialogs.count == 0                                   # refused before asking the owner to approve
    assert agent.ctx.history is old_history and agent.ctx.history != []
    assert aid in pending_actions._load_queue()                 # still staged, not consumed
    assert tab.pending_actions_status_lbl.text() == pending_actions.TURN_RUNNING_REFUSAL


def test_approving_reset_applies_when_idle(make_tab, monkeypatch):
    tab, agent = make_tab(turn_running=lambda: False)
    _stage_and_select(tab, agent)
    dialogs = _dialogs(monkeypatch)

    tab._approve_pending_action()

    assert dialogs.count == 1
    assert agent.ctx.history == []
    assert pending_actions._load_queue() == {}
    assert tab.pending_actions_status_lbl.text() == "Chat history cleared."


def test_turn_starting_while_the_approval_dialog_is_open_is_caught_at_the_mutation(make_tab, monkeypatch):
    state = {"running": False}
    tab, agent = make_tab(turn_running=lambda: state["running"])
    aid = _stage_and_select(tab, agent)
    _dialogs(monkeypatch, during=lambda: state.update(running=True))
    old_history = agent.ctx.history

    tab._approve_pending_action()

    assert agent.ctx.history is old_history and agent.ctx.history != []
    assert aid in pending_actions._load_queue()
    assert tab.pending_actions_status_lbl.text() == pending_actions.TURN_RUNNING_REFUSAL


def test_a_broken_admission_callable_refuses(make_tab, monkeypatch):
    def broken():
        raise RuntimeError("cannot tell")
    tab, agent = make_tab(turn_running=broken)
    aid = _stage_and_select(tab, agent)
    dialogs = _dialogs(monkeypatch)

    tab._approve_pending_action()

    assert dialogs.count == 0 and aid in pending_actions._load_queue() and agent.ctx.history != []


def test_edit_prompt_approval_is_not_gated_by_the_turn(make_tab, monkeypatch):
    tab, agent = make_tab(turn_running=lambda: True)
    _stage_and_select(tab, agent, kind="edit_prompt")
    dialogs = _dialogs(monkeypatch)

    tab._approve_pending_action()

    assert dialogs.count == 1
    assert agent.ctx.system_prompt == "NEW PROMPT"
    assert pending_actions._load_queue() == {}


def test_tab_built_without_the_callable_keeps_the_legacy_behaviour(make_tab, monkeypatch):
    tab, agent = make_tab()                                     # exactly how ~8 existing tests construct it
    _stage_and_select(tab, agent)
    _dialogs(monkeypatch)
    tab._approve_pending_action()
    assert agent.ctx.history == [] and pending_actions._load_queue() == {}


# ── wiring: the callable really reaches the tab (static, no widget construction) ───────

def _calls_named(path, name):
    tree = ast.parse((REPO / path).read_text(encoding="utf-8"))
    return [n for n in ast.walk(tree)
            if isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", None)) == name]


def test_window_passes_its_turn_predicate_to_the_settings_panel():
    calls = _calls_named("ui/main_window.py", "SettingsPanel")
    assert len(calls) == 1
    assert "turn_running" in {kw.arg for kw in calls[0].keywords}


def test_panel_passes_the_callable_on_to_the_tools_tab():
    calls = _calls_named("ui/settings/panel.py", "ToolsTab")
    assert len(calls) == 1
    assert "turn_running" in {kw.arg for kw in calls[0].keywords}


def test_one_definition_of_main_turn_running_shared_with_the_chat_switch_guard():
    """No second busy flag: _chat_switch_admitted and the injected predicate use the same function."""
    src = (REPO / "ui/main_window.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    defs = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_main_turn_running"]
    assert len(defs) == 1
    admitted = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_chat_switch_admitted")
    assert any(isinstance(c, ast.Call) and getattr(c.func, "id", None) == "_main_turn_running"
               for c in ast.walk(admitted))
