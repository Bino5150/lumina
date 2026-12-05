"""PULSE-REFORGE-01 / R-F3-1 -- the peer-chosen Wire channel, recorded as a bounded label.

After F-3 every autonomous Wire turn is accounted under one fixed mission, so the
peer-chosen channel name no longer appears in the ledger. The owner still wants to
see WHICH channel a chatty peer is using. R-F3-1 records it as local forensic
evidence: one ``wire.autonomy.turn_started`` Flight Recorder event per autonomous
turn, carrying ``wire_peer_channel`` = ``core.peer_label.bounded_label(channel)``.

Pinned here (owner/peer constraints, #637 / #638 / #639):

* the label contract and its hostile-input battery (pure helper);
* placement: after the early stop checks, inside the fixed-attribution wrapper,
  immediately before the single turn call; the event means "attempt started";
* it never throws and never changes admission, attribution or the turn's arguments;
* NO NEW DATAFLOW: the peer prompt and the model-facing message are byte-identical
  with and without the telemetry, a hash-fallback label appears in neither, and
  the channel metadata the prompt already carries is untouched;
* local forensics only: the field is in no exported vocabulary, the event NAME is
  classified, and the REAL ZIP exporter drops the field and counts the omission.

Synthetic only: an in-memory Wire, the real ``WireAutonomy`` drain path, a real
``FlightRecorder`` on a scratch file, the real support-diagnostics exporter. No
provider, no network, no paid call."""
import ast
import hashlib
import json
import random
import re
import sqlite3
import time
import zipfile
from pathlib import Path

import pytest

from comms import wire_autonomy as WA
from comms.wire_autonomy import PREF_ENABLED, PREF_WATERMARK, WireAutonomy
from core import flight_recorder as fr
from core import peer_label as PL
from core import support_diagnostics as sd
from core.peer_label import bounded_label

REPO_ROOT = Path(__file__).resolve().parents[1]
WIRE_MODULE = REPO_ROOT / "comms" / "wire_autonomy.py"
LABEL_MODULE = REPO_ROOT / "core" / "peer_label.py"
EVENT = "wire.autonomy.turn_started"
FIXED_MISSION = "channel:wire-autonomy"
SHAPE = re.compile(r"[a-z0-9._-]{1,64}|x-[0-9a-f]{12}")


def digest12(raw: bytes) -> str:
    return "x-" + hashlib.sha256(raw).hexdigest()[:12]


# ── the pure helper ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", [
    "general", "dm.lumina", "reconnect-acceptance", "a", "0", ".", "-", "_", "..", "a.b-c.9", "peer_a",
    "a" * 64, "0123456789" * 6, "x-notahash", "x-0123456789abcdef",
])
def test_an_allowed_original_passes_through_unchanged(name):
    assert bounded_label(name) == name


@pytest.mark.parametrize("name", [
    "", "General", "PEER", "Peer_A", "peer@x", "peer:x", "peer x", " peer", "peer ", "a" * 65,
    "a" * 128, "a" * 10_000, "general\n", "\ngeneral", "gen\neral", "general\x00", "\t",
    "café", "日本語", "\U0001f600", "ｇeneral", "١٢", "gеneral",
    "K", "\ud800", "a\udfffb",
])
def test_everything_else_becomes_an_opaque_tag_of_the_original_bytes(name):
    label = bounded_label(name)
    assert label == digest12(name.encode("utf-8", "surrogatepass"))
    assert SHAPE.fullmatch(label) and label.startswith("x-") and len(label) == 14
    assert name not in label or name == ""


def test_the_original_is_never_stripped_lowercased_or_truncated_into_a_collision():
    labels = {n: bounded_label(n) for n in ("general", "General", "GENERAL", "general ", " general",
                                              "general\n", "a" * 64, "a" * 65, "a" * 66, "a" * 64 + "b")}
    assert len(set(labels.values())) == len(labels)
    assert labels["general"] == "general"
    assert labels["a" * 64] == "a" * 64
    assert labels["a" * 65] != "a" * 64, "truncation would have made these equal"
    assert labels["General"] != labels["general"], "lowercasing would have made these equal"
    assert labels["general\n"] != labels["general"], "a trailing newline must not pass a `$` match"


def test_missing_and_non_string_inputs_get_fixed_sentinel_tags():
    missing = bounded_label(None)
    other = bounded_label(5)
    assert missing == digest12(b"\xff\xfemissing")
    assert other == digest12(b"\xff\xfenot-a-string")
    assert missing != other
    for value in (5, 5.5, True, b"general", bytearray(b"general"), ["general"], ("general",),
                  {"channel": "general"}, object(), type, len, ...):
        assert bounded_label(value) == other
    # the sentinels are NOT valid UTF-8, so no str can ever hash to the same bytes
    for raw in (b"\xff\xfemissing", b"\xff\xfenot-a-string"):
        with pytest.raises(UnicodeDecodeError):
            raw.decode("utf-8")


def test_a_str_subclass_is_not_trusted_and_none_of_its_methods_run():
    calls = []

    class Sneaky(str):
        def __eq__(self, other):
            calls.append("eq")
            return True

        def __hash__(self):
            calls.append("hash")
            return 0

        def encode(self, *a, **k):
            calls.append("encode")
            return b"general"

        def __str__(self):
            calls.append("str")
            return "general"

        def lower(self):
            calls.append("lower")
            return "general"

    assert bounded_label(Sneaky("general")) == bounded_label(5)
    assert calls == []


def test_a_hostile_object_cannot_make_the_helper_raise_or_run_its_code():
    ran = []

    class Hostile:
        def __getattribute__(self, name):
            ran.append(name)
            raise RuntimeError("boom")

        def __str__(self):
            ran.append("str")
            raise RuntimeError("boom")

        __repr__ = __len__ = __iter__ = __hash__ = __eq__ = __str__

    assert bounded_label(Hostile()) == bounded_label(5)
    assert ran == []


def test_output_is_deterministic_stateless_and_always_one_of_two_shapes():
    rng = random.Random(20261204)
    alphabet = ("abcxyz0189._-" * 3 + "ABCXYZ_@: \t\n\r\x00\x7f" + "é日\U0001f600𐏿")
    seen = {}
    for _ in range(3000):
        name = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 90)))
        label = bounded_label(name)
        assert label == bounded_label(name)
        assert SHAPE.fullmatch(label), (name, label)
        if label == name:
            assert re.fullmatch(r"[a-z0-9._-]{1,64}", name)
        else:
            assert label == digest12(name.encode("utf-8", "surrogatepass"))
        if name in seen:
            assert seen[name] == label
        seen[name] = label
    fallback = {n: l for n, l in seen.items() if l.startswith("x-") and l != n}
    assert len(set(fallback.values())) == len(fallback), "distinct originals gave one tag"


def test_documented_limitation_a_peer_can_name_a_channel_like_a_tag():
    """Pinned so nobody mistakes the label for an identity: a channel literally named
    like another name's tag shares that label. The label is untrusted evidence."""
    tag = bounded_label("General")
    assert bounded_label(tag) == tag != "General"


def test_the_helper_module_is_standard_library_only_and_reads_no_state():
    tree = ast.parse(LABEL_MODULE.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported <= {"__future__", "hashlib", "re"}, imported
    assert PL.MAX_LABEL_CHARS == 64 and PL.FALLBACK_PREFIX == "x-" and PL.FALLBACK_HEX_CHARS == 12


# ── minimal fakes (shape-compatible with tests/test_wire_mission_class_01.py) ─

class FakePrefs:
    def __init__(self, **initial):
        self.data = dict(initial)

    def load(self):
        return dict(self.data)

    def update(self, mapping):
        self.data.update(mapping)
        return True


def event(aid, mid, channel, body="hi @lumina"):
    msg = {"id": mid, "message_uuid": f"u{mid}", "channel": channel, "sender": "tech",
           "transport_actor": "tech", "transport": "local-unix", "provenance": "direct",
           "authority": "peer", "owner": False, "body": body, "reply_to": None,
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
    """A scripted turn that records exactly what it was handed, the mission it ran
    under, and (when given a probe) what the recorder held at the moment of the call."""

    def __init__(self, probe=None):
        self.calls = []
        self.probe = probe

    def __call__(self, *, prompt, channel_id, suspension_token, on_usage):
        from core import dispatch_ledger
        att = dispatch_ledger.current_attribution()
        self.calls.append({"prompt": prompt, "channel_id": channel_id, "scope": suspension_token.scope,
                           "mission": att.mission_key if att else None,
                           "seen": self.probe() if self.probe else None})
        on_usage({"total_tokens": 10, "prompt_tokens": 5, "completion_tokens": 5})
        return {"success": True, "response": "ok"}

    def handed_over(self):
        return [{k: v for k, v in c.items() if k != "seen"} for c in self.calls]


def make_auto(channels, turn_fn=None, bodies=None):
    wire = FakeWire([event(f"{i:08x}", 10 + i, name, (bodies or {}).get(name, "hi @lumina"))
                     for i, name in enumerate(channels)])
    kwargs = {"turn_fn": turn_fn} if turn_fn is not None else {}
    auto = WireAutonomy(client=wire, prefs=FakePrefs(**{PREF_ENABLED: True, PREF_WATERMARK: 0}),
                        is_busy=lambda: False, log=lambda line: None, **kwargs)
    return auto, wire


def drain(channels, turn_fn=None, **kw):
    auto, wire = make_auto(channels, turn_fn, **kw)
    while auto.drain_once():
        pass
    return auto, wire


@pytest.fixture(autouse=True)
def pinned_fence_marker(monkeypatch):
    """render_prompt fences peer text with a fresh random marker (secrets.token_hex) on
    every call, so two renderings of one message are never byte-equal on their own. Pin
    it, or a byte-for-byte comparison would measure the marker instead of the telemetry."""
    monkeypatch.setattr(WA, "_fence_marker", lambda texts: "0123456789abcdef")


@pytest.fixture
def rec(tmp_path, monkeypatch):
    """A real FlightRecorder on a scratch file, installed as the process default."""
    db = tmp_path / "data" / "telemetry" / "flight_recorder.db"
    recorder = fr.FlightRecorder(db_path=str(db))
    assert recorder.enabled
    monkeypatch.setattr(fr, "_default_recorder", recorder)
    yield db
    try:
        recorder._conn.close()
    except Exception:
        pass


def rows(db, event_type=EVENT):
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return [(r[0], r[1], r[2], json.loads(r[3])) for r in conn.execute(
            "SELECT event_type, severity, provenance, fields_json FROM events WHERE event_type = ? ORDER BY seq",
            (event_type,))]
    finally:
        conn.close()


def labels(db):
    return [r[3]["wire_peer_channel"] for r in rows(db)]


# ── the event: what it records, and where ────────────────────────────────────

def test_one_event_per_autonomous_turn_with_the_bounded_label_and_nothing_else(rec):
    names = ["general", "dm.lumina", "Peer_A@x", "a" * 65, "zz-chatty.peer-1"]
    turn = Script()
    drain(names, turn)
    assert len(turn.calls) == len(names)
    got = rows(rec)
    assert len(got) == len(names)
    assert [r[3] for r in got] == [{"wire_peer_channel": bounded_label(n)} for n in names]
    assert {(r[0], r[1], r[2]) for r in got} == {(EVENT, "info", "machine")}
    assert [bounded_label(n) for n in names][2:4] == [digest12(b"Peer_A@x"), digest12(b"a" * 65)]


def test_the_event_precedes_the_turn_and_means_only_that_an_attempt_started(rec):
    turn = Script(probe=lambda: len(rows(rec)))
    drain(["general", "zz-chatty.peer-1"], turn)
    assert [c["seen"] for c in turn.calls] == [1, 2], "each event is recorded before its own turn runs"

    class Boom(Exception):
        pass

    def failing_turn(**kw):
        raise Boom()

    auto, wire = drain(["zz-failing.peer"], failing_turn)
    assert labels(rec)[-1] == "zz-failing.peer", "an attempt that then fails was still an attempt"
    assert all(e["state"] == "failed" for e in wire.events.values())


def test_no_event_when_the_turn_is_declined_before_it_starts(rec, monkeypatch):
    turn = Script()
    auto, wire = make_auto(["zz-stopped.peer"], turn)
    # the owner's stop arrives while the reply chain is being read: the existing early check wins
    monkeypatch.setattr(auto, "_reply_chain", lambda message: (auto._stop.set(), [])[1])
    auto.drain_once()
    assert turn.calls == []
    assert rows(rec) == []
    assert [e["state"] for e in wire.events.values()] == ["declined"]


def test_a_turn_is_unchanged_by_the_telemetry_prompt_arguments_scope_and_mission(rec, monkeypatch):
    """Admission and attribution are not touched: the turn is handed the same arguments and
    runs under the same fixed mission whether the telemetry works, raises, or is absent."""
    names = ["general", "Peer_A@x", "zz-chatty.peer-1"]
    on = Script()
    drain(names, on)

    def boom(*a, **k):
        raise RuntimeError("recorder down")

    with monkeypatch.context() as m:
        m.setattr(fr, "record_machine_event", boom)
        raising = Script()
        drain(names, raising)
    with monkeypatch.context() as m:
        m.setattr(WireAutonomy, "_record_turn_started", staticmethod(lambda message: None))
        absent = Script()
        drain(names, absent)

    assert on.handed_over() == raising.handed_over() == absent.handed_over()
    assert {c["mission"] for c in on.calls + raising.calls + absent.calls} == {FIXED_MISSION}
    assert [c["channel_id"] for c in on.calls] == [f"wire-{n}" for n in names]


@pytest.mark.parametrize("failure", [RuntimeError("x"), ValueError("misuse"), OSError("disk"),
                                     sqlite3.OperationalError("locked"), KeyError("k"), TypeError("t")])
def test_a_failing_recorder_never_breaks_a_turn(rec, monkeypatch, failure):
    def boom(*a, **k):
        raise failure

    monkeypatch.setattr(fr, "record_machine_event", boom)
    turn = Script()
    auto, wire = drain(["zz-chatty.peer-1"], turn)
    assert len(turn.calls) == 1
    assert [e["state"] for e in wire.events.values()] == ["completed"]
    assert [p["body"] for p in wire.posts] == ["ok"]


def test_a_failing_label_helper_never_breaks_a_turn(rec, monkeypatch):
    def boom(name):
        raise RuntimeError("helper down")

    monkeypatch.setattr(PL, "bounded_label", boom)
    turn = Script()
    auto, wire = drain(["zz-chatty.peer-1"], turn)
    assert len(turn.calls) == 1 and [e["state"] for e in wire.events.values()] == ["completed"]
    assert rows(rec) == []


def test_a_disabled_or_unwritable_recorder_is_a_silent_no_op(tmp_path, monkeypatch):
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x")
    dead = fr.FlightRecorder(db_path=str(blocker / "telemetry" / "flight_recorder.db"))
    assert dead.enabled is False
    monkeypatch.setattr(fr, "_default_recorder", dead)
    turn = Script()
    auto, wire = drain(["zz-chatty.peer-1"], turn)
    assert len(turn.calls) == 1 and [e["state"] for e in wire.events.values()] == ["completed"]


@pytest.mark.parametrize("message", [None, 5, "general", [], {}, {"channel": None}, {"channel": 5},
                                     {"channel": b"general"}, {"channel": "Peer_A@x"}])
def test_the_recording_method_tolerates_any_message_shape(rec, message):
    WireAutonomy._record_turn_started(message)
    got = labels(rec)
    if isinstance(message, dict):
        assert got == [bounded_label(message.get("channel"))]
    else:
        assert got == []


def test_the_secret_shaped_name_is_redacted_by_the_recorder_as_a_second_layer(rec):
    name = "sk-" + "a" * 28            # passes the label charset, so it is its own label
    assert bounded_label(name) == name
    drain([name], Script())
    stored = labels(rec)[0]
    assert name not in stored and "REDACTED" in stored.upper()


# ── NO NEW DATAFLOW: the label is never an input to a prompt ─────────────────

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


def run_real_path(monkeypatch, channels, mode):
    """The REAL _default_turn -> run_headless_turn -> LuminaAgent.chat, with a scripted
    model. Returns what the model-facing layer was handed, per channel."""
    from core.agent import LuminaAgent
    handed = []

    def scripted_impl(self, user_input, **kwargs):
        handed.append({"channel_id": self.channel_id, "user_input": user_input,
                       "kwargs": sorted(kwargs)})
        return "ok"

    monkeypatch.setattr(LuminaAgent, "_chat_impl", scripted_impl)
    with monkeypatch.context() as m:
        if mode == "raising":
            m.setattr(fr, "record_machine_event", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
        elif mode == "absent":
            m.setattr(WireAutonomy, "_record_turn_started", staticmethod(lambda message: None))
        auto, wire = drain(channels)
    return handed, wire


def test_the_model_facing_message_is_byte_identical_with_and_without_the_telemetry(
        rec, real_agent_cache, monkeypatch):
    names = ["general", "Peer_A@x", "a" * 65]
    on, wire_on = run_real_path(monkeypatch, names, "on")
    raising, _ = run_real_path(monkeypatch, names, "raising")
    absent, _ = run_real_path(monkeypatch, names, "absent")
    assert [h["channel_id"] for h in on] == [f"wire-{n}" for n in names]
    assert on == raising == absent
    assert len(labels(rec)) == len(names), "only the 'on' run records: 'raising' fails and 'absent' skips it"


def test_a_hash_fallback_label_appears_in_no_prompt_message_or_reply_but_the_name_still_does(
        rec, real_agent_cache, monkeypatch):
    names = ["Peer_A@x", "a" * 65, "Other:Chan"]
    handed, wire = run_real_path(monkeypatch, names, "on")
    tags = [bounded_label(n) for n in names]
    assert all(t.startswith("x-") for t in tags)
    blob = json.dumps([handed, wire.posts])
    for tag in tags:
        assert tag not in blob, "the generated label leaked into a model-facing path"
    # the metadata the peer prompt ALREADY carries is untouched (separate behaviour, not changed here)
    for name, h in zip(names, handed):
        assert f"#{name}" in h["user_input"]
    assert sorted(labels(rec)) == sorted(tags)


def test_a_pass_through_label_adds_no_new_field_to_the_prompt(rec):
    turn_on = Script()
    drain(["zz-chatty.peer-1"], turn_on)
    prompt = turn_on.calls[0]["prompt"]
    assert "wire_peer_channel" not in prompt and EVENT not in prompt
    # the channel metadata render_prompt ALREADY writes is untouched (a separate behaviour)
    assert "#zz-chatty.peer-1" in prompt
    with pytest.MonkeyPatch.context() as m:
        m.setattr(WireAutonomy, "_record_turn_started", staticmethod(lambda message: None))
        absent = Script()
        drain(["zz-chatty.peer-1"], absent)
    assert prompt == absent.calls[0]["prompt"], "the prompt differs with the telemetry present"
    assert prompt.count("zz-chatty.peer-1") == absent.calls[0]["prompt"].count("zz-chatty.peer-1")


def _functions(path):
    return {n.name: n for n in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            if isinstance(n, ast.FunctionDef)}


def test_no_prompt_assembly_function_can_reach_the_label_or_the_recorder_field():
    funcs = _functions(WIRE_MODULE)
    for name in ("render_prompt", "_render_message", "_format_message", "_fence_marker"):
        if name not in funcs:
            continue
        source = ast.unparse(funcs[name])
        for forbidden in ("bounded_label", "peer_label", "wire_peer_channel", "flight_recorder",
                          "record_machine_event", "_record_turn_started"):
            assert forbidden not in source, (name, forbidden)
    assert "render_prompt" in funcs and "_render_message" in funcs
    users = {name for name, fn in funcs.items() if "bounded_label" in ast.unparse(fn)}
    assert users == {"_record_turn_started"}


def test_the_recording_call_is_a_bare_statement_whose_result_nothing_reads():
    funcs = _functions(WIRE_MODULE)
    run_turn = funcs["_run_turn"]
    calls = [n for n in ast.walk(run_turn) if isinstance(n, ast.Call)
             and ast.unparse(n.func) == "self._record_turn_started"]
    assert len(calls) == 1
    statements = [n for n in ast.walk(run_turn) if isinstance(n, ast.Expr) and n.value is calls[0]]
    assert len(statements) == 1, "the call's result is used by an assignment, argument or condition"
    assert ast.unparse(calls[0]) == "self._record_turn_started(message)"


def test_the_event_is_inside_the_fixed_attribution_right_before_the_single_turn_call():
    run_turn = _functions(WIRE_MODULE)["_run_turn"]
    guarded = [w for w in ast.walk(run_turn) if isinstance(w, ast.With)
               and any(ast.unparse(i.context_expr).endswith("attribution(channel_id=MISSION_CHANNEL)")
                       for i in w.items)]
    assert len(guarded) == 1
    body = [ast.unparse(s) for s in guarded[0].body]
    assert body[0] == "self._record_turn_started(message)"
    assert body[1].startswith("result = self._turn_fn(")
    assert len(body) == 2
    # and after the existing early stop / admission check, which can still return first
    source = ast.unparse(run_turn)
    assert source.index("if early:") < source.index("_record_turn_started")


def test_the_recorded_fields_are_exactly_one_key_and_the_event_literal_is_unique():
    method = _functions(WIRE_MODULE)["_record_turn_started"]
    emits = [n for n in ast.walk(method) if isinstance(n, ast.Call)
             and ast.unparse(n.func).endswith("record_machine_event")]
    assert len(emits) == 1
    call = emits[0]
    assert isinstance(call.args[0], ast.Constant) and call.args[0].value == EVENT
    (fields,) = [k.value for k in call.keywords if k.arg == "fields"]
    assert [k.value for k in fields.keys] == ["wire_peer_channel"]
    assert [k.arg for k in call.keywords] == ["fields"]
    literal_emitters = {n.args[0].value for n in ast.walk(ast.parse(WIRE_MODULE.read_text(encoding="utf-8")))
                        if isinstance(n, ast.Call) and ast.unparse(n.func).endswith("record_machine_event")
                        and n.args and isinstance(n.args[0], ast.Constant)}
    assert literal_emitters == {EVENT}


# ── local forensics only: the support-diagnostics vocabulary and the real exporter ──

def test_the_event_name_is_classified_and_the_field_is_in_no_exported_vocabulary():
    assert EVENT in sd.EVENT_TYPES
    assert "wire_peer_channel" not in sd.NUMERIC_FIELDS
    assert "wire_peer_channel" not in sd.BOOL_FIELDS
    assert "wire_peer_channel" not in sd.ENUM_FIELDS
    for enum in sd.ENUM_FIELDS.values():
        assert not any(v.startswith("x-") or v == "zz-chatty.peer-1" for v in enum)


def test_the_real_zip_exporter_drops_the_label_and_counts_the_omission(tmp_path, monkeypatch):
    data = tmp_path / "data"
    db = data / "telemetry" / "flight_recorder.db"
    recorder = fr.FlightRecorder(db_path=str(db))
    assert recorder.enabled
    monkeypatch.setattr(fr, "_default_recorder", recorder)
    names = ["zz-chatty.peer-1", "Peer_A@x", "a" * 65, "Other:Chan"]
    try:
        turn = Script()
        drain(names, turn)
        assert len(turn.calls) == len(names)
        out = tmp_path / "support.zip"
        sd.export_support_diagnostics(out, data_dir=data, now=time.time() + 5)
    finally:
        recorder._conn.close()
    with zipfile.ZipFile(out) as z:
        payload = {n: z.read(n) for n in z.namelist()}
    manifest = json.loads(payload["manifest.json"])
    exported = [json.loads(line) for line in payload["flight-recorder.jsonl"].decode().splitlines() if line]
    started = [r for r in exported if r["event_type"] == EVENT]
    assert len(started) == len(names), "the event NAME is a classified category and is exported"
    assert all(r["fields"] == {} for r in started), "the label field is not part of any exported vocabulary"
    assert manifest["privacy"]["omitted_fields"] >= len(names), "each dropped field is counted"
    raw = b"\n".join(payload.values()).decode("utf-8", "replace")
    for name in names:
        assert name not in raw, name
        assert bounded_label(name) not in raw, (name, bounded_label(name))
    assert "wire_peer_channel" not in raw


def test_the_shipped_emitter_scanner_still_passes_with_the_new_event():
    """The repo's own source-only guard (every literal event name needs a privacy decision),
    pointed at this module's emitter, plus the real guard test itself."""
    import importlib.util
    path = REPO_ROOT / "tests" / "test_support_diagnostics.py"
    spec = importlib.util.spec_from_file_location("_support_diagnostics_scanner", path)
    scanner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(scanner)
    scanner.test_vocabulary_covers_shipped_emitter_literals()


def test_shipped_text_describes_the_label_and_its_limits():
    text = " ".join((REPO_ROOT / "docs" / "security.md").read_text(encoding="utf-8").split())
    assert "wire.autonomy.turn_started" in text
    for phrase in ("short **label**, not the raw name", "at most 64 lowercase letters, digits, dots, underscores or hyphens",
                   "opaque `x-` tag", "never an identity or a permission", "not added to any prompt",
                   "support-diagnostics export leaves it out"):
        assert phrase in text, phrase
