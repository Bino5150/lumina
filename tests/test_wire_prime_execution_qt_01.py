"""Actual Qt Prime worker + real local transcript, no provider or live relay."""
import json
import os
import time
import threading
from types import SimpleNamespace
from pathlib import Path

import pytest
pytest.importorskip('PySide6')
from PySide6.QtWidgets import QWidget, QPlainTextEdit, QLabel, QApplication

from core.context import ContextManager
from core import suspension_runtime as runtime, suspension as S
from tools.registry import ToolRegistry
from tools.memory import init_chat_db, create_chat, load_chat_messages
from ui.main_window import LuminaWindow, StreamSignals, COLORS
from ui.wire_prime_execution import PrimeExecutionController
from ui.wire_prime_panel import WirePrimePanel
from comms.wire_prime_execution_store import PrimeExecutionStore
from comms.wire_prime_execution import PrimeExecution
from test_wire_prime_dispatch_01 import Wire, enqueue, report

pytestmark = pytest.mark.lumina_qt


def wait_for(predicate):
    end = time.monotonic() + 8
    while not predicate() and time.monotonic() < end:
        QApplication.processEvents()
        time.sleep(.005)
    assert predicate()


class Bubble:
    def finalize(self): pass


class Chat:
    def __init__(self):
        self.input = QPlainTextEdit('Keep my MPC question')
        self.notes = []
        self.running = False
    def add_operator_message(self, text): self.notes.append(text)
    def add_user_message(self, text, **kwargs): pass
    def set_turn_running(self, value): self.running = value
    def create_live_bubble(self, **kwargs): return Bubble()
    def clear_messages(self): pass
    def scroll_to_bottom_now(self): pass


class Window(QWidget):
    _load_chat = LuminaWindow._load_chat
    _on_finished = LuminaWindow._on_finished
    def __init__(self):
        super().__init__()
        self.agent = SimpleNamespace(ctx=ContextManager())
        self.chat_widget = Chat()
        self.worker = None
        self._current_chat_id = create_chat('MPC campaign')
        self._prefs = {}
        self._live_bubble = None
        self._wire_unread_pending = None
        self._context_generation = SimpleNamespace(bump=lambda: None)
        self._site_action_dialog = None
        self._pending_images = [('untouched', 'image')]
        self._pending_audio = object()
        self._pending_text_attachments = [('MPC evidence', 'keep this too')]
        self.status_lbl = QLabel()
        self.signals = StreamSignals()
        self.signals.finished.connect(self._on_finished)
    def _chat_switch_admitted(self): return True
    def _refresh_chat_list(self): pass
    def _refresh_operator_telemetry(self, **kwargs): pass


def test_actual_prime_worker_uses_tools_and_preserves_draft_media_and_chat(tmp_path, monkeypatch):
    init_chat_db()
    w = Window()
    previous = w._current_chat_id
    audio, images, files = w._pending_audio, w._pending_images, w._pending_text_attachments
    store, wire = PrimeExecutionStore(tmp_path/'intake.db'), Wire(tmp_path/'wire')
    enqueue(store, wire)
    controller = PrimeExecutionController(w, store)
    controller.engine = PrimeExecution(store, wire, enabled=lambda: True,
        session_id=lambda: 'prime-session', artifact_dir=tmp_path/'reports')
    monkeypatch.setattr(controller, 'enabled', lambda: True)
    w._wire_prime_execution = controller
    observed, tools = [], []
    entered, release = threading.Event(), threading.Event()
    registry = ToolRegistry()
    registry.register('synthetic_inspect', lambda: tools.append('ran') or 'inspection evidence', 'fixture', {})
    def chat(text, **kwargs):
        observed.append((text, kwargs))
        entered.set()
        assert release.wait(5)
        token = kwargs['suspension_token']
        with runtime.carrying(token):
            provider = runtime.admit(S.LeaseKind.PROVIDER, 'synthetic provider admission')
            provider.release()
            assert registry.call('synthetic_inspect', {}) == 'inspection evidence'
        w.agent._turn_outcome = None
        w.agent._turn_failure_class = None
        return report()
    w.agent.chat = chat
    execution = controller.engine.tick(idle=True)
    controller._launch(execution)
    wait_for(entered.is_set)
    w.chat_widget.input.setPlainText('Owner edited the draft while Prime worked')
    files.append(('new owner attachment', 'also untouched'))
    release.set()
    wait_for(lambda: controller.active is None)
    wait_for(lambda: execution.row['phase'] == 'reporting')
    controller.engine.tick(idle=True)
    assert execution.row['phase'] == 'finished' and tools == ['ran']
    assert observed[0][1]['source'] == 'WIRE_OWNER_ASSIGNMENT'
    assert observed[0][1]['attachments'] and 'delete everything' not in observed[0][0]
    assert w._current_chat_id == previous
    assert w.chat_widget.input.toPlainText() == 'Owner edited the draft while Prime worked'
    assert w._pending_audio is audio and w._pending_images is images and w._pending_text_attachments is files
    rows = load_chat_messages(execution.row['details']['chat_id'])
    metadata = rows[0]['metadata']
    if isinstance(metadata, str): metadata = json.loads(metadata)
    assert metadata['source'] == 'WIRE_OWNER_ASSIGNMENT'
    assert metadata['wire_assignment']['attempt_id'] == execution.attempt_id
    assert w.agent._wire_execution_token is None
    controller.close(); w.close(); w.deleteLater()


def test_prime_policy_is_opt_in_and_one_action_starts_existing_wake_listener(tmp_path, monkeypatch):
    from core import persistence
    from ui.settings.communications_tab import CommunicationsTab
    prefs = {}
    monkeypatch.setattr(persistence, 'load', lambda: dict(prefs))
    monkeypatch.setattr(persistence, 'update', lambda changes: prefs.update(changes))
    tab = CommunicationsTab(SimpleNamespace(), COLORS)
    monkeypatch.setattr(tab, '_wire_seat_refused', lambda *args: False)
    assert 'off' in tab.wire_prime_status.text()
    changes, wakes = [], []
    tab.wire_prime_toggle_changed.connect(changes.append)
    tab.wire_wake_toggle_changed.connect(wakes.append)
    tab.wire_prime_toggle.click()
    assert prefs['wire_prime_execution'] is True and prefs['wire_wake_listener'] is True
    assert changes == wakes == [True]
    tab.wire_prime_toggle.click()
    assert prefs['wire_prime_execution'] is False and changes == [True, False]
    assert wakes == [True], 'turning off execution does not stop passive inbox notifications'
    tab.close(); tab.deleteLater()


def test_live_listener_session_prerequisite_is_visible_to_controller(tmp_path):
    w = QWidget()
    w.chat_widget = Chat()
    w._wire_listener = SimpleNamespace(is_running=True, session_id='current-gui')
    controller = PrimeExecutionController(w, PrimeExecutionStore(tmp_path/'intake.db'))
    assert controller.session_id() == 'current-gui'
    w._wire_listener.is_running = False
    assert controller.session_id() is None
    controller.close(); w.close(); w.deleteLater()


def test_panel_shows_actionable_missing_grant_and_durable_execution_result(tmp_path):
    store, wire = PrimeExecutionStore(tmp_path/'intake.db'), Wire(tmp_path/'wire')
    item = enqueue(store, wire, peer=True)
    store.diagnose(item['intake_id'], 'needs_bino', 'Issue an owner task addressed to Lumina.')
    panel = WirePrimePanel(store, COLORS)
    panel.refresh()
    assert any('Needs Bino:' in label.text() for label in panel.findChildren(QLabel))
    enqueue(store, wire, aid='owner-result')
    engine = PrimeExecution(store, wire, enabled=lambda: True, session_id=lambda: 'prime-session',
                            artifact_dir=tmp_path/'reports')
    execution = engine.tick(idle=True)
    engine.started(execution, chat_id=42)
    engine.root_finished(execution, report())
    engine.tick(idle=True)
    panel.refresh()
    assert any('Prime execution · finished' in label.text() for label in panel.findChildren(QLabel))
    assert 'awaiting review' not in panel.summary.text()
    assert any('Canonical owner task instruction:' in widget.toPlainText()
               for widget in panel.findChildren(QPlainTextEdit))
    panel.show(); panel.resize(1100, 350); panel.toggle.click(); QApplication.processEvents()
    panel.detail.verticalScrollBar().setValue(panel.detail.verticalScrollBar().maximum())
    if os.environ.get('WIRE_PRIME_OWNER_SHOT'):
        target = Path(os.environ['WIRE_PRIME_OWNER_SHOT'])
        assert panel.grab().save(str(target.with_stem(target.stem + '-execution')))
    panel.close(); panel.deleteLater()
    engine.close()


def test_legacy_release_cannot_assert_no_execution_for_a_prime_owned_task(tmp_path):
    from ui.wire_panel import WireWakePanel
    from test_wire_wake_adapter_01 import _wake_record
    store, wire = PrimeExecutionStore(tmp_path/'intake.db'), Wire(tmp_path/'wire')
    enqueue(store, wire)
    w = QWidget()
    w.chat_widget = Chat()
    w.wire_panel = WireWakePanel(COLORS)
    released = []
    w._wire_listener = SimpleNamespace(release_task=lambda *args: released.append(args))
    controller = PrimeExecutionController(w, store)
    controller.engine = PrimeExecution(store, wire, enabled=lambda: True, session_id=lambda: 'prime-session',
                                        artifact_dir=tmp_path/'reports')
    w._wire_prime_execution = controller
    execution = controller.engine.tick(idle=True)
    controller.engine.started(execution, chat_id=42)
    panel = w.wire_panel
    panel.set_session({'session_id':'prime-session'})
    panel.apply_wake_event({'source':'live', 'wake':_wake_record('owned', task_ref='wire-task',
                           state='claimed', claimed_by_session='prime-session')})
    controller.protect_execution_rows(store.execution_list())
    assert not panel._rows['owned']._release_btn.isEnabled()
    assert 'Prime tracks' in panel._rows['owned']._release_btn.toolTip()
    # Recheck at the handler too, including stale rows or an already-open dialog.
    LuminaWindow._release_wire_coordination_task(w, 'owned', 'wire-task')
    assert released == [] and 'inaccurate' in w.chat_widget.notes[-1]
    LuminaWindow._release_wire_coordination_task(w, 'manual', 'ordinary-coordination-task')
    assert released == [('manual', 'ordinary-coordination-task')]
    controller.close(); w.close(); w.deleteLater()


from test_wire_autonomy_01 import Relay, needs_relay, WIRE_SRC


@needs_relay
@pytest.mark.skipif(WIRE_SRC is None or not (WIRE_SRC / 'aivengers_wire' / 'owner.py').exists(),
                    reason='requires schema-2 owner-capable Wire fixture')
def test_issued_owner_task_reaches_actual_gui_worker_with_conversations_off(tmp_path, monkeypatch):
    from comms.wire_wake_listener import WireWakeListener
    from tools.aivengers_wire import AivengersWireClient
    init_chat_db()
    relay = Relay().start()
    listener = controller = w = None
    try:
        assert relay.wire('seat', 'add', 'bino', '--role', 'owner').returncode == 0
        client = AivengersWireClient(state_dir=relay.state)
        listener = WireWakeListener(client=client, watch_timeout_ms=200)
        listener.start()
        wait_for(lambda: listener.session_id is not None)
        issued = relay.wire('--json', 'task', 'issue', 'project: actual worker', '--seat', 'bino',
            '--channel', 'project.owner', '--title', 'Inspect: fixture',
            '--body', 'Run the synthetic inspection.', '--assigned-to', 'lumina')
        assert issued.returncode == 0, issued.stderr
        source = json.loads(issued.stdout)['message']
        w = Window()
        w._wire_listener = listener
        store = PrimeExecutionStore(tmp_path/'intake.db')
        controller = PrimeExecutionController(w, store)
        controller.engine = PrimeExecution(store, client, enabled=lambda: True,
            session_id=controller.session_id, artifact_dir=tmp_path/'reports')
        monkeypatch.setattr(controller, 'enabled', lambda: True)
        w._wire_prime_execution = controller
        calls = []
        registry = ToolRegistry()
        registry.register('synthetic_inspect', lambda: calls.append('tool ran') or 'evidence', 'fixture', {})
        def chat(text, **kwargs):
            with runtime.carrying(kwargs['suspension_token']):
                lease = runtime.admit(S.LeaseKind.PROVIDER, 'synthetic provider')
                lease.release()
                assert registry.call('synthetic_inspect', {}) == 'evidence'
            w.agent._turn_outcome = w.agent._turn_failure_class = None
            return report()
        w.agent.chat = chat
        # No conversation consumer, manual enqueue, owner-route callback or
        # manually offered Wake: issuance is the only input to the real path.
        controller.tick()
        wait_for(lambda: calls == ['tool ran'])
        wait_for(lambda: controller.active is None and not controller._io_busy)
        wait_for(lambda: any(row.row['phase'] == 'reporting' for row in controller.engine._attempts.values()))
        controller.tick()
        wait_for(lambda: client.task_get('project: actual worker')['state'] == 'completed')
        wait_for(lambda: not controller._io_busy)
        item = store.snapshot()[0][0]
        execution, = store.execution_list()
        assert execution['intake_id'] == item['intake_id']
        posted = client.message_by_id(execution['details']['response_message_id'])
        assert posted['channel'] == 'project.owner' and posted['reply_to'] == source['id']
        assert calls == ['tool ran']
    finally:
        if controller is not None: controller.close()
        if w is not None: w.close(); w.deleteLater()
        if listener is not None: listener.shutdown()
        relay.stop()
