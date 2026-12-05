"""PULSE-TRANSPORT-COST-GUARD-01 (S1) -- durable dispatch ledger.

Every potentially billable provider request is written here BEFORE it is
sent, and settled after. The ledger reserves a conservative token exposure
for each request, refuses a request that would pass a mission or
provider-lane limit, keeps an ambiguous outcome's reservation (unknown is
never zero), and opens a per-lane breaker after consecutive transport
failures. Design: reports/PULSE-TRANSPORT-COST-GUARD-01/R0.1 + R0.2.

This is TOKEN accounting, not a dollar ceiling. Provider pricing is not
modelled here, and nothing in this module claims a monetary limit.

Not to be confused with ``memory/ledger.db`` (core/idempotency.py): that is
the rebuildable side-effect idempotency cache and is never archived. This
ledger (``DATA_DIR/ledger/dispatch_ledger.db``) is financial state: it is
captured by Agent Backup and fails closed.

Two counters, per scope:
  U  uncached exposure  = uncached input + output
  T  total input exposure = all input, cached included
A request counts at its full reservation (estimated input treated as all
uncached, plus its output allowance) until a received response replaces it
with the provider-reported split. Cached tokens come only from provider
receipts.

Scopes: per MISSION (cumulative; the chat a turn belongs to), and per
provider LANE (rolling 24 hours). Both are recomputed from rows, so they
survive typed continues, native recovery and restarts.

Invariants (I1-I8 of the design):
  * admit() runs the restore, breaker and limit checks and inserts the
    reservation in ONE ``BEGIN IMMEDIATE`` transaction, committed before it
    returns. No check is made outside the transaction that writes its
    result. mark_sent() and settle() are each one short transaction. No
    transaction is ever held across a network call.
  * A ledger that cannot be opened or written refuses billable dispatch.
  * ``*_unknown`` rows keep their reservation; only an owner resolution
    changes them, and the row is never deleted.
  * Owner reset/renew/resolve/acknowledge are recorded with the ingress
    kind and event id, never erase history and never replay anything.
  * The ledger never gates cancellation or the Emergency Stop:
    settle(urgent=True) never waits on a lock, and a failed write leaves the
    committed ``sent`` row as the durable unresolved reservation.
"""
from __future__ import annotations

import contextlib
import contextvars
import ipaddress
import json
import os
import socket
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlsplit

import config
from core import wire_seat_gate
from core.operator_commands import format_tokens

SCHEMA_VERSION = 1
LEDGER_KIND = "pulse_dispatch_ledger"
LEDGER_DIRNAME = "ledger"
LEDGER_FILENAME = "dispatch_ledger.db"
LANE_WINDOW_SECONDS = 24 * 3600

# Tests point this at a temporary file; None means DATA_DIR/ledger/...
LEDGER_PATH: Optional[str] = None

DEFAULTS = {
    "pulse_mission_uncached_tokens": 60_000_000,
    "pulse_mission_total_input_tokens": 400_000_000,
    "pulse_lane_uncached_tokens_24h": 40_000_000,
    "pulse_lane_total_input_tokens_24h": 250_000_000,
    "pulse_breaker_transport_failures": 3,
}
UNLIMITED = "unlimited"

# PULSE-REFORGE-01 -- audit event kinds for an owner ceiling change (rows in
# the existing event table; no schema change). The intent is committed before
# prefs.json is touched, so a crash leaves evidence; prefs.json stays the
# single source of the effective value.
POLICY_INTENT = "policy_change_intent"
POLICY_APPLIED = "policy_change_applied"
POLICY_ABORTED = "policy_change_aborted"
POLICY_EVENT_KINDS = frozenset({POLICY_INTENT, POLICY_APPLIED, POLICY_ABORTED})

# ── states ───────────────────────────────────────────────────────────────
ADMITTED = "admitted"
SENT = "sent"
SETTLED_COMPLETE = "settled_complete"
SETTLED_USAGE_MISSING = "settled_usage_missing"
REJECTED_HTTP = "rejected_http"
TRANSPORT_UNKNOWN = "transport_unknown"
CANCELLED_UNKNOWN = "cancelled_unknown"
ERROR_UNKNOWN = "error_unknown"
CRASH_UNKNOWN = "crash_unknown"
RELEASED_UNSENT = "released_unsent"
RESOLVED_CHARGED = "resolved_charged"
RESOLVED_UNCHARGED = "resolved_uncharged"

UNKNOWN_STATES = frozenset({TRANSPORT_UNKNOWN, CANCELLED_UNKNOWN, ERROR_UNKNOWN, CRASH_UNKNOWN})
RECEIVED_STATES = frozenset({SETTLED_COMPLETE, SETTLED_USAGE_MISSING, REJECTED_HTTP})
_SETTLE_OUTCOMES = RECEIVED_STATES | UNKNOWN_STATES - {CRASH_UNKNOWN}
# Union precedence when two copies of one receipt disagree (restore reconcile).
_RANK = {ADMITTED: 0, SENT: 1, **{s: 2 for s in UNKNOWN_STATES},
         RELEASED_UNSENT: 3, SETTLED_COMPLETE: 3, SETTLED_USAGE_MISSING: 3, REJECTED_HTTP: 3,
         RESOLVED_CHARGED: 4, RESOLVED_UNCHARGED: 4}

# A received HTTP status in this set is a pre-inference rejection by the
# providers' documented semantics, booked at zero exposure. That is a
# rejection-semantics rule, NOT a billing receipt. Any other status (5xx
# included) and a status-less provider error keep the input side booked.
ZERO_EXPOSURE_HTTP_STATUSES = frozenset({400, 401, 402, 403, 429})

# ── refusal reasons (fixed codes, never provider/model text) ─────────────
R_UNAVAILABLE = "ledger_unavailable"
R_RESTORED = "restored_pending_reconcile"
R_BREAKER = "breaker_open"
R_MISSION_U = "mission_uncached_limit"
R_MISSION_T = "mission_total_input_limit"
R_LANE_U = "lane_uncached_limit"
R_LANE_T = "lane_total_input_limit"
R_CONFIG = "limit_configuration_invalid"

REFUSAL_TEXT = {
    R_UNAVAILABLE: "the dispatch ledger is unavailable, so no paid request can be accounted for",
    R_RESTORED: ("this data folder was restored from a backup and its spending record has not been "
                 "reconciled yet (owner: /pulse restore reconcile <path> or /pulse restore acknowledge)"),
    R_BREAKER: ("this provider's circuit breaker is open after repeated transport failures "
                "(owner: /pulse reset <lane>)"),
    R_MISSION_U: "this conversation reached its uncached-token allowance (owner: /pulse renew)",
    R_MISSION_T: "this conversation reached its total-input-token allowance (owner: /pulse renew)",
    R_LANE_U: "this provider reached its 24-hour uncached-token allowance",
    R_LANE_T: "this provider reached its 24-hour total-input-token allowance",
    R_CONFIG: "a Pulse token limit in settings is invalid, so paid requests are refused",
}


class LedgerError(Exception):
    """The ledger could not do what was asked (I/O, schema, state)."""


@dataclass(frozen=True)
class Limits:
    mission_u: Optional[int]
    mission_t: Optional[int]
    lane_u: Optional[int]
    lane_t: Optional[int]
    breaker_threshold: int
    unlimited: tuple = ()


def _limit_value(key: str):
    raw = getattr(config, key.upper(), DEFAULTS[key])
    if raw is None:
        raw = DEFAULTS[key]
    if raw == UNLIMITED:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise LedgerError(R_CONFIG)
    return raw


def limits_from_config() -> Limits:
    """Shipped defaults unless the owner set a value; only the literal
    string "unlimited" disables a limit. Anything else invalid raises."""
    values = {k: _limit_value(k) for k in DEFAULTS}
    threshold = values["pulse_breaker_transport_failures"]
    if threshold is None or threshold < 1:
        raise LedgerError(R_CONFIG)
    return Limits(values["pulse_mission_uncached_tokens"], values["pulse_mission_total_input_tokens"],
                  values["pulse_lane_uncached_tokens_24h"], values["pulse_lane_total_input_tokens_24h"],
                  threshold, tuple(sorted(k for k, v in values.items() if v is None)))


# ── attribution (which mission / root turn a dispatch belongs to) ────────
@dataclass(frozen=True)
class Attribution:
    mission_key: Optional[str]
    root_turn_id: Optional[str] = None
    turn_id: Optional[str] = None


_ATTRIBUTION: contextvars.ContextVar = contextvars.ContextVar("pulse_attribution", default=None)


def current_attribution() -> Optional[Attribution]:
    return _ATTRIBUTION.get()


def begin_attribution(*, chat_id=None, channel_id=None, root_turn_id=None, turn_id=None):
    """Set this thread's attribution for one turn; returns a reset token.
    A chat-less nested turn (a subagent) inherits its parent's mission."""
    parent = _ATTRIBUTION.get()
    if chat_id is not None:
        mission = f"chat:{chat_id}"
    elif parent is not None and parent.mission_key:
        mission = parent.mission_key
    elif channel_id is not None:
        mission = f"channel:{channel_id}"
    else:
        mission = None
    return _ATTRIBUTION.set(Attribution(mission, root_turn_id, turn_id))


def end_attribution(token) -> None:
    try:
        _ATTRIBUTION.reset(token)
    except Exception:
        pass


@contextlib.contextmanager
def attribution(**kwargs):
    token = begin_attribution(**kwargs)
    try:
        yield
    finally:
        end_attribution(token)


@contextlib.contextmanager
def carrying_attribution(captured):
    """Re-enter, on another thread, an attribution captured at dispatch time.

    The attribution lives in a ContextVar, and a ThreadPoolExecutor worker does
    NOT inherit its submitter's context. Delegated background work therefore
    captures ``current_attribution()`` where it is created and re-enters it
    here, so a child turn started on the worker finds its parent's mission
    (begin_attribution() above inherits it) instead of minting a private
    mission with a fresh budget. Only the mission attribution crosses: no other
    context variable (execution scope, suspension token) is copied implicitly.

    ``None`` -- work created outside any attributed turn -- re-enters nothing,
    which is exactly today's behaviour for such work."""
    if captured is None:
        yield
        return
    if not isinstance(captured, Attribution):
        raise TypeError("carrying_attribution() takes a captured Attribution or None")
    token = _ATTRIBUTION.set(captured)
    try:
        yield
    finally:
        end_attribution(token)


# ── request description ──────────────────────────────────────────────────
BYTES_PER_TOKEN = 3  # same estimator as core.agent.TurnTokenBudget


def estimate_input_tokens(messages, tools) -> int:
    """ASCII bytes / 3 plus one token per other byte. Over-estimates real
    chat traffic (~4.1 bytes/token observed), the right side for a reserve."""
    try:
        blob = json.dumps([messages, tools], default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        blob = repr((messages, tools))
    raw = blob.encode("utf-8", "replace")
    ascii_bytes = len(blob.encode("ascii", "ignore"))
    return ascii_bytes // BYTES_PER_TOKEN + (len(raw) - ascii_bytes) + 1


@dataclass(frozen=True)
class DispatchRequest:
    lane: str
    backend: Optional[str]
    model: Optional[str]
    cost_class: str
    exempt: bool
    operation_kind: str
    phase: str
    est_input: int
    max_output: int
    extra_dispatches: int = 0

    @property
    def reserve_u(self) -> int:
        return (self.est_input + self.max_output) * (1 + self.extra_dispatches)

    @property
    def reserve_t(self) -> int:
        return self.est_input * (1 + self.extra_dispatches)


@dataclass(frozen=True)
class Admission:
    dispatch_id: str
    request: DispatchRequest
    recorded: bool = True


_LIMIT_REASONS = {
    R_MISSION_U: ("conversation", "uncached", "u"),
    R_MISSION_T: ("conversation", "total-input", "t"),
    R_LANE_U: ("provider", "uncached", "u"),
    R_LANE_T: ("provider", "total-input", "t"),
}
_LIMIT_SETTING = {R_MISSION_U: "conversation uncached", R_MISSION_T: "conversation total",
                  R_LANE_U: "lane uncached", R_LANE_T: "lane total"}


def _explain_limit(reason: str, detail) -> Optional[str]:
    """PULSE-REFORGE-01: what actually refused, in fixed words and numbers
    only (no provider, model or tool text). The allowance is passed by the
    REQUEST's reservation (estimated input counted as all uncached plus its
    output allowance), not necessarily by usage so far -- say so."""
    spec = _LIMIT_REASONS.get(reason)
    if spec is None or not isinstance(detail, dict):
        return None
    try:
        scope, kind, _ = spec
        used, reserve, ceiling = int(detail["used"]), int(detail["reserve"]), int(detail["ceiling"])
        setting = f"/pulse limit {_LIMIT_SETTING[reason]} <number|unlimited>"
        if scope == "conversation":
            allotments = int(detail.get("allotments", 1))
            return (f"this request would pass this conversation's {kind}-token allowance: "
                    f"{format_tokens(used)} used + {format_tokens(reserve)} reserved by this request "
                    f"> {format_tokens(ceiling)} ({allotments} allotment(s)) "
                    f"(owner: /pulse renew, or {setting})")
        return (f"this request would pass the 24-hour {kind}-token allowance for provider "
                f"'{detail.get('lane', 'unknown')}': "
                f"{format_tokens(used)} in the window + {format_tokens(reserve)} reserved by this "
                f"request > {format_tokens(ceiling)}; older use leaves the window as it ages "
                f"(owner: {setting})")
    except (KeyError, TypeError, ValueError):
        return None


@dataclass(frozen=True)
class Refusal:
    reason: str
    # The numbers behind a limit refusal. Never compared: Refusal(R_MISSION_U)
    # still equals a populated refusal of that reason.
    detail: Optional[dict] = field(default=None, compare=False, repr=False)

    @property
    def text(self) -> str:
        return _explain_limit(self.reason, self.detail) or REFUSAL_TEXT.get(self.reason, self.reason)


def _loopback_host(host: Optional[str]) -> bool:
    if not host:
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        pass
    if host.lower() != "localhost":
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    addresses = {info[4][0] for info in infos}
    try:
        return bool(addresses) and all(ipaddress.ip_address(a.split("%")[0]).is_loopback
                                       for a in addresses)
    except ValueError:
        return False


def is_verified_local(cost_class: str, base_url) -> bool:
    """Non-billable only with BOTH a local-compute backend class AND an
    effective endpoint on this machine (literal loopback address, or
    localhost resolving only to loopback). Evaluated per dispatch."""
    if cost_class != "local_compute" or not isinstance(base_url, str):
        return False
    try:
        return _loopback_host(urlsplit(base_url).hostname)
    except ValueError:
        return False


def describe(llm, *, operation_kind: str, phase: str, messages, tools, max_tokens) -> DispatchRequest:
    from core.backend_identity import identity_of_backend
    identity = identity_of_backend(llm)
    cost_class = getattr(identity.cost_class, "value", str(identity.cost_class))
    try:
        max_output = int(max_tokens) if max_tokens is not None else int(config.RESPONSE_RESERVE_TOKENS)
    except (TypeError, ValueError):
        max_output = int(config.RESPONSE_RESERVE_TOKENS)
    extra = getattr(llm, "MAX_INTERNAL_EXTRA_DISPATCHES", 0)
    lane = identity.backend_lane if isinstance(identity.backend_lane, str) and identity.backend_lane else "unknown"
    name = getattr(llm, "name", None)
    if not isinstance(cost_class, str):
        cost_class = "unknown_debit"
    return DispatchRequest(
        # An unidentifiable backend is accounted (and billable) as "unknown",
        # never refused for its identity alone and never exempt.
        lane=lane, backend=name if isinstance(name, str) else None,
        model=identity.model if isinstance(identity.model, str) else None, cost_class=cost_class,
        exempt=is_verified_local(cost_class, getattr(llm, "base_url", None)),
        operation_kind=operation_kind, phase=phase,
        est_input=estimate_input_tokens(messages, tools), max_output=max(0, max_output),
        extra_dispatches=extra if isinstance(extra, int) and extra > 0 else 0,
    )


# ── store ────────────────────────────────────────────────────────────────
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS dispatch (
        receipt_id TEXT PRIMARY KEY, incarnation TEXT NOT NULL,
        mission_key TEXT, root_turn_id TEXT, turn_id TEXT,
        operation_kind TEXT NOT NULL, phase TEXT NOT NULL,
        lane TEXT NOT NULL, backend TEXT, model TEXT, cost_class TEXT NOT NULL,
        exempt INTEGER NOT NULL, est_input INTEGER NOT NULL, max_output INTEGER NOT NULL,
        extra_dispatches INTEGER NOT NULL, reserve_u INTEGER NOT NULL, reserve_t INTEGER NOT NULL,
        state TEXT NOT NULL, admitted_at REAL NOT NULL, sent_at REAL, settled_at REAL,
        http_status INTEGER, exception_type TEXT,
        usage_input INTEGER, usage_cached INTEGER, usage_output INTEGER, usage_reasoning INTEGER,
        expo_u INTEGER NOT NULL, expo_t INTEGER NOT NULL,
        resolution_event TEXT)""",
    "CREATE INDEX IF NOT EXISTS dispatch_mission ON dispatch (mission_key)",
    "CREATE INDEX IF NOT EXISTS dispatch_lane ON dispatch (lane, admitted_at)",
    "CREATE INDEX IF NOT EXISTS dispatch_state ON dispatch (state)",
    """CREATE TABLE IF NOT EXISTS breaker (
        lane TEXT PRIMARY KEY, consecutive INTEGER NOT NULL, open INTEGER NOT NULL,
        opened_at REAL, changed_at REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS event (
        event_uid TEXT PRIMARY KEY, at REAL NOT NULL, kind TEXT NOT NULL,
        lane TEXT, mission_key TEXT, receipt_id TEXT, restore_id TEXT,
        ingress_kind TEXT, ingress_event_id TEXT, detail TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS event_kind ON event (kind, mission_key)",
    """CREATE TABLE IF NOT EXISTS restore_disposition (
        restore_id TEXT PRIMARY KEY, disposition TEXT NOT NULL, event_uid TEXT NOT NULL,
        at REAL NOT NULL)""",
)


@dataclass(frozen=True)
class Provenance:
    """Who asked for an owner action: the ingress envelope's kind and event."""
    ingress_kind: str
    ingress_event_id: Optional[str] = None


class DispatchLedger:
    """One per ledger file per process (see get_ledger())."""

    def __init__(self, path: str, *, data_root: Optional[str] = None, clock=time.time):
        self.path = path
        self.data_root = data_root if data_root is not None else os.path.dirname(os.path.dirname(path))
        self.clock = clock
        self._lock = threading.Lock()
        self._conn = self._open(path)
        self._init_schema()
        self.incarnation = self._meta("incarnation")
        self.startup_reconciled = self._reconcile_on_startup()
        self.restore_ids = self._scan_restore_ids()

    # connection plumbing ------------------------------------------------
    @staticmethod
    def _open(path: str, busy_ms: int = 5000) -> sqlite3.Connection:
        from core.test_isolation import refuse_if_production_path
        refuse_if_production_path(path)
        folder = os.path.dirname(path)
        os.makedirs(folder, mode=0o700, exist_ok=True)
        conn = sqlite3.connect(path, timeout=busy_ms / 1000.0, isolation_level=None,
                               check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(f"PRAGMA busy_timeout={int(busy_ms)}")
        return conn

    @contextlib.contextmanager
    def _txn(self, conn=None):
        """One BEGIN IMMEDIATE transaction. The shared connection is
        serialized by the in-process lock; a private connection (urgent
        settle) never takes that lock, so it can never queue behind another
        thread's admit that is itself waiting on busy_timeout."""
        private = conn is not None
        conn = conn or self._conn
        with (contextlib.nullcontext() if private else self._lock):
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")

    def _init_schema(self) -> None:
        with self._txn() as c:
            for stmt in _SCHEMA:
                c.execute(stmt)
            row = c.execute("SELECT value FROM meta WHERE key='kind'").fetchone()
            if row is None:
                c.execute("INSERT INTO meta VALUES ('kind', ?)", (LEDGER_KIND,))
                c.execute("INSERT INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
                c.execute("INSERT INTO meta VALUES ('incarnation', ?)", (uuid.uuid4().hex,))
            elif row[0] != LEDGER_KIND:
                raise LedgerError("not a Pulse dispatch ledger")
            version = c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if version is None or version[0] != str(SCHEMA_VERSION):
                raise LedgerError("unsupported dispatch ledger schema version")

    def _meta(self, key: str) -> Optional[str]:
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._conn.close()

    # startup / restore ---------------------------------------------------
    def _reconcile_on_startup(self) -> dict:
        """admitted (never marked sent) -> released_unsent: provably not sent.
        sent (never settled) -> crash_unknown: reservation retained."""
        now = self.clock()
        with self._txn() as c:
            released = c.execute(
                "UPDATE dispatch SET state=?, settled_at=?, expo_u=0, expo_t=0 WHERE state=?",
                (RELEASED_UNSENT, now, ADMITTED)).rowcount
            crashed = c.execute("UPDATE dispatch SET state=?, settled_at=? WHERE state=?",
                                (CRASH_UNKNOWN, now, SENT)).rowcount
        return {"released_unsent": released, "crash_unknown": crashed}

    def _scan_restore_ids(self) -> tuple:
        """Restore ids from the Wire gate's second restore marker, read through
        the gate's own lister (listed and lstat'ed only, never opened). This
        module never names the restore engine's history folder. Anything the
        gate would refuse counts as one unknown restore, "unreadable"."""
        return wire_seat_gate.restore_marker_ids(self.data_root)

    def restore_pending(self, conn=None) -> tuple:
        if not self.restore_ids:
            return ()
        conn = conn or self._conn
        done = {r[0] for r in conn.execute("SELECT restore_id FROM restore_disposition")}
        return tuple(r for r in self.restore_ids if r not in done)

    # exposure ------------------------------------------------------------
    @staticmethod
    def _sum(conn, where: str, args: tuple) -> tuple:
        row = conn.execute(f"SELECT COALESCE(SUM(expo_u),0), COALESCE(SUM(expo_t),0) FROM dispatch "
                           f"WHERE exempt=0 AND {where}", args).fetchone()
        return int(row[0]), int(row[1])

    def _mission_allotments(self, conn, mission_key: str) -> int:
        row = conn.execute("SELECT COUNT(*) FROM event WHERE kind='mission_renewed' AND mission_key=?",
                           (mission_key,)).fetchone()
        return 1 + int(row[0])

    def exposure(self, *, mission_key=None, lane=None, conn=None) -> dict:
        conn = conn or self._conn
        out = {}
        if mission_key is not None:
            out["mission"] = self._sum(conn, "mission_key=?", (mission_key,))
            out["mission_allotments"] = self._mission_allotments(conn, mission_key)
        if lane is not None:
            out["lane"] = self._sum(conn, "lane=? AND admitted_at>=?",
                                    (lane, self.clock() - LANE_WINDOW_SECONDS))
        return out

    # the three dispatch transactions --------------------------------------
    def admit(self, request: DispatchRequest, attribution: Optional[Attribution],
              limits: Limits) -> "Admission | Refusal":
        """Restore, breaker and limit checks plus the reservation INSERT, in
        one BEGIN IMMEDIATE transaction committed before returning. Any
        error -> LedgerError (the caller refuses billable dispatch)."""
        attribution = attribution or Attribution(None)
        dispatch_id = uuid.uuid4().hex
        now = self.clock()
        try:
            with self._txn() as c:
                if not request.exempt:
                    if self.restore_pending(c):
                        return Refusal(R_RESTORED)
                    row = c.execute("SELECT open FROM breaker WHERE lane=?", (request.lane,)).fetchone()
                    if row is not None and row[0]:
                        return Refusal(R_BREAKER)
                    if attribution.mission_key is not None:
                        u, t = self._sum(c, "mission_key=?", (attribution.mission_key,))
                        n = self._mission_allotments(c, attribution.mission_key)
                        if limits.mission_u is not None and u + request.reserve_u > limits.mission_u * n:
                            return Refusal(R_MISSION_U, {"used": u, "reserve": request.reserve_u,
                                                         "ceiling": limits.mission_u * n, "allotments": n})
                        if limits.mission_t is not None and t + request.reserve_t > limits.mission_t * n:
                            return Refusal(R_MISSION_T, {"used": t, "reserve": request.reserve_t,
                                                         "ceiling": limits.mission_t * n, "allotments": n})
                    u, t = self._sum(c, "lane=? AND admitted_at>=?",
                                     (request.lane, now - LANE_WINDOW_SECONDS))
                    if limits.lane_u is not None and u + request.reserve_u > limits.lane_u:
                        return Refusal(R_LANE_U, {"used": u, "reserve": request.reserve_u,
                                                  "ceiling": limits.lane_u, "lane": request.lane})
                    if limits.lane_t is not None and t + request.reserve_t > limits.lane_t:
                        return Refusal(R_LANE_T, {"used": t, "reserve": request.reserve_t,
                                                  "ceiling": limits.lane_t, "lane": request.lane})
                c.execute(
                    "INSERT INTO dispatch (receipt_id, incarnation, mission_key, root_turn_id, turn_id, "
                    "operation_kind, phase, lane, backend, model, cost_class, exempt, est_input, "
                    "max_output, extra_dispatches, reserve_u, reserve_t, state, admitted_at, "
                    "expo_u, expo_t) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (dispatch_id, self.incarnation, attribution.mission_key, attribution.root_turn_id,
                     attribution.turn_id, request.operation_kind, request.phase, request.lane,
                     request.backend, request.model, request.cost_class, int(request.exempt),
                     request.est_input, request.max_output, request.extra_dispatches,
                     request.reserve_u, request.reserve_t, ADMITTED, now,
                     request.reserve_u, request.reserve_t))
        except sqlite3.Error as exc:
            raise LedgerError(type(exc).__name__) from exc
        return Admission(dispatch_id, request)

    def mark_sent(self, admission: Admission) -> None:
        """Committed before the transport call. Raises LedgerError if the row
        is not exactly ADMITTED (the caller then must not send)."""
        try:
            with self._txn() as c:
                n = c.execute("UPDATE dispatch SET state=?, sent_at=? WHERE receipt_id=? AND state=?",
                              (SENT, self.clock(), admission.dispatch_id, ADMITTED)).rowcount
                if n != 1:
                    raise LedgerError("reservation is no longer admitted")
        except sqlite3.Error as exc:
            raise LedgerError(type(exc).__name__) from exc

    def release_unsent(self, admission: Admission) -> None:
        """An admitted reservation that was never marked sent."""
        with contextlib.suppress(Exception):
            with self._txn() as c:
                c.execute("UPDATE dispatch SET state=?, settled_at=?, expo_u=0, expo_t=0 "
                          "WHERE receipt_id=? AND state=?",
                          (RELEASED_UNSENT, self.clock(), admission.dispatch_id, ADMITTED))

    def settle(self, admission: Admission, outcome: str, *, usage=None, http_status=None,
               exception_type: Optional[str] = None, breaker_threshold: Optional[int] = None,
               urgent: bool = False) -> Optional[dict]:
        """Record how a sent request ended. urgent=True (cancel / E-stop)
        never waits on a lock: a failed write leaves the SENT row as the
        durable unresolved reservation. Returns breaker info, or None if
        nothing was written."""
        if outcome not in _SETTLE_OUTCOMES:
            raise ValueError(f"not a settle outcome: {outcome}")
        try:
            conn = self._open(self.path, busy_ms=0) if urgent else None
            try:
                return self._settle(conn, admission, outcome, usage, http_status, exception_type,
                                    breaker_threshold)
            finally:
                if conn is not None:
                    conn.close()
        except Exception:
            if urgent:
                return None
            raise

    def _settle(self, conn, admission, outcome, usage, http_status, exception_type, threshold):
        req = admission.request
        fields = _usage_fields(usage)
        if outcome == SETTLED_COMPLETE and fields is None:
            outcome = SETTLED_USAGE_MISSING
        if outcome == SETTLED_COMPLETE:
            inp, cached, out, _ = fields
            expo_u, expo_t = max(0, inp - cached) + out, inp
        elif outcome == REJECTED_HTTP:
            if isinstance(http_status, int) and http_status in ZERO_EXPOSURE_HTTP_STATUSES:
                expo_u = expo_t = 0
            else:
                expo_u = expo_t = req.reserve_t
        else:  # usage missing, or any unknown: the full reservation stays
            expo_u, expo_t = req.reserve_u, req.reserve_t
        info = {"breaker_opened": False}
        with self._txn(conn) as c:
            n = c.execute(
                "UPDATE dispatch SET state=?, settled_at=?, http_status=?, exception_type=?, "
                "usage_input=?, usage_cached=?, usage_output=?, usage_reasoning=?, expo_u=?, expo_t=? "
                "WHERE receipt_id=? AND state IN (?, ?)",
                (outcome, self.clock(), http_status if isinstance(http_status, int) else None,
                 exception_type, *(fields or (None, None, None, None)), expo_u, expo_t,
                 admission.dispatch_id, SENT, CRASH_UNKNOWN)).rowcount
            if n != 1 or req.exempt:
                return info if n == 1 else None
            if outcome == TRANSPORT_UNKNOWN:
                info["breaker_opened"] = self._count_transport_failure(c, req.lane, threshold)
            elif outcome in RECEIVED_STATES:
                c.execute("UPDATE breaker SET consecutive=0, changed_at=? WHERE lane=?",
                          (self.clock(), req.lane))
        return info

    def _count_transport_failure(self, c, lane: str, threshold: Optional[int]) -> bool:
        threshold = threshold or DEFAULTS["pulse_breaker_transport_failures"]
        now = self.clock()
        row = c.execute("SELECT consecutive, open FROM breaker WHERE lane=?", (lane,)).fetchone()
        consecutive = (row[0] if row else 0) + 1
        was_open = bool(row and row[1])
        opens = not was_open and consecutive >= threshold
        if row is None:
            c.execute("INSERT INTO breaker VALUES (?,?,?,?,?)",
                      (lane, consecutive, int(opens), now if opens else None, now))
        else:
            c.execute("UPDATE breaker SET consecutive=?, open=?, opened_at=COALESCE(?, opened_at), "
                      "changed_at=? WHERE lane=?",
                      (consecutive, int(was_open or opens), now if opens else None, now, lane))
        if opens:
            self._event(c, "breaker_opened", None, lane=lane,
                        detail={"consecutive_transport_failures": consecutive, "threshold": threshold})
        return opens

    # owner actions ---------------------------------------------------------
    def _event(self, c, kind: str, provenance: Optional[Provenance], **kw) -> str:
        uid = uuid.uuid4().hex
        c.execute("INSERT INTO event VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (uid, self.clock(), kind, kw.get("lane"), kw.get("mission_key"), kw.get("receipt_id"),
                   kw.get("restore_id"), provenance.ingress_kind if provenance else None,
                   provenance.ingress_event_id if provenance else None,
                   json.dumps(kw.get("detail") or {}, sort_keys=True)))
        return uid

    def record_policy_event(self, kind: str, provenance: Provenance, detail: dict) -> str:
        """PULSE-REFORGE-01: one audit row for an owner ceiling change. Uses the
        existing event table (no schema change); kinds are a closed set, and
        the row records the ingress kind and event id like every owner action.
        Raises LedgerError if it cannot be written."""
        if kind not in POLICY_EVENT_KINDS:
            raise ValueError(f"not a policy event kind: {kind}")
        try:
            with self._txn() as c:
                return self._event(c, kind, provenance, detail=detail)
        except sqlite3.Error as exc:
            raise LedgerError(type(exc).__name__) from exc

    def policy_history(self, limit: int = 5) -> list:
        """The newest applied owner ceiling changes, newest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT at, ingress_kind, detail FROM event WHERE kind=? ORDER BY at DESC LIMIT ?",
                (POLICY_APPLIED, int(limit))).fetchall()
        out = []
        for at, ingress_kind, detail in rows:
            try:
                parsed = json.loads(detail)
            except ValueError:
                parsed = {}
            out.append({"at": at, "ingress_kind": ingress_kind, "detail": parsed})
        return out

    def owner_reset_breaker(self, lane: str, provenance: Provenance) -> bool:
        """Close one lane's breaker. Never touches any dispatch row."""
        with self._txn() as c:
            row = c.execute("SELECT consecutive, open FROM breaker WHERE lane=?", (lane,)).fetchone()
            if row is None or not row[1]:
                return False
            c.execute("UPDATE breaker SET consecutive=0, open=0, opened_at=NULL, changed_at=? WHERE lane=?",
                      (self.clock(), lane))
            self._event(c, "breaker_reset", provenance, lane=lane,
                        detail={"consecutive_at_reset": row[0]})
        return True

    def owner_renew_mission(self, mission_key: str, provenance: Provenance) -> int:
        """One more default allotment for this mission. Repeatable; never
        touches dispatch rows or the lane window. Returns allotments now."""
        with self._txn() as c:
            self._event(c, "mission_renewed", provenance, mission_key=mission_key)
            return self._mission_allotments(c, mission_key)

    def owner_resolve_unknown(self, receipt_id: str, charged: bool, provenance: Provenance) -> bool:
        target = RESOLVED_CHARGED if charged else RESOLVED_UNCHARGED
        with self._txn() as c:
            row = c.execute("SELECT state FROM dispatch WHERE receipt_id=?", (receipt_id,)).fetchone()
            if row is None or row[0] not in UNKNOWN_STATES:
                return False
            uid = self._event(c, "unknown_resolved", provenance, receipt_id=receipt_id,
                              detail={"from_state": row[0], "resolution": target})
            if charged:
                c.execute("UPDATE dispatch SET state=?, resolution_event=? WHERE receipt_id=?",
                          (target, uid, receipt_id))
            else:
                c.execute("UPDATE dispatch SET state=?, resolution_event=?, expo_u=0, expo_t=0 "
                          "WHERE receipt_id=?", (target, uid, receipt_id))
        return True

    def owner_acknowledge_restore(self, provenance: Provenance) -> tuple:
        """The owner's STATEMENT that no newer ledger exists -- recorded
        before the post-restore refusal lifts. Not proof of anything."""
        with self._txn() as c:
            pending = self.restore_pending(c)
            for restore_id in pending:
                uid = self._event(c, "restore_acknowledged", provenance, restore_id=restore_id,
                                  detail={"statement": "owner states no newer ledger exists",
                                          "independently_verified": False})
                c.execute("INSERT INTO restore_disposition VALUES (?,?,?,?)",
                          (restore_id, "owner_acknowledged", uid, self.clock()))
        return pending

    def owner_reconcile_restore(self, other_path: str, provenance: Provenance) -> dict:
        """Idempotent union with another ledger file, by receipt id: missing
        rows are added, a shared row keeps the more advanced state (ties keep
        the larger exposure), events are unioned by uid, and each lane keeps
        its most recently changed breaker state. Nothing is discarded."""
        try:
            other = sqlite3.connect(f"file:{other_path}?mode=ro", uri=True)
        except sqlite3.Error as exc:
            raise LedgerError("the other ledger could not be opened read-only") from exc
        try:
            kind = other.execute("SELECT value FROM meta WHERE key='kind'").fetchone()
            version = other.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if not kind or kind[0] != LEDGER_KIND or not version or version[0] != str(SCHEMA_VERSION):
                raise LedgerError("the other file is not a recognized Pulse dispatch ledger")
            columns = [r[1] for r in other.execute("PRAGMA table_info(dispatch)")]
            rows = other.execute(f"SELECT {', '.join(columns)} FROM dispatch").fetchall()
            events = other.execute("SELECT * FROM event").fetchall()
            breakers = other.execute("SELECT * FROM breaker").fetchall()
        except sqlite3.Error as exc:
            raise LedgerError("the other ledger could not be read") from exc
        finally:
            other.close()
        added = upgraded = 0
        with self._txn() as c:
            mine = [r[1] for r in c.execute("PRAGMA table_info(dispatch)")]
            if mine != columns:
                raise LedgerError("the other ledger's dispatch layout differs")
            ri, si, ui = columns.index("receipt_id"), columns.index("state"), columns.index("expo_u")
            for row in rows:
                local = c.execute(f"SELECT {', '.join(columns)} FROM dispatch WHERE receipt_id=?",
                                  (row[ri],)).fetchone()
                if local is None:
                    c.execute(f"INSERT INTO dispatch VALUES ({', '.join('?' * len(columns))})", row)
                    added += 1
                    continue
                theirs, ours = _RANK.get(row[si], -1), _RANK.get(local[si], -1)
                if theirs > ours or (theirs == ours and row[si] != local[si] and row[ui] > local[ui]):
                    c.execute(f"DELETE FROM dispatch WHERE receipt_id=?", (row[ri],))
                    c.execute(f"INSERT INTO dispatch VALUES ({', '.join('?' * len(columns))})", row)
                    upgraded += 1
            for event in events:
                c.execute("INSERT OR IGNORE INTO event VALUES (?,?,?,?,?,?,?,?,?,?)", event)
            for lane, consecutive, is_open, opened_at, changed_at in breakers:
                local = c.execute("SELECT changed_at FROM breaker WHERE lane=?", (lane,)).fetchone()
                if local is None or changed_at > local[0]:
                    c.execute("INSERT OR REPLACE INTO breaker VALUES (?,?,?,?,?)",
                              (lane, consecutive, is_open, opened_at, changed_at))
            pending = self.restore_pending(c)
            for restore_id in pending:
                uid = self._event(c, "restore_reconciled", provenance, restore_id=restore_id,
                                  detail={"rows_added": added, "rows_upgraded": upgraded})
                c.execute("INSERT INTO restore_disposition VALUES (?,?,?,?)",
                          (restore_id, "reconciled", uid, self.clock()))
        return {"rows_added": added, "rows_upgraded": upgraded, "restores": pending}

    # status ----------------------------------------------------------------
    def status(self, *, mission_key=None) -> dict:
        with self._lock:
            c = self._conn
            out = {
                "breakers_open": [r[0] for r in c.execute("SELECT lane FROM breaker WHERE open=1")],
                "unknown": [dict(zip(("receipt_id", "state", "lane", "expo_u", "expo_t"), r))
                            for r in c.execute(
                                "SELECT receipt_id, state, lane, expo_u, expo_t FROM dispatch WHERE "
                                f"state IN ({','.join('?' * len(UNKNOWN_STATES))}) ORDER BY admitted_at",
                                tuple(sorted(UNKNOWN_STATES)))],
                "restore_pending": list(self.restore_pending(c)),
                "lanes": {},
            }
            since = self.clock() - LANE_WINDOW_SECONDS
            for (lane,) in c.execute("SELECT DISTINCT lane FROM dispatch WHERE exempt=0 AND admitted_at>=?",
                                     (since,)).fetchall():
                out["lanes"][lane] = self._sum(c, "lane=? AND admitted_at>=?", (lane, since))
            if mission_key is not None:
                out["mission"] = self._sum(c, "mission_key=?", (mission_key,))
                out["mission_allotments"] = self._mission_allotments(c, mission_key)
        return out


def _nonneg(value) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _usage_fields(usage) -> Optional[tuple]:
    """(input, cached, output, reasoning|None) from a provider usage dict, or
    None when input/output are not both reported. Absent is NULL, never 0."""
    if not isinstance(usage, dict):
        return None
    inp, out = _nonneg(usage.get("prompt_tokens")), _nonneg(usage.get("completion_tokens"))
    if inp is None or out is None:
        return None
    cached = _nonneg((usage.get("prompt_tokens_details") or {}).get("cached_tokens")) or 0
    reasoning = _nonneg((usage.get("completion_tokens_details") or {}).get("reasoning_tokens"))
    return inp, min(cached, inp), out, reasoning


# ── process-wide access ──────────────────────────────────────────────────
_LEDGERS: dict = {}
_LEDGERS_LOCK = threading.Lock()


def ledger_path() -> str:
    return LEDGER_PATH or os.path.join(config.DATA_DIR, LEDGER_DIRNAME, LEDGER_FILENAME)


def get_ledger() -> DispatchLedger:
    """The process's ledger for the current path. Raises LedgerError."""
    path = ledger_path()
    with _LEDGERS_LOCK:
        ledger = _LEDGERS.get(path)
        if ledger is None:
            try:
                ledger = DispatchLedger(path)
            except LedgerError:
                raise
            except Exception as exc:
                raise LedgerError(type(exc).__name__) from exc
            _LEDGERS[path] = ledger
        return ledger


def reset_for_tests() -> None:
    with _LEDGERS_LOCK:
        for ledger in _LEDGERS.values():
            ledger.close()
        _LEDGERS.clear()


# ── chokepoint helpers ───────────────────────────────────────────────────
def admit_dispatch(llm, *, operation_kind: str, phase: str, messages, tools, max_tokens):
    """Admit one dispatch (reservation committed). Returns (admission, None),
    (None, Refusal), or (Admission(recorded=False), None) for a verified-
    local dispatch the ledger could not record. Never raises: any failure
    for a potentially billable lane is a refusal (fail closed)."""
    try:
        request = describe(llm, operation_kind=operation_kind, phase=phase,
                           messages=messages, tools=tools, max_tokens=max_tokens)
    except Exception:
        return None, Refusal(R_UNAVAILABLE)
    try:
        limits = limits_from_config()
    except LedgerError:
        if request.exempt:
            return Admission("", request, recorded=False), None
        return None, Refusal(R_CONFIG)
    try:
        outcome = get_ledger().admit(request, current_attribution(), limits)
    except Exception:
        if request.exempt:
            return Admission("", request, recorded=False), None
        return None, Refusal(R_UNAVAILABLE)
    if isinstance(outcome, Refusal):
        return None, outcome
    return outcome, None


def mark_sent(admission: Admission) -> bool:
    """Commit SENT immediately before the transport call. False means do
    NOT send (the reservation is released as unsent). Never raises."""
    if not admission.recorded:
        return True
    try:
        get_ledger().mark_sent(admission)
        return True
    except Exception:
        release(admission)
        return admission.request.exempt


def release(admission: Optional[Admission]) -> None:
    """An admitted reservation that will not be sent (a later local refusal)."""
    if admission is None or not admission.recorded:
        return
    try:
        get_ledger().release_unsent(admission)
    except Exception:
        pass


def classify_exception(exc) -> tuple:
    """(outcome, http_status) for a dispatch that raised."""
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return TRANSPORT_UNKNOWN, None
    if isinstance(exc, RuntimeError):
        status = getattr(exc, "http_status", None)
        return REJECTED_HTTP, status if isinstance(status, int) and not isinstance(status, bool) else None
    return ERROR_UNKNOWN, None


def finish(admission: Optional[Admission], outcome: str, *, usage=None, http_status=None,
           exception_type=None, urgent: bool = False) -> Optional[dict]:
    """Settle one dispatch. Never raises; a failed write leaves the SENT row
    (startup reconcile turns it into crash_unknown, reservation kept)."""
    if admission is None or not admission.recorded:
        return None
    try:
        threshold = limits_from_config().breaker_threshold
    except LedgerError:
        threshold = None
    try:
        return get_ledger().settle(admission, outcome, usage=usage, http_status=http_status,
                                   exception_type=exception_type, breaker_threshold=threshold,
                                   urgent=urgent)
    except Exception:
        return None
