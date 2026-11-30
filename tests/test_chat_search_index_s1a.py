"""S1-A parity/lifecycle tests against synthetic authoritative source stores."""
import os
import sqlite3

import pytest

import config
from core import chat_history as chat
from core import chat_search_index as index
from tools import memory


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / 'chat-index.db'
    monkeypatch.setattr(config, 'DB_PATH', str(path))
    memory.init_chat_db()
    with sqlite3.connect(path) as conn:
        conn.execute("INSERT INTO chats(id,name,created_at,updated_at) VALUES(1,'synthetic alpha','2024','2026')")
        conn.execute("INSERT INTO chat_messages(id,chat_id,role,content,created_at) VALUES(1,1,'user','mixedcanary older HOLD','2024')")
    monkeypatch.setattr(index, '_runtime_binding', None)
    return path


def source(conn):
    return conn.execute('SELECT id,chat_id,role,content,metadata,created_at FROM chat_messages ORDER BY id').fetchall()


def add(path, row_id=101, content='mixedcanary recent conjecture'):
    with sqlite3.connect(path) as conn:
        conn.execute('INSERT INTO chat_messages(id,chat_id,role,content,created_at) VALUES(?,1,?,?,?)',
                     (row_id,'assistant',content,'2026'))


def postings(path):
    with sqlite3.connect(path) as conn:
        return [r[0] for r in conn.execute("SELECT rowid FROM chat_messages_fts WHERE chat_messages_fts MATCH 'mixedcanary' ORDER BY rowid")]


@pytest.mark.parametrize('version', [sqlite3.sqlite_version], ids=[f'sqlite-{sqlite3.sqlite_version}'])
def test_linked_sqlite_rank1_rejects_a_deliberate_hole(version):
    # The canonical -v test ID records the actual linked library on host/CI.
    assert index.parity_capable(), f'SQLite {version} cannot prove external-content parity'


def test_historical_mixed_restart_source_identity_and_same_schema(db):
    with sqlite3.connect(db) as conn:
        before = source(conn)
    state = chat.init_chat_history_fts()
    assert state.ready and state.rebuilt and postings(db) == [1]
    add(db)
    rows = chat.search_chat_history('mixedcanary')
    assert rows.status == 'complete' and [r['message_id'] for r in rows] == [101,1]
    assert rows[1]['source_handle'] == 'chat_row:1:1'
    assert rows[1]['role'] == 'user' and rows[1]['created_at'] == '2024'
    assert rows[1]['content'] == 'mixedcanary older HOLD'
    state = chat.init_chat_history_fts()
    assert state.ready and not state.rebuilt
    with sqlite3.connect(db) as conn:
        assert source(conn)[0] == before[0]
        assert index.normalize_sql(conn.execute("SELECT sql FROM sqlite_master WHERE name='chat_messages_fts'").fetchone()[0]) == index.FTS_SQL
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='chat_messages_au'").fetchone()


def test_uninitialized_existing_index_and_missing_trigger_demote_until_startup(db):
    with sqlite3.connect(db) as conn:
        conn.execute(index.FTS_SQL)
        for statement in index.TRIGGERS.values():conn.execute(statement)
    add(db)
    assert postings(db) == [101]
    rows = chat.search_chat_history('mixedcanary')
    assert rows.status == 'degraded' and [r['message_id'] for r in rows] == [101,1]
    assert chat.init_chat_history_fts().ready and postings(db) == [1,101]
    with sqlite3.connect(db) as conn:conn.execute('DROP TRIGGER chat_messages_ai')
    add(db,102,'mixedcanary unindexed source')
    rows = chat.search_chat_history('mixedcanary')
    assert rows.status == 'degraded' and {r['message_id'] for r in rows} == {1,101,102}
    assert chat.init_chat_history_fts().ready and postings(db) == [1,101,102]


@pytest.mark.parametrize('variant', ['wrong-table','wrong-trigger'])
def test_unknown_schema_is_not_dropped_or_blessed(db,variant):
    if variant == 'wrong-table':
        with sqlite3.connect(db) as conn:conn.execute('CREATE TABLE chat_messages_fts(role TEXT,content TEXT)')
    else:
        assert chat.init_chat_history_fts().ready
        with sqlite3.connect(db) as conn:
            conn.execute('DROP TRIGGER chat_messages_ai')
            conn.execute('CREATE TRIGGER chat_messages_ai AFTER INSERT ON chat_messages BEGIN SELECT 1; END')
    with sqlite3.connect(db) as conn:
        before = conn.execute("SELECT name,sql FROM sqlite_master ORDER BY name").fetchall()
        source_before = source(conn)
    assert not chat.init_chat_history_fts().ready
    with sqlite3.connect(db) as conn:
        assert conn.execute('SELECT name,sql FROM sqlite_master ORDER BY name').fetchall() == before
        assert source(conn) == source_before
    result = chat.search_chat_history('mixedcanary')
    assert result.status == 'degraded' and result[0]['message_id'] == 1


def test_runtime_tripwires_are_read_only_in_a_readonly_connection(db,monkeypatch):
    assert chat.init_chat_history_fts().ready
    statements = []
    def readonly():
        conn = sqlite3.connect(f'file:{db}?mode=ro',uri=True)
        conn.row_factory = sqlite3.Row
        conn.set_trace_callback(statements.append)
        return conn
    monkeypatch.setattr(chat,'get_db',readonly)
    result = chat.search_chat_history('mixedcanary')
    assert result.status == 'complete' and result[0]['message_id'] == 1
    assert not any('INSERT ' in s.upper() or 'REBUILD' in s.upper() or 'INTEGRITY-CHECK' in s.upper() for s in statements)


def test_root_switch_and_file_replacement_reset_runtime_proof(db,tmp_path,monkeypatch):
    assert chat.init_chat_history_fts().ready
    other = tmp_path / 'other.db'
    with sqlite3.connect(db) as old, sqlite3.connect(other) as new:old.backup(new)
    monkeypatch.setattr(config,'DB_PATH',str(other))
    assert chat.search_chat_history('mixedcanary').status == 'degraded'
    monkeypatch.setattr(config,'DB_PATH',str(db))
    assert chat.search_chat_history('mixedcanary').status == 'degraded'
    assert chat.init_chat_history_fts().ready
    os.replace(other,db)
    assert chat.search_chat_history('mixedcanary').status == 'degraded'
    assert chat.init_chat_history_fts().ready


def test_append_delete_and_missing_delete_tripwire(db):
    assert chat.init_chat_history_fts().ready
    add(db)
    with sqlite3.connect(db) as conn:conn.execute('DELETE FROM chat_messages WHERE id=101')
    assert [r['message_id'] for r in chat.search_chat_history('mixedcanary')] == [1]
    with sqlite3.connect(db) as conn:
        conn.execute('DROP TRIGGER chat_messages_ad')
        conn.execute('DELETE FROM chat_messages WHERE id=1')
    rows = chat.search_chat_history('mixedcanary')
    assert rows == [] and rows.status == 'degraded' and 'older HOLD' not in rows.rendered
    assert chat.init_chat_history_fts().ready


def test_direct_update_limit_is_disclosed_and_repaired_at_maintenance(db):
    assert chat.init_chat_history_fts().ready
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE chat_messages SET content='replacement evidence' WHERE id=1")
    # Outside the immutable append/delete contract: aggregates cannot detect it.
    rows = chat.search_chat_history('mixedcanary')
    assert rows[0]['content'] == 'replacement evidence'  # source wins over stale text
    assert 'older HOLD' not in rows.rendered
    state = chat.init_chat_history_fts()
    assert state.ready and state.rebuilt and postings(db) == []
    assert chat.search_chat_history('replacement')[0]['message_id'] == 1


@pytest.mark.parametrize('gate', ['rows','bytes','disk','time','capability'])
def test_maintenance_gates_leave_source_and_schema_untouched(db,monkeypatch,gate):
    assert index.MAX_ROWS == 50000 and index.MAX_TEXT_BYTES == 32*1024*1024
    if gate == 'rows':monkeypatch.setattr(index,'MAX_ROWS',0)
    if gate == 'bytes':monkeypatch.setattr(index,'MAX_TEXT_BYTES',1)
    if gate == 'time':monkeypatch.setattr(index,'MAINTENANCE_SECONDS',0)
    if gate == 'capability':monkeypatch.setattr(index,'parity_capable',lambda:False)
    with sqlite3.connect(db) as conn:
        before = source(conn)
        state = index.maintain_index(conn,free_bytes=0 if gate == 'disk' else 10*1024**3)
        assert not state.ready and not conn.in_transaction
        assert state.resource_limited == (gate != 'capability')
        assert source(conn) == before
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='chat_messages_fts'").fetchone() is None
    assert chat.search_chat_history('mixedcanary')[0]['message_id'] == 1


def test_outer_transaction_ownership_and_replay_rollback(db):
    conn = sqlite3.connect(db)
    try:
        conn.execute("INSERT INTO chat_messages(id,chat_id,role,content,created_at) VALUES(2,1,'user','uncommitted caller source','t')")
        before = source(conn)
        state = index.maintain_index(conn)
        assert state.ready and conn.in_transaction and source(conn) == before
        # Startup cannot publish this caller's uncommitted index proof.
        assert not index.startup(conn).ready and conn.in_transaction
        conn.rollback()
        assert source(conn) == [before[0]]
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='chat_messages_fts'").fetchone() is None
    finally:conn.close()


def test_failure_after_rebuild_rolls_back_derived_work_and_releases_writer(db):
    class FailAfterRebuild(sqlite3.Connection):
        def execute(self,statement,parameters=()):
            cursor = super().execute(statement,parameters)
            if "VALUES('rebuild')" in statement:raise sqlite3.OperationalError('injected interruption after rebuild')
            return cursor
    conn = sqlite3.connect(db,factory=FailAfterRebuild)
    try:
        before = source(conn)
        assert not index.maintain_index(conn).ready
        assert not conn.in_transaction and source(conn) == before
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='chat_messages_fts'").fetchone()
        with sqlite3.connect(db,timeout=0.1) as writer:
            writer.execute("INSERT INTO chat_messages(chat_id,role,content,created_at) VALUES(1,'user','writer free','t')")
    finally:conn.close()


def test_readonly_maintenance_failure_does_not_start_or_leak_a_transaction(db):
    assert chat.init_chat_history_fts().ready
    conn = sqlite3.connect(f'file:{db}?mode=ro',uri=True)
    try:
        before = source(conn)
        assert not index.maintain_index(conn).ready
        assert not conn.in_transaction and source(conn) == before
    finally:conn.close()


@pytest.mark.parametrize('stage',['parity','rebuild'])
@pytest.mark.parametrize('error_code',[sqlite3.SQLITE_INTERRUPT,sqlite3.SQLITE_CORRUPT])
def test_only_own_expired_interrupt_is_a_resource_gate(db,monkeypatch,stage,error_code):
    clock = [0.0]
    monkeypatch.setattr(index.time,'monotonic',lambda:clock[0])
    class Failure(sqlite3.Connection):
        def execute(self,statement,parameters=()):
            if stage == 'parity' and "VALUES('integrity-check',1)" in statement:
                clock[0] = 3.0
                exc = sqlite3.DatabaseError('size space time are not classification evidence')
                exc.sqlite_errorcode = error_code
                raise exc
            cursor = super().execute(statement,parameters)
            if stage == 'rebuild' and "VALUES('rebuild')" in statement:
                clock[0] = 3.0
                exc = sqlite3.DatabaseError('injected native failure after derived write')
                exc.sqlite_errorcode = error_code
                raise exc
            return cursor
    conn = sqlite3.connect(db,factory=Failure)
    try:
        before = source(conn)
        state = index.maintain_index(conn)
        assert not state.ready and state.resource_limited == (error_code == sqlite3.SQLITE_INTERRUPT)
        assert not conn.in_transaction and source(conn) == before
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='chat_messages_fts'").fetchone()
    finally:conn.close()


def test_deferral_preserves_unknown_schema_and_outer_transaction(db):
    conn = sqlite3.connect(db)
    try:
        conn.execute('CREATE TABLE chat_messages_fts(role TEXT,content TEXT)')
        conn.commit()
        conn.execute("INSERT INTO chat_messages(chat_id,role,content,created_at) VALUES(1,'user','caller pending','t')")
        before = source(conn)
        with pytest.raises(index.MaintenanceUnavailable):index.defer_index(conn)
        assert conn.in_transaction and source(conn) == before
        assert conn.execute("SELECT sql FROM sqlite_master WHERE name='chat_messages_fts'").fetchone()[0].startswith('CREATE TABLE')
        conn.rollback()
    finally:conn.close()
