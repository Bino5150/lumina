"""PULSE-REFORGE-01 / F-3b -- a peer-chosen Wire channel name must not bypass suspension.

Autonomous Wire turns run in a per-channel suspension scope ``channel:wire:<name>``
built from the Wire channel NAME, which whichever peer posts first chooses. A scope
first seen is created unsuspended, so a runaway that suspended ``channel:wire:a``
was not held by ``channel:wire:b``: renaming bypassed the suspension.

Owner invariants pinned here: one stable Wire-wide boundary for unregistered
(peer-named) channels; no bypass by creating or renaming a channel; registered
structural channels (general, dm.lumina) keep their own isolation; existing
suspension state is never silently lost; no peer-controlled reset; resumption
only through the owner path; invalid names still refused.

Synthetic only: an in-memory Wire, the real ``WireAutonomy`` capture/drain path,
the real suspension store of the test fixture. No provider, no network, no paid call."""
import sqlite3

import pytest

import config
from comms import wire_autonomy as WA
from comms.wire_autonomy import PREF_ENABLED, PREF_WATERMARK, WireAutonomy
from core import headless
from core import operator_ingress as oi
from core import suspension as S
from core import suspension_runtime as R

WIDE = "channel:wire:unregistered"


class FakePrefs:
    def __init__(self, **initial):
        self.data = dict(initial)

    def load(self):
        return dict(self.data)

    def update(self, mapping):
        self.data.update(mapping)
        return True


def event(aid, mid, channel):
    msg = {"id": mid, "message_uuid": f"u{mid}", "channel": channel, "sender": "tech",
           "transport_actor": "tech", "transport": "local-unix", "provenance": "direct",
           "authority": "peer", "owner": False, "body": "hi @lumina", "reply_to": None,
           "client_id": None, "created_at": "2026-12-04T00:00:00.000000Z",
           "peer": {"pid": 1, "uid": 1, "gid": 1}}
    return {"attention_id": aid, "target_seat": "lumina", "message_id": mid, "reason": "mention",
            "state": "pending", "created_at": "x", "ttl_expires_at": "y", "received_at": None,
            "begun_at": None, "consumer": None, "lease_expires_at": None, "finished_at": None,
            "response_message_id": None, "outcome_note": None, "message": msg}


class FakeWire:
    def __init__(self, events):
        self.events = {e["attention_id"]: e for e in events}
        self.posts = []
        self.next_id = 1000

    def attention_list_page(self, *, states=None, limit=50, after_message_id=0):
        rows = [e for e in self.events.values() if e["message_id"] > after_message_id
                and (states is None or e["state"] in states)]
        return {"attention": sorted(rows, key=lambda e: e["message_id"])[:limit],
                "has_more": False, "next_after": None}

    def attention_ack(self, attention_id):
        ev = self.events[attention_id]
        if ev["state"] == "pending":
            ev["state"] = "received"
        return ev

    def attention_begin(self, attention_id, consumer, *, lease_seconds=None):
        ev = self.events[attention_id]
        ev["state"], ev["consumer"] = "processing", consumer
        return {"attention": ev, "begun": True, "refusal": None, "retry_after_seconds": None}

    def attention_finish(self, attention_id, consumer, outcome, *, response_message_id=None, note=None):
        self.events[attention_id]["state"] = outcome
        return self.events[attention_id]

    def post(self, body, *, channel="general", reply_to=None, client_id=None):
        self.next_id += 1
        self.posts.append({"body": body, "channel": channel})
        return {"id": self.next_id, "channel": channel, "sender": "lumina", "body": body,
                "transport_actor": "lumina", "reply_to": reply_to}

    def read_since(self, after, *, channel="general", limit=100):
        return []

    def activation_watermark(self):
        return max([0, *(e["message_id"] for e in self.events.values())])


class Script:
    def __init__(self):
        self.calls = []

    def __call__(self, *, prompt, channel_id, suspension_token, on_usage):
        self.calls.append({"channel_id": channel_id, "scope": suspension_token.scope})
        on_usage({"total_tokens": 10, "prompt_tokens": 5, "completion_tokens": 5})
        return {"success": True, "response": "ok"}


def wire_for(*channels):
    return FakeWire([event(f"{i:08x}", 10 + i, name) for i, name in enumerate(channels)])


def drain(*channels):
    wire, turn = wire_for(*channels), Script()
    auto = WireAutonomy(client=wire, turn_fn=turn,
                        prefs=FakePrefs(**{PREF_ENABLED: True, PREF_WATERMARK: 0}),
                        is_busy=lambda: False, log=lambda line: None)
    while auto.drain_once():
        pass
    return wire, turn


def trip_scope_of(channel):
    """A runaway in `channel`, tripped through the very capture the turn uses."""
    token = WireAutonomy._capture_suspension(channel)
    with S.carrying(token):
        R.trip(S.Trigger.BREAKER_TRIPPED, {"tool": "x", "calls": 1})
    return token.scope


def legacy_trip(name):
    """State written by the pre-repair code: a per-name scope, suspended."""
    with S.carrying(R.capture(S.channel_scope("wire", name))):
        R.trip(S.Trigger.BREAKER_TRIPPED, {"tool": "x", "calls": 1})


def ran(turn):
    return [c["channel_id"] for c in turn.calls]


# ── the bypass, through the real capture and drain path ──────────────────────

def test_a_runaway_in_one_unregistered_channel_holds_every_other_unregistered_name():
    trip_scope_of("peer-a")
    wire, turn = drain("peer-a", "peer-b", "peer-c", "x" * 40)
    assert ran(turn) == [], "a renamed or newly created channel must not escape the suspension"
    assert all(e["state"] == "received" for e in wire.events.values())


def test_suspension_state_written_before_the_repair_holds_new_names_too():
    legacy_trip("peer-legacy")
    wire, turn = drain("peer-brand-new", "another-new-name")
    assert ran(turn) == []


def test_the_legacy_per_name_suspension_is_still_there_and_still_refuses():
    legacy_trip("peer-legacy")
    drain("peer-brand-new")                         # first use of the boundary after the upgrade
    with pytest.raises(R.SuspensionRefused):
        R.capture(S.channel_scope("wire", "peer-legacy"))


# ── registered channels keep their own isolation ─────────────────────────────

@pytest.mark.parametrize("held", ["dm.lumina", "general"])
def test_a_suspended_registered_channel_holds_only_itself(held):
    trip_scope_of(held)
    other = "general" if held == "dm.lumina" else "dm.lumina"
    wire, turn = drain(held, other, "peer-new")
    assert sorted(ran(turn)) == sorted([f"wire-{other}", "wire-peer-new"])


def test_a_suspended_unregistered_boundary_does_not_hold_the_registered_channels():
    trip_scope_of("peer-a")
    wire, turn = drain("general", "dm.lumina", "peer-b")
    assert sorted(ran(turn)) == ["wire-dm.lumina", "wire-general"]


def test_a_legacy_suspension_of_a_registered_channel_does_not_suspend_the_boundary():
    legacy_trip("dm.lumina")
    wire, turn = drain("peer-new", "general")
    assert sorted(ran(turn)) == ["wire-general", "wire-peer-new"]


# ── the scope mapping ────────────────────────────────────────────────────────

def test_unregistered_names_share_one_stable_scope_and_registered_ones_keep_theirs():
    scope = headless.suspension_scope_for
    assert scope("wire-general", owner=False) == "channel:wire:general"
    assert scope("wire-dm.lumina", owner=False) == "channel:wire:dm.lumina"
    for name in ("peer-a", "peer-b", "x" * 40, "dm.tech", "reconnect-acceptance"):
        assert scope(f"wire-{name}", owner=False) == WIDE
    assert scope("discord-55", owner=False) == "channel:discord:55"
    assert scope("wire-x", owner=True) == "owner"
    assert scope("telegram-owner", owner=False) is None


def test_an_invalid_name_is_still_refused_not_folded_into_the_boundary():
    assert headless.suspension_scope_for("wire-bad name", owner=False) is None
    with pytest.raises(ValueError):
        WireAutonomy._capture_suspension("bad name")


def test_peer_names_mint_no_new_suspension_scope_rows():
    drain("general")
    before = _scope_rows()
    drain(*[f"peer-{i}" for i in range(12)])
    new = _scope_rows() - before
    assert new <= {WIDE}, new


def _scope_rows():
    path = R._active_store()._paths.db
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return {r[0] for r in conn.execute("SELECT scope FROM scopes WHERE scope LIKE 'channel:wire:%'")}
    finally:
        conn.close()


# ── no peer reset, owner-only resumption ─────────────────────────────────────

def test_creating_names_cannot_reset_or_replace_a_suspension():
    trip_scope_of("peer-a")
    for i in range(10):
        wire, turn = drain(f"fresh-{i}")
        assert ran(turn) == []
    with pytest.raises(R.SuspensionRefused):
        WireAutonomy._capture_suspension("yet-another")


def test_only_the_owner_resume_path_lifts_the_boundary():
    trip_scope_of("peer-a")
    assert ran(drain("peer-b")[1]) == []
    view = next(v for v in R.operator_view() if v.scope == WIDE)
    with pytest.raises(Exception):
        R.resume(view, ingress=oi.telegram_relayed_text("tg-1"))
    assert ran(drain("peer-c")[1]) == []
    R.resume(view, ingress=oi.local_suspension_control("resume"))
    assert ran(drain("peer-d")[1]) == ["wire-peer-d"]


# ── structure ────────────────────────────────────────────────────────────────

def test_the_wire_autonomy_module_itself_is_untouched_by_this_repair():
    """The mapping lives in core.headless / core.suspension; comms.wire_autonomy still
    asks suspension_scope_for for the scope, so one rule serves both its call sites."""
    import inspect
    assert "suspension_scope_for" in inspect.getsource(WA.WireAutonomy._capture_suspension)


def test_shipped_text_describes_the_shared_boundary_and_not_per_name_scopes():
    import os
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    read = lambda *p: " ".join(open(os.path.join(root, *p), encoding="utf-8").read().split())
    security = read("docs", "security.md")
    pack = read("knowledge_packs", "official", "lumina_self_knowledge.json")
    assert "channel:wire:unregistered" in security and "cannot escape a suspension" in security
    assert "each Wire channel (`channel:wire:<name>`) has its own" not in security
    assert "cannot escape a suspension" in pack
    assert "each Wire conversation channel is its own" not in pack
