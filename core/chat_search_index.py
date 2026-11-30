"""S1-A: maintain the existing derived chat FTS index, never its source.

Full content parity is a startup/maintenance write diagnostic. Runtime reads
use a bound startup proof plus read-only tripwires for shipped append/delete
writers. Direct source UPDATE/index manipulation is outside that contract.
"""
from dataclasses import dataclass
from functools import lru_cache
import os
import re
import shutil
import sqlite3
import threading
import time

MAX_ROWS = 50_000
MAX_TEXT_BYTES = 32 * 1024 * 1024
MAINTENANCE_SECONDS = 2.0
FTS_NAME = 'chat_messages_fts'
FTS_SQL = "CREATE VIRTUAL TABLE chat_messages_fts USING fts5(role, content, content='chat_messages', content_rowid='id')"
TRIGGERS = {
    'chat_messages_ai': 'CREATE TRIGGER chat_messages_ai AFTER INSERT ON chat_messages BEGIN '
                        'INSERT INTO chat_messages_fts(rowid, role, content) VALUES (new.id, new.role, new.content); END',
    'chat_messages_ad': 'CREATE TRIGGER chat_messages_ad AFTER DELETE ON chat_messages BEGIN '
                        'INSERT INTO chat_messages_fts(chat_messages_fts, rowid, role, content) '
                        "VALUES ('delete', old.id, old.role, old.content); END",
}
EXPECTED = {FTS_NAME: FTS_SQL, **TRIGGERS}
_runtime_binding = None
_proof_lock = threading.RLock()


@dataclass(frozen=True)
class IndexState:
    ready: bool
    detail: str
    rebuilt: bool = False
    resource_limited: bool = False


class MaintenanceUnavailable(Exception):
    pass


class MaintenanceGate(MaintenanceUnavailable):
    """Only declared index resource gates permit degraded disaster recovery."""


def normalize_sql(sql):
    # Same ASCII whitespace convention as Restore, not Unicode str.split().
    return re.sub(r'[ \t\n\f\r]+', ' ', str(sql or '')).strip()


def _read(conn, statement, parameters=()):
    return conn.execute(statement, parameters).fetchall()


def _missing_objects(read):
    rows = read('SELECT type,name,sql FROM sqlite_master WHERE lower(name) IN (?,?,?)', tuple(EXPECTED))
    seen = set()
    for kind, name, sql in rows:
        expected_type = 'table' if name == FTS_NAME else 'trigger'
        if name not in EXPECTED or kind != expected_type or normalize_sql(sql) != EXPECTED[name]:
            raise MaintenanceUnavailable('Unknown or conflicting chat index schema; left unchanged.')
        seen.add(name)
    return [name for name in EXPECTED if name not in seen]


@lru_cache(maxsize=1)
def parity_capable():
    """A linked SQLite must reject a deliberate hole, not ignore rank=1."""
    conn = sqlite3.connect(':memory:')
    try:
        conn.execute('CREATE TABLE probe(id INTEGER PRIMARY KEY,content TEXT)')
        conn.execute("INSERT INTO probe VALUES(1,'deliberate historical hole')")
        conn.execute("CREATE VIRTUAL TABLE probe_fts USING fts5(content,content='probe',content_rowid='id')")
        try:
            conn.execute("INSERT INTO probe_fts(probe_fts,rank) VALUES('integrity-check',1)")
        except sqlite3.DatabaseError:
            pass
        else:
            return False
        conn.execute("INSERT INTO probe_fts(probe_fts) VALUES('rebuild')")
        conn.execute("INSERT INTO probe_fts(probe_fts,rank) VALUES('integrity-check',1)")
        return True
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def _database_path(read):
    return next((row[2] for row in read('PRAGMA database_list') if row[1] == 'main'), '')


def _binding(conn, read):
    path = _database_path(read)
    if not path:
        return ('memory', id(conn))
    path = os.path.realpath(path)
    stat = os.stat(path)
    return (path, stat.st_dev, stat.st_ino)


def _space_available(conn):
    path = _database_path(lambda sql, parameters=(): _read(conn, sql, parameters))
    return None if not path else shutil.disk_usage(os.path.dirname(path)).free


def maintain_index(conn, *, free_bytes=None):
    """Derived-only atomic maintenance; caller-owned transactions stay owned.

    Callers supply a connection with no external progress handler. The known
    startup and staged Restore callers meet this contract. No connection is
    closed here; standalone transactions are finalized, outer ones preserved.
    """
    if not parity_capable():
        return IndexState(False, 'FTS rank=1 content parity is unavailable; maintenance pending.')
    deadline = time.monotonic() + MAINTENANCE_SECONDS
    outer = conn.in_transaction
    started = False
    previous_busy = None
    rebuilt = False

    def check():
        if time.monotonic() >= deadline:
            raise MaintenanceGate('Chat index maintenance deadline exhausted; maintenance pending.')

    def execute(statement, parameters=()):
        check()
        cursor = conn.execute(statement, parameters)
        check()
        return cursor

    try:
        previous_busy = conn.execute('PRAGMA busy_timeout').fetchone()[0]
        conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        execute(f'PRAGMA busy_timeout={max(1, int((deadline-time.monotonic())*1000))}')
        check()
        conn.execute('SAVEPOINT search_chat_maintenance' if outer else 'BEGIN IMMEDIATE')
        started = True
        check()
        read = lambda sql, parameters=(): execute(sql, parameters).fetchall()
        missing = _missing_objects(read)
        count, text_bytes = read('''
            SELECT count(*),coalesce(sum(n),0) FROM (
                SELECT length(CAST(role AS BLOB))+length(CAST(content AS BLOB)) AS n
                FROM chat_messages LIMIT ?)
        ''', (MAX_ROWS+1,))[0]
        if count > MAX_ROWS or text_bytes > MAX_TEXT_BYTES:
            raise MaintenanceGate('Chat index exceeds bounded maintenance size; maintenance pending.')
        available = _space_available(conn) if free_bytes is None else free_bytes
        required = 2*1024**3 + max(64*1024**2, 4*text_bytes)
        if available is not None and available < required:
            raise MaintenanceGate('Chat index maintenance disk reserve unavailable; maintenance pending.')
        for name in missing:
            execute(EXPECTED[name])
        try:
            execute("INSERT INTO chat_messages_fts(chat_messages_fts,rank) VALUES('integrity-check',1)")
        except sqlite3.DatabaseError as exc:
            # A known-shaped derived-index parity mismatch, not an arbitrary
            # unreadable-source error or unknown schema, is rebuildable.
            if getattr(exc, 'sqlite_errorcode', None) != sqlite3.SQLITE_CORRUPT_VTAB:
                raise  # preserve the actual error code; only our expired interrupt is a time gate
            check()
            execute("INSERT INTO chat_messages_fts(chat_messages_fts) VALUES('rebuild')")
            rebuilt = True
            execute("INSERT INTO chat_messages_fts(chat_messages_fts,rank) VALUES('integrity-check',1)")
        check()
        conn.execute('RELEASE search_chat_maintenance' if outer else 'COMMIT')
        started = False
        return IndexState(True, 'Chat FTS source/content parity verified.', rebuilt)
    except (MaintenanceUnavailable, sqlite3.Error, OSError) as exc:
        if isinstance(exc, MaintenanceUnavailable):
            detail = str(exc)
        else:
            detail = 'Chat index maintenance unavailable or interrupted; source unchanged, maintenance pending.'
        # Do not turn arbitrary database/source failures into resource refusals.
        # The installed progress handler is the sole interrupt source here.
        own_deadline_interrupt = (isinstance(exc, sqlite3.Error)
                                  and getattr(exc, 'sqlite_errorcode', None) == sqlite3.SQLITE_INTERRUPT
                                  and time.monotonic() >= deadline)
        return IndexState(False, detail, resource_limited=isinstance(exc, MaintenanceGate) or own_deadline_interrupt)
    finally:
        conn.set_progress_handler(None, 0)
        if started and conn.in_transaction:
            if outer:
                conn.execute('ROLLBACK TO search_chat_maintenance')
                conn.execute('RELEASE search_chat_maintenance')
            else:
                conn.rollback()
        if previous_busy is not None:
            conn.execute(f'PRAGMA busy_timeout={int(previous_busy)}')


def defer_index(conn):
    """Suspend only known derived sync when a validated Restore hits a gate.

    Missing or incomplete postings must not make source append/delete fail.
    Unknown schema and actual SQL failures propagate; no readiness is installed.
    A later eligible startup recreates the same pair and proves source parity.
    """
    conn.execute('SAVEPOINT search_chat_defer')
    try:
        _missing_objects(lambda sql, parameters=(): _read(conn, sql, parameters))
        for name in TRIGGERS:
            conn.execute(f'DROP TRIGGER IF EXISTS {name}')
        conn.execute('RELEASE search_chat_defer')
    except Exception:
        if conn.in_transaction:
            conn.execute('ROLLBACK TO search_chat_defer')
            conn.execute('RELEASE search_chat_defer')
        raise


def startup(conn):
    """Only the runtime startup caller installs a committed, bound proof."""
    global _runtime_binding
    with _proof_lock:
        _runtime_binding = None
        # A caller-owned uncommitted repair must not become runtime readiness.
        if conn.in_transaction:
            return IndexState(False, 'Runtime startup requires a fresh owned connection.')
        try:
            before = _binding(conn, lambda sql, p=(): _read(conn, sql, p))
            state = maintain_index(conn)
            after = _binding(conn, lambda sql, p=(): _read(conn, sql, p))
            if state.ready and before == after:
                _runtime_binding = after
                return state
            return state if not state.ready else IndexState(False, 'Selected database changed during startup.')
        except (sqlite3.Error, OSError):
            return IndexState(False, 'Selected database unavailable; bounded source search only.')


def runtime_ready(conn, *, read=None):
    """Read-only tripwires, inside the caller's same-snapshot read budget."""
    global _runtime_binding
    read = read or (lambda sql, p=(): _read(conn, sql, p))
    with _proof_lock:
        try:
            if _runtime_binding is None or _binding(conn, read) != _runtime_binding:
                _runtime_binding = None
                return False
            if _missing_objects(read):
                _runtime_binding = None
                return False
            source = tuple(read('SELECT count(*),max(id) FROM chat_messages')[0])
            postings = tuple(read('SELECT count(*),max(id) FROM chat_messages_fts_docsize')[0])
            if source != postings:
                _runtime_binding = None
                return False
            return True
        except MaintenanceUnavailable:
            _runtime_binding = None
            return False
        except OSError:
            _runtime_binding = None
            return False
        except sqlite3.Error as exc:
            _runtime_binding = None
            if any(w in str(exc).lower() for w in ('interrupt', 'locked', 'busy')):
                raise
            return False
