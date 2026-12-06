"""Closure telemetry: fixed private observations, never prompt/control inputs."""
from collections import defaultdict
import copy
import importlib.util
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from core import context_measurement as c0
from core import dispatch_ledger, flight_recorder, palace_measurement as pm
from core import support_diagnostics as sd


def report(**changes):
    return {"mode": "derived", "render_reason": "selected", "estimator": "chars4",
            "resident_estimate_count": 101, "cap_chars": 6000,
            "capped_closet_count": 2, "capped_closet_state": "available",
            "original_estimate_count": 200, "capped_resident_estimate_count": 70,
            "comparison_scope": "capped_closet_payloads", "projection_state": "current",
            "projection_generation": "a" * 32, **changes}


@pytest.fixture
def recorded(monkeypatch):
    events = []
    monkeypatch.setattr(flight_recorder, "record_machine_event",
                        lambda event, **kw: events.append((event, kw)))
    token = dispatch_ledger.begin_attribution(chat_id=1, root_turn_id="root", turn_id="attempt")
    try:
        yield events
    finally:
        dispatch_ledger.end_attribution(token)


def test_required_events_are_observational_and_no_private_fields_escape(recorded):
    private = "private correction never scheduled vendor meeting"
    raw = report(text=private, closet_id=1234567, ref="palace:drawer/1234567",
                 exception=private, source_inventory_revision=private)
    before = copy.deepcopy(raw)
    pm.observe_render(raw)
    pm.observe_publication({"generation_from": "b"*32, "generation_to": "a"*32,
        "reason": "correction", "immediate": True, "text": private,
        "affected_prefix_state": "measured_proxy", "affected_prefix_byte_offset": 3,
        "affected_suffix_utf8_bytes": 9, "affected_suffix_estimated_tokens": 2})
    pm.observe_readback(status="resolved", kind="drawer")
    assert [e for e, _ in recorded] == ["palace.render", "palace.publication", "palace.readback"]
    assert raw == before
    payload = json.dumps(recorded)
    for secret in [private, "1234567", "palace:drawer/", "a"*32, "b"*32]:
        assert secret not in payload
    render, publication = recorded[0][1]["fields"], recorded[1][1]["fields"]
    assert render["estimate_basis"] == "chars4"
    assert render["resident_estimate_state"] == render["comparison_state"] == "estimated"
    assert render["resident_estimate_count"] == 101
    assert render["original_estimate_count"] == 200
    assert render["capped_resident_estimate_count"] == 70
    assert render["comparison_scope"] == "capped_closet_payloads"
    assert render["capped_closet_count"] == 2 and render["cap_chars"] == 6000
    assert publication["publication_reason"] == "correction"
    assert publication["affected_suffix_estimate_basis"] == "utf8_bytes4"
    assert publication["affected_suffix_estimate_count"] == 2
    assert publication["generation_to_fingerprint"] == render["projection_generation_fingerprint"]
    assert all(kw["turn_id"] == "attempt" for _, kw in recorded)
    assert len(json.dumps(render)) < flight_recorder.MAX_FIELDS_JSON_BYTES


def test_no_attribution_never_opens_the_recorder(monkeypatch):
    monkeypatch.setattr(dispatch_ledger, "current_attribution", lambda: None)
    def forbidden(*a, **kw):
        pytest.fail("GUI/standalone observation opened a Recorder")
    monkeypatch.setattr(flight_recorder, "get_recorder", forbidden)
    pm.observe_render(report())
    pm.observe_publication({"generation_to": "a"*32, "reason": "ordinary_publication"})
    pm.observe_readback(status="resolved", kind="closet")


@pytest.mark.parametrize("value", [False, True, -1, 2**63, 1.5, "private", [1], {"private": 1}])
def test_non_plain_bounded_counts_are_not_measurements(value, recorded):
    pm.observe_render(report(resident_estimate_count=value, capped_closet_count=value,
                             original_estimate_count=value))
    fields = recorded[-1][1]["fields"]
    assert fields["resident_estimate_count"] is None
    assert fields["resident_estimate_state"] == "invalid"
    assert fields["capped_closet_count"] is None
    assert fields["original_estimate_count"] is None
    assert fields["comparison_state"] == "unavailable"
    assert fields["capped_closet_state"] == "unavailable"


def test_zero_missing_and_comparison_scope_are_distinct(recorded):
    pm.observe_render(report(resident_estimate_count=0, original_estimate_count=0,
                             capped_resident_estimate_count=0, capped_closet_count=0))
    zero = recorded[-1][1]["fields"]
    assert zero["resident_estimate_count"] == zero["original_estimate_count"] == 0
    assert zero["resident_estimate_state"] == zero["comparison_state"] == "estimated"
    pm.observe_render(report(resident_estimate_count=None, comparison_scope="whole_legacy"))
    missing = recorded[-1][1]["fields"]
    assert missing["resident_estimate_count"] is None
    assert missing["resident_estimate_state"] == "unavailable"
    assert missing["comparison_scope"] == "unavailable"
    assert missing["original_estimate_count"] is None
    pm.observe_render(report(mode="legacy", render_reason="recall_unavailable"))
    legacy = recorded[-1][1]["fields"]
    assert legacy["render_reason"] == "recall_unavailable"
    assert legacy["capped_closet_count"] is None
    assert legacy["projection_state"] == "legacy_no_manifest"
    assert legacy["projection_generation_fingerprint"] is None
    assert legacy["comparison_state"] == "unavailable"


def test_unknown_labels_never_log_free_text_or_claim_native_usage(recorded):
    private = "my private forbidden exception text"
    pm.observe_render(report(mode=private, render_reason=private, estimator="provider_reported"))
    pm.observe_publication({"reason": private, "generation_to": private, "immediate": "true"})
    pm.observe_readback(status=private, kind=private)
    assert private not in json.dumps(recorded)
    fields = recorded[0][1]["fields"]
    assert fields["mode"] == fields["render_reason"] == "unknown"
    assert fields["estimate_basis"] == "unavailable"
    assert fields["resident_estimate_count"] is None
    assert fields["projection_state"] == "unavailable"
    assert recorded[1][1]["fields"]["immediate"] is None
    assert recorded[2][1]["fields"]["readback_status"] == "unknown"


def test_deferred_and_missing_prefix_do_not_invent_publications_or_zero(recorded):
    pm.observe_publication(None)
    assert recorded == []
    pm.observe_publication({"kind": "deferred", "reason": "ordinary_publication",
                            "immediate": False, "pending": 1})
    fields = recorded[-1][1]["fields"]
    assert fields["publication_action"] == "deferred"
    assert fields["publication_reason"] == "ordinary_publication"
    assert fields["immediate"] is False and fields["pending_count"] == 1
    assert fields["affected_prefix_state"] == "unavailable"
    assert fields["affected_prefix_byte_offset"] is None
    assert fields["affected_suffix_estimate_count"] is None
    assert fields["generation_to_fingerprint"] is None


def test_recorder_and_emitter_failures_are_nonthrowing(recorded, monkeypatch, capsys):
    def broken(*a, **kw):
        raise RuntimeError("private memory in exception")
    monkeypatch.setattr(flight_recorder, "record_machine_event", broken)
    pm.observe_render(report())
    pm.observe_publication({"generation_to": "a"*32})
    pm.observe_readback(status="error", kind="closet")
    monkeypatch.setattr(pm, "_emit", broken)
    pm.observe_render(report())
    pm.observe_publication({"generation_to": "a"*32})
    pm.observe_readback(status="error", kind="closet")
    assert capsys.readouterr().out == "" and recorded == []


def test_c0_projection_join_requires_the_exact_system_render(monkeypatch):
    events = []
    monkeypatch.setattr(c0, "_emit", lambda agent, event, admission, fields: events.append(fields))
    system = "private system memory"
    snapshot = {"revision": c0.fingerprint(system, "rendered-system"),
                "components": {}, "palace": report()}
    agent = SimpleNamespace(ctx=SimpleNamespace(_component_measurement=snapshot))
    admission = SimpleNamespace(dispatch_id="test", request=None)
    messages = [{"role": "system", "content": system}]
    before = copy.deepcopy(messages)
    token = c0.begin_request(agent, admission, messages, [], phase="work")
    try:
        c0.observe_transport_payload({"messages": messages})
        c0.observe_transport_payload({"messages": [{"role": "system", "content": "changed"}]})
    finally:
        c0.end_request(token)
    assert messages == before
    first, transport, changed = events
    assert first["projection_state"] == transport["projection_state"] == "current"
    assert first["palace_projection_generation_fingerprint"] == transport["palace_projection_generation_fingerprint"]
    assert first["palace_resident_estimate_count"] == 101
    assert first["invalidation_state"] == "producer_reported"
    assert changed["projection_state"] == changed["invalidation_state"] == "unavailable"
    assert "palace_projection_generation_fingerprint" not in changed
    assert "a"*32 not in json.dumps(events)


@pytest.mark.parametrize("event", sorted(pm.EVENT_TYPES))
def test_support_projection_drops_all_palace_payloads_even_old_field_names(event):
    fields = {"duration_s": 1, "reason": "clean", "success": True,
              "resident_estimate_count": 42, "projection_generation_fingerprint": "private",
              "text": "private memory"}
    row = {"seq": 1, "ts": 1, "event_type": event, "severity": "info", "provenance": "machine",
           "backend": None, "runtime_id": "runtime", "turn_id": "turn", "model": None,
           "fields_json": json.dumps(fields)}
    privacy = defaultdict(int)
    projected = sd._project(row, b"synthetic", privacy, defaultdict(int))
    assert projected["event_type"] == event
    assert projected["fields"] == {}
    assert privacy["omitted_fields"] == len(fields)


def test_actual_recorder_preserves_counts_and_contains_no_private_report(tmp_path, recorded, monkeypatch):
    recorder = flight_recorder.FlightRecorder(db_path=str(tmp_path / "flight.db"))
    monkeypatch.setattr(flight_recorder, "record_machine_event", recorder.record_machine_event)
    try:
        pm.observe_render(report(text="private memory passage", ref="palace:drawer/9876543"))
        with sqlite3.connect(str(tmp_path / "flight.db")) as db:
            rows = db.execute("SELECT event_type,fields_json FROM events").fetchall()
        assert len(rows) == 1 and rows[0][0] == "palace.render"
        fields = json.loads(rows[0][1])
        assert fields["resident_estimate_count"] == 101
        assert fields["estimate_basis"] == "chars4"
        assert "private memory passage" not in rows[0][1] and "9876543" not in rows[0][1]
    finally:
        recorder.close()


def test_new_projection_labels_are_classified_but_not_export_authorized(monkeypatch):
    assert sd.ENUM_FIELDS["projection_state"] == frozenset({"legacy_no_manifest"})
    assert sd.ENUM_FIELDS["invalidation_state"] == frozenset({"not_implemented"})
    for source in [report(), report(mode="legacy"), report(projection_generation=None)]:
        fields = pm.request_fields(source)
        for key in ["projection_state", "invalidation_state"]:
            assert fields[key] in sd.ENUM_FIELDS[key] | sd.LOCAL_ENUM_FIELDS[key]
    spec = importlib.util.spec_from_file_location(
        "closure_source_inventory", Path(__file__).with_name("test_support_diagnostics.py"))
    inventory = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(inventory)
    inventory.test_vocabulary_covers_shipped_emitter_literals()
    monkeypatch.setattr(sd, "LOCAL_ENUM_FIELDS", {})
    with pytest.raises(AssertionError, match="Unclassified projection_state"):
        inventory.test_vocabulary_covers_shipped_emitter_literals()


def test_new_local_projection_labels_are_omitted_from_context_support_row():
    row = {"seq": 1, "ts": 1, "event_type": "context.request", "severity": "info",
           "provenance": "machine", "backend": None, "runtime_id": "r", "turn_id": "t",
           "model": None, "fields_json": json.dumps(pm.request_fields(report()))}
    assert sd._project(row, b"synthetic", defaultdict(int), defaultdict(int))["fields"] == {}
