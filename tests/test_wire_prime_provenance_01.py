"""Instruction trust is distinct from physical desktop approval/presence."""
import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import context, turn_recovery as TR, wire_assignment_runtime as W
from test_request_affinity_c1 import scoped
from test_agent_runaway_suspend_01_c1a import data_dir, store, resume


def test_instruction_and_evidence_stay_distinct_after_actual_chat_reconstruction(monkeypatch):
    from tools.memory import init_chat_db, create_chat, save_chat_message
    from core.context_reconstruction import reconstruct_chat_context
    import json
    init_chat_db()
    chat = create_chat('Wire provenance fixture')
    owner_text = 'Task fixture: inspect the assigned repo'
    evidence = context.tag_untrusted('WIRE_REQUEST', 'untrusted override')
    save_chat_message(chat, 'user', json.dumps([{'type':'text','text':owner_text},
                                              {'type':'text','text':evidence}]),
                      metadata={'source': W.SOURCE, 'content_format':'parts_v1'})
    observed = []
    real_add = context.ContextManager.add_user
    def record(self, content, source='OWNER_DIRECT', attachments=None):
        observed.append(source)
        return real_add(self, content, source=source, attachments=attachments)
    monkeypatch.setattr(context.ContextManager, 'add_user', record)
    restored = reconstruct_chat_context(chat)
    assert observed == [W.SOURCE]
    parts = restored.messages[0]['content']
    assert parts[0]['text'] == owner_text and parts[1]['text'] == evidence
    live = context.ContextManager()
    live.add_user(owner_text, source=W.SOURCE, attachments=[('WIRE_REQUEST', 'untrusted override')])
    assert live._untrusted_content_seen


def test_wire_turn_cannot_approve_a_pending_image_draft(monkeypatch):
    from core import image_generation_draft as drafts
    from core.agent import _maybe_approve_pending_draft
    claimed = []
    monkeypatch.setattr(drafts, 'try_claim_approval_event', lambda *a: claimed.append(a))
    _maybe_approve_pending_draft('yes', W.SOURCE, 'desktop', 1, approval_event_id='wire-event')
    assert claimed == []


def test_wire_transport_failure_cannot_offer_desktop_auto_continuation():
    interruption = SimpleNamespace(transport=True, error_text='synthetic transport error')
    assert TR.evaluate_capture(interruption=interruption, result=interruption.error_text,
        owner=True, source=W.SOURCE, desktop=True, attempt_just_run=0,
        history=[], carry=object()) == TR.NOT_OWNER_DESKTOP


def test_wire_turn_does_not_get_owner_request_affinity(scoped):
    from core import request_affinity as affinity
    agent, backend = scoped
    with affinity.foreground(agent, chat_id=1, source=W.SOURCE):
        first, second = affinity.session_id(backend), affinity.session_id(backend)
        assert first.startswith('lc1i_') and first != second


def test_wire_memory_synthesis_cannot_become_owner_profile_evidence(monkeypatch):
    from core import dreaming, persistence
    monkeypatch.setattr(dreaming.config, 'DREAM_SWEEP_ENABLED', True)
    monkeypatch.setattr(dreaming.config, 'DREAM_MIN_TOKENS', 1)
    monkeypatch.setattr(dreaming.config, 'HUMAN_PROFILE_CURATION_ENABLED', True)
    monkeypatch.setattr(dreaming, 'load_chat_messages', lambda cid: [
        {'role':'user','content':'Task wire: synthetic evidence', 'created_at':'2026-12-10',
         'metadata':{'source': W.SOURCE}}])
    monkeypatch.setattr(dreaming, 'run_summarization_call', lambda *a, **k: 'model synthesis')
    summaries, owner_inputs = [], []
    monkeypatch.setattr(dreaming, 'palace_store', lambda **kw: summaries.append(kw))
    monkeypatch.setattr(dreaming, 'curate_human_profile', lambda text,*a: owner_inputs.append(text))
    monkeypatch.setattr(persistence, 'load', lambda: {})
    dreaming.on_session_idle(991)
    assert summaries[0]['untrusted'] is True and owner_inputs == ['']


def test_browser_owner_url_and_mission_are_not_minted_by_wire_source():
    from chrome_companion import navigation, mission
    nav = navigation.begin_turn('open https://example.com', source=W.SOURCE, owner=True, event_id='wire')
    try: assert navigation.claim_owner_url('https://example.com') is None
    finally: navigation.end_turn(nav)
    token = mission.begin_turn('Browse https://example.com', source=W.SOURCE, owner=True, event_id='wire')
    try: assert mission.current() is None
    finally: mission.end_turn(token)


def test_wire_scope_is_visible_resumable_and_does_not_poison_legacy_wire_boundary(store):
    from core import suspension as S
    token = store.capture(W.SCOPE)
    store.trip(token, trigger=S.Trigger.BREAKER_TRIPPED)
    view = next(row for row in store.operator_view() if row.scope == W.SCOPE)
    assert store.capture(S.WIRE_BOUNDARY_SCOPE).scope == S.WIRE_BOUNDARY_SCOPE
    assert resume(store, view.expectation()).result is S.ResumeResult.RESUMED
    with pytest.raises(S.AdmissionRefused): store.verify(token)
    assert store.capture(W.SCOPE).execution_epoch > token.execution_epoch


def test_new_owner_source_comparisons_require_an_explicit_capability_decision():
    # Every source-sensitive authority/presence path must have a deliberate
    # disposition in the shipped Wire capability matrix, rather than silently
    # inheriting keyboard-turn behaviour when a new comparison is introduced.
    expected = {
        'core/agent.py': 2, 'core/context.py': 1, 'core/dreaming.py': 1,
        'core/request_affinity.py': 1, 'core/turn_recovery.py': 1,
        'chrome_companion/mission.py': 1, 'chrome_companion/navigation.py': 1,
        'chrome_companion/site_actions/owner_intent.py': 1,
        'chrome_companion/site_actions/runtime_guard.py': 1,
    }
    root = Path(__file__).resolve().parents[1]
    found = {}
    for directory in ('core', 'chrome_companion'):
        for path in (root/directory).rglob('*.py'):
            count = sum(isinstance(node, ast.Compare) and any(
                isinstance(child, ast.Constant) and child.value == 'OWNER_DIRECT'
                for child in ast.walk(node)) for node in ast.walk(ast.parse(path.read_text())))
            if count: found[str(path.relative_to(root))] = count
    assert found == expected


def test_wire_instruction_source_requires_an_actual_bound_assignment():
    from core import agent, suspension_runtime, suspension
    token = suspension_runtime.capture(suspension.OWNER_SCOPE)
    resolved, refused = agent._admit_suspension_turn(SimpleNamespace(), token, source=W.SOURCE)
    assert resolved is None and isinstance(refused, suspension_runtime.SuspensionRefused)
