"""SUBAGENT-AND-SCHEDULED-EXECUTION-RESTORATION-01, Slice B1 -- the durable
schedule registry FOUNDATION.

Persistence infrastructure only: these tests pin that the registry file, its
ownership binding, its restore pause, its migration machinery and its Verified
Agent Backup unit behave exactly as designed AND that nothing in B1 can run,
queue, claim, dispatch or deliver anything. PySide6-free, deterministic clock,
isolated synthetic state only (conftest redirects the data dir, secrets and
runtime dirs; every registry here lives under tmp_path).
"""
from __future__ import annotations

import ast
import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import textwrap
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

import core.agent_backup as ab
import core.agent_backup_export as abx
import core.agent_backup_inventory as inv
import core.agent_backup_restore as ar
import core.agent_backup_restore_intake as ri
import core.schedule_registry as R
from core import operator_ingress as oi
from core import suspension as S
from core import suspension_runtime as sr
from core import wire_seat_gate
from test_agent_backup import NO_CREDENTIALS, NO_IDENTITY_TRAILERS
from test_agent_backup_restore_02 import restore, rows, source, target  # noqa: F401  (fixtures)

REPO = Path(__file__).resolve().parents[1]
SOUL_A, SOUL_B = "soul-aaaaaaaa", "soul-bbbbbbbb"
BODY_A, BODY_B = "a1a1a1a1a1a1a1a1", "b2b2b2b2b2b2b2b2"
RESTORE_ID = "ab" * 16
OTHER_RESTORE_ID = "cd" * 16


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

class World:
    """A data root plus the identity the registry will see (mutable, so a test
    can move the same file to 'another soul' or 'another machine')."""

    def __init__(self, root: Path):
        self.root = root
        root.mkdir(mode=0o700, exist_ok=True)
        self.soul, self.body = SOUL_A, BODY_A
        self.now = 1_000_000.0
        self.open_ones = []

    @property
    def path(self) -> str:
        return str(self.root / "scheduler" / "registry.db")

    def tick(self, seconds=1.0):
        self.now += seconds
        return self.now

    def open(self, **kw) -> "R.ScheduleRegistry":
        reg = R.ScheduleRegistry(self.path, data_root=str(self.root), clock=lambda: self.now,
                                 soul_id_provider=kw.pop("soul", lambda: self.soul),
                                 body_fp_provider=kw.pop("body", lambda: self.body), **kw)
        self.open_ones.append(reg)
        return reg

    def mark_restored(self, restore_id=RESTORE_ID):
        """The restore engine's marker: private folders (700), as the engine makes them."""
        hist = self.root / "restore_history"
        hist.mkdir(mode=0o700, exist_ok=True)
        hist.chmod(0o700)
        (hist / restore_id).mkdir(mode=0o700, exist_ok=True)
        (hist / restore_id).chmod(0o700)

    def mark_unreadable_restore_evidence(self):
        """An unrecognised, non-private entry: the gate's lister reports 'unreadable'."""
        hist = self.root / "restore_history"
        hist.mkdir(exist_ok=True)
        (hist / "not-a-restore-id").mkdir(exist_ok=True)
        hist.chmod(0o755)

    def close(self):
        for reg in self.open_ones:
            reg.close()


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path / "root")
    try:
        yield w
    finally:
        w.close()


def sql(path, statement, args=()):
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        return conn.execute(statement, args).fetchall()
    finally:
        conn.close()


def table_rows(path, table):
    return sql(path, f"SELECT * FROM {table}")


def fresh(world, **kw):
    reg = world.open(**kw)
    reg.close()
    return world.path


def tamper(path, *statements):
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        for statement in statements:
            conn.execute(statement)
    finally:
        conn.close()


LOCAL = oi.local_text_submission


# ---------------------------------------------------------------------------
# 1. The file: creation, identity, structure
# ---------------------------------------------------------------------------

def test_first_open_creates_exactly_the_versioned_schema_and_identity(world):
    reg = world.open()
    assert reg.created is True and reg.schema_version == R.SCHEMA_VERSION == 1
    assert len(reg.incarnation) == 32 and int(reg.incarnation, 16) >= 0
    names = {r[0] for r in sql(world.path, "SELECT name FROM sqlite_master WHERE type='table' "
                                            "AND name NOT LIKE 'sqlite_%'")}
    assert names == set(R.TABLES)
    meta = dict(table_rows(world.path, "meta"))
    assert meta == {"kind": "schedule_registry", "schema_version": "1", "incarnation": reg.incarnation}
    assert sql(world.path, "PRAGMA journal_mode") == [("wal",)]
    assert (world.root / "scheduler").stat().st_mode & 0o777 == 0o700
    reg.close()
    again = world.open()
    assert again.created is False and again.incarnation == reg.incarnation


def test_the_b2_b3_tables_exist_and_stay_empty_in_this_slice(world):
    reg = world.open()
    for table in R.INERT_TABLES:
        assert table_rows(world.path, table) == [], table
    status = reg.status()
    assert status["inert"] is True and all(status["row_counts"][t] == 0 for t in R.INERT_TABLES)


def test_a_closed_registry_refuses_everything_and_its_gate_is_closed(world):
    reg = world.open()
    reg.close()
    reg.close()                                                  # closing twice is harmless
    assert reg.execution_gate() == R.ExecutionGate(False, R.UNIDENTIFIED, "registry_closed")
    for call in (reg.binding, reg.status):
        with pytest.raises(R.RegistryError) as info:
            call()
        assert info.value.code == R.E_CLOSED
    with pytest.raises(R.RegistryError):
        reg.activate_here(LOCAL())


def test_a_second_open_in_the_same_process_shares_nothing_unsafe(world):
    first, second = world.open(), world.open()
    assert first.incarnation == second.incarnation
    assert first.binding() == second.binding()


def test_a_crash_while_creating_leaves_nothing_and_the_next_open_creates_cleanly(world, monkeypatch):
    broken = R._SCHEMA[:5] + ("CREATE TABLE this is not sql",) + R._SCHEMA[5:]
    monkeypatch.setattr(R, "_SCHEMA", broken)
    with pytest.raises(sqlite3.Error):
        world.open()
    assert sql(world.path, "SELECT count(*) FROM sqlite_master") == [(0,)]  # one transaction: all or nothing
    monkeypatch.undo()
    reg = world.open()
    assert reg.created is True and reg.status()["inert"] is True


def test_two_openers_racing_to_create_end_with_one_registry_and_one_incarnation(world, monkeypatch):
    first = world.open()
    real = R.inspect
    monkeypatch.setattr(R, "inspect", lambda path: R.Inspection("absent"))   # the second opener looked too early
    second = world.open()
    monkeypatch.setattr(R, "inspect", real)
    assert first.created is True and second.created is False
    assert second.incarnation == first.incarnation and len(table_rows(world.path, "owner_binding")) == 1


@pytest.mark.parametrize("swap", ["wrong_kind", "newer_version", "malformed"])
def test_a_file_swapped_after_inspection_is_still_refused_when_it_is_opened(world, monkeypatch, swap):
    """inspect() looks read-only; the connection that is then opened re-verifies, so a restore or a
    person replacing the file in between cannot slip an unverified file past the check."""
    path = fresh(world)
    if swap == "wrong_kind":
        tamper(path, "UPDATE meta SET value='something_else' WHERE key='kind'")
    elif swap == "newer_version":
        tamper(path, "UPDATE meta SET value='2' WHERE key='schema_version'")
    else:
        tamper(path, "CREATE TABLE sneaky (a)")
    monkeypatch.setattr(R, "inspect", lambda p: R.Inspection("ok", None, "", 1, None))
    with pytest.raises(R.RegistryError):
        world.open()


def test_an_empty_file_is_treated_as_absent_but_a_half_made_file_is_refused(world):
    Path(world.path).parent.mkdir(mode=0o700)
    Path(world.path).write_bytes(b"")
    assert world.open().created is True
    other = World(world.root.parent / "second")
    Path(other.path).parent.mkdir(mode=0o700)
    tamper(other.path, "CREATE TABLE schedule (x)")  # tables but no meta: not ours, never recreated over
    with pytest.raises(R.RegistryError) as info:
        other.open()
    assert info.value.code == R.E_NOT_REGISTRY


@pytest.mark.parametrize("make, code", [
    (lambda p: tamper(p, "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)",
                      "INSERT INTO meta VALUES ('kind','pulse_dispatch_ledger')"), R.E_WRONG_KIND),
    (lambda p: tamper(p, "CREATE TABLE unrelated (a)"), R.E_NOT_REGISTRY),
])
def test_a_foreign_sqlite_file_is_refused_and_its_bytes_are_never_touched(world, make, code):
    Path(world.path).parent.mkdir(mode=0o700)
    make(world.path)
    before = Path(world.path).read_bytes()
    with pytest.raises(R.RegistryError) as info:
        world.open()
    assert info.value.code == code
    assert Path(world.path).read_bytes() == before


def test_garbage_and_corruption_are_refused_in_place_never_silently_replaced(world):
    path = fresh(world)
    raw = Path(path).read_bytes()
    Path(path).write_bytes(b"this is not a database" * 50)
    garbage = Path(path).read_bytes()
    with pytest.raises(R.RegistryError) as info:
        world.open()
    assert info.value.code in (R.E_UNREADABLE, R.E_INTEGRITY)
    assert Path(path).read_bytes() == garbage                      # left in place for recovery
    Path(path).write_bytes(raw[:len(raw) // 2] + b"\0" * (len(raw) - len(raw) // 2))
    damaged = Path(path).read_bytes()
    with pytest.raises(R.RegistryError):
        world.open()
    assert Path(path).read_bytes() == damaged


def test_a_newer_schema_version_is_refused_by_name_without_touching_the_file(world):
    path = fresh(world)
    tamper(path, "UPDATE meta SET value='2' WHERE key='schema_version'")
    before = Path(path).read_bytes()
    with pytest.raises(R.RegistryError) as info:
        world.open()
    assert info.value.code == R.E_UNSUPPORTED
    assert "version 2" in info.value.message and "up to 1" in info.value.message
    assert Path(path).read_bytes() == before
    assert R.inspect(path).state == "refused" and R.inspect(path).schema_version == 2


@pytest.mark.parametrize("value", ["x", "", "-1", "1.5", "99999999"])
def test_a_nonsense_schema_version_is_refused(world, value):
    path = fresh(world)
    tamper(path, f"UPDATE meta SET value='{value}' WHERE key='schema_version'")
    with pytest.raises(R.RegistryError) as info:
        world.open()
    assert info.value.code in (R.E_VERSION_INVALID, R.E_UNSUPPORTED)


MALFORMED = {
    "missing table": ["DROP TABLE delivery"],
    "extra table": ["CREATE TABLE sneaky (a)"],
    "missing column": ["ALTER TABLE schedule DROP COLUMN notify"],
    "extra column": ["ALTER TABLE schedule ADD COLUMN extra TEXT"],
    "hostile trigger": ["CREATE TRIGGER t AFTER INSERT ON event BEGIN DELETE FROM event; END"],
    "hostile view": ["CREATE VIEW v AS SELECT 1"],
    "dropped uniqueness index": ["DROP INDEX one_live_occurrence_per_schedule"],
    "weakened uniqueness index": ["DROP INDEX one_live_occurrence_per_schedule",
                                  "CREATE UNIQUE INDEX one_live_occurrence_per_schedule ON occurrence (schedule_id)"],
    "extra index": ["CREATE INDEX sneaky_idx ON event (kind)"],
}


@pytest.mark.parametrize("what", sorted(MALFORMED))
def test_a_malformed_schema_is_refused_even_with_the_right_version(world, what):
    path = fresh(world)
    tamper(path, *MALFORMED[what])
    with pytest.raises(R.RegistryError) as info:
        world.open()
    assert info.value.code == R.E_MALFORMED, what


def test_a_link_or_non_file_where_the_registry_belongs_is_refused_not_followed(world, tmp_path):
    (world.root / "scheduler").mkdir(mode=0o700)
    victim = tmp_path / "victim.db"
    victim.write_bytes(b"")
    os.symlink(victim, world.path)
    with pytest.raises(R.RegistryError) as info:
        world.open()
    assert info.value.code == R.E_UNSAFE_PATH
    os.unlink(world.path)
    os.mkdir(world.path)
    with pytest.raises(R.RegistryError) as info:
        world.open()
    assert info.value.code == R.E_UNSAFE_PATH
    os.rmdir(world.path)
    shutil_target = tmp_path / "elsewhere"
    shutil_target.mkdir()
    os.rmdir(world.root / "scheduler")
    os.symlink(shutil_target, world.root / "scheduler")
    with pytest.raises(R.RegistryError) as info:
        world.open()
    assert info.value.code == R.E_UNSAFE_PATH
    assert list(shutil_target.iterdir()) == []                      # nothing was written through the link


def test_the_isolation_guard_refuses_a_production_looking_path(world, monkeypatch):
    from core import test_isolation
    monkeypatch.setattr(test_isolation, "_forbidden_roots", lambda: [os.path.realpath(world.root)])
    with pytest.raises(RuntimeError, match="TEST-ISOLATION"):
        world.open()
    assert not Path(world.path).exists()


def test_the_guard_fires_before_an_existing_production_looking_file_is_even_inspected(world, monkeypatch):
    fresh(world)                                # a real registry already sits at the path
    from core import test_isolation
    monkeypatch.setattr(test_isolation, "_forbidden_roots", lambda: [os.path.realpath(world.root)])
    monkeypatch.setattr(R, "inspect", lambda path: pytest.fail("the file was inspected before the guard ran"))
    with pytest.raises(RuntimeError, match="TEST-ISOLATION"):
        world.open()


def test_the_process_singleton_follows_the_path_and_resets(world, monkeypatch):
    monkeypatch.setattr(R, "REGISTRY_PATH", world.path)
    monkeypatch.setattr(R, "_default_soul_provider", lambda root: (lambda: SOUL_A))
    monkeypatch.setattr(R, "_default_body_provider", lambda: BODY_A)
    try:
        first = R.get_registry()
        assert R.get_registry() is first and R.registry_path() == world.path
        R.reset_for_tests()
        assert R.get_registry() is not first
    finally:
        R.reset_for_tests()


# ---------------------------------------------------------------------------
# 2. Database-level invariants B2 will rely on (raw SQL, no API: B1 has none)
# ---------------------------------------------------------------------------

SCHED = "sch_" + "0" * 16


def add_schedule(path, sid=SCHED):
    sql(path, "INSERT INTO schedule (schedule_id, name, state, authorization, definition, trigger, missed_policy, "
              "notify, created_at, created_ingress_kind, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (sid, "n", "active", "owner", "{}", "{}", "skip", "{}", 1.0, "local_text_submission", 1.0))


def add_occ(path, seq, state, sid=SCHED):
    sql(path, "INSERT INTO occurrence (occurrence_id, schedule_id, seq, due_at, created_at, state, schedule_revision) "
              "VALUES (?,?,?,?,?,?,?)", (f"{sid}.{seq}", sid, seq, 1.0, 1.0, state, 1))


def test_the_database_itself_admits_at_most_one_live_occurrence_per_schedule(world):
    path = fresh(world)
    add_schedule(path)
    add_occ(path, 1, "claimed")
    with pytest.raises(sqlite3.IntegrityError):
        add_occ(path, 2, "running")           # a second claimed/running one for the same schedule
    add_occ(path, 2, "queued")                # not live: allowed
    add_schedule(path, "sch_" + "1" * 16)
    add_occ(path, 1, "claimed", "sch_" + "1" * 16)  # another schedule: allowed
    sql(path, "UPDATE occurrence SET state='completed' WHERE occurrence_id=?", (f"{SCHED}.1",))
    sql(path, "UPDATE occurrence SET state='claimed' WHERE occurrence_id=?", (f"{SCHED}.2",))  # the next one may now claim


@pytest.mark.parametrize("statement, args", [
    ("INSERT INTO schedule (schedule_id, name, state, authorization, definition, trigger, missed_policy, notify, "
     "created_at, created_ingress_kind, updated_at) VALUES ('bad-id','n','active','owner','{}','{}','skip','{}',1,'k',1)", ()),
    ("INSERT INTO schedule (schedule_id, name, state, authorization, definition, trigger, missed_policy, notify, "
     "created_at, created_ingress_kind, updated_at) VALUES (?, 'n','nope','owner','{}','{}','skip','{}',1,'k',1)", (SCHED,)),
    ("INSERT INTO schedule (schedule_id, name, state, authorization, definition, trigger, missed_policy, notify, "
     "created_at, created_ingress_kind, updated_at) VALUES (?, 'n','active','nobody','{}','{}','skip','{}',1,'k',1)", (SCHED,)),
    ("INSERT INTO occurrence (occurrence_id, schedule_id, seq, due_at, created_at, state, schedule_revision) "
     "VALUES ('x.1', ?, 1, 1, 1, 'queued', 1)", ("sch_" + "9" * 16,)),   # unknown parent: foreign key
    ("INSERT INTO owner_binding VALUES (2,'s','b',1,'active',NULL)", ()),   # singleton row
    ("INSERT INTO owner_binding VALUES (1,'s','b',1,'whenever',NULL)", ()),   # unknown activation
])
def test_check_constraints_and_foreign_keys_are_enforced(world, statement, args):
    path = fresh(world)
    sql(path, "DELETE FROM owner_binding")
    with pytest.raises(sqlite3.IntegrityError):
        sql(path, statement, args)


def test_per_schedule_sequence_delivery_channel_and_effect_ordinal_are_unique(world):
    path = fresh(world)
    add_schedule(path)
    add_occ(path, 1, "queued")
    with pytest.raises(sqlite3.IntegrityError):
        sql(path, "INSERT INTO occurrence (occurrence_id, schedule_id, seq, due_at, created_at, state, "
                  "schedule_revision) VALUES ('other.id', ?, 1, 1, 1, 'queued', 1)", (SCHED,))
    sql(path, "INSERT INTO delivery (delivery_id, occurrence_id, channel, state) VALUES ('d1', ?, 'gui', 'pending')",
        (f"{SCHED}.1",))
    with pytest.raises(sqlite3.IntegrityError):
        sql(path, "INSERT INTO delivery (delivery_id, occurrence_id, channel, state) VALUES ('d2', ?, 'gui', 'pending')",
            (f"{SCHED}.1",))
    sql(path, "INSERT INTO effect_intent VALUES ('i1', ?, 1, 'tool', 'read_only', 'h', 'intended', 1, NULL)",
        (f"{SCHED}.1",))
    with pytest.raises(sqlite3.IntegrityError):
        sql(path, "INSERT INTO effect_intent VALUES ('i2', ?, 1, 'tool', 'read_only', 'h', 'intended', 1, NULL)",
            (f"{SCHED}.1",))


def test_execution_ownership_metadata_columns_are_present_for_the_later_slices(world):
    path = fresh(world)
    columns = {r[1] for r in sql(path, "PRAGMA table_info(occurrence)")}
    assert {"claim_runtime_id", "claim_hostname", "claim_boot_id", "claim_pid", "claim_start_ticks",
            "claimed_at", "started_at", "finished_at"} <= columns
    assert {r[1] for r in sql(path, "PRAGMA table_info(owner_binding)")} == {
        "id", "soul_id", "body_fp", "bound_at", "activation", "prior_binding"}


# ---------------------------------------------------------------------------
# 3. Versioned migration machinery (empty chain at v1; exercised synthetically)
# ---------------------------------------------------------------------------

def make_v0(path):
    """A synthetic version-0 registry: just a meta table."""
    Path(path).parent.mkdir(mode=0o700, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    for item in (("kind", "schedule_registry"), ("schema_version", "0"), ("incarnation", "ee" * 16)):
        conn.execute("INSERT INTO meta VALUES (?,?)", item)
    conn.close()


def v0_to_v1(conn):
    for statement in R._SCHEMA:
        if not statement.startswith("CREATE TABLE meta"):
            conn.execute(statement)


def test_the_shipped_chain_is_empty_and_a_version_zero_file_has_no_path(world):
    assert R.MIGRATIONS == {}
    make_v0(world.path)
    before = Path(world.path).read_bytes()
    with pytest.raises(R.RegistryError) as info:
        world.open()
    assert info.value.code == R.E_NO_PATH and "version 0" in info.value.message
    assert Path(world.path).read_bytes() == before


def test_a_synthetic_v0_to_v1_migration_runs_inside_a_verified_safety_copy(world, monkeypatch):
    make_v0(world.path)
    monkeypatch.setattr(R, "MIGRATIONS", {0: v0_to_v1})
    reg = world.open()
    assert reg.migrated_from == 0 and reg.created is False and reg.schema_version == 1
    assert dict(table_rows(world.path, "meta"))["schema_version"] == "1"
    with contextlib.closing(sqlite3.connect(world.path)) as check:
        R.verify_structure(check)
    folder = world.root / "scheduler" / "premigration"
    copies = sorted(p.name for p in folder.iterdir())
    assert reg.safety_copy in copies and len(copies) == 2
    copy = folder / reg.safety_copy
    record = json.loads((folder / reg.safety_copy.replace(".db", ".json")).read_text())
    import hashlib
    assert record["sha256"] == hashlib.sha256(copy.read_bytes()).hexdigest()
    assert record["bytes"] == copy.stat().st_size and record["source_schema_version"] == 0
    assert record["row_counts"] == {"meta": 3} and record["source_incarnation"] == "ee" * 16
    assert copy.stat().st_mode & 0o777 == 0o400
    assert sql(str(copy), "PRAGMA integrity_check") == [("ok",)]
    assert dict(sql(str(copy), "SELECT key, value FROM meta"))["schema_version"] == "0"   # the PRE-migration state
    events = sql(world.path, "SELECT kind, detail FROM event WHERE kind='schema_migrated'")
    assert json.loads(events[0][1])["from_version"] == 0


def test_a_migrated_registry_does_not_gain_execution_authority_it_did_not_have(world, monkeypatch):
    make_v0(world.path)
    monkeypatch.setattr(R, "MIGRATIONS", {0: v0_to_v1})
    reg = world.open()
    assert reg.binding().activation == R.PAUSED_MISMATCH and reg.execution_gate().permitted is False
    assert sql(world.path, "SELECT kind FROM event WHERE kind='binding_missing'") == [("binding_missing",)]


def test_a_v1_to_v2_migration_keeps_an_active_binding_and_a_sticky_pause(world, monkeypatch):
    reg = world.open()
    reg.close()
    paused = World(world.root.parent / "paused-root")
    p = paused.open()
    p.close()
    tamper(paused.path, "UPDATE owner_binding SET activation='paused_restored'")
    schema_v2 = R._SCHEMA + ("CREATE TABLE extra_v2 (a INTEGER)",)
    monkeypatch.setattr(R, "_SCHEMA", schema_v2)
    monkeypatch.setattr(R, "SCHEMA_VERSION", 2)
    monkeypatch.setattr(R, "MIGRATIONS", {1: lambda c: c.execute("CREATE TABLE extra_v2 (a INTEGER)")})
    R._expected_structure.cache_clear()
    try:
        migrated = world.open()
        assert migrated.migrated_from == 1 and migrated.schema_version == 2
        assert migrated.execution_gate().permitted is True          # was active, same soul and machine
        still = paused.open()
        assert still.execution_gate() == R.ExecutionGate(False, R.PAUSED_RESTORED, R.PAUSED_RESTORED)
    finally:
        monkeypatch.undo()
        R._expected_structure.cache_clear()


def test_a_failing_step_rolls_everything_back_and_a_retry_succeeds(world, monkeypatch):
    make_v0(world.path)

    def bad_step(conn):
        v0_to_v1(conn)
        raise RuntimeError("synthetic failure after real work")

    monkeypatch.setattr(R, "MIGRATIONS", {0: bad_step})
    with pytest.raises(R.RegistryError) as info:
        world.open()
    assert info.value.code == R.E_MIGRATION
    assert dict(table_rows(world.path, "meta"))["schema_version"] == "0"
    assert {r[0] for r in sql(world.path, "SELECT name FROM sqlite_master WHERE type='table'")} == {"meta"}
    monkeypatch.setattr(R, "MIGRATIONS", {0: v0_to_v1})
    assert world.open().migrated_from == 0


def test_a_step_that_leaves_a_wrong_schema_is_rolled_back_not_trusted(world, monkeypatch):
    make_v0(world.path)
    monkeypatch.setattr(R, "MIGRATIONS", {0: lambda c: c.execute("CREATE TABLE schedule (a)")})
    with pytest.raises(R.RegistryError) as info:
        world.open()
    assert info.value.code == R.E_MALFORMED
    assert dict(table_rows(world.path, "meta"))["schema_version"] == "0"


@pytest.mark.skipif(os.geteuid() == 0, reason="permission bits do not bind root")
def test_when_the_safety_copy_cannot_be_made_nothing_migrates_and_nothing_is_left(world, monkeypatch):
    make_v0(world.path)
    folder = world.root / "scheduler" / "premigration"
    folder.mkdir(mode=0o500)
    monkeypatch.setattr(R, "MIGRATIONS", {0: v0_to_v1})
    try:
        with pytest.raises(R.RegistryError) as info:
            world.open()
        assert info.value.code == R.E_COPY
        assert dict(table_rows(world.path, "meta"))["schema_version"] == "0"
        assert sorted(folder.iterdir()) == []
    finally:
        folder.chmod(0o700)


def test_a_safety_copy_that_fails_its_integrity_check_blocks_the_migration(world, monkeypatch):
    make_v0(world.path)
    original = sqlite3.connect

    class DamagedCopy(sqlite3.Connection):
        """Pretend the second connection's copy came out damaged."""
        def execute(self, statement, *args):
            if statement.strip().upper() == "PRAGMA INTEGRITY_CHECK":
                return SimpleNamespace(fetchone=lambda: ("*** in database main ***",))
            return super().execute(statement, *args)

    def fake_connect(target, *args, **kw):
        if str(target).endswith(".db.tmp"):
            kw["factory"] = DamagedCopy
        return original(target, *args, **kw)

    monkeypatch.setattr(R.sqlite3, "connect", fake_connect)
    monkeypatch.setattr(R, "MIGRATIONS", {0: v0_to_v1})
    with pytest.raises(R.RegistryError) as info:
        world.open()
    assert info.value.code == R.E_COPY and "integrity" in info.value.message
    monkeypatch.undo()
    assert dict(table_rows(world.path, "meta"))["schema_version"] == "0"
    assert not list((world.root / "scheduler" / "premigration").glob("*"))


def test_a_process_killed_mid_migration_leaves_the_old_version_intact_and_retryable(world):
    make_v0(world.path)
    script = textwrap.dedent(f"""
        import os, sys
        sys.path.insert(0, {str(REPO)!r})
        import core.schedule_registry as R
        def step(conn):
            conn.execute("CREATE TABLE half_done (a)")
            os._exit(9)                      # killed with the transaction open
        R.MIGRATIONS = {{0: step}}
        R.ScheduleRegistry({world.path!r}, data_root={str(world.root)!r},
                           soul_id_provider=lambda: "s", body_fp_provider=lambda: "b")
        """)
    proc = subprocess.run([sys.executable, "-c", script], env=os.environ.copy(), capture_output=True, timeout=60)
    assert proc.returncode == 9, proc.stderr.decode()[-400:]
    verdict = R.inspect(world.path)
    assert verdict.state == "refused" and verdict.code == R.E_NO_PATH and verdict.schema_version == 0
    assert dict(table_rows(world.path, "meta"))["schema_version"] == "0"
    assert not sql(world.path, "SELECT name FROM sqlite_master WHERE name='half_done'")


# ---------------------------------------------------------------------------
# 4. Ownership binding and restore pause
# ---------------------------------------------------------------------------

def test_a_fresh_registry_binds_this_soul_and_machine_and_is_active(world):
    reg = world.open()
    binding = reg.binding()
    assert (binding.soul_id, binding.body_fp, binding.activation) == (SOUL_A, BODY_A, R.ACTIVE)
    assert reg.execution_gate() == R.ExecutionGate(True, R.ACTIVE, "active")


@pytest.mark.parametrize("soul, body", [(None, BODY_A), (SOUL_A, None), (None, None)])
def test_a_registry_created_where_identity_is_unknown_is_unidentified_and_never_guessed(world, soul, body):
    reg = world.open(soul=lambda: soul, body=lambda: body)
    assert reg.binding().activation == R.UNIDENTIFIED
    assert reg.execution_gate().permitted is False
    again = world.open()                       # identity now available: still paused, only activation lifts it
    assert again.execution_gate().permitted is False and again.binding().activation == R.UNIDENTIFIED
    assert again.activate_here(LOCAL()).prior_activation == R.UNIDENTIFIED
    assert again.execution_gate().permitted is True and again.binding().soul_id == SOUL_A


def test_an_identity_that_is_only_briefly_unreadable_pauses_that_open_without_persisting(world):
    world.open().close()
    quiet = world.open(soul=lambda: None)
    assert quiet.execution_gate() == R.ExecutionGate(False, R.UNIDENTIFIED, "identity_unavailable")
    assert quiet.binding().activation == R.ACTIVE               # not persisted: nothing changed
    assert world.open().execution_gate().permitted is True      # identity back: resumes, same soul and machine


@pytest.mark.parametrize("field", ["soul", "body"])
def test_another_soul_or_machine_pauses_and_the_pause_outlives_the_cause(world, field):
    world.open().close()
    if field == "soul":
        world.soul = SOUL_B
    else:
        world.body = BODY_B
    moved = world.open()
    assert moved.binding().activation == R.PAUSED_MISMATCH
    assert moved.execution_gate() == R.ExecutionGate(False, R.PAUSED_MISMATCH, R.PAUSED_MISMATCH)
    moved.close()
    world.soul, world.body = SOUL_A, BODY_A                     # back where it began
    assert world.open().execution_gate().permitted is False     # sticky: only the owner lifts it
    detail = json.loads(sql(world.path, "SELECT detail FROM event WHERE kind='ownership_mismatch'")[0][0])
    assert detail == {"soul_matches": field != "soul", "body_matches": field != "body"}


def test_a_restore_marker_pauses_an_existing_registry_even_when_identity_matches(world):
    world.open().close()
    world.mark_restored()
    restored = world.open()
    assert restored.binding().activation == R.PAUSED_RESTORED
    assert restored.execution_gate() == R.ExecutionGate(False, R.PAUSED_RESTORED, R.PAUSED_RESTORED)
    restored.close()
    import shutil
    shutil.rmtree(world.root / "restore_history")               # evidence removed: the pause stays
    assert world.open().execution_gate().permitted is False


def test_a_registry_created_in_a_restored_root_waits_for_the_owner_like_any_restore(world):
    world.mark_restored()                      # an older archive without a registry was restored here
    reg = world.open()
    assert reg.created is True and reg.binding().activation == R.PAUSED_RESTORED
    assert reg.execution_gate() == R.ExecutionGate(False, R.PAUSED_RESTORED, R.PAUSED_RESTORED)
    assert reg.status()["restore_pending"] == [RESTORE_ID]
    assert reg.activate_here(LOCAL()).restores_dispositioned == (RESTORE_ID,)
    assert reg.execution_gate().permitted is True


def test_mismatch_and_restore_together_need_one_activation_that_records_both(world):
    world.open().close()
    world.soul = SOUL_B
    world.mark_restored()
    reg = world.open()
    assert reg.binding().activation == R.PAUSED_MISMATCH
    outcome = reg.activate_here(LOCAL())
    assert outcome.prior_activation == R.PAUSED_MISMATCH and outcome.restores_dispositioned == (RESTORE_ID,)
    assert outcome.rebound is True
    binding = reg.binding()
    assert (binding.soul_id, binding.activation) == (SOUL_B, R.ACTIVE)
    assert json.loads(binding.prior_binding)["activation"] == R.PAUSED_MISMATCH
    assert [r[:2] for r in table_rows(world.path, "restore_disposition")] == [(RESTORE_ID, "owner_activated")]
    assert reg.execution_gate().permitted is True
    again = reg.activate_here(LOCAL())                          # idempotent: no new dispositions
    assert again.restores_dispositioned == () and len(table_rows(world.path, "restore_disposition")) == 1
    reg.close()
    world.mark_restored(OTHER_RESTORE_ID)                       # a SECOND restore pauses it again
    assert world.open().execution_gate().reason == R.PAUSED_RESTORED


def test_a_missing_binding_in_an_existing_registry_is_a_pause_not_a_fresh_start(world):
    world.open().close()
    tamper(world.path, "DELETE FROM owner_binding")
    reg = world.open()
    assert reg.binding().activation == R.PAUSED_MISMATCH
    assert reg.execution_gate().permitted is False and reg.execution_gate().activation == R.PAUSED_MISMATCH


def test_the_gate_re_reads_identity_and_restores_on_every_call(world):
    reg = world.open()
    assert reg.execution_gate().permitted is True
    world.body = BODY_B                                         # the file is moved while open
    assert reg.execution_gate() == R.ExecutionGate(False, R.PAUSED_MISMATCH, "ownership_mismatch")
    world.body = BODY_A
    world.mark_restored()
    assert reg.execution_gate() == R.ExecutionGate(False, R.PAUSED_RESTORED, "restore_pending")


def test_unreadable_restore_evidence_pauses_and_cannot_be_activated_away(world):
    world.open().close()
    world.mark_unreadable_restore_evidence()
    reg = world.open()
    assert reg.binding().activation == R.PAUSED_RESTORED
    assert reg.status()["restore_pending"] == ["unreadable"]
    with pytest.raises(R.ActivationRefused) as info:
        reg.activate_here(LOCAL())
    assert info.value.code == "restore_evidence_unreadable"
    assert reg.execution_gate().permitted is False and table_rows(world.path, "restore_disposition") == []


def test_a_planted_disposition_cannot_make_unreadable_restore_evidence_count_as_handled(world):
    world.open().close()
    world.mark_unreadable_restore_evidence()
    tamper(world.path, "INSERT INTO restore_disposition VALUES ('unreadable','owner_activated','x',1.0)")
    reg = world.open()
    assert reg.status()["restore_pending"] == ["unreadable"]
    assert reg.execution_gate() == R.ExecutionGate(False, R.PAUSED_RESTORED, R.PAUSED_RESTORED)


def test_a_paused_owner_registry_stays_paused_and_only_a_local_activation_resumes_it(world):
    world.open().close()
    tamper(world.path, "UPDATE owner_binding SET activation='paused_owner'")
    reg = world.open()
    assert reg.execution_gate() == R.ExecutionGate(False, R.PAUSED_OWNER, R.PAUSED_OWNER)
    reg.activate_here(LOCAL())
    assert reg.execution_gate().permitted is True


class _Forged:
    kind = oi.IngressKind.LOCAL_TEXT_SUBMISSION
    event_id = None
    _mint = object()


@pytest.mark.parametrize("ingress", [
    lambda: oi.telegram_relayed_text("tg-1"),
    lambda: oi.local_runtime_action("some_other_button"),
    lambda: oi.local_suspension_control("resume"),
    lambda: oi.local_suspension_control(oi.WIRE_SEAT_RELEASE_ACTION),
    lambda: _Forged(),
    lambda: SimpleNamespace(kind=oi.IngressKind.LOCAL_TEXT_SUBMISSION, event_id=None, _mint=oi._MINT),
    lambda: None,
    lambda: "local_text_submission",
], ids=["telegram", "other-runtime-action", "other-suspension-action", "wire-release-action", "forged-minted",
        "lookalike-object", "none", "string"])
def test_activation_refuses_everything_that_is_not_a_genuine_local_envelope(world, ingress):
    world.open().close()
    world.mark_restored()
    reg = world.open()
    with pytest.raises(R.ActivationRefused) as info:
        reg.activate_here(ingress())
    assert info.value.code == "not_local"
    assert reg.execution_gate().permitted is False and table_rows(world.path, "restore_disposition") == []


@pytest.mark.parametrize("ingress", [
    LOCAL,
    lambda: oi.local_runtime_action(oi.SCHEDULE_ACTIVATION_ACTION),
    lambda: oi.local_suspension_control(oi.SCHEDULE_ACTIVATION_ACTION),
])
def test_activation_accepts_exactly_the_three_local_forms_and_records_the_ingress(world, ingress):
    world.open().close()
    world.mark_restored()
    reg = world.open()
    envelope = ingress()
    reg.activate_here(envelope)
    event = sql(world.path, "SELECT ingress_kind, ingress_event_id FROM event WHERE kind='registry_activated'")
    assert event == [(envelope.kind.value, envelope.event_id)]


def test_activation_needs_an_identity_to_bind_to(world):
    world.open().close()
    world.mark_restored()
    reg = world.open(body=lambda: None)
    with pytest.raises(R.ActivationRefused) as info:
        reg.activate_here(LOCAL())
    assert info.value.code == "identity_unavailable" and reg.execution_gate().permitted is False


def test_status_names_neither_the_soul_nor_the_machine(world):
    reg = world.open()
    rendered = json.dumps(reg.status())
    assert SOUL_A not in rendered and BODY_A not in rendered
    reg.activate_here(LOCAL())
    for (detail,) in sql(world.path, "SELECT detail FROM event"):
        assert SOUL_A not in detail and BODY_A not in detail


def test_the_machine_fingerprint_comes_from_the_companion_primitive_and_fails_closed(tmp_path, monkeypatch):
    from chrome_companion import body
    ident = tmp_path / "machine-id"
    ident.write_text("0123456789abcdef0123456789abcdef\n")
    monkeypatch.setattr(body, "MACHINE_ID_PATH", str(ident))
    assert R._default_body_provider() == body.machine_fingerprint() and len(R._default_body_provider()) == 16
    ident.write_text("short")
    assert R._default_body_provider() is None
    monkeypatch.setattr(body, "MACHINE_ID_PATH", str(tmp_path / "missing"))
    assert R._default_body_provider() is None


# ---------------------------------------------------------------------------
# 5. The authoritative soul identity accessor
# ---------------------------------------------------------------------------

@pytest.fixture
def started_runtime(tmp_path):
    data = tmp_path / "soul-root"
    (data / "memory").mkdir(parents=True)
    (data / "memory").chmod(0o700)
    store = S.initialize(data, ingress=oi.local_suspension_control("init"))
    soul = store.soul_id
    store.close()
    try:
        yield data, soul
    finally:
        sr.stop()


def test_the_accessor_returns_the_authenticated_store_id_only_while_active(started_runtime, tmp_path):
    data, soul = started_runtime
    sr.stop()                                                   # (conftest keeps a disposable runtime running)
    assert sr.soul_id() is None                                 # not started: fail closed
    sr.start(data, role="test", heartbeat=False)
    assert sr.status().state is sr.State.ACTIVE
    assert sr.soul_id() == soul and sr.soul_id(data) == soul
    assert sr.soul_id(tmp_path / "another-root") is None        # a different root never gets this soul
    assert sr.soul_id(str(data) + "/../soul-root") == soul      # compared by real path
    sr.stop()
    assert sr.soul_id() is None


def test_the_accessor_is_none_once_the_open_store_reports_a_fault(started_runtime, monkeypatch):
    data, soul = started_runtime
    sr.start(data, role="test", heartbeat=False)
    assert sr.soul_id() == soul
    monkeypatch.setattr(type(sr._store), "fault", property(lambda self: object()))
    assert sr.soul_id() is None


def test_the_accessor_is_none_for_an_uninitialized_or_faulted_store(tmp_path):
    data = tmp_path / "empty"
    (data / "memory").mkdir(parents=True)
    (data / "memory").chmod(0o700)
    try:
        sr.start(data, role="test", heartbeat=False)
        assert sr.status().state is sr.State.UNINITIALIZED and sr.soul_id() is None
    finally:
        sr.stop()


def test_the_registry_binds_the_real_authenticated_soul_through_the_accessor(started_runtime, tmp_path, monkeypatch):
    data, soul = started_runtime
    from chrome_companion import body
    ident = tmp_path / "machine-id"
    ident.write_text("feedfacefeedfacefeedfacefeedface\n")
    monkeypatch.setattr(body, "MACHINE_ID_PATH", str(ident))
    sr.start(data, role="test", heartbeat=False)
    reg = R.ScheduleRegistry(str(data / "scheduler" / "registry.db"), data_root=str(data))
    try:
        assert reg.binding().soul_id == soul and reg.binding().body_fp == body.machine_fingerprint()
        assert reg.execution_gate().permitted is True
        sr.stop()                                               # the runtime goes away: identity unavailable
        assert reg.execution_gate() == R.ExecutionGate(False, R.UNIDENTIFIED, "identity_unavailable")
    finally:
        reg.close()


def test_the_registry_does_not_duplicate_the_pin_reading_logic():
    src = (REPO / "core/schedule_registry.py").read_text()
    for forbidden in ("soul_identity", "_read_identity", "O_NOFOLLOW", "pin_hash", "open_store", "SuspensionStore"):
        assert forbidden not in src, forbidden
    assert "suspension_runtime.soul_id" in src


# ---------------------------------------------------------------------------
# 6. B1 executes nothing: the boundary, pinned
# ---------------------------------------------------------------------------

def _imports(tree):
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
            names.update(f"{node.module}.{a.name}" for a in node.names)
    return names


def test_the_registry_module_imports_nothing_that_could_run_work():
    tree = ast.parse((REPO / "core/schedule_registry.py").read_text())
    imported = _imports(tree)
    banned = ("core.agent", "core.task_queue", "core.dispatch_ledger", "core.llm", "core.backends", "core.headless",
              "core.telegram", "core.suspension", "tools", "ui", "subprocess", "socket", "requests", "httpx",
              "asyncio", "concurrent", "multiprocessing", "http", "urllib")
    for name in imported:
        assert not any(name == b or name.startswith(b + ".") for b in banned), name
    # The only suspension-side name it may reach is the runtime accessor, imported lazily.
    assert [n for n in imported if n.startswith("core.suspension")] == ["core.suspension_runtime"]
    called = {n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
              for n in ast.walk(tree) if isinstance(n, ast.Call)}
    assert not called & {"Thread", "Timer", "ThreadPoolExecutor", "Popen", "run", "system", "start", "submit",
                         "create_task", "admit_dispatch", "import_module", "__import__", "eval", "exec"}


def test_the_registry_has_no_function_that_creates_claims_runs_or_delivers():
    tree = ast.parse((REPO / "core/schedule_registry.py").read_text())
    functions = {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    verbs = ("create_schedule", "edit_schedule", "cut_occurrence", "claim", "run", "execute_", "dispatch", "deliver",
             "settle", "enqueue", "fire", "start", "schedule_", "append_effect", "ack_result", "purge")
    assert not [f for f in functions if any(v in f for v in verbs)], sorted(functions)
    assert not any(isinstance(n, ast.AsyncFunctionDef) for n in ast.walk(tree))


def test_nothing_in_the_product_imports_the_registry_yet():
    tracked = subprocess.run(["git", "ls-files", "*.py"], cwd=REPO, capture_output=True, text=True, check=True).stdout.split()
    assert "core/agent_backup.py" in tracked
    importers = []
    for rel in tracked:
        if rel.startswith("tests/") or rel == "core/schedule_registry.py":
            continue
        try:
            tree = ast.parse((REPO / rel).read_text(errors="replace"))
        except SyntaxError:
            continue
        reaches = {n for n in _imports(tree) if n in ("core.schedule_registry", "schedule_registry")}
        reaches |= {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and n.value == "core.schedule_registry"}
        if reaches:
            importers.append(rel)
    assert importers == [], importers


def test_registering_and_opening_never_touch_the_pulse_ledger_or_a_provider(world, monkeypatch):
    from core import dispatch_ledger
    monkeypatch.setattr(dispatch_ledger, "get_ledger", lambda: pytest.fail("the registry must not open the ledger"))
    monkeypatch.setattr(dispatch_ledger, "admit_dispatch", lambda *a, **k: pytest.fail("no dispatch from the registry"))
    reg = world.open()
    reg.activate_here(LOCAL())
    reg.status()
    reg.execution_gate()
    assert not (world.root / "ledger").exists()


def test_the_registry_never_names_the_restore_history_folder():
    src = (REPO / "core/schedule_registry.py").read_text()
    assert "restore_history" not in src and "HISTORY_DIRNAME" not in src
    assert "wire_seat_gate.restore_marker_ids(self.data_root)" in src


# ---------------------------------------------------------------------------
# 7. Verified Agent Backup integration
# ---------------------------------------------------------------------------

def put_registry(data: Path, *, soul=SOUL_A, body=BODY_A) -> R.ScheduleRegistry:
    reg = R.ScheduleRegistry(str(data / "scheduler" / "registry.db"), data_root=str(data),
                             soul_id_provider=lambda: soul, body_fp_provider=lambda: body)
    return reg


def build_v2(source, dest):
    data, base = source
    return abx.build_review_export_with_receipt(str(data), str(base), str(dest),
                                                identity_trailers_path=NO_IDENTITY_TRAILERS,
                                                credentials_path=NO_CREDENTIALS)


def members(manifest):
    return {m["logical_id"]: m for m in manifest["members"]}


def read_zip(path):
    with zipfile.ZipFile(path) as z:
        return {n: z.read(n) for n in z.namelist()}


def test_archives_made_before_a_registry_existed_still_verify_and_restore(source, target, tmp_path):
    manifest, _ = build_v2(source, tmp_path / "old.zip")
    assert "state.databases.schedule_registry_db" not in members(manifest)
    assert abx.verify_export(str(tmp_path / "old.zip"))["valid"] is True
    plan, receipt = restore(tmp_path / "old.zip", *target)
    assert ar.verify_restored_root(target[0], receipt)["passed"] is True
    assert not (target[0] / "scheduler").exists()


def test_the_registry_is_captured_verified_and_restored_paused_by_the_real_engine(source, target, tmp_path):
    data, base = source
    live = put_registry(data)                   # open, bound active, WAL files present while exporting
    manifest, receipt = build_v2(source, tmp_path / "with.zip")
    member = members(manifest)["state.databases.schedule_registry_db"]
    assert (member["archive_path"], member["required"], member["content_kind"]) == (
        "state/databases/schedule_registry.db", False, "sqlite_database")
    assert member["database_metadata"]["integrity_check"] == "ok"
    verdict = abx.verify_export(str(tmp_path / "with.zip"))
    assert verdict["valid"] is True, verdict["errors"]
    payload = read_zip(tmp_path / "with.zip")["state/databases/schedule_registry.db"]
    assert payload.startswith(b"SQLite format 3")
    live.close()

    plan, restored_receipt = restore(tmp_path / "with.zip", *target)
    restored = target[0] / "scheduler" / "registry.db"
    assert restored.is_file() and ar.verify_restored_root(target[0], restored_receipt)["passed"] is True
    # Restore wrote the file only: it neither activated nor dispositioned anything.
    assert rows(restored, "SELECT restore_id FROM restore_disposition") == []
    assert rows(restored, "SELECT activation FROM owner_binding") == [("active",)]   # as archived, until opened

    same_everything = R.ScheduleRegistry(str(restored), data_root=str(target[0]),
                                         soul_id_provider=lambda: SOUL_A, body_fp_provider=lambda: BODY_A)
    try:
        assert same_everything.binding().activation == R.PAUSED_RESTORED
        assert same_everything.execution_gate() == R.ExecutionGate(False, R.PAUSED_RESTORED, R.PAUSED_RESTORED)
        assert same_everything.status()["restore_pending"] == [plan["restore_id"]]
        assert same_everything.activate_here(LOCAL()).restores_dispositioned == (plan["restore_id"],)
        assert same_everything.execution_gate().permitted is True
    finally:
        same_everything.close()


def test_restoring_onto_another_soul_and_machine_pauses_for_mismatch_and_restore(source, target, tmp_path):
    data, _ = source
    put_registry(data).close()
    build_v2(source, tmp_path / "with.zip")
    restore(tmp_path / "with.zip", *target)
    other = R.ScheduleRegistry(str(target[0] / "scheduler/registry.db"), data_root=str(target[0]),
                               soul_id_provider=lambda: SOUL_B, body_fp_provider=lambda: BODY_B)
    try:
        assert other.binding().activation == R.PAUSED_MISMATCH and other.execution_gate().permitted is False
        assert other.activate_here(LOCAL()).rebound is True
        assert (other.binding().soul_id, other.binding().body_fp) == (SOUL_B, BODY_B)
    finally:
        other.close()


def test_a_tampered_registry_member_is_refused_before_anything_is_written(source, target, tmp_path):
    data, _ = source
    put_registry(data).close()
    build_v2(source, tmp_path / "with.zip")
    items = read_zip(tmp_path / "with.zip")
    items["state/databases/schedule_registry.db"] = items["state/databases/schedule_registry.db"][:-9] + b"tampered!"
    bad = tmp_path / "tampered.zip"
    with zipfile.ZipFile(bad, "w", zipfile.ZIP_DEFLATED) as z:
        for name, payload in items.items():
            z.writestr(ab._make_v1_zipinfo(name), payload)
    assert abx.verify_export(str(bad))["valid"] is False
    with pytest.raises(ar.RestoreRefused):
        restore(bad, *target)
    assert not target[0].exists()


GOOD_BYTES = {}


def registry_bytes(tmp_path):
    """A real registry as non-WAL bytes (the shape the backup snapshot carries)."""
    if "b" not in GOOD_BYTES:
        w = World(tmp_path / "bytes-root")
        w.open().close()
        copy = tmp_path / "bytes-copy.db"
        with contextlib.closing(sqlite3.connect(w.path)) as src, contextlib.closing(sqlite3.connect(copy)) as dst:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")
        GOOD_BYTES["b"] = copy.read_bytes()
    return GOOD_BYTES["b"]


def test_the_verifier_proves_the_registry_role_not_just_some_sqlite_file(tmp_path):
    good = registry_bytes(tmp_path)
    assert ab._verify_sqlite_payload(good, "schedule_registry") == (True, "")
    with contextlib.closing(sqlite3.connect(":memory:")) as lookalike:
        lookalike.executescript("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT); "
                                "INSERT INTO meta VALUES('kind','pulse_dispatch_ledger');")
        assert not ab._verify_sqlite_payload(lookalike.serialize(), "schedule_registry")[0]
    with contextlib.closing(sqlite3.connect(":memory:")) as missing:
        missing.deserialize(good)
        missing.execute("DROP TABLE owner_binding")
        missing.commit()
        assert not ab._verify_sqlite_payload(missing.serialize(), "schedule_registry")[0]
    with contextlib.closing(sqlite3.connect(":memory:")) as wrong_kind:
        wrong_kind.deserialize(good)
        wrong_kind.execute("UPDATE meta SET value='something_else' WHERE key='kind'")
        wrong_kind.commit()
        ok, reason = ab._verify_sqlite_payload(wrong_kind.serialize(), "schedule_registry")
    assert not ok and "schedule_registry" in reason
    assert not ab._verify_sqlite_payload(b"not sqlite", "schedule_registry")[0]
    assert ab._SQLITE_ROLE_BY_LOGICAL_ID["state.databases.schedule_registry_db"] == "schedule_registry"


def test_the_backup_verifier_checks_structure_but_not_the_schema_version(tmp_path):
    """A newer-version registry still verifies as an archive member (the registry
    itself refuses to open it, by name): the validator never learns versions."""
    with contextlib.closing(sqlite3.connect(":memory:")) as conn:
        conn.deserialize(registry_bytes(tmp_path))
        conn.execute("UPDATE meta SET value='9' WHERE key='schema_version'")
        conn.commit()
        assert ab._verify_sqlite_payload(conn.serialize(), "schedule_registry") == (True, "")


def test_a_damaged_live_registry_stops_the_export_instead_of_being_skipped(source, tmp_path):
    data, _ = source
    put_registry(data).close()
    Path(data / "scheduler/registry.db").write_bytes(b"garbage" * 200)
    dest = tmp_path / "never.zip"
    with pytest.raises(ab.AgentBackupError):
        build_v2(source, dest)
    assert not dest.exists()


def test_an_ordinary_v1_backup_is_not_invalidated_by_a_registry(source, tmp_path):
    data, base = source
    live = put_registry(data)
    dest = tmp_path / "v1.zip"
    ab.build_agent_backup(str(data), str(base), str(dest), identity_trailers_path=NO_IDENTITY_TRAILERS,
                          credentials_path=NO_CREDENTIALS)
    assert ab.verify_agent_backup(str(dest))["valid"] is True
    assert "state/databases/schedule_registry.db" in read_zip(dest)
    live.close()


@pytest.fixture(autouse=True)
def _fresh_export_cache():
    abx._c1_observation_cache.clear()
    yield
    abx._c1_observation_cache.clear()


def c1_initialized(data: Path):
    (data / "memory").chmod(0o700)
    store = S.initialize(data, ingress=oi.local_suspension_control("init"))
    store.trip(store.capture(S.OWNER_SCOPE), trigger=S.Trigger.BREAKER_TRIPPED,
               evidence={"trip_kind": "stale_streak", "executed_calls": 7})
    store.close()


def test_a_registry_does_not_block_a_verified_agent_backup_and_is_part_of_its_coverage(source, tmp_path):
    data, base = source
    c1_initialized(data)
    without = abx.export_verified_agent_backup(str(data), str(base), str(tmp_path / "without.zip"),
                                               credentials_path=NO_CREDENTIALS,
                                               identity_trailers_path=NO_IDENTITY_TRAILERS)[1]
    assert without["full_agent_coverage"] is True and without["coverage_blockers"] == []
    live = put_registry(data)
    live.activate_here(LOCAL())
    report = inv.inventory(str(data))
    assert report.no_known_blockers, report.blockers
    manifest, receipt = abx.export_verified_agent_backup(str(data), str(base), str(tmp_path / "with.zip"),
                                                         credentials_path=NO_CREDENTIALS,
                                                         identity_trailers_path=NO_IDENTITY_TRAILERS)
    assert receipt["full_agent_coverage"] is True and receipt["coverage_blockers"] == []
    assert "state.databases.schedule_registry_db" in members(manifest)
    parity = inv.parity(report, manifest)
    # The registry is both expected by the inventory and archived. (A Verified Agent Backup also carries
    # its own sanitized C1 record, which the data-root inventory rightly does not predict.)
    assert parity["missing_from_archive"] == [] and parity["unexpected_in_archive"] == ["state/c1/recovery_state.json"]
    assert "state/databases/schedule_registry.db" in report.expected_archive_paths()
    assert abx.confirm_export_result(str(tmp_path / "with.zip"), manifest, receipt)["full_agent_coverage"] is True
    live.close()


def test_negative_control_without_the_inventory_declarations_a_registry_would_block(source, monkeypatch):
    data, base = source
    baseline = set(inv.inventory(str(data)).blockers)
    put_registry(data).close()
    assert set(inv.inventory(str(data)).blockers) == baseline
    monkeypatch.setattr(inv, "_CONTAINERS", inv._CONTAINERS - {"scheduler"})
    assert set(inv.inventory(str(data)).blockers) - baseline == {"scheduler"}
    monkeypatch.undo()
    monkeypatch.setattr(inv, "_CAPTURED_FILES", {k: v for k, v in inv._CAPTURED_FILES.items()
                                                 if k != "scheduler/registry.db"})
    assert set(inv.inventory(str(data)).blockers) - baseline == {"scheduler/registry.db"}


def test_the_inventory_classes_every_registry_file_and_blocks_everything_else_under_scheduler(source):
    data, _ = source
    put_registry(data).close()
    scheduler = data / "scheduler"
    for name in ("registry.db-wal", "registry.db-shm", "registry.db-journal"):
        (scheduler / name).write_bytes(b"")
    premigration = scheduler / "premigration"
    premigration.mkdir(mode=0o700)
    stem = "registry.v1.20261202T093000Z.deadbeef"
    for suffix in (".db", ".json", ".db.tmp", ".json.tmp"):
        (premigration / (stem + suffix)).write_bytes(b"x")
    classes = {e.relpath: e for e in inv.inventory(str(data)).entries if e.relpath.startswith("scheduler/")}
    assert classes["scheduler/registry.db"].cls == inv.CAPTURED
    assert classes["scheduler/registry.db"].logical_id == "state.databases.schedule_registry_db"
    for name in ("registry.db-wal", "registry.db-shm", "registry.db-journal"):
        assert classes["scheduler/" + name].cls == inv.CAPTURED and classes["scheduler/" + name].archive_path is None
    for suffix in (".db", ".json", ".db.tmp", ".json.tmp"):
        assert classes[f"scheduler/premigration/{stem}{suffix}"].cls == inv.EPHEMERAL
    baseline = set(inv.inventory(str(data)).blockers)
    assert not {b for b in baseline if b.startswith("scheduler")}
    for stray in ("notes.txt", "premigration/other.db", "premigration/registry.v1.not-a-stamp.db"):
        (scheduler / stray).write_bytes(b"x")
    blockers = set(inv.inventory(str(data)).blockers) - baseline
    assert {"scheduler/notes.txt", "scheduler/premigration/other.db",
            "scheduler/premigration/registry.v1.not-a-stamp.db"} <= set(blockers)


def test_a_linked_scheduler_folder_is_unsafe_for_the_inventory(source, tmp_path):
    data, _ = source
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    baseline = set(inv.inventory(str(data)).blockers)
    os.symlink(elsewhere, data / "scheduler")
    assert set(inv.inventory(str(data)).blockers) - baseline == {"scheduler"}


def test_the_restore_intake_names_the_registry_as_a_recoverable_unit(source, target, tmp_path):
    data, _ = source
    put_registry(data).close()
    build_v2(source, tmp_path / "with.zip")
    assert ri._unit_of("state.databases.schedule_registry_db") == "schedule_registry"
    disposition, text = ri._UNIT_POLICY["schedule_registry"]
    assert disposition == "recover" and "paused" in text and "activates this machine" in text
    assert ri._DATA_TARGETS["schedule_registry"] == ["scheduler/registry.db"]
    assert ar._placement("state/databases/schedule_registry.db", "ab" * 16) == ("data", "scheduler/registry.db", "sqlite")
    intake = ri.intake_archive(str(tmp_path / "with.zip"))
    assert intake["refusal"] is None
    assert "schedule_registry" in json.dumps(intake)
    preview = ri.preview_recovery(intake, str(target[0]), str(target[1]))
    assert preview["writes_performed"] is False
    assert "schedule_registry" in json.dumps(preview)
