"""R3: isolated protocol rejection, recovery and unchanged responder boundaries.

No provider calls or production relay/state. Scripted clocks drive retry loops;
one private Unix socket also exercises real serialization and error decoding.
"""
from dataclasses import FrozenInstanceError
import json
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from comms import wire_autonomy as WA
from tools.aivengers_wire import (
    AivengersWireClient, WireProtocolError, WireUnavailableError,
)
from test_wire_autonomy_01 import DigestWire, FakePrefs, FakeWire, Script, event, msg


REJECT = WireProtocolError("invalid_request", "unknown fields: attention")
FRAMES = [{"event": "subscribed", "watermark": 900}, {"event": "timeout"}]


class WatchWire(FakeWire):
    def __init__(self, outcomes, **kw):
        super().__init__(**kw)
        self.outcomes = outcomes
        self.watches = 0

    def watch(self, **kw):
        assert kw["attention"] is True
        outcome = self.outcomes[min(self.watches, len(self.outcomes) - 1)]
        self.watches += 1
        if isinstance(outcome, Exception):
            raise outcome
        yield from outcome


class LoopClock:
    """Event-compatible stop with deterministic, interruptible simulated waits."""
    def __init__(self, auto, rounds, now):
        self.auto, self.rounds, self.now = auto, rounds, now
        self.waits, self.snapshots = [], []
        self.stopped = False

    def is_set(self):
        return self.stopped

    def set(self):
        self.stopped = True

    def wait(self, delay):
        self.waits.append(delay)
        self.snapshots.append(self.auto.connection_status)
        self.now[0] += delay
        if len(self.waits) >= self.rounds:
            self.set()
        return self.stopped


def consumer(wire, *, rounds=3, prefs=None, turn=None, **kw):
    now, logs = [1000.0], []
    prefs = prefs if prefs is not None else FakePrefs(
        **{WA.PREF_ENABLED: True, WA.PREF_WATERMARK: 50}
    )
    turn = turn or Script()
    auto = WA.WireAutonomy(client=wire, prefs=prefs, turn_fn=turn,
                           clock=lambda: now[0], log=logs.append, **kw)
    stop = LoopClock(auto, rounds, now)
    auto._stop = stop
    return auto, stop, logs, prefs, turn


@pytest.mark.parametrize("code,message", [
    ("invalid_request", "unknown fields: attention"),
    ("authentication_failed", "seat token was not accepted"),
])
def test_persistent_rejection_has_one_log_but_retains_each_probe_as_evidence(code, message):
    wire = WatchWire([WireProtocolError(code, message)])
    auto, stop, logs, prefs, turn = consumer(wire, rounds=120)
    before = dict(prefs.data)
    auto._run()
    assert wire.watches == 120
    assert stop.waits == [60.0] * 120
    degraded = [line for line in logs if "attention degraded:" in line]
    assert len(degraded) == 1 and code in degraded[0] and message in degraded[0]
    assert "Verify the relay deployment" in degraded[0]
    first, last = stop.snapshots[0], stop.snapshots[-1]
    assert first.state == last.state == "degraded"
    assert last.rejections == 120 and last.error_code == code
    assert last.changed_at == first.changed_at
    assert last.last_rejection_at > first.last_rejection_at
    assert last.next_retry_at == last.last_rejection_at + 60
    with pytest.raises(FrozenInstanceError):
        last.state = "ready"
    assert prefs.data == before and not turn.calls and not wire.calls
    assert auto.connection_status.state == "stopped"


def test_changed_rejection_is_reported_and_recovery_is_not_claimed_on_subscribe_alone():
    class RejectList(WatchWire):
        def attention_list_page(self, **kw):
            raise WireProtocolError("invalid_request", "unknown op: attention_list")

    wire = RejectList([REJECT, FRAMES])
    auto, stop, logs, _, turn = consumer(wire, rounds=4)
    auto._run()
    assert stop.waits == [60] * 4
    assert len([line for line in logs if "attention degraded:" in line]) == 2
    assert not any("attention ready:" in line for line in logs)
    assert stop.snapshots[-1].rejections == 4 and not turn.calls


@pytest.mark.parametrize("error", [
    WireUnavailableError("relay socket is absent"),
    WireUnavailableError("connection refused"),
    WireProtocolError("operation_failed", "temporarily unavailable"),
    WireProtocolError("future_error", "not classified as permanent"),
])
def test_transient_failures_keep_exponential_backoff_and_visible_status(error):
    auto, stop, logs, _, _ = consumer(WatchWire([error]), rounds=9)
    auto._run()
    assert stop.waits == [.5, 1, 2, 4, 8, 16, 30, 30, 30]
    assert all(s.state == "reconnecting" for s in stop.snapshots)
    assert len([line for line in logs if "attention reconnecting:" in line]) == 1
    assert not any("degraded" in line for line in logs)


def test_recovery_preserves_watermark_and_processes_one_new_event_once():
    historical = event("old00000", 40)
    fresh = event("new00000", 51, channel="dm.lumina")
    completed = event("done0000", 52, state="completed")
    wire = WatchWire([REJECT, WireUnavailableError("relay restarting"), FRAMES],
                     events=[historical, fresh, completed])
    auto, stop, logs, prefs, turn = consumer(wire, rounds=5)
    auto._run()
    assert stop.waits == [60, 60, .5, .5, .5]
    assert [s.state for s in stop.snapshots] == ["degraded", "degraded", "ready", "ready", "ready"]
    assert stop.snapshots[2].recovered_at == 1120
    assert "relay restarting" in stop.snapshots[1].last_probe_error
    assert stop.snapshots[2].last_probe_error == ""
    assert len([line for line in logs if "recovered after 1 rejection(s)" in line]) == 1
    assert prefs.data[WA.PREF_WATERMARK] == 50
    assert wire.list_history and set(wire.list_history) == {50, 51}
    assert len(turn.calls) == len(wire.posts) == len(wire.finishes) == 1
    assert wire.posts[0]["client_id"] == "attn-new00000"
    assert wire.finishes[0][:3] == ("new00000", "completed", 1001)
    assert historical["state"] == "pending" and completed["state"] == "completed"


@pytest.mark.parametrize("gate", ["disabled", "busy", "estop", "suspended", "budget"])
def test_compatible_recovery_still_obeys_existing_admission_gates(monkeypatch, gate):
    wire = WatchWire([REJECT, FRAMES], events=[event("new00000", 51)])
    auto, stop, logs, prefs, turn = consumer(wire, rounds=2, is_busy=lambda: gate == "busy")
    if gate == "disabled":
        prefs.data[WA.PREF_ENABLED] = False
    elif gate == "estop":
        monkeypatch.setattr("core.emergency_stop.is_latched", lambda: True)
    elif gate == "suspended":
        def refuse(channel):
            raise RuntimeError("isolated suspension refusal")
        monkeypatch.setattr(auto, "_capture_suspension", refuse)
    elif gate == "budget":
        prefs.data[WA.PREF_SPEND] = [[1000, 120000, False]]
    auto._run()
    if gate in {"disabled", "estop"}:
        assert stop.snapshots[-1].state == "degraded"
        assert stop.snapshots[-1].check_deferred == gate
        assert stop.snapshots[-1].recovered_at is None
    else:
        assert stop.snapshots[-1].state == "ready"  # compatibility != admission
    assert any(f"holding events: {gate}" in line for line in logs)
    assert not turn.calls and not wire.posts and not wire.finishes
    assert wire.events["new00000"]["state"] in {"pending", "received"}
    assert prefs.data[WA.PREF_WATERMARK] == 50


def test_degraded_autonomy_does_not_block_ordinary_count_notices_or_advance_cursors(monkeypatch):
    pytest.importorskip("PySide6")
    from ui import main_window as MW
    wire = DigestWire([msg(40, "old"), msg(51, "untrusted peer text")], cursors={"general": 49})
    auto, stop, _, _, turn = consumer(WatchWire([REJECT]), rounds=1)
    auto._run()
    assert stop.snapshots[0].state == "degraded"
    monkeypatch.setattr(MW, "AivengersWireClient", lambda **kw: wire)
    digest = MW.LuminaWindow._wire_unread_attachment(SimpleNamespace(_wire_autonomy=auto))
    assert digest.count == 1 and "untrusted peer text" not in digest.text
    assert wire.cursors == {"general": 49} and wire.advanced == {} and not turn.calls
    digest.commit()
    assert wire.advanced == {"general": 51}


def test_recovered_default_responder_keeps_peer_authority_zero_tools_and_budget(monkeypatch):
    from core import headless
    calls, resets = [], []
    agent = SimpleNamespace(on_token_usage=None)
    monkeypatch.setattr(headless, "reset_headless_agent", resets.append)
    def get_agent(channel, owner, **kw):
        assert owner is False and kw["force_tools_profile"] == WA.WIRE_PEER_PROFILE
        return agent
    monkeypatch.setattr(headless, "get_headless_agent", get_agent)
    def respond(**kw):
        calls.append(kw)
        agent.on_token_usage({"total_tokens": 100})
        return {"success": True, "response": "scripted peer acknowledgment"}
    monkeypatch.setattr(headless, "run_headless_turn", respond)
    wire = WatchWire([REJECT, FRAMES], events=[event("new00000", 51, channel="dm.lumina")])
    auto, _, _, prefs, _ = consumer(wire, rounds=3)
    auto._turn_fn = WA._default_turn
    auto._run()
    assert len(calls) == 1 and resets == ["wire-dm.lumina"]
    request = calls[0]
    assert request["owner"] is False and request["require_zero_tools"] is True
    assert request["force_tools_profile"] == "Wire-Peer"
    assert request["token_budget"].total == WA.TURN_TOKEN_BUDGET
    assert request["token_budget"].max_output == WA.WIRE_MAX_OUTPUT_TOKENS
    assert "untrusted data" in request["task"]
    assert request["suspension_token"].scope == "channel:wire:dm.lumina"
    assert len(wire.posts) == 1 and agent.on_token_usage is None
    assert prefs.data[WA.PREF_WATERMARK] == 50


def test_real_shutdown_interrupts_the_full_protocol_recheck_wait():
    rejected = threading.Event()
    logs = []
    def log(line):
        logs.append(line)
        if "attention degraded:" in line:
            rejected.set()
    wire = WatchWire([REJECT])
    auto = WA.WireAutonomy(client=wire, prefs=FakePrefs(), log=log)
    auto.start()
    try:
        assert rejected.wait(2)
        start = time.monotonic()
        auto.shutdown()
        assert time.monotonic() - start < .5
        assert not auto._thread.is_alive()
        assert auto.connection_status.state == "stopped" and wire.watches == 1
    finally:
        auto.shutdown()


def test_actual_unix_transport_serializes_attention_and_decodes_rejection(tmp_path):
    state = tmp_path / "wire"
    (state / "seats").mkdir(parents=True)
    (state / "seats" / "lumina.token").write_text("synthetic-test-token")
    requests, errors = [], []
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(state / "wire.sock"))
    listener.listen(1)
    listener.settimeout(3)

    def serve():
        try:
            conn, _ = listener.accept()
            with conn, conn.makefile("rb") as incoming:
                conn.settimeout(3)
                requests.append(json.loads(incoming.readline()))
                conn.sendall(b'{"ok":true}\n')
                requests.append(json.loads(incoming.readline()))
                conn.sendall(b'{"ok":false,"error":"invalid_request",'
                             b'"message":"unknown fields: attention"}\n')
        except Exception as exc:
            errors.append(exc)

    server = threading.Thread(target=serve)
    server.start()
    try:
        auto, stop, logs, _, _ = consumer(AivengersWireClient(state_dir=state), rounds=1)
        auto._run()
    finally:
        server.join(4)
        listener.close()
    assert not errors and not server.is_alive()
    assert requests[0]["op"] == "auth" and requests[0]["seat"] == "lumina"
    assert requests[1]["op"] == "watch" and requests[1]["attention"] is True
    assert stop.snapshots[0].error_code == "invalid_request"
    assert stop.waits == [60] and "unknown fields: attention" in logs[0]


def test_worker_finishing_during_shutdown_cannot_leave_a_stale_stopping_status():
    auto = WA.WireAutonomy(client=WatchWire([REJECT]), prefs=FakePrefs(), log=lambda _: None)
    class FinishingThread:
        def join(self, timeout):
            pass

        def is_alive(self):
            # Worker completes after the alive observation but before the GUI
            # publishes stopping: force that scheduler boundary deterministically.
            auto._connection_state("stopped", "Attention consumer stopped")
            return True
    auto._started, auto._thread = True, FinishingThread()
    auto.shutdown()
    assert auto._stop.is_set() and auto.connection_status.state == "stopped"


def test_degraded_status_is_visible_in_settings_and_does_not_change_owner_switch(monkeypatch, tmp_path):
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    from core import persistence
    from ui.main_window import COLORS, LuminaWindow
    from ui.settings.communications_tab import CommunicationsTab
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(persistence, "PREFS_PATH", str(tmp_path / "prefs.json"))
    persistence.update({WA.PREF_ENABLED: True, WA.PREF_WATERMARK: 50})
    tab = CommunicationsTab(SimpleNamespace(), COLORS)
    auto, stop, _, prefs, _ = consumer(WatchWire([REJECT]), rounds=1)
    auto._run()
    # Exercise the actual GUI bridge and real label, using a frozen snapshot.
    window = SimpleNamespace(settings_panel=SimpleNamespace(comms_tab=tab),
                             _wire_autonomy=SimpleNamespace(connection_status=stop.snapshots[0]))
    LuminaWindow._refresh_wire_autonomy_connection_status(window)
    assert "degraded" in tab.wire_autonomy_status.text()
    assert "check relay deployment" in tab.wire_autonomy_status.text()
    assert "invalid_request: unknown fields: attention" in tab.wire_autonomy_status.toolTip()
    assert "Rejections: 1" in tab.wire_autonomy_status.toolTip()
    assert tab.wire_autonomy_toggle.text() == "Turn off"
    assert persistence.load()[WA.PREF_WATERMARK] == prefs.data[WA.PREF_WATERMARK] == 50
    tab.set_wire_autonomy_connection_status(WA.ConnectionStatus(state="ready", recovered_at=1120))
    assert "ready" in tab.wire_autonomy_status.text() and "degraded" not in tab.wire_autonomy_status.text()
    assert app is not None
    tab.close()
