"""R3 R1 review regressions: positive protocol evidence, never gated recovery.

Controlled clocks/fake prefs/isolated clients only. No paid backend or live board.
"""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from comms import wire_autonomy as WA
from tools.aivengers_wire import WireProtocolError, WireUnavailableError
from test_wire_autonomy_01 import event
from test_wire_autonomy_resilience_r3 import REJECT, WatchWire, consumer

ONE_FRAME = [{"event": "timeout"}]
LIST_REJECT = WireProtocolError("invalid_request", "unknown op: attention_list")


class ListWire(WatchWire):
    def __init__(self, **kw):
        super().__init__([ONE_FRAME], **kw)
        self.list_calls = 0
        self.failure = LIST_REJECT

    def attention_list_page(self, **kw):
        self.list_calls += 1
        if self.failure is not None:
            raise self.failure
        return super().attention_list_page(**kw)


def between_waits(stop, action):
    original = stop.wait
    def wait(delay):
        result = original(delay)
        action(len(stop.waits))
        return result
    stop.wait = wait


@pytest.mark.parametrize("gate", ["estop", "estop_unreadable", "disabled", "no_watermark", "rate_limited"])
def test_gated_attempts_never_erase_an_unverified_incompatibility(monkeypatch, gate):
    wire = ListWire()
    auto, stop, logs, prefs, turn = consumer(wire, rounds=5)
    def hold(index):
        if index != 1:
            return
        if gate == "estop":
            monkeypatch.setattr("core.emergency_stop.is_latched", lambda: True)
        elif gate == "estop_unreadable":
            def unreadable():
                raise OSError("isolated stop state unreadable")
            monkeypatch.setattr("core.emergency_stop.is_latched", unreadable)
        elif gate == "disabled":
            prefs.data[WA.PREF_ENABLED] = False
        elif gate == "no_watermark":
            prefs.data[WA.PREF_WATERMARK] = None
        else:
            auto._retry_at = float("inf")
    between_waits(stop, hold)
    auto._run()
    assert wire.list_calls == 1
    assert [s.state for s in stop.snapshots] == ["degraded"] * 5
    assert [s.rejections for s in stop.snapshots] == [1] * 5
    assert all(s.recovered_at is None for s in stop.snapshots)
    assert [s.check_deferred for s in stop.snapshots] == [None] + [gate] * 4
    assert stop.waits == [60] * 5
    assert len([line for line in logs if "attention degraded:" in line]) == 1
    assert not any("recovered after" in line or "attention ready:" in line for line in logs)
    assert not turn.calls and not wire.posts


def test_gate_release_preserves_episode_until_actual_compatible_exchange(monkeypatch):
    latched = [False]
    monkeypatch.setattr("core.emergency_stop.is_latched", lambda: latched[0])
    wire = ListWire()
    auto, stop, logs, prefs, _ = consumer(wire, rounds=6)
    def change(index):
        if index == 1:
            latched[0] = True
        if index == 3:
            latched[0] = False
        if index == 5:
            wire.failure = None
    between_waits(stop, change)
    auto._run()
    assert [s.state for s in stop.snapshots] == ["degraded"] * 5 + ["ready"]
    assert [s.rejections for s in stop.snapshots] == [1, 1, 1, 2, 3, 3]
    assert wire.list_calls == 4
    assert all(s.recovered_at is None for s in stop.snapshots[:5])
    assert stop.snapshots[-1].recovered_at == 1300
    assert stop.snapshots[-1].check_deferred is None
    assert len([l for l in logs if "recovered after 3 rejection(s)" in l]) == 1
    assert len([l for l in logs if "attention degraded:" in l]) == 1
    assert prefs.data[WA.PREF_WATERMARK] == 50


def test_a_previous_success_is_not_evidence_for_a_later_gated_drain(monkeypatch):
    wire = ListWire()
    wire.failure = None
    auto, stop, logs, _, _ = consumer(wire, rounds=3)
    def change(index):
        if index == 1:
            wire.failure = LIST_REJECT
        if index == 2:
            monkeypatch.setattr("core.emergency_stop.is_latched", lambda: True)
    between_waits(stop, change)
    auto._run()
    assert [s.state for s in stop.snapshots] == ["ready", "degraded", "degraded"]
    assert wire.list_calls == 2 and stop.snapshots[-1].rejections == 1
    assert stop.snapshots[-1].recovered_at is None
    assert not any("recovered after" in line for line in logs)


@pytest.mark.parametrize("gate", ["busy", "budget", "suspended"])
def test_verified_compatibility_recovers_without_admitting_a_turn(monkeypatch, gate):
    wire = ListWire(events=[event("fresh000", 51)])
    auto, stop, logs, prefs, turn = consumer(wire, rounds=2, is_busy=lambda: gate == "busy")
    if gate == "budget":
        prefs.data[WA.PREF_SPEND] = [[1000, 120000, False]]
    if gate == "suspended":
        def refuse(channel):
            raise RuntimeError("isolated suspension")
        monkeypatch.setattr(auto, "_capture_suspension", refuse)
    between_waits(stop, lambda _: setattr(wire, "failure", None))
    auto._run()
    assert [s.state for s in stop.snapshots] == ["degraded", "ready"]
    assert stop.snapshots[-1].recovered_at is not None
    assert any("recovered after 1 rejection(s)" in l for l in logs)
    assert not turn.calls and not wire.posts and not wire.finishes
    assert prefs.data[WA.PREF_WATERMARK] == 50


def test_shutdown_while_check_returns_does_not_publish_recovery():
    wire = ListWire()
    auto, stop, logs, _, _ = consumer(wire, rounds=3)
    original = wire.attention_list_page
    def listing(**kw):
        if wire.list_calls:
            stop.set()
            return {"attention": [], "has_more": False, "next_after": None}
        return original(**kw)
    wire.attention_list_page = listing
    auto._run()
    assert auto.connection_status.state == "stopped"
    assert auto.connection_status.recovered_at is None
    assert not any("recovered after" in l for l in logs)


def test_transient_drain_errors_back_off_and_reset_only_after_positive_check():
    wire = ListWire()
    wire.failure = WireProtocolError("operation_failed", "database is locked")
    auto, stop, logs, _, _ = consumer(wire, rounds=9)
    def change(index):
        if index == 6:
            wire.failure = None
        if index == 7:
            wire.failure = WireUnavailableError("relay interrupted")
    between_waits(stop, change)
    auto._run()
    assert stop.waits == [.5, 1, 2, 4, 8, 16, .5, .5, 1]
    assert [s.state for s in stop.snapshots[:6]] == ["reconnecting"] * 6
    assert stop.snapshots[6].state == "ready"
    assert len([l for l in logs if "database is locked" in l]) == 1


def test_skipped_check_does_not_reset_transport_backoff(monkeypatch):
    wire = ListWire()
    wire.failure = WireUnavailableError("missing")
    latched = [False]
    monkeypatch.setattr("core.emergency_stop.is_latched", lambda: latched[0])
    auto, stop, _, _, _ = consumer(wire, rounds=4)
    def change(index):
        latched[0] = index == 2
    between_waits(stop, change)
    auto._run()
    assert stop.waits == [.5, 1, 2, 2]
    assert wire.list_calls == 3
    assert stop.snapshots[2].check_deferred == "estop"


def test_unexpected_drain_failure_is_visible_and_logged_once_until_restored():
    wire = ListWire()
    wire.failure = None
    auto, stop, logs, prefs, turn = consumer(wire, rounds=6)
    remaining = auto._ledger.remaining
    def unreadable():
        raise OSError("spend ledger unreadable")
    auto._ledger.remaining = unreadable
    def change(index):
        if index == 1:
            wire.events["fresh000"] = event("fresh000", 51)
        if index == 4:
            auto._ledger.remaining = remaining
    between_waits(stop, change)
    auto._run()
    assert [s.state for s in stop.snapshots] == ["ready"] + ["reconnecting"] * 3 + ["ready"] * 2
    assert len([l for l in logs if "unexpected OSError" in l]) == 1
    assert "OSError" in stop.snapshots[2].last_probe_error
    assert len(turn.calls) == len(wire.posts) == 1
    assert prefs.data[WA.PREF_WATERMARK] == 50


def test_alternating_failures_and_prolonged_degradation_recover_once():
    rejects = 1440
    outcomes = [item for _ in range(rejects) for item in (REJECT, WireUnavailableError("relay restarting"))]
    outcomes += [ONE_FRAME, ONE_FRAME]
    wire = WatchWire(outcomes, events=[event("fresh000", 51)])
    auto, stop, logs, prefs, turn = consumer(wire, rounds=len(outcomes))
    auto._run()
    assert stop.waits[:2 * rejects] == [60] * (2 * rejects)
    assert stop.snapshots[2 * rejects - 1].rejections == rejects
    assert stop.snapshots[2 * rejects - 1].state == "degraded"
    assert "relay restarting" in stop.snapshots[2 * rejects - 1].last_probe_error
    assert stop.snapshots[-1].state == "ready"
    assert len([l for l in logs if "attention degraded:" in l]) == 1
    assert len([l for l in logs if "recovered after" in l]) == 1
    assert len(logs) <= 6 and len(turn.calls) == len(wire.posts) == len(wire.finishes) == 1
    assert prefs.data[WA.PREF_WATERMARK] == 50


def test_unchanged_gui_polling_does_not_scan_or_reset_tooltip(monkeypatch, tmp_path):
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    from core import persistence, wire_seat_gate
    from ui.main_window import COLORS, LuminaWindow
    from ui.settings.communications_tab import CommunicationsTab
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(persistence, "PREFS_PATH", str(tmp_path / "prefs.json"))
    persistence.update({WA.PREF_ENABLED: False})
    tab = CommunicationsTab(SimpleNamespace(), COLORS)
    scans, refreshes = [], []
    actual = wire_seat_gate.process_seat_verdict
    monkeypatch.setattr(wire_seat_gate, "process_seat_verdict", lambda: scans.append(1) or actual())
    refresh = tab._refresh_wire_autonomy_status
    monkeypatch.setattr(tab, "_refresh_wire_autonomy_status", lambda: refreshes.append(1) or refresh())
    window = SimpleNamespace(settings_panel=SimpleNamespace(comms_tab=tab), _wire_autonomy=None)
    for _ in range(10):
        LuminaWindow._refresh_wire_autonomy_connection_status(window)
    assert not scans and not refreshes
    tab._prefs[WA.PREF_ENABLED] = True
    status = WA.ConnectionStatus(state="degraded", detail="unknown attention", check_deferred="estop")
    window._wire_autonomy = SimpleNamespace(connection_status=status)
    LuminaWindow._refresh_wire_autonomy_connection_status(window)
    assert "degraded" in tab.wire_autonomy_status.text() and "estop" in tab.wire_autonomy_status.toolTip()
    saved = tab.wire_autonomy_status.toolTip()
    for _ in range(10):
        window._wire_autonomy.connection_status = replace(status)
        LuminaWindow._refresh_wire_autonomy_connection_status(window)
    assert not scans and len(refreshes) == 1 and tab.wire_autonomy_status.toolTip() == saved
    window._wire_autonomy.connection_status = replace(status, state="ready", check_deferred=None)
    LuminaWindow._refresh_wire_autonomy_connection_status(window)
    assert len(refreshes) == 2 and "ready" in tab.wire_autonomy_status.text()
    assert app is not None
    tab.close()
