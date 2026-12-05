"""PULSE-REFORGE-01 (first U3/U4 slice) -- owner-selected cumulative limits, live.

Synthetic only: a temporary ledger and a temporary prefs.json, no backend, no
network, no provider, no Qt. The ledger stays the one accounting authority;
these tests pin that a limit can be chosen (finite, unlimited or the shipped
default) without a restart, that "unlimited" removes exactly one cumulative
limit and nothing else, that the choice is persisted and audited, that only
the desktop owner chat can make it, and that an existing installation keeps its
effective limits until the owner acts."""
import ast
import json
import os
import re
import types
import sqlite3
import subprocess
import threading

import pytest

import config
from core import dispatch_ledger as dl
from core import operator_ingress as oi
from core import persistence
from core import pulse_admin
from core import pulse_policy as pp

KEYS = {
    ("conversation", "uncached"): "pulse_mission_uncached_tokens",
    ("conversation", "total"): "pulse_mission_total_input_tokens",
    ("lane", "uncached"): "pulse_lane_uncached_tokens_24h",
    ("lane", "total"): "pulse_lane_total_input_tokens_24h",
}
PROV = dl.Provenance("local_text_submission", None)


@pytest.fixture
def prefs(tmp_path, monkeypatch):
    """A temporary prefs.json plus a running config that holds the shipped
    defaults (what an installation with no pulse_* keys runs)."""
    path = tmp_path / "memory" / "prefs.json"
    path.parent.mkdir(parents=True)
    monkeypatch.setattr(persistence, "PREFS_PATH", str(path))
    for key in (*KEYS.values(), "pulse_breaker_transport_failures"):
        monkeypatch.setattr(config, key.upper(), dl.DEFAULTS[key], raising=False)
    return path


def write_prefs(path, data):
    path.write_text(json.dumps(data))


def read_prefs(path):
    return json.loads(path.read_text())


def events(kind=None):
    if not os.path.exists(dl.ledger_path()):      # a no-op path never even opens the ledger
        return []
    conn = sqlite3.connect(dl.ledger_path())
    try:
        sql = "SELECT kind, ingress_kind, ingress_event_id, detail FROM event"
        args = ()
        if kind:
            sql += " WHERE kind=?"
            args = (kind,)
        return [(k, i, e, json.loads(d)) for k, i, e, d in conn.execute(sql + " ORDER BY at, rowid", args)]
    finally:
        conn.close()


def request(est=100, out=50, lane="openrouter"):
    return dl.DispatchRequest(lane=lane, backend=lane, model="m", cost_class="api_metered",
                              exempt=False, operation_kind="foreground_chat", phase="work",
                              est_input=est, max_output=out)


def admit(mission="chat:1", **kw):
    return dl.get_ledger().admit(request(**kw), dl.Attribution(mission, "r", "r"), dl.limits_from_config())


# ── parsing and validation ───────────────────────────────────────────────

@pytest.mark.parametrize("text,expected", [
    ("60000000", 60_000_000), ("60m", 60_000_000), ("60M", 60_000_000), ("1.5b", 1_500_000_000),
    ("250k", 250_000), ("1", 1), ("0.5m", 500_000), ("unlimited", dl.UNLIMITED),
    ("UNLIMITED", dl.UNLIMITED), (" Unlimited ", dl.UNLIMITED), ("default", None), ("Default", None),
])
def test_parse_accepts_numbers_the_word_unlimited_and_the_word_default(text, expected):
    assert pp.parse_value(text) == expected


@pytest.mark.parametrize("text", [
    "", " ", "0", "-5", "1.5", "abc", "none", "off", "null", "true", "nan", "inf", "1e9", "6o m",
    "60 m", "unlimited!", "unlim", "∞", "0m", "1.0000001k", str(10 ** 15 + 1), "1000t",
])
def test_parse_refuses_everything_else_and_never_guesses_unlimited(text):
    with pytest.raises(pp.PolicyError):
        pp.parse_value(text)


def test_a_pseudo_unlimited_number_is_refused_with_a_pointer_to_the_word():
    with pytest.raises(pp.PolicyError, match="unlimited"):
        pp.parse_value(str(10 ** 16))


def test_scope_and_kind_words_and_the_breaker_is_not_a_limit():
    assert pp.key_for("chat", "u")[2] == "pulse_mission_uncached_tokens"
    assert pp.key_for("provider", "total-input")[2] == "pulse_lane_total_input_tokens_24h"
    for bad in (("breaker", "uncached"), ("lane", "threshold"), ("", ""), ("lane", "breaker")):
        with pytest.raises(pp.PolicyError):
            pp.key_for(*bad)
    assert "pulse_breaker_transport_failures" not in pp.CEILINGS.values()


# ── live change, persistence, no restart ─────────────────────────────────

def test_a_finite_limit_applies_to_the_very_next_admission_without_a_restart(prefs):
    write_prefs(prefs, {"theme": "dark"})
    assert dl.limits_from_config().lane_u == 40_000_000
    result = pp.apply_change("lane", "uncached", "100", provenance=PROV)
    assert result["changed"] and result["from"] == 40_000_000 and result["to"] == 100
    assert dl.limits_from_config().lane_u == 100
    refused = admit(est=100, out=50)
    assert isinstance(refused, dl.Refusal) and refused.reason == dl.R_LANE_U
    assert read_prefs(prefs) == {"theme": "dark", "pulse_lane_uncached_tokens_24h": 100}


@pytest.mark.parametrize("scope,kind", list(KEYS))
def test_each_of_the_four_limits_is_selectable_and_only_that_one_changes(prefs, scope, kind):
    write_prefs(prefs, {})
    before = {k: getattr(config, k.upper()) for k in KEYS.values()}
    pp.apply_change(scope, kind, "12345", provenance=PROV)
    key = KEYS[(scope, kind)]
    for k in KEYS.values():
        assert getattr(config, k.upper()) == (12345 if k == key else before[k])
    assert read_prefs(prefs) == {key: 12345}
    assert getattr(config, "PULSE_BREAKER_TRANSPORT_FAILURES") == 3


def test_unlimited_removes_one_limit_and_accounting_continues(prefs):
    write_prefs(prefs, {})
    pp.apply_change("conversation", "uncached", "300", provenance=PROV)
    first = admit(est=100, out=50)
    assert isinstance(first, dl.Admission)
    assert isinstance(admit(est=100, out=50), dl.Admission)
    assert isinstance(admit(est=100, out=50), dl.Refusal)  # 450 > 300
    pp.apply_change("conversation", "uncached", "unlimited", provenance=PROV)
    assert dl.limits_from_config().mission_u is None
    for _ in range(20):
        assert isinstance(admit(est=100, out=50), dl.Admission)
    status = dl.get_ledger().status(mission_key="chat:1")
    assert status["mission"][0] == 22 * 150            # every reservation was recorded
    conn = sqlite3.connect(dl.ledger_path())
    assert conn.execute("SELECT COUNT(*) FROM dispatch WHERE state='admitted'").fetchone()[0] == 22
    conn.close()


def test_unlimited_for_one_limit_leaves_every_other_limit_enforced(prefs):
    write_prefs(prefs, {})
    pp.apply_change("conversation", "uncached", "unlimited", provenance=PROV)
    pp.apply_change("lane", "uncached", "200", provenance=PROV)
    assert isinstance(admit(est=100, out=50), dl.Admission)
    refused = admit(est=100, out=50)
    assert isinstance(refused, dl.Refusal) and refused.reason == dl.R_LANE_U
    pp.apply_change("lane", "uncached", "unlimited", provenance=PROV)
    pp.apply_change("conversation", "total", "100", provenance=PROV)
    refused = admit(est=100, out=50)
    assert isinstance(refused, dl.Refusal) and refused.reason == dl.R_MISSION_T


def test_unlimited_does_not_touch_the_breaker_unknown_custody_or_the_restore_gate(prefs):
    write_prefs(prefs, {})
    for scope, kind in KEYS:
        pp.apply_change(scope, kind, "unlimited", provenance=PROV)
    ledger = dl.get_ledger()
    adm = admit()
    ledger.mark_sent(adm)
    for _ in range(3):
        sent = admit()
        ledger.mark_sent(sent)
        ledger.settle(sent, dl.TRANSPORT_UNKNOWN, breaker_threshold=3)
    refused = admit()
    assert isinstance(refused, dl.Refusal) and refused.reason == dl.R_BREAKER
    # an unknown outcome keeps its full reservation, still counted with no limit selected
    assert ledger.status()["unknown"] and ledger.status()["lanes"]["openrouter"][0] > 0
    assert dl.limits_from_config().breaker_threshold == 3


def test_default_stores_null_and_means_the_shipped_default_never_unlimited(prefs):
    write_prefs(prefs, {})
    pp.apply_change("lane", "uncached", "100", provenance=PROV)
    pp.apply_change("lane", "uncached", "default", provenance=PROV)
    assert read_prefs(prefs) == {"pulse_lane_uncached_tokens_24h": None}
    assert config.PULSE_LANE_UNCACHED_TOKENS_24H is None
    assert dl.limits_from_config().lane_u == 40_000_000
    by = {(c.scope, c.kind): c for c in pp.describe()}
    assert by[("lane", "uncached")].source == "shipped default"


def test_changing_to_what_is_already_in_force_changes_nothing_and_records_nothing(prefs):
    write_prefs(prefs, {"pulse_lane_uncached_tokens_24h": 777})
    config.PULSE_LANE_UNCACHED_TOKENS_24H = 777
    before = prefs.read_bytes()
    result = pp.apply_change("lane", "uncached", "777", provenance=PROV)
    assert result["changed"] is False
    assert prefs.read_bytes() == before and events() == []
    write_prefs(prefs, {})
    config.PULSE_LANE_UNCACHED_TOKENS_24H = 40_000_000
    assert pp.apply_change("lane", "uncached", "default", provenance=PROV)["changed"] is False


def test_an_existing_installation_keeps_its_limits_until_the_owner_acts(prefs):
    """No migration, no key rename, no write at import or at describe()."""
    write_prefs(prefs, {"pulse_mission_uncached_tokens": 5_000_000,
                        "pulse_lane_total_input_tokens_24h": "unlimited", "theme": "dark"})
    config.PULSE_MISSION_UNCACHED_TOKENS = 5_000_000
    config.PULSE_LANE_TOTAL_INPUT_TOKENS_24H = "unlimited"
    before = prefs.read_bytes()
    limits = dl.limits_from_config()
    assert (limits.mission_u, limits.lane_t, limits.mission_t, limits.lane_u) == (
        5_000_000, None, 400_000_000, 40_000_000)
    pp.describe()
    pulse_admin.run("", ingress_kind="local_text_submission", mission_key="chat:1")
    pulse_admin.run("limits", ingress_kind="local_text_submission", mission_key="chat:1")
    assert prefs.read_bytes() == before
    assert events() == []


def test_a_limit_the_owner_never_set_is_the_finite_shipped_default(prefs):
    """Missing and null are the default (finite), never unlimited."""
    write_prefs(prefs, {"pulse_lane_uncached_tokens_24h": None})
    config.PULSE_LANE_UNCACHED_TOKENS_24H = None
    limits = dl.limits_from_config()
    assert limits.lane_u == 40_000_000 and limits.mission_u == 60_000_000 and limits.unlimited == ()


def test_an_invalid_running_value_still_refuses_paid_requests_and_can_be_repaired_live(prefs):
    write_prefs(prefs, {"pulse_lane_uncached_tokens_24h": "Unlimited"})
    config.PULSE_LANE_UNCACHED_TOKENS_24H = "Unlimited"      # wrong case: invalid, not unlimited
    with pytest.raises(dl.LedgerError):
        dl.limits_from_config()
    refused = dl.admit_dispatch(_FakeLLM(), operation_kind="foreground_chat", phase="work",
                                messages=[{"role": "user", "content": "x"}], tools=None, max_tokens=10)
    assert refused[0] is None and refused[1].reason == dl.R_CONFIG
    assert "INVALID" in pulse_admin.run("limits", ingress_kind="local_text_submission")
    reply = pulse_admin.run("limit lane uncached 50m", ingress_kind="local_text_submission",
                            may_set_policy=True)
    assert "is now 50M" in reply
    assert dl.limits_from_config().lane_u == 50_000_000      # no restart
    assert events(dl.POLICY_APPLIED)[0][3]["from"] == "invalid"


class _FakeLLM:
    name = "openrouter"
    display_name = "OpenRouter"
    base_url = "https://openrouter.ai/api/v1"

    def configured_model(self):
        return "m"


# ── failure handling: never half-applied, never destructive ──────────────

def test_an_unreadable_prefs_file_is_left_exactly_as_it_is_and_nothing_changes(prefs):
    prefs.write_bytes(b"{ this is not json")
    before = prefs.read_bytes()
    with pytest.raises(pp.PolicyError, match="could not be read"):
        pp.apply_change("lane", "uncached", "10", provenance=PROV)
    assert prefs.read_bytes() == before
    assert config.PULSE_LANE_UNCACHED_TOKENS_24H == 40_000_000
    assert events() == []
    prefs.write_text("[1, 2]")
    with pytest.raises(pp.PolicyError):
        pp.apply_change("lane", "uncached", "10", provenance=PROV)
    assert prefs.read_text() == "[1, 2]"


def test_a_ledger_that_cannot_record_the_intent_blocks_the_change(prefs, monkeypatch):
    write_prefs(prefs, {"a": 1})
    before = prefs.read_bytes()

    def broken():
        raise dl.LedgerError("down")
    monkeypatch.setattr(dl, "get_ledger", broken)
    with pytest.raises(pp.PolicyError, match="ledger could not record"):
        pp.apply_change("lane", "uncached", "10", provenance=PROV)
    assert prefs.read_bytes() == before and config.PULSE_LANE_UNCACHED_TOKENS_24H == 40_000_000


def test_a_failed_prefs_write_leaves_the_running_limit_and_records_an_abort(prefs, monkeypatch):
    write_prefs(prefs, {})
    monkeypatch.setattr(persistence, "save", lambda _p: False)
    with pytest.raises(pp.PolicyError, match="written"):
        pp.apply_change("lane", "uncached", "10", provenance=PROV)
    assert config.PULSE_LANE_UNCACHED_TOKENS_24H == 40_000_000
    kinds = [e[0] for e in events()]
    assert kinds == [dl.POLICY_INTENT, dl.POLICY_ABORTED]
    assert events(dl.POLICY_ABORTED)[0][3]["reason"] == "write_failed"


def test_a_missing_prefs_file_is_created_with_only_the_one_key(prefs):
    assert not prefs.exists()
    pp.apply_change("lane", "total", "9m", provenance=PROV)
    assert read_prefs(prefs) == {"pulse_lane_total_input_tokens_24h": 9_000_000}


def test_update_strict_never_injects_defaults_or_overwrites_an_unreadable_file(prefs):
    assert persistence.update_strict({"k": 1}) == "set"
    assert read_prefs(prefs) == {"k": 1}
    prefs.write_bytes(b"\xff\xfe not utf8")
    before = prefs.read_bytes()
    assert persistence.update_strict({"k": 2}) == "unreadable"
    assert prefs.read_bytes() == before
    assert persistence.read_strict() == ("unreadable", None)


# ── audit trail ──────────────────────────────────────────────────────────

def test_every_change_is_audited_with_provenance_previous_and_new_value(prefs):
    write_prefs(prefs, {})
    provenance = dl.Provenance("local_text_submission", "evt-1")
    pp.apply_change("lane", "uncached", "70m", provenance=provenance)
    pp.apply_change("lane", "uncached", "unlimited", provenance=provenance)
    pp.apply_change("lane", "uncached", "default", provenance=provenance)
    applied = events(dl.POLICY_APPLIED)
    assert [(a[3]["from"], a[3]["to"]) for a in applied] == [
        (40_000_000, 70_000_000), (70_000_000, "unlimited"), ("unlimited", "default")]
    assert all(a[1] == "local_text_submission" and a[2] == "evt-1" for a in applied)
    assert all(a[3]["key"] == "pulse_lane_uncached_tokens_24h" for a in applied)
    intents = events(dl.POLICY_INTENT)
    assert len(intents) == 3
    history = dl.get_ledger().policy_history(2)
    assert [h["detail"]["to"] for h in history] == ["default", "unlimited"]


def test_audit_rows_never_change_exposure_allotments_or_status_counts(prefs):
    write_prefs(prefs, {})
    ledger = dl.get_ledger()
    adm = admit()
    ledger.mark_sent(adm)
    before = (ledger.exposure(mission_key="chat:1", lane="openrouter"), ledger.status(mission_key="chat:1"))
    pp.apply_change("conversation", "uncached", "unlimited", provenance=PROV)
    after = (ledger.exposure(mission_key="chat:1", lane="openrouter"), ledger.status(mission_key="chat:1"))
    assert before == after


def test_policy_event_kinds_are_a_closed_set(prefs):
    with pytest.raises(ValueError):
        dl.get_ledger().record_policy_event("mission_renewed", PROV, {})


def test_audit_rows_survive_a_restore_reconcile_and_never_become_policy(prefs, tmp_path):
    write_prefs(prefs, {})
    pp.apply_change("lane", "uncached", "70m", provenance=PROV)
    other = tmp_path / "other" / "ledger" / "dispatch_ledger.db"
    twin = dl.DispatchLedger(str(other))
    twin.record_policy_event(dl.POLICY_APPLIED, PROV, {"key": "pulse_lane_uncached_tokens_24h",
                                                      "from": 1, "to": "unlimited"})
    twin.close()
    dl.get_ledger().owner_reconcile_restore(str(other), PROV)
    assert len(events(dl.POLICY_APPLIED)) == 2           # unioned, nothing lost
    assert dl.limits_from_config().lane_u == 70_000_000  # but the audit never decides the limit


def test_receipts_written_before_the_change_are_untouched(prefs):
    write_prefs(prefs, {})
    ledger = dl.get_ledger()
    for _ in range(3):
        adm = admit()
        ledger.mark_sent(adm)
        ledger.settle(adm, dl.SETTLED_COMPLETE,
                      usage={"prompt_tokens": 100, "completion_tokens": 10,
                             "prompt_tokens_details": {"cached_tokens": 60}})
    conn = sqlite3.connect(dl.ledger_path())
    snapshot = conn.execute("SELECT * FROM dispatch ORDER BY receipt_id").fetchall()
    pp.apply_change("lane", "uncached", "1m", provenance=PROV)
    pp.apply_change("lane", "uncached", "unlimited", provenance=PROV)
    assert conn.execute("SELECT * FROM dispatch ORDER BY receipt_id").fetchall() == snapshot
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "1"
    conn.close()


# ── in-flight semantics and concurrency ──────────────────────────────────

def test_a_request_already_sent_settles_normally_under_a_tightened_limit(prefs):
    write_prefs(prefs, {})
    ledger = dl.get_ledger()
    adm = admit(est=100, out=50)
    ledger.mark_sent(adm)
    pp.apply_change("lane", "uncached", "10", provenance=PROV)
    ledger.settle(adm, dl.SETTLED_COMPLETE, usage={"prompt_tokens": 100, "completion_tokens": 10})
    conn = sqlite3.connect(dl.ledger_path())
    assert conn.execute("SELECT state, expo_u FROM dispatch WHERE receipt_id=?",
                        (adm.dispatch_id,)).fetchone() == (dl.SETTLED_COMPLETE, 110)
    conn.close()
    assert isinstance(admit(), dl.Refusal)                # the NEXT admission sees the new limit


def test_admission_racing_a_limit_change_sees_the_old_or_the_new_never_garbage(prefs):
    write_prefs(prefs, {})
    stop = threading.Event()
    seen, errors = set(), []

    def reader():
        # a short wait per read: a bare busy loop would starve the writer of the GIL
        while not stop.wait(0.0005):
            try:
                seen.add(dl.limits_from_config().lane_u)
            except Exception as exc:                      # pragma: no cover - the assertion below reports it
                errors.append(repr(exc))

    threads = [threading.Thread(target=reader) for _ in range(4)]
    for t in threads:
        t.start()
    try:
        for i in range(30):
            pp.apply_change("lane", "uncached", "1000" if i % 2 else "2000", provenance=PROV)
    finally:
        stop.set()
        for t in threads:
            t.join()
    assert not errors and seen
    assert seen <= {40_000_000, 1000, 2000}
    assert read_prefs(prefs)["pulse_lane_uncached_tokens_24h"] == 1000


def test_a_saved_choice_is_read_back_the_way_startup_reads_it_and_gives_the_same_limit(prefs, monkeypatch):
    """config.py loads each key once at import with _p.get(key, default) and the
    ledger interprets it with _limit_value. Replay exactly that for every form
    the command can write, as a restart would."""
    write_prefs(prefs, {})
    forms = [("conversation", "uncached", "80m", 80_000_000), ("conversation", "total", "unlimited", None),
             ("lane", "uncached", "default", 40_000_000), ("lane", "total", "9b", 9_000_000_000)]
    for scope, kind, text, _ in forms:
        pp.apply_change(scope, kind, text, provenance=PROV)
    live = dl.limits_from_config()
    saved = read_prefs(prefs)
    for (scope, kind), key in KEYS.items():
        monkeypatch.setattr(config, key.upper(), saved.get(key, dl.DEFAULTS[key]), raising=False)
    restarted = dl.limits_from_config()
    assert restarted == live
    assert (restarted.mission_u, restarted.mission_t, restarted.lane_u, restarted.lane_t) == (
        80_000_000, None, 40_000_000, 9_000_000_000)


def test_long_owner_work_survives_any_cumulative_volume_when_no_limit_is_selected(prefs):
    """A parent chat plus child workers that carry its attribution, far past the
    shipped defaults' reach in request count, with every cumulative limit
    removed: every request is admitted, recorded and counted against ONE mission."""
    write_prefs(prefs, {})
    for scope, kind in KEYS:
        pp.apply_change(scope, kind, "unlimited", provenance=PROV)
    ledger = dl.get_ledger()
    limits = dl.limits_from_config()
    assert (limits.mission_u, limits.mission_t, limits.lane_u, limits.lane_t) == (None,) * 4
    parent = dl.Attribution("chat:42", "root", "turn")
    refused, errors = [], []

    def child():
        try:
            with dl.carrying_attribution(parent):
                for _ in range(100):
                    out = ledger.admit(request(est=2_000_000, out=50_000), dl.current_attribution(), limits)
                    (refused if isinstance(out, dl.Refusal) else []).append(out)
        except Exception as exc:                          # pragma: no cover - reported by the assertion
            errors.append(repr(exc))

    workers = [threading.Thread(target=child) for _ in range(4)]
    for w in workers:
        w.start()
    for _ in range(100):
        out = ledger.admit(request(est=2_000_000, out=50_000), parent, limits)
        if isinstance(out, dl.Refusal):
            refused.append(out)
    for w in workers:
        w.join()
    assert not errors and not refused
    used = ledger.status(mission_key="chat:42")["mission"]
    assert used == (500 * 2_050_000, 500 * 2_000_000)      # 1.025B U and 1.0B T: past every shipped default
    assert used[0] > dl.DEFAULTS["pulse_mission_uncached_tokens"]


# ── B1: unlimited changes refusal behaviour only ─────────────────────────

class _Clock:
    def __init__(self):
        self.t = 2_000_000.0

    def __call__(self):
        self.t += 1.0
        return self.t


def _drive(tmp_path, name, limits):
    """One fixed dispatch script (settled with a cached split, usage missing,
    a received 429, a received 500, transport unknowns that open the breaker,
    a cancelled request, an unsent release) against a fresh ledger under
    `limits`. Returns everything an observer could compare."""
    ledger = dl.DispatchLedger(str(tmp_path / name / "ledger" / "dispatch_ledger.db"), clock=_Clock())
    att = dl.Attribution("chat:7", "root", "turn")
    breaker_info = []

    def go(outcome=None, **kw):
        adm = ledger.admit(request(est=120, out=40), att, limits)
        assert isinstance(adm, dl.Admission), adm
        if outcome is None:
            ledger.release_unsent(adm)
            return
        ledger.mark_sent(adm)
        breaker_info.append(ledger.settle(adm, outcome, breaker_threshold=limits.breaker_threshold, **kw))

    go(dl.SETTLED_COMPLETE, usage={"prompt_tokens": 100, "completion_tokens": 9,
                                   "prompt_tokens_details": {"cached_tokens": 70},
                                   "completion_tokens_details": {"reasoning_tokens": 4}})
    go(dl.SETTLED_COMPLETE, usage=None)                          # usage missing: full reservation stays
    go(dl.REJECTED_HTTP, http_status=429)
    go(dl.REJECTED_HTTP, http_status=500)
    go(None)                                                     # admitted, never sent
    go(dl.CANCELLED_UNKNOWN, urgent=False)
    for _ in range(3):
        go(dl.TRANSPORT_UNKNOWN, exception_type="ConnectionError")
    rows = ledger.exposure(mission_key="chat:7", lane="openrouter")
    conn = sqlite3.connect(ledger.path)
    table = conn.execute(
        "SELECT state, operation_kind, phase, lane, mission_key, exempt, est_input, max_output, "
        "extra_dispatches, reserve_u, reserve_t, expo_u, expo_t, usage_input, usage_cached, "
        "usage_output, usage_reasoning, http_status, exception_type FROM dispatch "
        "ORDER BY admitted_at, rowid").fetchall()
    breakers = conn.execute("SELECT lane, consecutive, open FROM breaker").fetchall()
    kinds = conn.execute("SELECT kind FROM event ORDER BY at, rowid").fetchall()
    conn.close()
    status = ledger.status(mission_key="chat:7")
    status["unknown"] = [(u["state"], u["lane"], u["expo_u"], u["expo_t"]) for u in status["unknown"]]
    ledger.close()
    return {"table": table, "breakers": breakers, "events": kinds, "exposure": rows,
            "status": status, "breaker_info": breaker_info}


def test_unlimited_changes_refusals_only_never_settlement_unknowns_or_observation(tmp_path):
    big = dl.Limits(10 ** 15, 10 ** 15, 10 ** 15, 10 ** 15, 3)
    off = dl.Limits(None, None, None, None, 3, unlimited=tuple(sorted(dl.DEFAULTS))[:4])
    with_ceilings, without = _drive(tmp_path, "finite", big), _drive(tmp_path, "unlimited", off)
    assert with_ceilings == without
    states = [row[0] for row in without["table"]]
    assert states.count(dl.TRANSPORT_UNKNOWN) == 3 and dl.RELEASED_UNSENT in states
    assert dl.SETTLED_USAGE_MISSING in states and without["breakers"] == [("openrouter", 3, 1)]
    assert without["status"]["unknown"] and without["status"]["lanes"]["openrouter"][0] > 0


def test_a_limit_chosen_by_the_owner_is_the_only_difference_in_what_is_refused(tmp_path):
    ledger = dl.DispatchLedger(str(tmp_path / "r" / "ledger" / "dispatch_ledger.db"), clock=_Clock())
    att = dl.Attribution("chat:8", "r", "t")
    tight = dl.Limits(200, None, None, None, 3)
    off = dl.Limits(None, None, None, None, 3)
    assert isinstance(ledger.admit(request(est=100, out=50), att, tight), dl.Admission)
    assert isinstance(ledger.admit(request(est=100, out=50), att, tight), dl.Refusal)
    after = ledger.admit(request(est=100, out=50), att, off)
    assert isinstance(after, dl.Admission)
    assert ledger.status(mission_key="chat:8")["mission"] == (300, 200)   # both reservations counted
    ledger.close()


# ── authority ────────────────────────────────────────────────────────────

def test_only_a_genuine_desktop_text_envelope_may_set_policy():
    assert oi.may_set_pulse_policy(oi.local_text_submission())
    assert not oi.may_set_pulse_policy(oi.telegram_relayed_text("tg-1"))
    assert not oi.may_set_pulse_policy(oi.local_runtime_action("image_approval"))
    assert not oi.may_set_pulse_policy(oi.local_suspension_control("resume"))
    assert not oi.may_set_pulse_policy(oi.local_suspension_control(oi.SCHEDULE_ACTIVATION_ACTION))
    assert not oi.may_set_pulse_policy(None)
    assert not oi.may_set_pulse_policy("local_text_submission")
    assert not oi.may_set_pulse_policy(object())

    class Forged(oi.OperatorIngress):
        pass
    with pytest.raises(TypeError):
        Forged(oi.IngressKind.LOCAL_TEXT_SUBMISSION, None, object())


def test_the_other_pulse_actions_still_accept_telegram_but_limit_does_not():
    relayed = oi.telegram_relayed_text("tg-9")
    assert oi.may_control_pulse(relayed) and not oi.may_set_pulse_policy(relayed)


def test_a_command_without_desktop_authority_changes_nothing(prefs):
    write_prefs(prefs, {})
    before = prefs.read_bytes()
    for kwargs in ({"may_set_policy": False}, {}):
        reply = pulse_admin.run("limit lane uncached unlimited", ingress_kind="telegram_relayed_text",
                                ingress_event_id="tg-2", **kwargs)
        assert reply == pulse_admin.POLICY_DESKTOP_ONLY
    assert prefs.read_bytes() == before and events() == []
    assert dl.limits_from_config().lane_u == 40_000_000


def test_a_malformed_limit_command_changes_nothing_and_says_why(prefs):
    write_prefs(prefs, {})
    for text in ("limit", "limit lane", "limit lane uncached", "limit lane uncached 1 2",
                 "limit lane uncached none", "limit breaker 5", "limit lane uncached 0",
                 "limit nowhere uncached 10", "limit lane flavor 10"):
        reply = pulse_admin.run(text, ingress_kind="local_text_submission", may_set_policy=True)
        assert reply.startswith(("Usage:", "/pulse limit:")), text
        assert "Nothing was changed" in reply or reply.startswith("Usage:")
    assert read_prefs(prefs) == {} and events() == []


def test_no_tool_model_or_agent_module_can_reach_the_policy_writer():
    """The writer is reachable only from the owner /pulse command. A tracked-
    file scan: nothing under tools/, no agent/backend/headless/telegram code
    imports or names it."""
    try:
        listing = subprocess.run(["git", "ls-files", "*.py"], capture_output=True, text=True, check=True,
                                 cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__)))).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    allowed = {"core/pulse_policy.py", "core/pulse_admin.py"}
    offenders = []
    for rel in listing.split():
        if rel.startswith("tests/") or rel in allowed:
            continue
        path = os.path.join(root, rel)
        try:
            text = open(path, encoding="utf-8").read()
        except (OSError, UnicodeDecodeError):
            continue
        if re.search(r"(?<![A-Za-z0-9_])pulse_policy(?![A-Za-z0-9_])", text):
            offenders.append(rel)
    assert offenders == []
    admin = open(os.path.join(root, "core", "pulse_admin.py"), encoding="utf-8").read()
    main_window = open(os.path.join(root, "ui", "main_window.py"), encoding="utf-8").read()
    assert "may_set_policy=may_set_pulse_policy(ingress)" in main_window
    assert main_window.count("pulse_admin.run(") == 1 and "if not may_set_policy" in admin


def _real_command_pulse():
    """The shipped LuminaWindow._command_pulse, compiled from source without Qt,
    so the authority hand-off is tested on the real code, not a copy."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    tree = ast.parse(open(os.path.join(root, "ui", "main_window.py"), encoding="utf-8").read())
    node = next(f for c in tree.body if isinstance(c, ast.ClassDef) and c.name == "LuminaWindow"
                for f in c.body if isinstance(f, ast.FunctionDef) and f.name == "_command_pulse")
    module = ast.Module(body=[node], type_ignores=[])
    namespace = {"IngressKind": oi.IngressKind, "may_set_pulse_policy": oi.may_set_pulse_policy}
    exec(compile(module, "main_window._command_pulse", "exec"), namespace)
    return namespace["_command_pulse"]


def _fake_window(replies):
    return types.SimpleNamespace(
        _current_chat_id=1, _telegram_active_dispatch=None,
        chat_widget=types.SimpleNamespace(add_operator_message=replies.append))


def test_the_shipped_command_handler_grants_policy_authority_to_the_desktop_chat_only(prefs):
    write_prefs(prefs, {})
    handler = _real_command_pulse()
    replies = []
    window = _fake_window(replies)
    handler(window, "limit lane uncached unlimited", ingress=oi.telegram_relayed_text("tg-3"))
    assert replies == [pulse_admin.POLICY_DESKTOP_ONLY]
    assert read_prefs(prefs) == {} and dl.limits_from_config().lane_u == 40_000_000
    handler(window, "limit lane uncached unlimited", ingress=oi.local_runtime_action("image_approval"))
    assert replies[-1] == pulse_admin.POLICY_DESKTOP_ONLY
    handler(window, "limit lane uncached unlimited", ingress=oi.local_text_submission())
    assert "no limit (unlimited)" in replies[-1]
    assert dl.limits_from_config().lane_u is None            # live, no restart
    assert read_prefs(prefs) == {"pulse_lane_uncached_tokens_24h": "unlimited"}
    assert events(dl.POLICY_APPLIED)[0][1] == "local_text_submission"
    # the ordinary /pulse actions are unchanged for the relayed owner chat
    handler(window, "limits", ingress=oi.telegram_relayed_text("tg-4"))
    assert replies[-1].startswith("Pulse limits")


# ── status, limits view and refusal explanations ─────────────────────────

def test_status_shows_each_scope_its_source_and_that_unlimited_is_still_counted(prefs):
    write_prefs(prefs, {"pulse_mission_uncached_tokens": 9_000_000})
    config.PULSE_MISSION_UNCACHED_TOKENS = 9_000_000
    pp.apply_change("lane", "uncached", "unlimited", provenance=PROV)
    adm = admit()
    dl.get_ledger().mark_sent(adm)
    status = pulse_admin.run("", ingress_kind="local_text_submission", mission_key="chat:1")
    assert "not a dollar ceiling" in status
    assert "conversation limits (cumulative, per allotment): U 9M [owner setting]" in status
    assert "T 400M [shipped default]" in status
    assert "provider limits (rolling 24h): U no limit (unlimited) [owner setting]" in status
    assert "T 250M [shipped default]" in status
    assert "no limit selected, still counted" in status
    assert "% of its limit" in status                       # the finite ones show headroom
    assert "last limit change: pulse_lane_uncached_tokens_24h 40000000 -> unlimited" in status
    assert pulse_admin.run("limits", ingress_kind="local_text_submission",
                           mission_key="chat:1").startswith("Pulse limits")


def test_a_hand_edit_of_prefs_is_reported_as_pending_a_restart_not_silently_live(prefs):
    write_prefs(prefs, {"pulse_lane_uncached_tokens_24h": "unlimited"})   # edited while running
    by = {(c.scope, c.kind): c for c in pp.describe()}
    lane_u = by[("lane", "uncached")]
    assert lane_u.pending_restart and lane_u.effective == 40_000_000      # still enforcing the old one
    assert "applies after a restart" in pulse_admin.run("limits", ingress_kind="local_text_submission")
    assert dl.limits_from_config().lane_u == 40_000_000


def test_a_refusal_names_the_scope_the_numbers_and_the_real_remedy(prefs):
    write_prefs(prefs, {})
    pp.apply_change("conversation", "uncached", "300", provenance=PROV)
    admit(est=100, out=50)
    admit(est=100, out=50)
    refused = admit(est=100, out=50)
    assert isinstance(refused, dl.Refusal) and refused.reason == dl.R_MISSION_U
    assert refused == dl.Refusal(dl.R_MISSION_U)                # equality ignores the detail
    text = refused.text
    assert "this conversation's uncached-token allowance" in text
    assert "300 used" in text and "150 reserved by this request" in text and "> 300" in text
    assert "/pulse renew" in text and "/pulse limit conversation uncached" in text
    assert "/pulse limit lane" not in text

    pp.apply_change("lane", "uncached", "200", provenance=PROV)
    pp.apply_change("conversation", "uncached", "unlimited", provenance=PROV)
    lane_refused = admit(est=100, out=50, mission="chat:2")
    assert isinstance(lane_refused, dl.Refusal) and lane_refused.reason == dl.R_LANE_U
    text = lane_refused.text
    assert "24-hour uncached-token allowance for provider 'openrouter'" in text
    assert "leaves the window as it ages" in text
    assert "/pulse limit lane uncached" in text
    assert "/pulse renew" not in text                           # a renewal never renews a lane


def test_a_refusal_without_numbers_keeps_the_original_fixed_text():
    assert dl.Refusal(dl.R_LANE_U).text == dl.REFUSAL_TEXT[dl.R_LANE_U]
    assert dl.Refusal(dl.R_BREAKER).text == dl.REFUSAL_TEXT[dl.R_BREAKER]
    assert dl.Refusal(dl.R_LANE_U, {"garbage": 1}).text == dl.REFUSAL_TEXT[dl.R_LANE_U]


def test_renew_is_not_an_accounting_reset_and_records_nothing_when_no_limit_is_selected(prefs):
    write_prefs(prefs, {})
    ledger = dl.get_ledger()
    pp.apply_change("conversation", "uncached", "unlimited", provenance=PROV)
    pp.apply_change("conversation", "total", "unlimited", provenance=PROV)
    reply = pulse_admin.run("renew", ingress_kind="local_text_submission", mission_key="chat:1")
    assert "nothing to renew" in reply
    assert ledger.status(mission_key="chat:1")["mission_allotments"] == 1
    assert events("mission_renewed") == []
    # one conversation limit selected again: a renewal means something, and is recorded
    pp.apply_change("conversation", "total", "default", provenance=PROV)
    assert "2 allotments" in pulse_admin.run("renew", ingress_kind="local_text_submission",
                                             mission_key="chat:1")
    assert len(events("mission_renewed")) == 1


# ── Lumina review R1 / R2 ────────────────────────────────────────────────────

def test_with_invalid_limits_every_usage_line_says_so_and_none_claims_no_limit(prefs):
    """R1: the ceiling lines say INVALID; the usage lines must not stay silent or
    imply a limit-free state while paid requests are being refused."""
    write_prefs(prefs, {})
    adm = admit()
    dl.get_ledger().mark_sent(adm)
    config.PULSE_LANE_UNCACHED_TOKENS_24H = "Unlimited"       # wrong case: invalid, not unlimited
    for command in ("", "limits"):
        out = pulse_admin.run(command, ingress_kind="local_text_submission", mission_key="chat:1")
        usage = [l for l in out.splitlines() if l.startswith(("this conversation:", "provider openrouter"))]
        assert len(usage) == 2, out
        assert all(l.endswith("(limits invalid, paid requests refused)") for l in usage), out
        assert "no limit selected" not in out and "INVALID" in out


def test_with_valid_limits_the_usage_lines_do_not_carry_the_invalid_note(prefs):
    write_prefs(prefs, {})
    adm = admit()
    dl.get_ledger().mark_sent(adm)
    out = pulse_admin.run("limits", ingress_kind="local_text_submission", mission_key="chat:1")
    assert "limits invalid" not in out and "% of its limit" in out


def test_shipped_text_does_not_claim_every_paid_request_is_on_the_ledger():
    """R2: F-1 (the vision specialist's paid call is not ledgered) must be stated
    wherever the shipped text describes the ledger or `unlimited`."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    read = lambda *p: " ".join(open(os.path.join(root, *p), encoding="utf-8").read().split())
    security, settings = read("docs", "security.md"), read("docs", "settings.md")
    pack = read("knowledge_packs", "official", "lumina_self_knowledge.json")
    for name, text in (("security.md", security), ("settings.md", settings), ("self-knowledge pack", pack)):
        assert "vision specialist" in text and "ledgered" in text, name
    assert "Every request to a provider that might charge for it is first written" not in security
    assert "Before any request to a provider that might charge for it" not in pack
    assert "Before any request to a paid provider" not in settings
    assert "Every request is still written" not in settings
    assert "does not mean all spend is visible" in pack
    assert "not a statement that all spend is visible" in security
    assert "not a statement that all spend is visible" in settings


# ── Agent Backup compatibility (no new key, same classification) ─────────

def test_every_value_form_the_owner_command_writes_is_kept_by_the_backup_scrubber(prefs):
    from core import agent_backup_export as ex
    for value in ("123456789", "unlimited", "default"):
        write_prefs(prefs, {})
        pp.apply_change("lane", "uncached", value, provenance=PROV)
    stored = read_prefs(prefs)
    assert set(stored) <= (ex._PULSE_LIMIT_PREFS | {ex._PULSE_BREAKER_PREF})
    for key in KEYS.values():
        for value in (None, "unlimited", 1, 10 ** 12):
            assert ex._pref_disposition(key, value) == "keep"
        assert ex._pref_disposition(key, "Unlimited") == "unclassified"
    scrubbed, counts = ex._scrub_preferences_counts(json.dumps(
        {"pulse_lane_uncached_tokens_24h": None, "pulse_mission_uncached_tokens": "unlimited"}).encode())
    kept = json.loads(scrubbed)
    assert kept["pulse_lane_uncached_tokens_24h"] is None
    assert kept["pulse_mission_uncached_tokens"] == "unlimited"
    assert counts["omitted"] == 0 and counts["unclassified"] == 0


def test_the_policy_module_adds_no_prefs_key_and_no_ledger_schema():
    import inspect
    source = inspect.getsource(pp)
    assert set(pp.CEILINGS.values()) == set(KEYS.values())
    assert "CREATE TABLE" not in source and "ALTER TABLE" not in source
    assert dl.SCHEMA_VERSION == 1
