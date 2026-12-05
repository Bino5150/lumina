"""PULSE-REFORGE-01 / F-3 -- a peer-chosen Wire channel name must not mint a Pulse mission.

comms/wire_autonomy.py hands each autonomous turn ``channel_id =
"wire-" + message["channel"]``. The Wire channel NAME is chosen by whichever
peer posts first, and core.dispatch_ledger.begin_attribution() turns a channel
id into the mission key ``channel:<id>`` -- the unit of a cumulative token
allowance. A new name therefore started a fresh allowance.

Synthetic only: an in-memory Wire, the REAL ``WireAutonomy._run_turn`` ->
``_default_turn`` -> ``core.headless.run_headless_turn`` -> ``LuminaAgent.chat``
(its real attribution wrapper), a scripted ``_chat_impl`` standing in for the
model, and the real dispatch ledger on a scratch file. No provider, no network,
no Qt, no paid call."""
import ast
import re
from pathlib import Path

import pytest

import config
from comms import wire_autonomy as WA
from comms.wire_autonomy import PREF_ENABLED, PREF_WATERMARK, WireAutonomy
from core import dispatch_ledger as dl

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE = REPO_ROOT / "comms" / "wire_autonomy.py"
FIXED_MISSION = "channel:wire-autonomy"


# ── minimal fakes (shape-compatible with tests/test_wire_autonomy_01.py) ─────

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


@pytest.fixture
def real_agent_cache():
    import core.headless as headless
    saved = (dict(headless._agents), dict(headless._last_used), dict(headless._is_owner),
             dict(headless._turn_locks))
    yield headless
    for store, old in zip((headless._agents, headless._last_used, headless._is_owner,
                           headless._turn_locks), saved):
        store.clear()
        store.update(old)


def request(est=100, out=50):
    return dl.DispatchRequest(lane="openrouter", backend="openrouter", model="m", cost_class="api_metered",
                              exempt=False, operation_kind="foreground_chat", phase="work",
                              est_input=est, max_output=out)


def run_peers(real_agent_cache, monkeypatch, channels, *, spend=False):
    """Drive one autonomous turn per peer channel through the real path.
    Returns [(agent.channel_id, mission_key_seen_inside_the_turn, admission_or_refusal)]."""
    from core.agent import LuminaAgent
    seen = []

    def scripted_impl(self, user_input, **kwargs):
        att = dl.current_attribution()
        outcome = None
        if spend:
            outcome = dl.get_ledger().admit(request(), att, dl.limits_from_config())
        seen.append((self.channel_id, att.mission_key if att else None, outcome))
        return "ok"

    monkeypatch.setattr(LuminaAgent, "_chat_impl", scripted_impl)
    events = [event(f"{i:08x}", 10 + i, name) for i, name in enumerate(channels)]
    auto = WireAutonomy(client=FakeWire(events),
                        prefs=FakePrefs(**{PREF_ENABLED: True, PREF_WATERMARK: 0}),
                        is_busy=lambda: False, log=lambda line: None)
    while auto.drain_once():
        pass
    return seen


# ── the finding, through the real path ───────────────────────────────────────

PEER_NAMES = ["general", "dm.lumina", "peer-chosen-a", "peer-chosen-b", "x" * 40]


def test_every_autonomous_wire_turn_is_accounted_under_one_fixed_mission(real_agent_cache, monkeypatch):
    seen = run_peers(real_agent_cache, monkeypatch, PEER_NAMES)
    assert [s[0] for s in seen] == [f"wire-{n}" for n in PEER_NAMES], "the turns did run, one per name"
    assert {s[1] for s in seen} == {FIXED_MISSION}


def test_a_new_peer_channel_name_does_not_start_a_fresh_allowance(real_agent_cache, monkeypatch):
    monkeypatch.setattr(config, "PULSE_MISSION_UNCACHED_TOKENS", 300, raising=False)
    monkeypatch.setattr(config, "PULSE_MISSION_TOTAL_INPUT_TOKENS", "unlimited", raising=False)
    seen = run_peers(real_agent_cache, monkeypatch, PEER_NAMES, spend=True)
    outcomes = [type(s[2]).__name__ for s in seen]
    # 300 / 150 per request: two admissions in all, however many distinct names asked.
    assert outcomes == ["Admission", "Admission", "Refusal", "Refusal", "Refusal"]
    conn_rows = dl.get_ledger().status(mission_key=FIXED_MISSION)["mission"]
    assert conn_rows == (300, 200)


def test_the_mission_key_never_contains_any_peer_supplied_text(real_agent_cache, monkeypatch):
    names = ["ZZ-peer-secret-1", "ZZ-peer-secret-2"]
    seen = run_peers(real_agent_cache, monkeypatch, names)
    assert all("ZZ" not in (s[1] or "") for s in seen)
    import sqlite3
    conn = sqlite3.connect(dl.ledger_path()) if Path(dl.ledger_path()).exists() else None
    if conn is not None:
        keys = [r[0] for r in conn.execute("SELECT DISTINCT mission_key FROM dispatch")]
        conn.close()
        assert all("ZZ" not in (k or "") for k in keys)


def test_what_the_channel_name_still_legitimately_keys_is_unchanged(real_agent_cache, monkeypatch):
    """Only the Pulse MISSION is fixed. The per-turn agent, its channel id and the
    suspension scope keep their per-channel identity (a separate surface; see
    PULSE-REFORGE-01 report, F-3b)."""
    from core.agent import LuminaAgent
    tokens = []

    def scripted_impl(self, user_input, **kwargs):
        tokens.append((self.channel_id, self.suspension_scope.name if hasattr(self.suspension_scope, "name")
                       else str(self.suspension_scope)))
        return "ok"

    monkeypatch.setattr(LuminaAgent, "_chat_impl", scripted_impl)
    auto = WireAutonomy(client=FakeWire([event("a" * 8, 5, "dm.lumina")]),
                        prefs=FakePrefs(**{PREF_ENABLED: True, PREF_WATERMARK: 0}),
                        is_busy=lambda: False, log=lambda line: None)
    assert auto.drain_once() == 1
    assert tokens[0][0] == "wire-dm.lumina" and "dm.lumina" in tokens[0][1]


# ── nothing else moves ───────────────────────────────────────────────────────

def test_other_missions_are_unchanged():
    with dl.attribution(chat_id=7, channel_id="wire-x"):
        assert dl.current_attribution().mission_key == "chat:7"
    with dl.attribution(chat_id=None, channel_id="discord-123"):
        assert dl.current_attribution().mission_key == "channel:discord-123"
    with dl.attribution(chat_id=3):
        with dl.attribution(chat_id=None, channel_id="subagent:1"):
            assert dl.current_attribution().mission_key == "chat:3"
    assert dl.current_attribution() is None


def test_a_wire_turn_cannot_inherit_into_or_leak_out_of_an_owner_chat_mission():
    with dl.attribution(chat_id=9):
        assert dl.current_attribution().mission_key == "chat:9"
    assert dl.current_attribution() is None
    import threading
    out = []
    t = threading.Thread(target=lambda: out.append(dl.current_attribution()))
    t.start()
    t.join()
    assert out == [None]


# ── structure: the fixed mission is set where the peer input is held ─────────

def _run_turn_tree():
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    return next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_run_turn")


def test_the_only_turn_call_is_inside_a_fixed_mission_attribution():
    func = _run_turn_tree()
    withs = [n for n in ast.walk(func) if isinstance(n, ast.With)]
    guarded = [w for w in withs
               if any(isinstance(i.context_expr, ast.Call)
                      and ast.unparse(i.context_expr.func).endswith("attribution")
                      and [ast.unparse(k.value) for k in i.context_expr.keywords] == ["MISSION_CHANNEL"]
                      for i in w.items)]
    assert len(guarded) == 1
    calls = [n for n in ast.walk(guarded[0]) if isinstance(n, ast.Call)
             and ast.unparse(n.func) == "self._turn_fn"]
    assert len(calls) == 1
    all_turn_calls = [n for n in ast.walk(ast.parse(MODULE.read_text(encoding="utf-8")))
                      if isinstance(n, ast.Call) and ast.unparse(n.func) == "self._turn_fn"]
    assert len(all_turn_calls) == 1, "no other path launches a turn"


def test_the_mission_constant_is_a_literal_with_no_peer_input():
    assert WA.MISSION_CHANNEL == "wire-autonomy"
    source = MODULE.read_text(encoding="utf-8")
    assert re.search(r'^MISSION_CHANNEL = "wire-autonomy"$', source, re.M)
    func = ast.unparse(_run_turn_tree())
    assert "attribution(channel_id=MISSION_CHANNEL)" in func


def test_existing_structural_pins_still_hold():
    source = MODULE.read_text(encoding="utf-8")
    assert "owner=False" in source and "owner=True" not in source
    assert source.count("force_tools_profile=WIRE_PEER_PROFILE") == 2
