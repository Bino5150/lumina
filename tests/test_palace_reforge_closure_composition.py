"""PALACE-REFORGE-01 closure: shared-interface composition, end to end.

Real Palace -> real ContextManager system-prompt build (Emperor's producer and
probe) -> real core.palace_measurement (Goblin's helper) -> real C0
begin_request join. Only the Flight Recorder sink and C0's emitter are
captured. Unit-level guarantees of each side live in
test_palace_reforge_closure_fallback.py and test_palace_measurement_closure.py;
this file proves the two halves agree on the interface agreed in Wire
#751-#753.
"""
import json
import re
from types import SimpleNamespace

import pytest

import config
from core import context_measurement as c0
from core import dispatch_ledger, flight_recorder
from tools import palace

ENTRY = ("Ledger entry LG{i:03d}: the quarterly reconciliation closed on time and the auditor signed the "
         "summary sheet. Inventory counts matched the warehouse report within tolerance for the period.")
REF = re.compile(r"palace:(?:drawer/\d+(?:…\d+)?|closet/\d+#\d+(?:…\d+)?~[0-9a-f]+)")
PRIVATE = ("Ledger", "LG0", "ledger", "finance", "quarterly", "palace:")


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "palace_compose.db"))
    monkeypatch.setattr(config, "PALACE_RESIDENT_VIEW", True)
    monkeypatch.setattr(palace, "_resident_publisher", None)
    monkeypatch.setattr(palace, "_resident_deferrals", type(palace._resident_deferrals)())
    palace.init_palace_db()
    for i in range(60):
        palace.palace_store(ENTRY.format(i=i), "finance", "ledger", 2, ["note"], untrusted=(i % 4 == 0))
    recorded, requests = [], []
    monkeypatch.setattr(flight_recorder, "record_machine_event",
                        lambda event, **kw: recorded.append((event, kw.get("fields", {}))))
    monkeypatch.setattr(c0, "_emit", lambda agent, event, admission, fields: requests.append(fields))
    return SimpleNamespace(recorded=recorded, requests=requests)


def _turn(root="root-1"):
    return dispatch_ledger.begin_attribution(chat_id=1, root_turn_id=root, turn_id=root)


def _owner(readback):
    """readback None = no probe at all (unknown); otherwise the probe's answer."""
    from core.context import ContextManager
    cm = ContextManager(owner=True)
    if readback is not None:
        cm.palace_readback_available = lambda: readback
    return cm


def _request(cm, system):
    agent = SimpleNamespace(ctx=cm)
    admission = SimpleNamespace(dispatch_id="compose", request=None)
    token = c0.begin_request(agent, admission, [{"role": "system", "content": system}], [], phase="work")
    c0.end_request(token)


def _no_private(blob):
    for needle in PRIVATE:
        assert needle not in blob, needle


def test_derived_render_joins_c0_under_the_exact_system(world):
    token = _turn()
    try:
        cm = _owner(True)
        prompt = cm._build_system_prompt(tool_budget=0)
        _request(cm, prompt)
        _request(cm, prompt + "\n(gate-modified)")
    finally:
        dispatch_ledger.end_attribution(token)
    assert REF.search(prompt)
    renders = [f for e, f in world.recorded if e == "palace.render"]
    assert len(renders) == 1
    r = renders[0]
    assert r["mode"] == "derived" and r["render_reason"] == "selected"
    assert r["estimate_basis"] == "chars4" and r["capped_closet_count"] == 1
    assert r["comparison_scope"] == "capped_closet_payloads"
    assert r["original_estimate_count"] > r["capped_resident_estimate_count"] > 0
    assert r["projection_state"] == "current"
    raw_generation = cm._component_measurement["palace"]["projection_generation"]
    assert re.fullmatch(r"[0-9a-f]{32}", raw_generation)
    assert r["projection_generation_fingerprint"] and r["projection_generation_fingerprint"] != raw_generation
    joined, modified = world.requests
    assert joined["projection_state"] == "current"
    assert joined["invalidation_state"] == "producer_reported"
    assert joined["palace_mode"] == "derived"
    assert joined["palace_projection_generation_fingerprint"] == r["projection_generation_fingerprint"]
    assert joined["palace_resident_estimate_count"] == cm._component_measurement["palace"][
        "resident_estimate_count"]
    assert modified["projection_state"] == "unavailable"
    assert "palace_mode" not in modified
    blob = json.dumps([world.recorded, world.requests], default=repr)
    _no_private(blob)
    assert raw_generation not in blob


@pytest.mark.parametrize("readback,reason", [(False, "recall_unavailable"), (None, "unknown")])
def test_fallback_render_reaches_c0_as_legacy(world, readback, reason):
    token = _turn()
    try:
        cm = _owner(readback)
        prompt = cm._build_system_prompt(tool_budget=0)
        _request(cm, prompt)
    finally:
        dispatch_ledger.end_attribution(token)
    assert not REF.search(prompt)
    (r,) = [f for e, f in world.recorded if e == "palace.render"]
    assert r["mode"] == "legacy" and r["render_reason"] == reason
    assert r["capped_closet_count"] is None and r["original_estimate_count"] is None
    (joined,) = world.requests
    assert joined["projection_state"] == "legacy_no_manifest"
    assert joined["palace_render_reason"] == reason
    assert joined.get("palace_projection_generation_fingerprint") is None


def test_publication_and_readback_events_compose(world):
    token = _turn("root-1")
    try:
        cm = _owner(True)
        cm._build_system_prompt(tool_budget=0)
        palace.palace_store("Held ledger fact HL1.", "finance", "ledger", 2, ["note"])
        prompt = cm._build_system_prompt(tool_budget=0)
        cm._build_system_prompt(tool_budget=0)
        palace.palace_recall(ref=REF.search(prompt).group(0))
        palace.palace_recall(ref="palace:drawer/999999")
    finally:
        dispatch_ledger.end_attribution(token)
    pubs = [f for e, f in world.recorded if e == "palace.publication"]
    assert [p["publication_action"] for p in pubs] == ["published", "deferred"]
    first, deferred = pubs
    assert first["immediate"] is True and first["generation_to_fingerprint"]
    assert deferred["publication_reason"] == "ordinary_publication" and deferred["immediate"] is False
    reads = [f for e, f in world.recorded if e == "palace.readback"]
    assert [r["readback_status"] for r in reads] == ["resolved", "missing"]
    assert reads[0]["readback_kind"] == "drawer_range"
    # D8 sets Readback.kind only once a target resolves; the helper labels the
    # empty kind "unknown" (a fixed label, never free text).
    assert reads[1]["readback_kind"] == "unknown"
    _no_private(json.dumps(world.recorded, default=repr))


def test_no_attribution_records_nothing_and_renders_the_same(world):
    """The GUI context meter builds prompts outside any turn: no recorder work."""
    cm = _owner(True)
    outside = cm._build_system_prompt(tool_budget=0)
    palace.palace_recall(ref=REF.search(outside).group(0))
    assert world.recorded == []
    token = _turn()
    try:
        inside = _owner(True)._build_system_prompt(tool_budget=0)
    finally:
        dispatch_ledger.end_attribution(token)
    assert inside == outside
    assert [e for e, _ in world.recorded] == ["palace.render"]
