"""PULSE-TRANSPORT-COST-GUARD-01 (S1) -- dispatch ledger kernel.

Synthetic only: temporary ledger files, no backend, no network, no Qt."""
import multiprocessing
import os
import sqlite3
import threading

import pytest

from core import dispatch_ledger as dl

LIMITS = dl.Limits(mission_u=1_000, mission_t=10_000, lane_u=5_000, lane_t=50_000, breaker_threshold=3)
PROV = dl.Provenance("local_text_submission", None)


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def req(est=100, out=50, lane="openrouter", exempt=False, extra=0):
    return dl.DispatchRequest(lane=lane, backend=lane, model="m", cost_class="api_metered",
                              exempt=exempt, operation_kind="foreground_chat", phase="work",
                              est_input=est, max_output=out, extra_dispatches=extra)


def att(mission="chat:1", root="r1"):
    return dl.Attribution(mission, root, root)


@pytest.fixture
def path(tmp_path):
    return str(tmp_path / "root" / "ledger" / "dispatch_ledger.db")


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def L(path, clock):
    ledger = dl.DispatchLedger(path, clock=clock)
    yield ledger
    ledger.close()


def row(path, receipt):
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT state, expo_u, expo_t, usage_reasoning, http_status FROM dispatch "
                            "WHERE receipt_id=?", (receipt,)).fetchone()
    finally:
        conn.close()


def sent(L, request=None, attribution=None, limits=LIMITS):
    adm = L.admit(request or req(), attribution or att(), limits)
    assert isinstance(adm, dl.Admission), adm
    L.mark_sent(adm)
    return adm


# ── states and exposure ───────────────────────────────────────────────────

def test_reservation_is_estimate_plus_output_all_uncached(L, path):
    adm = L.admit(req(est=100, out=50), att(), LIMITS)
    assert row(path, adm.dispatch_id)[:3] == (dl.ADMITTED, 150, 100)


def test_extra_dispatch_doubles_the_reservation():
    assert req(est=100, out=50, extra=1).reserve_u == 300
    assert req(est=100, out=50, extra=1).reserve_t == 200


def test_settled_with_usage_books_the_provider_split(L, path):
    adm = sent(L)
    L.settle(adm, dl.SETTLED_COMPLETE, usage={"prompt_tokens": 90, "completion_tokens": 7,
                                              "prompt_tokens_details": {"cached_tokens": 60}})
    state, u, t, reasoning, _ = row(path, adm.dispatch_id)
    assert (state, u, t) == (dl.SETTLED_COMPLETE, 30 + 7, 90)
    assert reasoning is None  # absent is NULL, never 0


def test_missing_usage_keeps_the_reservation(L, path):
    adm = sent(L)
    L.settle(adm, dl.SETTLED_COMPLETE, usage=None)
    assert row(path, adm.dispatch_id)[:3] == (dl.SETTLED_USAGE_MISSING, 150, 100)


@pytest.mark.parametrize("status", [400, 401, 402, 403, 429])
def test_pre_inference_rejections_book_zero(L, path, status):
    adm = sent(L)
    L.settle(adm, dl.REJECTED_HTTP, http_status=status)
    assert row(path, adm.dispatch_id)[:3] == (dl.REJECTED_HTTP, 0, 0)


@pytest.mark.parametrize("status", [500, 502, 404, None])
def test_other_rejections_keep_the_input_side(L, path, status):
    adm = sent(L)
    L.settle(adm, dl.REJECTED_HTTP, http_status=status)
    assert row(path, adm.dispatch_id)[1:3] == (100, 100)


@pytest.mark.parametrize("outcome", [dl.TRANSPORT_UNKNOWN, dl.CANCELLED_UNKNOWN, dl.ERROR_UNKNOWN])
def test_unknown_outcomes_keep_the_full_reservation_forever(L, path, clock, outcome):
    adm = sent(L)
    L.settle(adm, outcome)
    clock.t += 365 * 86400  # a year later: still unknown, still counted in the mission
    assert row(path, adm.dispatch_id)[:3] == (outcome, 150, 100)
    assert L.exposure(mission_key="chat:1")["mission"] == (150, 100)


def test_mark_sent_refuses_a_row_that_is_no_longer_admitted(L):
    adm = L.admit(req(), att(), LIMITS)
    L.release_unsent(adm)
    with pytest.raises(dl.LedgerError):
        L.mark_sent(adm)


def test_settle_rejects_an_unknown_outcome_name(L):
    with pytest.raises(ValueError):
        L.settle(sent(L), "made_up")


# ── crash recovery ────────────────────────────────────────────────────────

def test_startup_releases_unsent_and_keeps_sent_as_crash_unknown(path, clock):
    first = dl.DispatchLedger(path, clock=clock)
    unsent = first.admit(req(), att(), LIMITS)
    in_flight = sent(first)
    first.close()
    second = dl.DispatchLedger(path, clock=clock)
    try:
        assert second.startup_reconciled == {"released_unsent": 1, "crash_unknown": 1}
        assert row(path, unsent.dispatch_id)[:3] == (dl.RELEASED_UNSENT, 0, 0)
        assert row(path, in_flight.dispatch_id)[:3] == (dl.CRASH_UNKNOWN, 150, 100)
    finally:
        second.close()


def test_a_late_receipt_may_still_settle_a_crash_unknown_row(path, clock):
    first = dl.DispatchLedger(path, clock=clock)
    adm = sent(first)
    first.close()
    second = dl.DispatchLedger(path, clock=clock)
    try:
        second.settle(adm, dl.SETTLED_COMPLETE, usage={"prompt_tokens": 10, "completion_tokens": 1})
        assert row(path, adm.dispatch_id)[0] == dl.SETTLED_COMPLETE
    finally:
        second.close()


# ── limits ────────────────────────────────────────────────────────────────

def test_mission_limit_spans_root_turns_and_restarts(path, clock):
    first = dl.DispatchLedger(path, clock=clock)
    sent(first, req(est=400, out=100), att(root="typed-continue-1"))
    first.close()
    second = dl.DispatchLedger(path, clock=clock)  # restart
    try:
        sent(second, req(est=300, out=100), att(root="typed-continue-2"))
        refused = second.admit(req(est=150, out=100), att(root="typed-continue-3"), LIMITS)
        assert refused == dl.Refusal(dl.R_MISSION_U)
    finally:
        second.close()


def test_mission_renew_is_repeatable_and_recorded(L, path):
    sent(L, req(est=900, out=50))
    assert L.admit(req(est=100, out=50), att(), LIMITS) == dl.Refusal(dl.R_MISSION_U)
    assert L.owner_renew_mission("chat:1", PROV) == 2
    assert isinstance(L.admit(req(est=100, out=50), att(), LIMITS), dl.Admission)
    assert L.owner_renew_mission("chat:1", PROV) == 3
    conn = sqlite3.connect(path)
    kinds = [r[0] for r in conn.execute("SELECT ingress_kind FROM event WHERE kind='mission_renewed'")]
    conn.close()
    assert kinds == ["local_text_submission"] * 2


def test_renew_never_touches_the_lane_window(L):
    limits = dl.Limits(None, None, lane_u=200, lane_t=None, breaker_threshold=3)
    sent(L, req(est=100, out=50), limits=limits)
    L.owner_renew_mission("chat:1", PROV)
    assert L.admit(req(est=100, out=50), att(), limits) == dl.Refusal(dl.R_LANE_U)


def test_lane_window_rolls_after_24h(L, clock):
    limits = dl.Limits(None, None, lane_u=200, lane_t=None, breaker_threshold=3)
    sent(L, req(est=100, out=50), att(mission="chat:a"), limits=limits)
    assert L.admit(req(est=100, out=50), att(mission="chat:b"), limits) == dl.Refusal(dl.R_LANE_U)
    clock.t += dl.LANE_WINDOW_SECONDS + 1
    assert isinstance(L.admit(req(est=100, out=50), att(mission="chat:b"), limits), dl.Admission)


def test_lane_window_survives_restart(path, clock):
    limits = dl.Limits(None, None, lane_u=200, lane_t=None, breaker_threshold=3)
    first = dl.DispatchLedger(path, clock=clock)
    sent(first, req(est=100, out=50), att(mission="chat:a"), limits=limits)
    first.close()
    second = dl.DispatchLedger(path, clock=clock)  # restart, other conversation
    try:
        assert second.admit(req(est=100, out=50), att(mission="chat:b"), limits) == dl.Refusal(dl.R_LANE_U)
    finally:
        second.close()


def test_total_input_limit_is_enforced_separately(L):
    limits = dl.Limits(None, mission_t=150, lane_u=None, lane_t=None, breaker_threshold=3)
    sent(L, req(est=100, out=0), limits=limits)
    assert L.admit(req(est=100, out=0), att(), limits) == dl.Refusal(dl.R_MISSION_T)


def test_exempt_local_dispatch_is_recorded_but_never_limited(L):
    limits = dl.Limits(1, 1, 1, 1, 3)
    adm = L.admit(req(est=10_000, out=10_000, exempt=True), att(), limits)
    assert isinstance(adm, dl.Admission)


# ── breaker ───────────────────────────────────────────────────────────────

def test_breaker_opens_on_the_third_consecutive_transport_failure(L):
    for n in range(1, 4):
        info = L.settle(sent(L, req(est=1, out=1)), dl.TRANSPORT_UNKNOWN, breaker_threshold=3)
        assert info["breaker_opened"] is (n == 3)
    assert L.admit(req(est=1, out=1), att(), LIMITS) == dl.Refusal(dl.R_BREAKER)
    assert isinstance(L.admit(req(est=1, out=1, lane="openai"), att(), LIMITS), dl.Admission)


def test_a_received_response_resets_the_consecutive_count(L):
    for outcome in (dl.TRANSPORT_UNKNOWN, dl.TRANSPORT_UNKNOWN, dl.REJECTED_HTTP,
                    dl.TRANSPORT_UNKNOWN, dl.TRANSPORT_UNKNOWN):
        L.settle(sent(L, req(est=1, out=1)), outcome, http_status=429, breaker_threshold=3)
    assert isinstance(L.admit(req(est=1, out=1), att(), LIMITS), dl.Admission)


def test_cancel_and_other_errors_do_not_count_toward_the_breaker(L):
    for outcome in (dl.TRANSPORT_UNKNOWN, dl.TRANSPORT_UNKNOWN, dl.CANCELLED_UNKNOWN, dl.ERROR_UNKNOWN):
        L.settle(sent(L, req(est=1, out=1)), outcome, breaker_threshold=3)
    assert isinstance(L.admit(req(est=1, out=1), att(), LIMITS), dl.Admission)


def test_owner_reset_closes_the_breaker_and_touches_no_dispatch_row(L, path):
    receipts = [sent(L, req(est=1, out=1)) for _ in range(3)]
    for adm in receipts:
        L.settle(adm, dl.TRANSPORT_UNKNOWN, breaker_threshold=3)
    before = [row(path, a.dispatch_id) for a in receipts]
    assert L.owner_reset_breaker("openrouter", dl.Provenance("telegram_relayed_text", "tg-1")) is True
    assert [row(path, a.dispatch_id) for a in receipts] == before
    assert isinstance(L.admit(req(est=1, out=1), att(), LIMITS), dl.Admission)
    conn = sqlite3.connect(path)
    ev = conn.execute("SELECT ingress_kind, ingress_event_id FROM event WHERE kind='breaker_reset'").fetchall()
    conn.close()
    assert ev == [("telegram_relayed_text", "tg-1")]


def test_breaker_survives_restart(path, clock):
    first = dl.DispatchLedger(path, clock=clock)
    for _ in range(3):
        first.settle(sent(first, req(est=1, out=1)), dl.TRANSPORT_UNKNOWN, breaker_threshold=3)
    first.close()
    second = dl.DispatchLedger(path, clock=clock)
    try:
        assert second.admit(req(est=1, out=1), att(), LIMITS) == dl.Refusal(dl.R_BREAKER)
    finally:
        second.close()


# ── owner resolution ──────────────────────────────────────────────────────

def test_resolve_unknown_changes_only_that_row_and_keeps_it(L, path):
    a, b = sent(L), sent(L)
    L.settle(a, dl.TRANSPORT_UNKNOWN)
    L.settle(b, dl.TRANSPORT_UNKNOWN)
    assert L.owner_resolve_unknown(a.dispatch_id, False, PROV) is True
    assert row(path, a.dispatch_id)[:3] == (dl.RESOLVED_UNCHARGED, 0, 0)
    assert row(path, b.dispatch_id)[:3] == (dl.TRANSPORT_UNKNOWN, 150, 100)
    assert L.owner_resolve_unknown(a.dispatch_id, True, PROV) is False  # not unknown any more


# ── restore ───────────────────────────────────────────────────────────────

def _mark_restored(path, restore_id="ab" * 16):
    """The restore engine's marker: private folders (700), as the engine makes them."""
    root = os.path.dirname(os.path.dirname(path))
    hist = os.path.join(root, "restore_history")
    os.makedirs(hist, mode=0o700, exist_ok=True)
    os.chmod(hist, 0o700)
    os.makedirs(os.path.join(hist, restore_id), mode=0o700, exist_ok=True)
    os.chmod(os.path.join(hist, restore_id), 0o700)


def test_a_restored_root_refuses_until_the_owner_acknowledges(path, clock):
    first = dl.DispatchLedger(path, clock=clock)
    first.close()
    _mark_restored(path)
    restored = dl.DispatchLedger(path, clock=clock)
    try:
        assert restored.admit(req(), att(), LIMITS) == dl.Refusal(dl.R_RESTORED)
        assert isinstance(restored.admit(req(exempt=True), att(), LIMITS), dl.Admission)
        assert restored.owner_acknowledge_restore(PROV) == ("ab" * 16,)
        conn = sqlite3.connect(path)
        detail = conn.execute("SELECT detail FROM event WHERE kind='restore_acknowledged'").fetchone()[0]
        conn.close()
        assert '"independently_verified": false' in detail
        assert isinstance(restored.admit(req(), att(), LIMITS), dl.Admission)
    finally:
        restored.close()


def test_a_marker_the_gate_would_refuse_still_refuses_billable_dispatch(path, clock):
    """The restore ids come from the Wire gate's own lister: a non-private
    or unrecognised entry under the marker folder is "unreadable", never
    silently skipped, and it must be acknowledged like any restore."""
    dl.DispatchLedger(path, clock=clock).close()
    root = os.path.dirname(os.path.dirname(path))
    os.makedirs(os.path.join(root, "restore_history", "not-a-restore-id"))
    os.chmod(os.path.join(root, "restore_history"), 0o755)  # not private
    L = dl.DispatchLedger(path, clock=clock)
    try:
        assert L.restore_ids == ("unreadable",)
        assert L.admit(req(), att(), LIMITS) == dl.Refusal(dl.R_RESTORED)
    finally:
        L.close()


def test_the_ledger_never_names_the_restore_history_folder():
    """S3B-01 pin, from the Pulse side: the ledger reads the marker only
    through core.wire_seat_gate.restore_marker_ids."""
    src = open(dl.__file__, encoding="utf-8").read()
    assert "restore_history" not in src and "HISTORY_DIRNAME" not in src
    assert "wire_seat_gate.restore_marker_ids(self.data_root)" in src


def test_restore_reconcile_is_an_idempotent_union(tmp_path, clock):
    live_path = str(tmp_path / "old_root" / "ledger" / "dispatch_ledger.db")
    live = dl.DispatchLedger(live_path, clock=clock)
    shared = sent(live)
    live.close()
    restored_path = str(tmp_path / "new_root" / "ledger" / "dispatch_ledger.db")
    import shutil
    os.makedirs(os.path.dirname(restored_path))
    shutil.copy(live_path, restored_path)  # the archive copy: shared row still SENT
    live = dl.DispatchLedger(live_path, clock=clock)  # newer life: it becomes crash_unknown...
    live.settle(shared, dl.SETTLED_COMPLETE, usage={"prompt_tokens": 20, "completion_tokens": 2})
    newer = sent(live)
    live.settle(newer, dl.TRANSPORT_UNKNOWN)
    live.close()
    _mark_restored(restored_path)
    restored = dl.DispatchLedger(restored_path, clock=clock)
    try:
        first = restored.owner_reconcile_restore(live_path, PROV)
        assert first["rows_added"] == 1 and first["rows_upgraded"] == 1
        again = restored.owner_reconcile_restore(live_path, PROV)
        assert again["rows_added"] == 0 and again["rows_upgraded"] == 0
        assert row(restored_path, shared.dispatch_id)[:3] == (dl.SETTLED_COMPLETE, 22, 20)
        assert row(restored_path, newer.dispatch_id)[:3] == (dl.TRANSPORT_UNKNOWN, 150, 100)
        conn = sqlite3.connect(restored_path)
        assert conn.execute("SELECT COUNT(*) FROM dispatch").fetchone()[0] == 2
        conn.close()
        assert isinstance(restored.admit(req(), att(), LIMITS), dl.Admission)
    finally:
        restored.close()


def test_reconcile_refuses_a_file_that_is_not_a_ledger(L, tmp_path):
    other = tmp_path / "other.db"
    conn = sqlite3.connect(str(other))
    conn.execute("CREATE TABLE meta (key TEXT, value TEXT)")
    conn.commit()
    conn.close()
    with pytest.raises(dl.LedgerError):
        L.owner_reconcile_restore(str(other), PROV)


# ── configuration and availability ───────────────────────────────────────

def test_missing_settings_resolve_to_the_ratified_defaults(monkeypatch):
    import config
    for key in dl.DEFAULTS:
        monkeypatch.delattr(config, key.upper(), raising=False)
    limits = dl.limits_from_config()
    assert (limits.mission_u, limits.mission_t, limits.lane_u, limits.lane_t, limits.breaker_threshold) == (
        60_000_000, 400_000_000, 40_000_000, 250_000_000, 3)


def test_only_the_literal_unlimited_disables_a_limit(monkeypatch):
    import config
    monkeypatch.setattr(config, "PULSE_LANE_UNCACHED_TOKENS_24H", "unlimited", raising=False)
    limits = dl.limits_from_config()
    assert limits.lane_u is None and limits.unlimited == ("pulse_lane_uncached_tokens_24h",)
    monkeypatch.setattr(config, "PULSE_LANE_UNCACHED_TOKENS_24H", "lots", raising=False)
    with pytest.raises(dl.LedgerError):
        dl.limits_from_config()


def test_a_corrupt_ledger_is_refused_and_left_in_place(tmp_path):
    path = tmp_path / "root" / "ledger" / "dispatch_ledger.db"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"this is not sqlite" * 100)
    with pytest.raises(Exception):
        dl.DispatchLedger(str(path))
    assert path.read_bytes() == b"this is not sqlite" * 100


# ── atomic admission (Lumina Condition 1) ────────────────────────────────

def test_two_threads_racing_the_last_sliver_admit_exactly_one(path):
    limits = dl.Limits(None, None, lane_u=1_000, lane_t=None, breaker_threshold=3)
    for _ in range(50):
        if os.path.exists(path):
            for suffix in ("", "-wal", "-shm"):
                if os.path.exists(path + suffix):
                    os.remove(path + suffix)
        seed = dl.DispatchLedger(path)
        sent(seed, req(est=700, out=150), limits=limits)  # 850 of 1000 used
        seed.close()
        barrier = threading.Barrier(2)
        results = []

        def racer():
            ledger = dl.DispatchLedger(path)  # its own connection
            barrier.wait()
            results.append(ledger.admit(req(est=100, out=50), att(), limits))
            ledger.close()

        threads = [threading.Thread(target=racer) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert sorted(type(r).__name__ for r in results) == ["Admission", "Refusal"]
        check = dl.DispatchLedger(path)
        assert check.exposure(lane="openrouter")["lane"][0] <= 1_000
        check.close()


def _process_racer(path, barrier, queue):
    ledger = dl.DispatchLedger(path)
    limits = dl.Limits(None, None, lane_u=1_000, lane_t=None, breaker_threshold=3)
    barrier.wait()
    queue.put(type(ledger.admit(req(est=100, out=50), att(), limits)).__name__)
    ledger.close()


def test_two_processes_racing_the_last_sliver_admit_exactly_one(path):
    limits = dl.Limits(None, None, lane_u=1_000, lane_t=None, breaker_threshold=3)
    seed = dl.DispatchLedger(path)
    sent(seed, req(est=700, out=150), limits=limits)
    seed.close()
    ctx = multiprocessing.get_context("fork")
    barrier, queue = ctx.Barrier(2), ctx.Queue()
    procs = [ctx.Process(target=_process_racer, args=(path, barrier, queue)) for _ in range(2)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(30)
    assert all(p.exitcode == 0 for p in procs)
    assert sorted(queue.get(timeout=5) for _ in range(2)) == ["Admission", "Refusal"]


def test_admit_refuses_when_the_write_lock_is_held_past_busy_timeout(path, monkeypatch):
    ledger = dl.DispatchLedger(path)
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        ledger._conn.execute("PRAGMA busy_timeout=50")
        with pytest.raises(dl.LedgerError):
            ledger.admit(req(), att(), LIMITS)
    finally:
        holder.execute("ROLLBACK")
        holder.close()
        ledger.close()


def test_urgent_settle_never_waits_on_a_held_lock(path):
    import time
    ledger = dl.DispatchLedger(path)
    adm = sent(ledger)
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        assert ledger.settle(adm, dl.CANCELLED_UNKNOWN, urgent=True) is None
        assert time.monotonic() - started < 1.0
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert row(path, adm.dispatch_id)[:3] == (dl.SENT, 150, 100)  # durable unresolved reservation
    ledger.close()
