"""Optional Wire host: actual Qt, published component and disposable relay."""
import ast
import importlib.util
import inspect
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import textwrap
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

if os.environ.get("LUMINA_REQUIRE_WIRE_CONSOLE") == "1":
    import PySide6
    import aivengers_wire.qt_console
else:
    pytest.importorskip("PySide6")
    pytest.importorskip("aivengers_wire.qt_console")

from PySide6.QtCore import Qt, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication, QHBoxLayout, QLabel, QMainWindow, QMessageBox, QPlainTextEdit,
    QTabWidget, QVBoxLayout, QWidget,
)
from aivengers_wire.client import WireClient
import aivengers_wire.qt_console as wire_console_module
from aivengers_wire.errors import WireError
from aivengers_wire.qt_console import WireConsoleWidget
from aivengers_wire.storage import WireStore
from core import persistence, wire_seat_gate
from ui.settings import wire_tab

pytestmark = pytest.mark.lumina_qt


def wait_for(predicate):
    end = time.monotonic() + 5
    while not predicate() and time.monotonic() < end:
        QApplication.processEvents()
        time.sleep(.005)
    assert predicate()


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def tab(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(persistence, "PREFS_PATH", str(tmp_path / "prefs.json"))
    monkeypatch.setenv("AIVENGERS_WIRE_STATE_DIR", str(tmp_path / "wire"))
    page = wire_tab.WireTab(SimpleNamespace(owner=False))
    yield page
    page.shutdown()
    page.hide()
    page.deleteLater()
    qapp.processEvents()


@pytest.fixture
def relay(tmp_path):
    store = WireStore(tmp_path / "wire")
    store.initialize()
    store.add_seat("human", role="owner")
    store.add_seat("gateway", can_forward=True)
    store.add_seat("worker")
    env = {**os.environ}
    env.pop("AIVENGERS_WIRE_SEAT", None)
    process = subprocess.Popen([sys.executable, "-m", "aivengers_wire", "--state-dir",
                                str(store.state_dir), "serve"], env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        client = WireClient(store, seat="human", owner_messages=True)
        end = time.monotonic() + 5
        while time.monotonic() < end:
            if process.poll() is not None:
                pytest.fail("Synthetic Wire relay failed: " + process.stderr.read().decode())
            try:
                client.request({"op": "ping"})
                break
            except WireError:
                time.sleep(.02)
        else:
            pytest.fail("Synthetic Wire relay did not start")
        yield store, client
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        process.stderr.close()


def connect(tab, store, *, show=False):
    tab.fields["state_dir"].setText(str(store.state_dir))
    tab.fields["seat"].setText("human")
    tab.connect_console()
    assert isinstance(tab.console, WireConsoleWidget), tab.status.text()
    assert tab.form_widget.isHidden()
    if show:
        tab.show()
        wait_for(lambda: "up to date" in tab.console.status.text() and not tab.console.busy)
    return tab.console


@pytest.mark.parametrize("name", ["bino", "alex", "my-human-seat"])
def test_chosen_human_name_posts_owner_and_reuses_credential(tab, relay, name):
    store, _ = relay
    store.add_seat(name)
    token = store.seat_dir / (name + ".token")
    before = token.read_bytes()
    tab.fields["state_dir"].setText(str(store.state_dir))
    tab.fields["seat"].setText(name)
    tab.connect_console()
    assert isinstance(tab.console, WireConsoleWidget), tab.status.text()
    owner = "human." + name
    assert tab.console.service.seat == owner
    assert tab.fields["seat"].text() == owner
    assert persistence.load()[wire_tab.PREF_CONNECTION]["seat"] == owner
    receipt = tab.console.service.post(route_key=owner, channel="human-setup", body="owner message",
                                       reply_to=None, client_id="human-setup-" + name)
    assert receipt["sender"] == receipt["transport_actor"] == owner
    assert receipt["authority"] == "owner" and receipt["owner"] is True
    assert token.read_bytes() == before
    assert WireClient(store, seat="worker", owner_messages=True).request({"op": "ping"})["seat"] == "worker"
    with store.connect() as db:
        assert db.execute("SELECT role FROM seats WHERE name='worker'").fetchone()[0] == "peer"


def test_connect_provisions_new_human_name(tab, relay):
    store, _ = relay
    tab.fields["state_dir"].setText(str(store.state_dir))
    tab.fields["seat"].setText("new-human")
    assert not (store.seat_dir / "new-human.token").exists()
    tab.connect_console()
    assert isinstance(tab.console, WireConsoleWidget), tab.status.text()
    assert (store.seat_dir / "new-human.token").exists()
    assert tab.console.service.post(route_key="new-human", channel="human-setup", body="owner",
                                    reply_to=None)["owner"] is True


def test_old_wire_component_reports_update_before_local_setup(tab, monkeypatch):
    import aivengers_wire.console_service as service_module
    monkeypatch.delattr(service_module, "HUMAN_SETUP_API_VERSION")
    store = Mock(side_effect=AssertionError("old component must not open local state"))
    monkeypatch.setattr("aivengers_wire.storage.WireStore", store)
    tab.connect_console()
    assert tab.console is None
    assert "Update the Wire component" in tab.status.text()
    assert wire_tab.INSTALL_COMMAND in tab.status.text()
    store.assert_not_called()


def test_opening_settings_neither_imports_wire_nor_connects(tmp_path):
    script = '''
import importlib.abc,sys
class Block(importlib.abc.MetaPathFinder):
 def find_spec(self,fullname,*args):
  if fullname.split('.')[0]=='aivengers_wire':
   raise AssertionError('Optional dependency imported before Connect')
sys.meta_path.insert(0,Block())
from PySide6.QtWidgets import QApplication
from ui.settings.wire_tab import WireTab
app=QApplication([])
tab=WireTab()
assert tab.console is None
tab.show();app.processEvents();tab.shutdown();tab.hide()
'''
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
           "LUMINA_DATA_DIR": str(tmp_path / "data"),
           "LUMINA_SECRETS_PATH": str(tmp_path / "secrets.json")}
    result = subprocess.run([sys.executable, "-c", script], env=env, cwd=tmp_path,
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "prefs.json").exists()


def test_human_default_does_not_inherit_agent_seat(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(persistence, "PREFS_PATH", str(tmp_path / "prefs.json"))
    monkeypatch.setenv("AIVENGERS_WIRE_SEAT", "tech")
    monkeypatch.setenv("LUMINA_WIRE_SEAT", "lumina")
    page = wire_tab.WireTab()
    assert page.fields["seat"].text() == "human"
    assert page.console is None
    page.shutdown()


def test_missing_package_has_actionable_feedback_and_no_prefs_write(tab, monkeypatch):
    def missing(*args):
        raise ModuleNotFoundError("missing", name="aivengers_wire")
    monkeypatch.setattr(wire_tab, "_load_console", missing)
    update = Mock()
    monkeypatch.setattr(persistence, "update", update)
    tab.connect_console()
    assert tab.console is None
    assert wire_tab.INSTALL_COMMAND in tab.status.text()
    update.assert_not_called()


def test_unsupported_console_api_does_not_start(tab, monkeypatch):
    monkeypatch.setattr(wire_console_module, "CONSOLE_API_VERSION", 99)
    tab.connect_console()
    assert tab.console is None
    assert "Unsupported" in tab.status.text()


@pytest.mark.parametrize("field", ["seat", "forward_seat", "forward_for"])
@pytest.mark.parametrize("value", ["../escape", "a/b"])
def test_path_shaped_seat_names_refused_before_store_or_prefs(tab, monkeypatch, field, value):
    store = Mock(side_effect=AssertionError("Store created before name validation"))
    update = Mock()
    monkeypatch.setattr("aivengers_wire.storage.WireStore", store)
    monkeypatch.setattr(persistence, "update", update)
    tab.fields[field].setText(value)
    tab.connect_console()
    assert tab.console is None
    assert "could not open" in tab.status.text()
    store.assert_not_called()
    update.assert_not_called()


def test_owner_seat_and_forwarding_use_real_shared_widget(tab, relay):
    store, client = relay
    tab.fields["forward_seat"].setText("gateway")
    tab.fields["forward_for"].setText("remote")
    persistence.update({"unrelated_setting": "preserved"})
    console = connect(tab, store, show=True)
    assert console.service.seat == "human"
    console.composer.setPlainText("Actual human instruction")
    console.send()
    wait_for(lambda: not console.busy)
    rows = client.read_messages(channel="general", after=0, limit=10)["messages"]
    assert len(rows) == 1 and rows[0]["owner"] is True
    console.routes.setCurrentIndex(1)
    console.composer.setPlainText("Remote peer text")
    console.send()
    wait_for(lambda: not console.busy)
    rows = client.read_messages(channel="general", after=0, limit=10)["messages"]
    assert rows[-1]["owner"] is False
    assert rows[-1]["sender"] == "remote" and rows[-1]["transport_actor"] == "gateway"
    prefs = persistence.load()
    assert prefs["unrelated_setting"] == "preserved"
    assert prefs[wire_tab.PREF_CONNECTION]["seat"] == "human"
    assert client.request({"op": "cursor", "channel": "general"})["last_message_id"] == 0


def test_initial_restore_gate_refuses_before_dependency_or_credentials(tab, monkeypatch):
    verdict = SimpleNamespace(allowed=False)
    monkeypatch.setattr(wire_seat_gate, "process_seat_verdict", lambda: verdict)
    monkeypatch.setattr(wire_seat_gate, "describe", lambda _: "restored copy is locked")
    loader = Mock()
    monkeypatch.setattr(wire_tab, "_load_console", loader)
    tab.connect_console()
    assert tab.console is None and "restored copy" in tab.status.text()
    loader.assert_not_called()


def test_gate_is_rechecked_before_each_rpc_and_token_read(tab, relay, monkeypatch):
    store, _ = relay
    console = connect(tab, store)
    client = console.service._client("human")
    assert client.request({"op": "ping"})["seat"] == "human"
    monkeypatch.setattr(wire_seat_gate, "process_seat_verdict", lambda: SimpleNamespace(allowed=False))
    monkeypatch.setattr(wire_seat_gate, "describe", lambda _: "restored copy is locked")
    token_reader = Mock(side_effect=AssertionError("Token read after gate refusal"))
    monkeypatch.setattr("aivengers_wire.client.load_token", token_reader)
    with pytest.raises(WireError, match="restored copy") as error:
        client.request({"op": "ping"})
    assert error.value.code is None
    token_reader.assert_not_called()


def test_gate_blocked_retry_keeps_original_unknown_send(tab, relay, monkeypatch):
    store, control_client = relay
    console = connect(tab, store)
    original = console.service.post
    def lost_response(**fields):
        original(**fields)
        raise WireError("synthetic response loss after relay commit")
    console.composer.setPlainText("One owner instruction")
    with monkeypatch.context() as patch:
        patch.setattr(console.service, "post", lost_response)
        console.send()
        wait_for(lambda: not console.busy)
    pending = json.loads(json.dumps(console.pending))
    assert pending is not None
    monkeypatch.setattr(wire_seat_gate, "process_seat_verdict", lambda: SimpleNamespace(allowed=False))
    monkeypatch.setattr(wire_seat_gate, "describe", lambda _: "restored copy is locked")
    console.retry_pending()
    wait_for(lambda: not console.busy)
    assert console.pending == pending
    assert console.composer.toPlainText() == "One owner instruction"
    rows = control_client.read_messages(channel="general", after=0, limit=10)["messages"]
    assert len(rows) == 1 and rows[0]["owner"] is True


def test_reused_channel_client_rechecks_gate_between_pages(tab, relay, monkeypatch):
    store, _ = relay
    connect(tab, store)
    assert tab.console is not None
    client = tab.console.service._client("human")
    allowed = [True]
    monkeypatch.setattr(wire_seat_gate, "process_seat_verdict", lambda: SimpleNamespace(allowed=allowed[0]))
    monkeypatch.setattr(wire_seat_gate, "describe", lambda _: "locked between pages")
    calls = []
    def first_page(self, payload):
        calls.append(payload)
        allowed[0] = False
        return {"channels": [{"channel": "general"}], "has_more": True, "next_after": "general"}
    monkeypatch.setattr(WireClient, "request", first_page)
    with pytest.raises(WireError, match="locked between pages"):
        client.list_channels(page_size=1)
    assert len(calls) == 1


def test_save_failure_is_truthful_and_does_not_remove_open_console(tab, relay, monkeypatch):
    store, _ = relay
    monkeypatch.setattr(persistence, "update", lambda mapping: False)
    connect(tab, store)
    assert isinstance(tab.console, WireConsoleWidget)
    assert "could not be saved" in tab.status.text()


def test_tab_switch_keeps_draft_and_pauses_polling(tab, relay, qapp):
    store, _ = relay
    console = connect(tab, store)
    tabs = QTabWidget()
    tabs.addTab(tab, "Wire")
    tabs.addTab(QWidget(), "Other")
    tabs.show()
    wait_for(lambda: "up to date" in console.status.text() and not console.busy)
    console.composer.setPlainText("Keep this human draft")
    tabs.setCurrentIndex(1)
    qapp.processEvents()
    assert not console.timer.isActive()
    tabs.setCurrentIndex(0)
    qapp.processEvents()
    assert console.composer.toPlainText() == "Keep this human draft"
    assert console.timer.isActive()
    tabs.hide()
    tabs.removeTab(0)
    tab.setParent(None)
    tabs.deleteLater()


def test_pending_disconnect_and_parent_close_cancel_preserve_retry(tab, relay, monkeypatch):
    store, _ = relay
    console = connect(tab, store)
    console.pending = {"kind": "post", "fields": {"client_id": "unchanged-retry"}}
    console.composer.setPlainText("pending draft")
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: QMessageBox.StandardButton.Cancel)
    assert tab.disconnect_console() is False
    assert tab.prepare_close() is False
    assert tab.console is console and not console.closed.is_set()
    assert console.pending["fields"]["client_id"] == "unchanged-retry"
    assert console.composer.toPlainText() == "pending draft"


def test_main_window_close_confirmation_precedes_shutdown(monkeypatch):
    from ui.main_window import LuminaWindow
    page = SimpleNamespace(prepare_close=Mock(return_value=False), shutdown=Mock())
    execution = SimpleNamespace(close=Mock())
    window = SimpleNamespace(settings_panel=page, _wire_prime_execution=execution)
    event = Mock()
    LuminaWindow.closeEvent(window, event)
    event.ignore.assert_called_once()
    page.shutdown.assert_not_called()
    execution.close.assert_not_called()


def make_settings_panel(monkeypatch):
    from ui.settings import panel as panel_module
    from ui.main_window import COLORS
    class OtherTab(QWidget):
        backend_connection_changed = Signal()
        backend_changed = Signal(str)
        wire_wake_toggle_changed = Signal(bool)
        wire_autonomy_toggle_changed = Signal(bool)
        wire_prime_toggle_changed = Signal(bool)
        def __init__(self, *args, **kwargs):
            super().__init__()
        def refresh_voices(self):
            pass
    for name in ("GeneralTab", "UserProfileTab", "MemoryTab", "KnowledgeTab", "SkillsTab",
                 "ToolsTab", "CommunicationsTab", "PersonasTab", "ScheduledTasksTab",
                 "AboutTab", "ComingSoonTab", "MultimodalTab"):
        monkeypatch.setattr(panel_module, name, OtherTab)
    return panel_module.SettingsPanel(SimpleNamespace(), COLORS)


def test_settings_panel_mounts_one_lazy_wire_tab_and_relays_close(qapp, monkeypatch):
    panel = make_settings_panel(monkeypatch)
    assert isinstance(panel.wire_tab, wire_tab.WireTab)
    assert panel.wire_tab.console is None
    tabs = panel.findChild(QTabWidget)
    assert sum(tabs.widget(i) is panel.wire_tab for i in range(tabs.count())) == 1
    panel.wire_tab.prepare_close = Mock(return_value=False)
    assert panel.prepare_close() is False
    panel.shutdown()
    assert panel.wire_tab._closed
    panel.hide()
    panel.deleteLater()


def test_main_window_startup_connects_settings_selection(qapp, monkeypatch):
    from ui.main_window import LuminaWindow
    panel = make_settings_panel(monkeypatch)
    handler = Mock()
    window = SimpleNamespace(settings_panel=panel, _on_settings_page_selected=handler)
    # Execute the actual UI builder's narrow signal-wiring slice, avoiding
    # unrelated agent/audio startup. The navigation harness must not supply it.
    constructor = ast.parse(textwrap.dedent(inspect.getsource(LuminaWindow.__init__)))
    assert any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
               and node.func.attr == "_build_ui" for node in ast.walk(constructor))
    builder = ast.parse(textwrap.dedent(inspect.getsource(LuminaWindow._build_ui))).body[0]
    wiring = [statement for statement in builder.body
              if any(isinstance(node, ast.Name) and node.id == "wire_view_selected"
                     for node in ast.walk(statement))]
    exec(compile(ast.Module(body=wiring, type_ignores=[]), "<startup-navigation>", "exec"),
         {"self": window})
    try:
        panel.show_wire_tab()
        panel.show_settings_tab()
        assert [call.args for call in handler.call_args_list] == [(True,), (False,)]
    finally:
        panel.shutdown()
        panel.deleteLater()


@pytest.mark.parametrize("font_family", [None, "DejaVu Sans"],
                         ids=["platform-font", "dejavu-fallback"])
def test_sidebar_wire_link_is_between_chat_and_review_and_reuses_console(qapp, font_family, relay, tmp_path, monkeypatch):
    from ui.main_window import LuminaWindow
    monkeypatch.setattr(persistence, "PREFS_PATH", str(tmp_path / "prefs.json"))
    monkeypatch.setattr("ui.main_window.list_personas", lambda: [])
    class NavigationWindow(QMainWindow):
        _build_sidebar = LuminaWindow._build_sidebar
        _sep = LuminaWindow._sep
        _section_lbl = LuminaWindow._section_lbl
        _set_avatar_placeholder = LuminaWindow._set_avatar_placeholder
        _show_panel = LuminaWindow._show_panel
        _on_settings_page_selected = LuminaWindow._on_settings_page_selected
        # Sidebar callbacks outside this navigation test are deliberately inert.
        def noop(self, *args):
            pass
        _pick_avatar = _on_persona_selected = _on_chat_selected = noop
        _new_chat = _clear_chat = _rename_chat = _delete_chat = noop
    window = NavigationWindow()
    central = QWidget()
    row = QHBoxLayout(central)
    sidebar = window._build_sidebar()
    row.addWidget(sidebar)
    body = QVBoxLayout()
    row.addLayout(body, 1)
    window.header_title = QLabel()
    window.chat_widget = QPlainTextEdit("Keep my chat draft")
    window.review_panel = QWidget()
    window.settings_panel = make_settings_panel(monkeypatch)
    if font_family:
        # Exercise wider fallback metrics without changing padding, font size,
        # window size, or the visible-tab guard below.
        tabs = window.settings_panel.tabs
        stylesheet = tabs.styleSheet()
        font_declaration = "font-family: 'JetBrains Mono', monospace;"
        assert font_declaration in stylesheet
        tabs.setStyleSheet(stylesheet.replace(
            font_declaration, f"font-family: '{font_family}';"))
    window.settings_panel.wire_view_selected.connect(window._on_settings_page_selected)
    for widget in (window.header_title, window.chat_widget, window.review_panel, window.settings_panel):
        body.addWidget(widget)
    window.setCentralWidget(central)
    window.resize(1150, 760)
    store, _ = relay
    console = connect(window.settings_panel.wire_tab, store)
    console.composer.setPlainText("Keep my Wire draft")
    window._show_panel("chat")
    window.show()
    try:
        nav_layout = window.btn_chat_nav.parentWidget().layout()
        buttons = (window.btn_chat_nav, window.btn_wire_nav, window.btn_review_nav, window.btn_settings_nav)
        assert [nav_layout.indexOf(button) for button in buttons] == sorted(nav_layout.indexOf(button) for button in buttons)
        QTest.mouseClick(window.btn_wire_nav, Qt.MouseButton.LeftButton)
        wait_for(lambda: "up to date" in console.status.text() and not console.busy)
        assert window.header_title.text() == "Wire"
        assert window.btn_wire_nav.isChecked() and not window.btn_chat_nav.isChecked()
        assert window.settings_panel.tabs.currentWidget() is window.settings_panel.wire_tab
        bar = window.settings_panel.tabs.tabBar()
        assert bar.sizeHint().width() <= bar.width(), "Default window must show every Settings tab"
        QTest.mouseClick(window.btn_chat_nav, Qt.MouseButton.LeftButton)
        assert window.chat_widget.isVisible() and not console.timer.isActive()
        assert window.chat_widget.toPlainText() == "Keep my chat draft"
        QTest.mouseClick(window.btn_wire_nav, Qt.MouseButton.LeftButton)
        assert window.settings_panel.wire_tab.console is console
        assert console.composer.toPlainText() == "Keep my Wire draft"
        assert len(window.settings_panel.findChildren(WireConsoleWidget)) == 1
        QTest.mouseClick(window.btn_settings_nav, Qt.MouseButton.LeftButton)
        assert window.btn_settings_nav.isChecked()
        assert window.settings_panel.tabs.currentWidget() is window.settings_panel.general_tab
        window.settings_panel.tabs.setCurrentWidget(window.settings_panel.comms_tab)
        window.settings_panel.show_wire_tab()
        assert window.btn_wire_nav.isChecked() and window.header_title.text() == "Wire"
        QTest.mouseClick(window.btn_settings_nav, Qt.MouseButton.LeftButton)
        assert window.settings_panel.tabs.currentWidget() is window.settings_panel.comms_tab
        assert window.btn_settings_nav.isChecked() and window.header_title.text() == "Settings"
    finally:
        window.settings_panel.shutdown()
        window.hide()
        window.deleteLater()


def test_parent_shutdown_is_nonblocking_and_discards_late_rpc(tab, relay):
    store, _ = relay
    console = connect(tab, store, show=True)
    entered, release = threading.Event(), threading.Event()
    def read(*args, **kwargs):
        entered.set()
        release.wait(3)
        return {"messages": [], "has_more": False}
    console.service.read_page = read
    console.refresh()
    wait_for(entered.is_set)
    start = time.monotonic()
    tab.shutdown()
    assert time.monotonic() - start < .2
    assert console.closed.is_set() and not console.timer.isActive()
    release.set()


def test_connection_routes_are_not_exported_in_agent_backup():
    from core import agent_backup_export as abx
    data, counts = abx._scrub_preferences_counts(json.dumps({wire_tab.PREF_CONNECTION: {
        "state_dir": "/synthetic/wire", "seat": "human", "forward_seat": "gateway", "forward_for": "remote"},
        "window_width": 1100}).encode())
    assert wire_tab.PREF_CONNECTION not in json.loads(data)
    assert json.loads(data)["window_width"] == 1100
    assert counts["destination_local"] == 1 and counts["unclassified"] == 0
