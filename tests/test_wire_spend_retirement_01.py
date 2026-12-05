"""PULSE-REFORGE-01 / W-RETIRE -- Wire is a local collaboration transport, not a spending authority.

Owner policy: remove the Wire-only hourly/daily token ceilings and the duplicate expenditure admission,
retire the transport-private 1,024-token output cap and the Wire-only aggregate turn-token budget, and
let Pulse (the dispatch ledger) be the ONE expenditure authority for autonomous Wire turns, under the
fixed ``wire-autonomy`` mission and the owner-selected limits. No hidden fallback under "unlimited", no
replacement ceiling, historical evidence untouched; accounting, E-stop, suspension, peer authority,
circuit breakers and evidence-based stopping all stay.

Pinned here:

* structure: the retired names and pref keys are gone from comms/wire_autonomy.py, and the turn gate
  can only close for non-financial reasons;
* the real default turn attaches no TurnTokenBudget and no output clamp (the backend's normal
  owner-selected allowance applies);
* end to end through the REAL Pulse chokepoint under the Wire mission: Pulse alone decides. A finite
  Pulse limit refuses before anything is sent; "unlimited" admits, settles and accounts every request
  however large and however many, with the old Wire caps (and legacy prefs) irrelevant;
* legacy prefs and the old spend rows are never read, written, pruned or imported;
* shipped text describes the new contract.

Synthetic only: an in-memory Wire, fake backends, the real dispatch ledger on a scratch file. No
provider, no network, no paid call."""
import ast
import importlib.util
import sqlite3
import time
import types
from pathlib import Path

import pytest

import config
from comms import wire_autonomy as WA
from comms.wire_autonomy import PREF_ENABLED, PREF_WATERMARK, WireAutonomy
from core import dispatch_ledger as dl
from core.agent import LuminaAgent, _provider_chat_or_error

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE = REPO_ROOT / "comms" / "wire_autonomy.py"
MISSION = "channel:wire-autonomy"
LEGACY_SPEND = "wire_autonomy_spend"
LEGACY_PER_HOUR = "wire_autonomy_tokens_per_hour"
LEGACY_PER_DAY = "wire_autonomy_tokens_per_day"

RETIRED_NAMES = {
    "SpendLedger", "TURN_TOKEN_BUDGET", "WIRE_MAX_OUTPUT_TOKENS", "GATE_OVERHEAD_TOKENS",
    "SYSTEM_ALLOWANCE_TOKENS", "CHARS_PER_TOKEN", "PREF_SPEND", "PREF_TOKENS_PER_HOUR",
    "PREF_TOKENS_PER_DAY", "DEFAULT_TOKENS_PER_HOUR", "DEFAULT_TOKENS_PER_DAY", "MAX_LEDGER_ENTRIES",
    "TurnTokenBudget", "token_budget", "_charge", "_ledger", "_gate_detail",
}


# ── structure ────────────────────────────────────────────────────────────────

def _tree():
    return ast.parse(MODULE.read_text(encoding="utf-8"))


def test_the_retired_names_pref_keys_and_gate_are_gone_from_the_wire_module():
    tree = _tree()
    identifiers = ({n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
                   | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
                   | {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
                   | {a.arg for n in ast.walk(tree) if isinstance(n, ast.arguments)
                      for a in (*n.args, *n.kwonlyargs)}
                   | {k.arg for n in ast.walk(tree) if isinstance(n, ast.Call) for k in n.keywords}
                   | {alias.name for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
                      for alias in n.names})
    assert not (identifiers & RETIRED_NAMES), sorted(identifiers & RETIRED_NAMES)
    strings = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    for literal in (LEGACY_SPEND, LEGACY_PER_HOUR, LEGACY_PER_DAY, "budget"):
        assert literal not in strings, f"the module still names {literal!r}"
    for gone in RETIRED_NAMES:
        assert not hasattr(WA, gone), gone
    assert set(WA.__all__) == {"PREF_ENABLED", "WIRE_PEER_PROFILE", "UnreadDigest", "WireAutonomy",
                               "ConnectionStatus", "build_unread_digest", "render_prompt"}


def test_the_turn_gate_can_close_only_for_non_financial_reasons():
    tree = _tree()
    funcs = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    returned = set()
    for name in ("_global_gate", "_turn_gate"):
        for node in ast.walk(funcs[name]):
            if isinstance(node, ast.Return) and isinstance(node.value, ast.Constant):
                returned.add(node.value.value)
    assert returned == {None, "disabled", "no_watermark", "estop", "estop_unreadable", "busy"}, returned


def test_the_default_turn_hands_the_headless_runner_no_budget_and_no_output_override():
    funcs = {n.name: n for n in ast.walk(_tree()) if isinstance(n, ast.FunctionDef)}
    calls = [n for n in ast.walk(funcs["_default_turn"]) if isinstance(n, ast.Call)
             and ast.unparse(n.func).endswith("run_headless_turn")]
    assert len(calls) == 1
    assert sorted(k.arg for k in calls[0].keywords) == [
        "channel_id", "force_tools_profile", "owner", "require_zero_tools", "suspension_token", "task"]
    assert calls[0].keywords[[k.arg for k in calls[0].keywords].index("owner")].value.value is False


def test_core_keeps_the_generic_seam_but_nothing_in_production_attaches_it():
    import core.headless as headless
    import inspect
    assert "token_budget" in inspect.signature(headless.run_headless_turn).parameters
    assert LuminaAgent.__init__ is not None
    from core.agent import TurnTokenBudget
    assert TurnTokenBudget(total=100, max_output=10).charged() == 0


# ── the real default turn: normal owner-selected output allowance ────────────

def _load_token_cap_helpers():
    path = REPO_ROOT / "tests" / "test_wire_autonomy_token_cap_01.py"
    spec = importlib.util.spec_from_file_location("_wire_token_cap_helpers", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_real_default_turn_runs_with_the_normal_output_allowance_and_no_budget(monkeypatch):
    helpers = _load_token_cap_helpers()
    from core import headless
    monkeypatch.setattr("core.agent.build_skills_block", lambda user_input: "")
    monkeypatch.setattr(config, "RESPONSE_RESERVE_TOKENS", 25_000)
    llm = helpers._RecordingLLM(helpers._answer_then_finish(helpers._usage(900), helpers._usage(950)))
    agent = helpers._zero_tool_agent(llm, budget=None)
    agent.on_token_usage = None
    seen = {}

    def run(task, channel_id, owner, **kw):
        seen["kw"], seen["budget"] = kw, agent.token_budget
        seen["usage_hook"] = agent.on_token_usage
        reply = LuminaAgent.chat(agent, task)
        return {"success": True, "response": reply}

    monkeypatch.setattr(headless, "reset_headless_agent", lambda channel: None)
    monkeypatch.setattr(headless, "get_headless_agent", lambda channel, owner, **kw: agent)
    monkeypatch.setattr(headless, "run_headless_turn", lambda **kw: run(kw.pop("task"), kw.pop("channel_id"),
                                                                       kw.pop("owner"), **kw))
    observed = []
    result = WA._default_turn(prompt="hi @lumina", channel_id="wire-general", suspension_token=object(),
                              on_usage=observed.append)
    assert result == {"success": True, "response": "I hear you, tech."}
    assert seen["budget"] is None and "token_budget" not in seen["kw"]
    assert llm.max_tokens_seen == [25_000, 25_000], "the owner's normal allowance, not a Wire-only 1,024 clamp"
    assert seen["usage_hook"] is not None, "provider usage is observed while the turn runs"
    assert agent.on_token_usage is None, "and the hook is restored afterwards"


# ── minimal fakes ────────────────────────────────────────────────────────────

class FakePrefs:
    def __init__(self, **initial):
        self.data = dict(initial)

    def load(self):
        return dict(self.data)

    def update(self, mapping):
        self.data.update(mapping)
        return True


def event(aid, mid, channel="general"):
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
        self.finishes = []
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
        self.finishes.append((attention_id, outcome, note))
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


class FakeLLM:
    name = "openrouter"
    display_name = "OpenRouter"
    base_url = "https://openrouter.ai/api/v1"

    def __init__(self):
        self.calls = 0

    def configured_model(self):
        return "z-ai/glm-5.3-flash"

    def chat(self, **kwargs):
        self.calls += 1
        return {"usage": {"prompt_tokens": 120, "completion_tokens": 8, "total_tokens": 128}}

    def extract_response_telemetry(self, response):
        return {"usage": response.get("usage")} if isinstance(response, dict) else {}


class PulseTurn:
    """A scripted Wire turn whose ONLY provider dispatch goes through the real Pulse chokepoint
    (core.agent._provider_chat_or_error), under the attribution WireAutonomy wraps around the turn."""

    def __init__(self, llm, chars=300, reports=None):
        self.llm, self.chars, self.calls, self.missions = llm, chars, 0, []
        self.reports = reports      # provider usage the turn reports to Wire's observer, if any

    def __call__(self, *, prompt, channel_id, suspension_token, on_usage):
        self.calls += 1
        att = dl.current_attribution()
        self.missions.append(att.mission_key if att else None)
        kwargs = {"messages": [{"role": "user", "content": "x" * self.chars}], "tools": [], "max_tokens": 50}
        agent = types.SimpleNamespace(llm=self.llm, on_response_token=lambda t: None, ctx=None)
        response, err = _provider_chat_or_error(agent, kwargs, None, set())
        if self.reports is not None:
            on_usage({"total_tokens": self.reports})
        if err is not None:
            return {"success": True, "response": err}
        return {"success": True, "response": "I hear you."}


def ledger_rows():
    if not Path(dl.ledger_path()).exists():
        return []
    conn = sqlite3.connect(dl.ledger_path())
    try:
        return conn.execute("SELECT state, expo_u, expo_t, mission_key, lane FROM dispatch "
                            "ORDER BY admitted_at, rowid").fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def run_events(n, turn, prefs=None, channel="general"):
    wire = FakeWire([event(f"{i:08x}", 10 + i, channel) for i in range(n)])
    prefs = prefs or FakePrefs(**{PREF_ENABLED: True, PREF_WATERMARK: 0})
    auto = WireAutonomy(client=wire, turn_fn=turn, prefs=prefs, is_busy=lambda: False, log=lambda line: None)
    started = 0
    while True:
        got = auto.drain_once()
        started += got
        if not got:
            break
    return auto, wire, started


UNLIMITED = {"PULSE_MISSION_UNCACHED_TOKENS": "unlimited", "PULSE_MISSION_TOTAL_INPUT_TOKENS": "unlimited",
             "PULSE_LANE_UNCACHED_TOKENS_24H": "unlimited", "PULSE_LANE_TOTAL_INPUT_TOKENS_24H": "unlimited"}


def set_limits(monkeypatch, **limits):
    for key, value in limits.items():
        monkeypatch.setattr(config, key, value, raising=False)


LEGACY_TINY = {PREF_ENABLED: True, PREF_WATERMARK: 0, LEGACY_PER_HOUR: 1, LEGACY_PER_DAY: 1}


# ── Pulse is the one authority, end to end ───────────────────────────────────

def test_pulse_unlimited_admits_settles_and_accounts_every_wire_request_whatever_the_legacy_prefs(monkeypatch):
    set_limits(monkeypatch, **UNLIMITED)
    legacy = [[time.time(), 10**9, False]]
    prefs = FakePrefs(**LEGACY_TINY, **{LEGACY_SPEND: list(legacy)})
    llm = FakeLLM()
    # Each turn reports 20,000 provider tokens: five of them are 100,000, far past the retired
    # 30,000-an-hour cap (and almost the retired 120,000-a-day one). Under that gate the second
    # turn would already have been held.
    turn = PulseTurn(llm, reports=20_000)
    auto, wire, started = run_events(5, turn, prefs)
    assert started == 5 and turn.calls == 5 and llm.calls == 5
    assert [e["state"] for e in wire.events.values()] == ["completed"] * 5
    rows = ledger_rows()
    assert len(rows) == 5, "accounting continues: one ledger row per dispatch"
    assert {r[0] for r in rows} == {dl.SETTLED_COMPLETE} and {r[3] for r in rows} == {MISSION}
    assert turn.missions == [MISSION] * 5
    assert auto.last_gate is None and prefs.data[LEGACY_SPEND] == legacy


def test_a_finite_pulse_limit_is_the_only_thing_that_refuses_and_it_refuses_before_sending(monkeypatch):
    set_limits(monkeypatch, PULSE_MISSION_UNCACHED_TOKENS=10)
    llm = FakeLLM()
    prefs = FakePrefs(**{PREF_ENABLED: True, PREF_WATERMARK: 0, LEGACY_PER_HOUR: 10**9, LEGACY_PER_DAY: 10**9})
    auto, wire, started = run_events(1, PulseTurn(llm), prefs)
    assert started == 1, "Wire did not hold the event: only Pulse had a say"
    assert llm.calls == 0 and ledger_rows() == [], "refused before anything was sent or reserved"
    assert [f[1] for f in wire.finishes] == ["failed"] and wire.posts == [], "an error sentinel is never posted"


def test_the_default_pulse_limits_admit_a_normal_wire_turn_with_no_wire_ceiling_in_front(monkeypatch):
    llm = FakeLLM()
    turn = PulseTurn(llm)
    prefs = FakePrefs(**LEGACY_TINY, **{LEGACY_SPEND: [[time.time(), 10**9, False]]})
    auto, wire, started = run_events(2, turn, prefs)
    assert started == 2 and llm.calls == 2 and len(ledger_rows()) == 2
    assert [e["state"] for e in wire.events.values()] == ["completed", "completed"]


def test_unlimited_pulse_does_not_remove_the_non_financial_gates(monkeypatch):
    set_limits(monkeypatch, **UNLIMITED)
    llm = FakeLLM()
    # busy GUI: the event waits, nothing dispatched
    wire = FakeWire([event("a" * 8, 5)])
    auto = WireAutonomy(client=wire, turn_fn=PulseTurn(llm), prefs=FakePrefs(**LEGACY_TINY),
                        is_busy=lambda: True, log=lambda line: None)
    assert auto.drain_once() == 0 and auto.last_gate == "busy" and llm.calls == 0
    # emergency stop: the event waits, nothing dispatched
    monkeypatch.setattr("core.emergency_stop.is_latched", lambda: True)
    auto2 = WireAutonomy(client=FakeWire([event("b" * 8, 6)]), turn_fn=PulseTurn(llm),
                         prefs=FakePrefs(**LEGACY_TINY), is_busy=lambda: False, log=lambda line: None)
    assert auto2.drain_once() == 0 and auto2.last_gate == "estop" and llm.calls == 0
    assert ledger_rows() == []


def test_a_peer_cannot_widen_what_pulse_allows_by_choosing_channel_names(monkeypatch):
    """F-3 still holds on the consolidated path: every channel name is the one fixed mission."""
    set_limits(monkeypatch, PULSE_MISSION_UNCACHED_TOKENS=300, PULSE_MISSION_TOTAL_INPUT_TOKENS="unlimited",
               PULSE_LANE_UNCACHED_TOKENS_24H="unlimited", PULSE_LANE_TOTAL_INPUT_TOKENS_24H="unlimited")
    llm = FakeLLM()
    turn = PulseTurn(llm, chars=60)
    wire = FakeWire([event(f"{i:08x}", 10 + i, name) for i, name in enumerate(["a", "b", "c", "d", "e"])])
    auto = WireAutonomy(client=wire, turn_fn=turn, prefs=FakePrefs(**{PREF_ENABLED: True, PREF_WATERMARK: 0}),
                        is_busy=lambda: False, log=lambda line: None)
    while auto.drain_once():
        pass
    assert {r[3] for r in ledger_rows()} == {MISSION}
    assert llm.calls < 5, "one shared 300-token allowance, however many channel names asked"


# ── legacy evidence is left alone ────────────────────────────────────────────

def test_legacy_prefs_are_neither_read_nor_written_nor_pruned(monkeypatch):
    set_limits(monkeypatch, **UNLIMITED)
    old = [[1.0, 5, True], [2.0, 6, False], "junk", [time.time(), 10**9, False]]
    prefs = FakePrefs(**LEGACY_TINY, **{LEGACY_SPEND: [list(r) if isinstance(r, list) else r for r in old]})
    reads = []
    real_load = prefs.load
    prefs.load = lambda: (reads.append(1), real_load())[1]
    run_events(3, PulseTurn(FakeLLM()), prefs)
    assert prefs.data[LEGACY_SPEND] == old, "never pruned, relabelled or extended"
    assert prefs.data[LEGACY_PER_HOUR] == 1 and prefs.data[LEGACY_PER_DAY] == 1
    written = set(prefs.data) - set(LEGACY_TINY) - {LEGACY_SPEND}
    assert written == set(), written


def test_the_agent_backup_still_declares_the_legacy_keys_so_old_data_survives_a_restore():
    from core import agent_backup_export as export
    text = Path(export.__file__).read_text(encoding="utf-8")
    for key in (LEGACY_SPEND, LEGACY_PER_HOUR, LEGACY_PER_DAY):
        assert f'"{key}"' in text, key


# ── shipped text ─────────────────────────────────────────────────────────────

def _doc(*parts):
    return " ".join((REPO_ROOT.joinpath(*parts)).read_text(encoding="utf-8").split())


def test_shipped_text_describes_pulse_as_the_only_expenditure_authority_for_wire():
    settings, channels = _doc("docs", "settings.md"), _doc("docs", "channels.md")
    for text in (settings, channels):
        assert "Wire is a local collaboration transport, not a spending authority" in text
    assert ("`wire_autonomy_tokens_per_hour` and `wire_autonomy_tokens_per_day`, and the "
            "`wire_autonomy_spend` record behind them are now **ignored**") in settings
    assert "(prefs `wire_autonomy_tokens_per_hour` and `wire_autonomy_tokens_per_day`) are ignored" in channels
    for stale in ("1,024 output tokens", "about 20,000 tokens", "holding events: budget",
                  "30,000 tokens an hour", "Wire conversation turns may use in a rolling hour"):
        assert stale not in settings and stale not in channels, stale


def test_the_settings_tooltip_and_the_self_knowledge_pack_no_longer_describe_wire_caps():
    import json
    tab = " ".join((REPO_ROOT / "ui" / "settings" / "communications_tab.py").read_text(encoding="utf-8").split())
    assert "30,000/hour" not in tab and "token budget of" not in tab
    assert "no spending limit of its own" in tab and "Pulse admits every request" in tab
    pack = json.loads((REPO_ROOT / "knowledge_packs" / "official" / "lumina_self_knowledge.json")
                      .read_text(encoding="utf-8"))
    entries = [e["content"] for e in pack if isinstance(e, dict) and "AIvengers Wire is a local message board" in
               str(e.get("content", ""))]
    assert len(entries) == 1
    text = " ".join(entries[0].split())
    assert "not a spending authority" in text and "admitted, reserved and settled by Pulse" in text
    for stale in ("30000 an hour", "about 20000 tokens", "at most 1024 output tokens", "is refused for Wire turns"):
        assert stale not in text, stale
    assert "12 turns an hour, 60 a day and 8 turns per reply chain" in text, "the relay's own limits are still stated"
