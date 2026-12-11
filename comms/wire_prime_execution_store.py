"""Durable execution receipts referencing Wire tasks, never a second scheduler."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import uuid

from comms.wire_prime_intake import PrimeIntakeStore
from comms.wire_prime_grant import OwnerAssignment


PHASES = frozenset({'prepared', 'claiming', 'ready', 'launching', 'running',
                    'waiting', 'reporting', 'finished', 'failed', 'interrupted', 'unknown'})
TERMINAL = frozenset({'finished', 'failed', 'interrupted', 'unknown'})
EDGES = {
    'prepared': {'claiming', 'interrupted', 'unknown'},
    'claiming': {'ready', 'unknown', 'interrupted'},
    'ready': {'launching', 'reporting', 'unknown', 'interrupted'},
    'launching': {'ready', 'running', 'reporting', 'unknown'},
    'running': {'waiting', 'reporting', 'unknown'},
    'waiting': {'ready', 'reporting', 'unknown'},
    'reporting': {'finished', 'failed', 'interrupted', 'unknown'},
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS wire_prime_execution (
    execution_id TEXT PRIMARY KEY,
    relay_root TEXT NOT NULL,
    task_ref TEXT NOT NULL,
    intake_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL UNIQUE,
    descriptor_json TEXT NOT NULL,
    source_json TEXT NOT NULL,
    phase TEXT NOT NULL,
    details_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(relay_root, task_ref)
);
CREATE TABLE IF NOT EXISTS wire_prime_execution_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    execution_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS wire_prime_intake_diagnostic (
    intake_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    note TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


class ExecutionConflict(ValueError):
    pass


class PrimeExecutionStore(PrimeIntakeStore):
    """Same DB/locking discipline as intake; reads do not create tables."""

    @staticmethod
    def _decode_execution(row):
        if row is None:
            return None
        record = dict(row)
        record['details'] = json.loads(record.pop('details_json'))
        return record

    @staticmethod
    def _initialize(conn):
        # executescript may commit pending work, so initialize BEFORE BEGIN.
        conn.executescript(_SCHEMA)
        conn.execute('BEGIN IMMEDIATE')

    @staticmethod
    def _event(conn, record, kind, payload):
        conn.execute("INSERT INTO wire_prime_execution_events "
                     "(execution_id,attempt_id,kind,payload_json,created_at) "
                     "VALUES (?,?,?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
                     (record['execution_id'], record['attempt_id'], kind,
                      json.dumps(payload, sort_keys=True, ensure_ascii=False)))

    def prepare(self, item: dict, assignment: OwnerAssignment, details: dict) -> tuple[dict, bool]:
        root, ref = item['relay_root'], assignment.task_ref
        identity = hashlib.sha256((root + '\0' + ref).encode()).hexdigest()
        attempt = str(uuid.uuid4())
        with self._write() as conn:
            self._initialize(conn)
            # Keep the additive schema compatible with the strict ordinary
            # backup/restore importer. References are checked in this same
            # serialized write transaction, without new schema FK shapes.
            intake = conn.execute('SELECT relay_root,source_json,request_json FROM wire_prime_intake WHERE intake_id=?',
                                  (item['intake_id'],)).fetchone()
            if (intake is None or intake['relay_root'] != root
                    or intake['source_json'] != json.dumps(item['source'], sort_keys=True)
                    or intake['request_json'] != json.dumps(item['request'], sort_keys=True)):
                raise ExecutionConflict('The execution must reference its exact saved intake.')
            old = conn.execute('SELECT * FROM wire_prime_execution WHERE execution_id=?',
                               (identity,)).fetchone()
            if old is not None:
                if old['descriptor_json'] != assignment.descriptor_json or old['source_json'] != assignment.source_json:
                    raise ExecutionConflict('This Wire task already has a different execution receipt.')
                return self._decode_execution(old), False
            conn.execute("INSERT INTO wire_prime_execution "
                         "(execution_id,relay_root,task_ref,intake_id,attempt_id,descriptor_json,"
                         "source_json,phase,details_json,created_at,updated_at) "
                         "VALUES (?,?,?,?,?,?,?,'prepared',?,strftime('%Y-%m-%dT%H:%M:%fZ','now'),"
                         "strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
                         (identity, root, ref, item['intake_id'], attempt,
                          assignment.descriptor_json, assignment.source_json,
                          json.dumps(details, sort_keys=True, ensure_ascii=False)))
            row = self._decode_execution(conn.execute('SELECT * FROM wire_prime_execution WHERE execution_id=?',
                                                       (identity,)).fetchone())
            self._event(conn, row, 'prepared', details)
            return row, True

    def execution_get(self, execution_id: str) -> dict | None:
        if not self.path.exists():
            return None
        with closing(self._read()) as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='wire_prime_execution'").fetchone():
                return None
            return self._decode_execution(conn.execute('SELECT * FROM wire_prime_execution WHERE execution_id=?',
                                                       (execution_id,)).fetchone())

    def execution_list(self, phases=None) -> list[dict]:
        if not self.path.exists():
            return []
        with closing(self._read()) as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='wire_prime_execution'").fetchone():
                return []
            rows = conn.execute('SELECT * FROM wire_prime_execution ORDER BY created_at,execution_id')
            return [self._decode_execution(row) for row in rows if phases is None or row['phase'] in phases]

    def transition(self, execution_id: str, attempt_id: str, *, expected, phase: str,
                   changes=None, kind='transition') -> dict | None:
        """Compare-and-update one attempt; stale callbacks never reopen work."""
        if phase not in PHASES or not set(expected) <= PHASES:
            raise ValueError('invalid Wire execution phase')
        changes = dict(changes or {})
        with self._write() as conn:
            self._initialize(conn)
            old = conn.execute('SELECT * FROM wire_prime_execution WHERE execution_id=?',
                               (execution_id,)).fetchone()
            if old is None or old['attempt_id'] != attempt_id or old['phase'] not in expected:
                return None
            if old['phase'] in TERMINAL and phase != old['phase']:
                raise ExecutionConflict('Terminal execution requires explicit receipt reconciliation, never a restart.')
            if phase != old['phase'] and phase not in EDGES.get(old['phase'], set()):
                raise ExecutionConflict('Invalid execution transition; no completion without a saved report.')
            details = json.loads(old['details_json'])
            details.update(changes)
            conn.execute("UPDATE wire_prime_execution SET phase=?,details_json=?,"
                         "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE execution_id=? AND attempt_id=?",
                         (phase, json.dumps(details, sort_keys=True, ensure_ascii=False), execution_id, attempt_id))
            row = self._decode_execution(conn.execute('SELECT * FROM wire_prime_execution WHERE execution_id=?',
                                                       (execution_id,)).fetchone())
            self._event(conn, row, kind, {'from': old['phase'], 'to': phase, 'changes': changes})
            return row

    def unexamined(self) -> list[dict]:
        """All retained intakes, without the display panel's page boundary."""
        if not self.path.exists():
            return []
        with closing(self._read()) as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='wire_prime_intake'").fetchone():
                return []
            diagnosed = conn.execute("SELECT 1 FROM sqlite_master WHERE name='wire_prime_intake_diagnostic'").fetchone()
            clause = (' AND intake_id NOT IN (SELECT intake_id FROM wire_prime_intake_diagnostic)'
                      if diagnosed else '')
            return [self._decode(row) for row in conn.execute(
                "SELECT * FROM wire_prime_intake WHERE state='needs_review'" + clause +
                ' ORDER BY created_at,intake_id')]

    def retry_diagnostic(self, intake_id: str) -> None:
        """A real owner click may retry lookup; it never reopens an attempt."""
        with self._write() as conn:
            self._initialize(conn)
            conn.execute('DELETE FROM wire_prime_intake_diagnostic WHERE intake_id=?', (intake_id,))

    def diagnose(self, intake_id: str, state: str, note: str) -> None:
        if state not in {'needs_bino', 'unavailable'}:
            raise ValueError('invalid Prime intake diagnostic')
        with self._write() as conn:
            self._initialize(conn)
            if not conn.execute('SELECT 1 FROM wire_prime_intake WHERE intake_id=?', (intake_id,)).fetchone():
                raise ExecutionConflict('Unknown Prime intake.')
            conn.execute("INSERT INTO wire_prime_intake_diagnostic VALUES (?,?,?,"
                         "strftime('%Y-%m-%dT%H:%M:%fZ','now')) ON CONFLICT(intake_id) DO UPDATE SET "
                         "state=excluded.state,note=excluded.note,updated_at=excluded.updated_at",
                         (intake_id, state, note))

    def diagnostics(self) -> dict:
        if not self.path.exists():
            return {}
        with closing(self._read()) as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='wire_prime_intake_diagnostic'").fetchone():
                return {}
            return {row['intake_id']: dict(row) for row in conn.execute('SELECT * FROM wire_prime_intake_diagnostic')}

    def events(self, execution_id: str) -> list[dict]:
        if not self.path.exists():
            return []
        with closing(self._read()) as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='wire_prime_execution_events'").fetchone():
                return []
            return [dict(row) for row in conn.execute('SELECT * FROM wire_prime_execution_events '
                                                     'WHERE execution_id=? ORDER BY event_id', (execution_id,))]
