"""core/schedule_registry.py -- the durable scheduled-execution registry
(SUBAGENT-AND-SCHEDULED-EXECUTION-RESTORATION-01, Slice B1: FOUNDATION ONLY).

This module is persistence infrastructure and nothing else. It owns one
SQLite file, ``DATA_DIR/scheduler/registry.db``, and the rules for opening,
verifying, migrating and fencing it. It deliberately holds no behavior that
could run anything:

  * it does not create, edit, cut, queue, claim, run, settle or deliver a
    schedule or an occurrence (the tables for those exist, inert and empty,
    so the next slices need no registry migration; their transitions are
    added with those slices, not here);
  * it never starts a thread, never imports the agent, the task queue, a
    provider or a tool, and nothing in the product imports it yet, so with
    this module alone nothing can fire, by construction rather than by flag;
  * it never reaches the Pulse dispatch ledger or any provider budget.

What it does provide:

  1. The registry file: a versioned schema, strict structural verification at
     every open, a quick integrity check, and refusal (never silent repair,
     never silent recreation over damage) of anything damaged, foreign, newer
     than this release or of an unknown shape. A refusal NEVER modifies the
     registry file: inspection opens it read-only first.
  2. Versioned migration machinery: an ordered, currently empty chain; every
     step runs inside one BEGIN IMMEDIATE transaction after a verified
     point-in-time safety copy (integrity_check, row counts, sha256 record),
     and rolls back whole on any failure.
  3. Host ownership binding. The registry records which soul (the
     authenticated soul id of the suspension store, via
     ``suspension_runtime.soul_id``) and which machine (the same install
     fingerprint the Browser Companion uses) it belongs to.
  4. Restore pause. A registry that arrives by Restore, or whose soul/machine
     does not match this one, opens PAUSED and stays paused until the owner
     activates it, desktop-locally, with a genuine local operator envelope.
     Nothing in Restore, in migration or in opening can lift the pause.

Honest limits, stated where they matter. The binding is ACCIDENT PREVENTION,
not security: a machine fingerprint can be copied. It is LOCAL OWNERSHIP
FENCING: it stops one machine's registry from silently executing on another
machine after a restore or a copy that left evidence. It is NOT cross-machine
execution exclusion and promises no distributed exactly-once anything: a data
root copied with cp/rsync onto a machine with the same install fingerprint,
or two machines sharing one live synced folder, are undetectable here and
unsupported. The fingerprint source is Linux's /etc/machine-id; any host that
cannot read one stays paused as ``unidentified`` rather than guessing.
"""
from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Callable, Optional

import config
from core import operator_ingress, wire_seat_gate

# ── identity of the file ─────────────────────────────────────────────────
REGISTRY_KIND = "schedule_registry"
SCHEMA_VERSION = 1
REGISTRY_DIRNAME = "scheduler"
REGISTRY_FILENAME = "registry.db"
PREMIGRATION_DIRNAME = "premigration"
#: Test seam, like dispatch_ledger.LEDGER_PATH: a full path overriding the default.
REGISTRY_PATH: Optional[str] = None

# ── activation states (owner_binding.activation) ─────────────────────────
ACTIVE = "active"
PAUSED_RESTORED = "paused_restored"
PAUSED_MISMATCH = "paused_mismatch"
PAUSED_OWNER = "paused_owner"
UNIDENTIFIED = "unidentified"
ACTIVATIONS = (ACTIVE, PAUSED_RESTORED, PAUSED_MISMATCH, PAUSED_OWNER, UNIDENTIFIED)
#: Activations that only an explicit desktop-local owner action may leave.
STICKY_PAUSES = frozenset({PAUSED_RESTORED, PAUSED_MISMATCH, UNIDENTIFIED})

#: Pseudo restore id the Wire gate's lister returns when it could not read a
#: restore marker (fail closed): this module treats it as ALWAYS pending.
_UNREADABLE = "unreadable"

# ── refusal codes (stable, content-free) ─────────────────────────────────
E_UNSAFE_PATH = "unsafe_path"
E_UNREADABLE = "unreadable"
E_INTEGRITY = "integrity_failed"
E_NOT_REGISTRY = "not_a_registry"
E_WRONG_KIND = "wrong_kind"
E_VERSION_INVALID = "schema_version_invalid"
E_UNSUPPORTED = "unsupported_version"
E_NO_PATH = "no_migration_path"
E_MALFORMED = "schema_malformed"
E_MIGRATION = "migration_failed"
E_COPY = "safety_copy_failed"
E_BUSY = "busy"
E_CLOSED = "closed"


class RegistryError(Exception):
    """A refusal. ``code`` is stable and content-free; the message may name a
    schema version number but never file contents, ids or paths of state."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class ActivationRefused(Exception):
    """Activation was refused. ``code`` is stable and content-free."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


# ── the schema (version 1) ───────────────────────────────────────────────
# B2/B3 tables are created inert: this slice never writes a row to them.
_SCHEMA = (
    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE schedule (
  schedule_id TEXT PRIMARY KEY CHECK (length(schedule_id)=20 AND schedule_id GLOB 'sch_[0-9a-f]*'),
  name        TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 200),
  state       TEXT NOT NULL CHECK (state IN ('active','paused','removed')),
  authorization TEXT NOT NULL CHECK (authorization IN ('owner','proposal')),
  revision    INTEGER NOT NULL DEFAULT 1,
  definition  TEXT NOT NULL,
  trigger     TEXT NOT NULL,
  missed_policy TEXT NOT NULL CHECK (missed_policy IN ('coalesce','run_once','skip')),
  valid_until REAL, max_lateness_s REAL,
  overlap_policy TEXT NOT NULL DEFAULT 'single_flight' CHECK (overlap_policy IN ('single_flight','skip_if_running')),
  notify      TEXT NOT NULL,
  origin_chat_id INTEGER,
  created_at REAL NOT NULL, created_ingress_kind TEXT NOT NULL, created_ingress_event TEXT,
  updated_at REAL NOT NULL, removed_at REAL)""",
    """CREATE TABLE occurrence (
  occurrence_id TEXT PRIMARY KEY,
  schedule_id TEXT NOT NULL REFERENCES schedule(schedule_id),
  seq INTEGER NOT NULL CHECK (seq >= 1),
  due_at REAL NOT NULL, created_at REAL NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('scheduled','queued','claimed','running','completed','failed',
                                       'cancelled','expired','interrupted','outcome_unknown')),
  state_reason TEXT, schedule_revision INTEGER NOT NULL,
  attempt INTEGER NOT NULL DEFAULT 0,
  coalesced_count INTEGER NOT NULL DEFAULT 0, coalesced_from REAL, coalesced_to REAL,
  claim_runtime_id TEXT, claim_hostname TEXT, claim_boot_id TEXT, claim_pid INTEGER, claim_start_ticks INTEGER,
  claimed_at REAL, started_at REAL, finished_at REAL,
  UNIQUE (schedule_id, seq))""",
    "CREATE UNIQUE INDEX one_live_occurrence_per_schedule ON occurrence (schedule_id) "
    "WHERE state IN ('claimed','running')",
    "CREATE INDEX occurrence_due ON occurrence (state, due_at)",
    """CREATE TABLE result (occurrence_id TEXT PRIMARY KEY REFERENCES occurrence(occurrence_id), body TEXT,
  truncated INTEGER NOT NULL DEFAULT 0, bytes INTEGER NOT NULL, created_at REAL NOT NULL,
  acknowledged_at REAL, pinned INTEGER NOT NULL DEFAULT 0, purged_at REAL)""",
    """CREATE TABLE effect_intent (intent_id TEXT PRIMARY KEY,
  occurrence_id TEXT NOT NULL REFERENCES occurrence(occurrence_id), ordinal INTEGER NOT NULL,
  tool_name TEXT NOT NULL, tier TEXT NOT NULL, args_hash TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('intended','completed','failed')), at REAL NOT NULL, settled_at REAL,
  UNIQUE (occurrence_id, ordinal))""",
    """CREATE TABLE delivery (delivery_id TEXT PRIMARY KEY,
  occurrence_id TEXT NOT NULL REFERENCES occurrence(occurrence_id),
  channel TEXT NOT NULL CHECK (channel IN ('gui','telegram')),
  state TEXT NOT NULL CHECK (state IN ('pending','sent','failed_retriable','failed_final','skipped')),
  attempts INTEGER NOT NULL DEFAULT 0, last_error_kind TEXT, next_attempt_at REAL, delivered_at REAL,
  UNIQUE (occurrence_id, channel))""",
    """CREATE TABLE event (event_uid TEXT PRIMARY KEY, at REAL NOT NULL, kind TEXT NOT NULL, schedule_id TEXT,
  occurrence_id TEXT, ingress_kind TEXT, ingress_event_id TEXT, detail TEXT NOT NULL)""",
    """CREATE TABLE owner_binding (id INTEGER PRIMARY KEY CHECK (id=1), soul_id TEXT NOT NULL,
  body_fp TEXT NOT NULL, bound_at REAL NOT NULL,
  activation TEXT NOT NULL CHECK (activation IN ('active','paused_restored','paused_mismatch','paused_owner','unidentified')),
  prior_binding TEXT)""",
    """CREATE TABLE restore_disposition (restore_id TEXT PRIMARY KEY, disposition TEXT NOT NULL,
  event_uid TEXT NOT NULL, at REAL NOT NULL)""",
)
#: Every table this slice's schema creates, in dependency order (status counts).
TABLES = ("meta", "schedule", "occurrence", "result", "effect_intent", "delivery", "event",
          "owner_binding", "restore_disposition")
#: Tables that carry B2/B3 data and must stay EMPTY in this slice.
INERT_TABLES = ("schedule", "occurrence", "result", "effect_intent", "delivery")

#: version -> callable(conn) migrating version -> version+1 INSIDE the open
#: transaction. Empty at version 1: the machinery exists and is tested with
#: synthetic steps; a real step is added only with a real schema change.
MIGRATIONS: dict = {}


# ── structure verification ───────────────────────────────────────────────
def _q(name: str) -> str:
    """A table name as a quoted SQL identifier (names come from files that may be hostile)."""
    return '"' + str(name).replace('"', '""') + '"'


def _normalize(sql: Optional[str]) -> str:
    return re.sub(r"\s+", " ", (sql or "")).strip().lower()


def _structure(conn) -> dict:
    """tables: name -> frozenset of (column, type, notnull, default, pk);
    indexes: name -> normalized sql; other: (type, name) of anything that is
    not a table or an index (a trigger or view is never legitimate here)."""
    tables, indexes, other = {}, {}, set()
    for typ, name, tbl, sql in conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master"):
        if name.startswith("sqlite_"):
            continue
        if typ == "table":
            cols = conn.execute(f"PRAGMA table_info({_q(name)})").fetchall()
            tables[name] = frozenset((c[1], (c[2] or "").upper(), int(c[3]), c[4], int(c[5])) for c in cols)
        elif typ == "index":
            indexes[name] = _normalize(sql)
        else:
            other.add((typ, name))
    return {"tables": tables, "indexes": indexes, "other": other}


@functools.lru_cache(maxsize=1)
def _expected_structure() -> dict:
    mem = sqlite3.connect(":memory:")
    try:
        for stmt in _SCHEMA:
            mem.execute(stmt)
        return _structure(mem)
    finally:
        mem.close()


def verify_structure(conn) -> None:
    """Raise RegistryError(E_MALFORMED) unless `conn`'s schema is exactly the
    current version's. Extra tables, columns, indexes, triggers or views are
    as unacceptable as missing ones: a registry that arrives by Restore is
    untrusted bytes, and an archived trigger is code."""
    want, got = _expected_structure(), _structure(conn)
    if got["other"]:
        raise RegistryError(E_MALFORMED, "the registry file carries a trigger or view, which no registry has")
    if set(got["tables"]) != set(want["tables"]):
        raise RegistryError(E_MALFORMED, "the registry file's tables are not the expected set")
    for name, cols in want["tables"].items():
        if got["tables"][name] != cols:
            raise RegistryError(E_MALFORMED, f"the registry table {name!r} does not have the expected columns")
    if got["indexes"] != want["indexes"]:
        raise RegistryError(E_MALFORMED, "the registry file's indexes are not the expected set")


# ── read-only inspection (never mutates the registry file) ───────────────
@dataclass(frozen=True)
class Inspection:
    """What a read-only look at a registry file found. ``state`` is one of
    absent, empty, ok, needs_migration, refused."""
    state: str
    code: Optional[str] = None
    message: str = ""
    schema_version: Optional[int] = None
    activation: Optional[str] = None


def _parse_version(raw) -> int:
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{1,6}", raw):
        raise RegistryError(E_VERSION_INVALID, "the registry's schema version is not a whole number")
    return int(raw)


def _unsafe(path: str) -> Optional[str]:
    """None when `path` may be opened; else why not. A link or special file
    where the registry belongs is refused, never followed."""
    import stat as _stat
    folder = os.path.dirname(path)
    try:
        if os.path.islink(folder):
            return "the registry folder is a link"
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"the registry file cannot be examined ({type(exc).__name__})"
    return None if _stat.S_ISREG(st.st_mode) else "the registry path is not a regular file"


def inspect(path: str) -> Inspection:
    """Look at `path` read-only. Never creates, repairs or migrates anything
    and never changes the registry file's bytes (SQLite may create its usual
    -wal/-shm sidecars). Never raises."""
    try:
        problem = _unsafe(path)
        if problem:
            return Inspection("refused", E_UNSAFE_PATH, problem)
        if not os.path.exists(path):
            return Inspection("absent")
        if os.path.getsize(path) == 0:
            return Inspection("empty")
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        except sqlite3.Error as exc:
            return Inspection("refused", E_UNREADABLE, f"the registry file cannot be opened ({type(exc).__name__})")
        try:
            conn.execute("PRAGMA query_only=ON")
            try:
                names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
            except sqlite3.Error:
                return Inspection("refused", E_UNREADABLE, "the registry file is not a readable SQLite database")
            if not names:
                return Inspection("empty")
            try:
                quick = conn.execute("PRAGMA quick_check").fetchone()
            except sqlite3.Error:
                return Inspection("refused", E_INTEGRITY, "the registry file failed its integrity check")
            if not quick or quick[0] != "ok":
                return Inspection("refused", E_INTEGRITY, "the registry file failed its integrity check")
            if "meta" not in names:
                return Inspection("refused", E_NOT_REGISTRY, "the file is not a schedule registry")
            meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
            if meta.get("kind") != REGISTRY_KIND:
                return Inspection("refused", E_WRONG_KIND, "the file is not a schedule registry")
            version = _parse_version(meta.get("schema_version"))
            if version > SCHEMA_VERSION:
                return Inspection("refused", E_UNSUPPORTED,
                                  f"the registry has schema version {version}; this release supports "
                                  f"versions up to {SCHEMA_VERSION}. It was left untouched.", version)
            if version < SCHEMA_VERSION:
                missing = [v for v in range(version, SCHEMA_VERSION) if v not in MIGRATIONS]
                if missing:
                    return Inspection("refused", E_NO_PATH,
                                      f"the registry has schema version {version} and this release has no "
                                      f"migration from version {missing[0]}", version)
                return Inspection("needs_migration", None, "", version)
            verify_structure(conn)
            activation = None
            with contextlib.suppress(sqlite3.Error):
                row = conn.execute("SELECT activation FROM owner_binding WHERE id=1").fetchone()
                activation = row[0] if row else None
            return Inspection("ok", None, "", version, activation)
        finally:
            conn.close()
    except RegistryError as exc:
        return Inspection("refused", exc.code, exc.message)
    except Exception as exc:  # fail closed, class name only
        return Inspection("refused", E_UNREADABLE, f"the registry file could not be examined ({type(exc).__name__})")


# ── ownership evaluation ─────────────────────────────────────────────────
@dataclass(frozen=True)
class Binding:
    soul_id: str
    body_fp: str
    bound_at: float
    activation: str
    prior_binding: Optional[str]


@dataclass(frozen=True)
class ExecutionGate:
    """The one answer B2/B3 must ask before they may do anything unattended.
    ``permitted`` is True only for an ACTIVE binding that matches THIS soul
    and THIS machine right now, with no restore awaiting the owner."""
    permitted: bool
    activation: str
    reason: str


@dataclass(frozen=True)
class ActivationOutcome:
    prior_activation: str
    restores_dispositioned: tuple
    rebound: bool


def _default_soul_provider(data_root: str) -> Callable[[], Optional[str]]:
    def provider() -> Optional[str]:
        from core import suspension_runtime
        return suspension_runtime.soul_id(data_root)
    return provider


def _default_body_provider() -> Optional[str]:
    try:
        from chrome_companion import body
        return body.machine_fingerprint()
    except Exception:  # BodyError (unreadable or unusable machine id) and anything else: unidentified
        return None


def _short(value: Optional[str]) -> str:
    """A non-reversible label for status and events: ids are never printed."""
    return hashlib.sha256((value or "").encode("utf-8")).hexdigest()[:12] if value else ""


class ScheduleRegistry:
    """One per registry file per process (see get_registry()). Opening may
    create the file and evaluate ownership; it never starts anything."""

    def __init__(self, path: str, *, data_root: Optional[str] = None, clock=time.time,
                 soul_id_provider: Optional[Callable[[], Optional[str]]] = None,
                 body_fp_provider: Optional[Callable[[], Optional[str]]] = None):
        from core.test_isolation import refuse_if_production_path
        refuse_if_production_path(path)     # before any I/O, inspection included
        self.path = path
        self.data_root = data_root if data_root is not None else os.path.dirname(os.path.dirname(path))
        self.clock = clock
        self._soul = soul_id_provider or _default_soul_provider(self.data_root)
        self._body = body_fp_provider or _default_body_provider
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self.created = False
        self.migrated_from: Optional[int] = None
        self.safety_copy: Optional[str] = None
        verdict = inspect(path)
        if verdict.state == "refused":
            raise RegistryError(verdict.code, verdict.message)
        self._conn = self._connect(path)
        try:
            if verdict.state in ("absent", "empty"):
                self.created = self._create()
                if not self.created:
                    self._verify_current()      # another opener created it first: adopt it, never overwrite
            elif verdict.state == "needs_migration":
                self._migrate(verdict.schema_version)
            else:
                self._verify_current()          # inspect() looked read-only; look again through THIS connection
            self.incarnation = self._meta("incarnation")
            self.schema_version = int(self._meta("schema_version"))
            self._evaluate_ownership()
        except BaseException:
            self.close()
            raise

    # connection plumbing --------------------------------------------------
    @staticmethod
    def _connect(path: str, busy_ms: int = 5000) -> sqlite3.Connection:
        from core.test_isolation import refuse_if_production_path
        refuse_if_production_path(path)
        folder = os.path.dirname(path)
        try:
            os.makedirs(folder, mode=0o700, exist_ok=True)
            conn = sqlite3.connect(path, timeout=busy_ms / 1000.0, isolation_level=None,
                                   check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(f"PRAGMA busy_timeout={int(busy_ms)}")
            conn.execute("PRAGMA foreign_keys=ON")
        except sqlite3.Error as exc:
            raise RegistryError(E_UNREADABLE, f"the registry file could not be opened ({type(exc).__name__})") from exc
        except OSError as exc:
            raise RegistryError(E_UNSAFE_PATH, f"the registry folder could not be prepared ({type(exc).__name__})") from exc
        return conn

    @contextlib.contextmanager
    def _txn(self):
        """One BEGIN IMMEDIATE transaction; any exception rolls it all back."""
        with self._lock:
            conn = self._conn
            if conn is None:
                raise RegistryError(E_CLOSED, "the registry is closed")
            try:
                conn.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                raise RegistryError(E_BUSY, "the registry is busy") from exc
            try:
                yield conn
            except BaseException:
                with contextlib.suppress(Exception):
                    conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                with contextlib.suppress(Exception):
                    self._conn.close()
                self._conn = None

    def _meta(self, key: str) -> Optional[str]:
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def _verify_current(self) -> None:
        """Kind, version and structure, read through the open connection."""
        with self._lock:
            c = self._conn
            try:
                meta = dict(c.execute("SELECT key, value FROM meta").fetchall())
            except sqlite3.Error as exc:
                raise RegistryError(E_NOT_REGISTRY, "the file is not a schedule registry") from exc
            if meta.get("kind") != REGISTRY_KIND:
                raise RegistryError(E_WRONG_KIND, "the file is not a schedule registry")
            version = _parse_version(meta.get("schema_version"))
            if version != SCHEMA_VERSION:
                raise RegistryError(E_UNSUPPORTED, f"the registry has schema version {version}; this release "
                                                   f"supports version {SCHEMA_VERSION} here")
            verify_structure(c)

    # creation ---------------------------------------------------------------
    def _create(self) -> bool:
        """First creation, in ONE transaction: a crash mid-way leaves an empty
        file, which the next open treats as absent. Returns False, having
        changed nothing, when the file already holds a schema (another opener
        won the race); the caller then verifies and adopts it."""
        with self._txn() as c:
            if c.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]:
                return False
            for stmt in _SCHEMA:
                c.execute(stmt)
            for key, value in (("kind", REGISTRY_KIND), ("schema_version", str(SCHEMA_VERSION)),
                               ("incarnation", uuid.uuid4().hex)):
                c.execute("INSERT INTO meta VALUES (?, ?)", (key, value))
            verify_structure(c)
        return True

    # migration ----------------------------------------------------------------
    def _migrate(self, from_version: int) -> None:
        """Run the ordered chain from `from_version` to SCHEMA_VERSION as ONE
        transaction, after a verified point-in-time safety copy. Any failure
        rolls the registry back to exactly where it was."""
        steps = [(v, MIGRATIONS[v]) for v in range(from_version, SCHEMA_VERSION)]
        with self._txn() as c:
            kind = c.execute("SELECT value FROM meta WHERE key='kind'").fetchone()
            now_version = c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if not kind or kind[0] != REGISTRY_KIND or not now_version or int(now_version[0]) != from_version:
                raise RegistryError(E_MIGRATION, "the registry changed while it was being opened")
            copy_name = self._safety_copy(from_version)
            try:
                for version, step in steps:
                    step(c)
                    c.execute("UPDATE meta SET value=? WHERE key='schema_version'", (str(version + 1),))
                verify_structure(c)
                self._event(c, "schema_migrated", None,
                            {"from_version": from_version, "to_version": SCHEMA_VERSION,
                             "safety_copy": copy_name})
            except RegistryError:
                raise
            except Exception as exc:
                raise RegistryError(E_MIGRATION, f"the migration failed and was rolled back ({type(exc).__name__})") from exc
        self.migrated_from = from_version
        self.safety_copy = copy_name

    def _safety_copy(self, from_version: int) -> str:
        """A verified, point-in-time copy taken by a SECOND connection while
        this one holds the write transaction (nothing can commit meanwhile).
        Returns the copy's file name. Raises RegistryError(E_COPY) on any
        failure, leaving nothing half-written behind."""
        folder = os.path.join(os.path.dirname(self.path), PREMIGRATION_DIRNAME)
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(self.clock()))
        stem = f"registry.v{from_version}.{stamp}.{secrets.token_hex(4)}"
        final_db, final_record = os.path.join(folder, stem + ".db"), os.path.join(folder, stem + ".json")
        tmp_db, tmp_record = final_db + ".tmp", final_record + ".tmp"
        made = []
        try:
            os.makedirs(folder, mode=0o700, exist_ok=True)
            src = sqlite3.connect(self.path, timeout=5.0)
            dst = sqlite3.connect(tmp_db)
            made.append(tmp_db)
            try:
                src.backup(dst)
                dst.execute("PRAGMA journal_mode=DELETE")
                verdict = dst.execute("PRAGMA integrity_check").fetchone()
                if not verdict or verdict[0] != "ok":
                    raise RegistryError(E_COPY, "the safety copy failed its integrity check")
                counts = {t: dst.execute(f"SELECT count(*) FROM {_q(t)}").fetchone()[0]
                          for (t,) in dst.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                                  "AND name NOT LIKE 'sqlite_%'").fetchall()}
                incarnation = dst.execute("SELECT value FROM meta WHERE key='incarnation'").fetchone()
            finally:
                src.close()
                dst.close()
            data = open(tmp_db, "rb").read()
            record = {"schema": "lumina.schedule_registry.premigration", "version": 1,
                      "source_schema_version": from_version,
                      "source_incarnation": incarnation[0] if incarnation else None,
                      "row_counts": counts, "bytes": len(data),
                      "sha256": hashlib.sha256(data).hexdigest(), "taken_at": self.clock()}
            fd = os.open(tmp_record, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            made.append(tmp_record)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(record, sort_keys=True))
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_db, 0o400)  # protective only; integrity rests on the recorded sha256
            os.replace(tmp_db, final_db)
            os.replace(tmp_record, final_record)
            return stem + ".db"
        except RegistryError:
            self._discard(made)
            raise
        except Exception as exc:
            self._discard(made)
            raise RegistryError(E_COPY, f"the safety copy could not be made ({type(exc).__name__})") from exc

    @staticmethod
    def _discard(paths) -> None:
        for path in paths:
            with contextlib.suppress(OSError):
                os.chmod(path, 0o600)
                os.unlink(path)

    # events -----------------------------------------------------------------------
    def _event(self, c, kind: str, provenance, detail: Optional[dict] = None) -> str:
        uid = uuid.uuid4().hex
        c.execute("INSERT INTO event (event_uid, at, kind, schedule_id, occurrence_id, ingress_kind, "
                  "ingress_event_id, detail) VALUES (?,?,?,?,?,?,?,?)",
                  (uid, self.clock(), kind, None, None,
                   getattr(getattr(provenance, "kind", None), "value", None),
                   getattr(provenance, "event_id", None),
                   json.dumps(detail or {}, sort_keys=True)))
        return uid

    # ownership --------------------------------------------------------------------
    def _identity(self) -> tuple:
        """(soul_id or None, body_fp or None), read fresh. Never raises."""
        try:
            soul = self._soul()
        except Exception:
            soul = None
        try:
            fp = self._body()
        except Exception:
            fp = None
        return (soul if isinstance(soul, str) and soul else None,
                fp if isinstance(fp, str) and fp else None)

    def _pending_restores(self, c) -> tuple:
        """Restore ids named by this root's restore markers and not yet
        dispositioned. The unreadable pseudo-id is always pending."""
        ids = wire_seat_gate.restore_marker_ids(self.data_root)
        if not ids:
            return ()
        done = {r[0] for r in c.execute("SELECT restore_id FROM restore_disposition")}
        return tuple(i for i in ids if i == _UNREADABLE or i not in done)

    def _read_binding(self, c) -> Optional[Binding]:
        row = c.execute("SELECT soul_id, body_fp, bound_at, activation, prior_binding FROM owner_binding "
                        "WHERE id=1").fetchone()
        return Binding(*row) if row else None

    def _evaluate_ownership(self) -> None:
        """Run at every open. Records a pause the moment its cause is seen so
        it survives the cause disappearing; never lifts one. A transient
        inability to read an identity pauses this open WITHOUT persisting."""
        soul, fp = self._identity()
        with self._txn() as c:
            now = self.clock()
            binding = self._read_binding(c)
            if binding is None:
                if self.created:
                    if soul and fp:
                        # A restore marker in this root pauses even a registry created just now: the
                        # owner activates scheduled execution once per restore, exactly as the Pulse
                        # ledger needs one acknowledgement per restore.
                        pending = self._pending_restores(c)
                        c.execute("INSERT INTO owner_binding VALUES (1,?,?,?,?,NULL)",
                                  (soul, fp, now, PAUSED_RESTORED if pending else ACTIVE))
                        self._event(c, "registry_bound", None,
                                    {"soul": _short(soul), "body": fp[:8], "restore_ids": list(pending)})
                    else:
                        c.execute("INSERT INTO owner_binding VALUES (1,?,?,?,?,NULL)",
                                  (soul or "", fp or "", now, UNIDENTIFIED))
                        self._event(c, "registry_created_unidentified", None,
                                    {"soul_known": bool(soul), "body_known": bool(fp)})
                else:
                    c.execute("INSERT INTO owner_binding VALUES (1,?,?,?,?,NULL)",
                              (soul or "", fp or "", now, PAUSED_MISMATCH))
                    self._event(c, "binding_missing", None, {"note": "an existing registry had no ownership binding"})
                return
            if binding.activation != ACTIVE:
                return  # a persisted pause stands; only activate_here lifts it
            if soul and fp and (soul != binding.soul_id or fp != binding.body_fp):
                c.execute("UPDATE owner_binding SET activation=? WHERE id=1", (PAUSED_MISMATCH,))
                self._event(c, "ownership_mismatch", None,
                            {"soul_matches": soul == binding.soul_id, "body_matches": fp == binding.body_fp})
                return
            pending = self._pending_restores(c)
            if pending:
                c.execute("UPDATE owner_binding SET activation=? WHERE id=1", (PAUSED_RESTORED,))
                self._event(c, "restore_detected", None, {"restore_ids": list(pending)})

    def binding(self) -> Optional[Binding]:
        with self._lock:
            if self._conn is None:
                raise RegistryError(E_CLOSED, "the registry is closed")
            return self._read_binding(self._conn)

    def execution_gate(self) -> ExecutionGate:
        """May anything run unattended from this registry RIGHT NOW? Read
        fresh, every call: stored activation, this soul, this machine and any
        restore awaiting the owner must all agree. B1 itself never asks (it
        executes nothing); B2/B3 must ask before every claim."""
        with self._lock:
            if self._conn is None:
                return ExecutionGate(False, UNIDENTIFIED, "registry_closed")
            c = self._conn
            binding = self._read_binding(c)
            if binding is None:
                return ExecutionGate(False, PAUSED_MISMATCH, "binding_missing")
            if binding.activation != ACTIVE:
                return ExecutionGate(False, binding.activation, binding.activation)
            soul, fp = self._identity()
            if not soul or not fp:
                return ExecutionGate(False, UNIDENTIFIED, "identity_unavailable")
            if soul != binding.soul_id or fp != binding.body_fp:
                return ExecutionGate(False, PAUSED_MISMATCH, "ownership_mismatch")
            pending = self._pending_restores(c)
            if pending:
                reason = "restore_evidence_unreadable" if _UNREADABLE in pending else "restore_pending"
                return ExecutionGate(False, PAUSED_RESTORED, reason)
            return ExecutionGate(True, ACTIVE, "active")

    def activate_here(self, ingress) -> ActivationOutcome:
        """The ONLY way out of a restore, mismatch or unidentified pause:
        rebind this registry to THIS soul and THIS machine and make it active.
        Desktop-local only (operator_ingress.may_activate_schedule_authority);
        a deliberate migration to another machine uses this same call and is
        therefore an explicit ownership transfer. Records the prior binding,
        the new binding, the ingress and one disposition per restore. It does
        not run, queue or schedule anything."""
        if not operator_ingress.may_activate_schedule_authority(ingress):
            raise ActivationRefused("not_local", "activating scheduled execution is accepted only from the desktop")
        soul, fp = self._identity()
        if not soul or not fp:
            raise ActivationRefused("identity_unavailable",
                                    "this soul or this machine cannot be identified, so nothing was activated")
        with self._txn() as c:
            binding = self._read_binding(c)
            if binding is None:
                raise ActivationRefused("binding_missing", "the registry has no ownership binding to replace")
            pending = self._pending_restores(c)
            if _UNREADABLE in pending:
                raise ActivationRefused("restore_evidence_unreadable",
                                        "the restore evidence in this folder cannot be read, so nothing was activated")
            prior = json.dumps({"activation": binding.activation, "soul": _short(binding.soul_id),
                                "body": binding.body_fp[:8], "bound_at": binding.bound_at}, sort_keys=True)
            uid = self._event(c, "registry_activated", ingress,
                              {"prior_activation": binding.activation, "prior_soul": _short(binding.soul_id),
                               "prior_body": binding.body_fp[:8], "new_soul": _short(soul), "new_body": fp[:8],
                               "restore_ids": list(pending)})
            for restore_id in pending:
                c.execute("INSERT INTO restore_disposition VALUES (?,?,?,?)",
                          (restore_id, "owner_activated", uid, self.clock()))
            rebound = soul != binding.soul_id or fp != binding.body_fp
            c.execute("UPDATE owner_binding SET soul_id=?, body_fp=?, bound_at=?, activation=?, prior_binding=? "
                      "WHERE id=1", (soul, fp, self.clock(), ACTIVE, prior))
        return ActivationOutcome(binding.activation, pending, rebound)

    # status -----------------------------------------------------------------------
    def status(self) -> dict:
        """Counts and the ownership verdict, with no identifier or content
        that could name the soul or the machine."""
        gate = self.execution_gate()
        with self._lock:
            c = self._conn
            if c is None:
                raise RegistryError(E_CLOSED, "the registry is closed")
            counts = {t: c.execute(f"SELECT count(*) FROM {_q(t)}").fetchone()[0] for t in TABLES}
            binding = self._read_binding(c)
            pending = self._pending_restores(c)
        return {"kind": REGISTRY_KIND, "schema_version": self.schema_version, "incarnation": self.incarnation,
                "activation": binding.activation if binding else None, "execution_permitted": gate.permitted,
                "gate_reason": gate.reason, "restore_pending": list(pending), "row_counts": counts,
                "inert": all(counts[t] == 0 for t in INERT_TABLES)}


# ── process-wide access ──────────────────────────────────────────────────
_REGISTRIES: dict = {}
_REGISTRIES_LOCK = threading.Lock()


def registry_path() -> str:
    return REGISTRY_PATH or os.path.join(config.DATA_DIR, REGISTRY_DIRNAME, REGISTRY_FILENAME)


def get_registry() -> ScheduleRegistry:
    """The process's registry for the current path. Raises RegistryError."""
    path = registry_path()
    with _REGISTRIES_LOCK:
        registry = _REGISTRIES.get(path)
        if registry is None:
            registry = ScheduleRegistry(path)
            _REGISTRIES[path] = registry
        return registry


def reset_for_tests() -> None:
    with _REGISTRIES_LOCK:
        for registry in _REGISTRIES.values():
            registry.close()
        _REGISTRIES.clear()
