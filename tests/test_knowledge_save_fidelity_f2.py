"""F2: truthful full-save-or-refuse against disposable SQLite state."""
import re
import sqlite3

import pytest

import config
from tools import knowledge


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "knowledge.db"
    monkeypatch.setattr(config, "DB_PATH", str(path))
    knowledge.init_knowledge_db()
    return path


def rows(path):
    with sqlite3.connect(path) as conn:
        return conn.execute("SELECT id, category, title, content FROM knowledge ORDER BY id").fetchall()


def saved_id(receipt, size):
    assert receipt.startswith("Knowledge saved to '")
    assert f"saved_chars={size}" in receipt and "complete=true" in receipt
    return int(re.search(r"\bid=(\d+)\b", receipt).group(1))


@pytest.mark.parametrize("size", [3999, 4000])
@pytest.mark.parametrize("symbol", ["x", "🧭"])
def test_accepted_content_and_receipt_match_committed_record(db, size, symbol):
    content = symbol * (size - len("FINAL_SENTINEL")) + "FINAL_SENTINEL"
    receipt = knowledge.save_knowledge("Notes", content, "Reference")
    entry_id = saved_id(receipt, size)
    assert f"saved_utf8_bytes={len(content.encode('utf-8'))}" in receipt
    assert rows(db) == [(entry_id, "notes", "Reference", content)]
    assert knowledge.read_knowledge(entry_id).endswith(content)
    assert f"[{entry_id}]" in knowledge.list_knowledge("notes")
    assert f"[{entry_id}]" in knowledge.search_knowledge("FINAL_SENTINEL")


@pytest.mark.parametrize("symbol", ["x", "🧭"])
def test_oversize_refused_before_connection_or_partial_insert(monkeypatch, symbol):
    def forbidden():
        pytest.fail("refused input opened a database")
    monkeypatch.setattr(knowledge, "get_db", forbidden)
    receipt = knowledge.save_knowledge("notes", symbol * 4000 + "Z")
    assert receipt.startswith("[Tool error:")
    assert "4001" in receipt and "4000" in receipt
    assert "characters" in receipt and "split" in receipt.lower()
    assert "saved" not in receipt.lower()


@pytest.mark.parametrize("category,content,title", [
    ("notes", "", None), ("notes", " \n", None),
    ("notes", None, None), ("notes", 123, None),
    (None, "text", None), ("", "text", None), (" \t", "text", None),
    (123, "text", None), ("notes", "text", 123),
    ("notes", "bad\ud800text", None), ("bad\ud800", "text", None),
    ("notes", "text", "bad\ud800"),
])
def test_invalid_input_refused_without_opening_database(monkeypatch, category, content, title):
    def forbidden():
        pytest.fail("invalid input opened a database")
    monkeypatch.setattr(knowledge, "get_db", forbidden)
    assert knowledge.save_knowledge(category, content, title).startswith("[Tool error:")


def test_retry_is_an_explicit_new_insert_not_an_exactly_once_claim(db):
    first = saved_id(knowledge.save_knowledge("notes", "same"), 4)
    second = saved_id(knowledge.save_knowledge("notes", "same"), 4)
    assert first != second
    assert rows(db) == [(first, "notes", None, "same"), (second, "notes", None, "same")]


def test_receipt_keeps_ids_and_counts_without_echoing_unbounded_metadata(db):
    category = "PRIVATE_CATEGORY" * 1000
    title = "PRIVATE_TITLE" * 1000
    content = "PRIVATE_CONTENT"
    receipt = knowledge.save_knowledge(category, content, title)
    entry_id = saved_id(receipt, len(content))
    assert len(receipt) < 300
    assert "PRIVATE_" not in receipt
    assert rows(db) == [(entry_id, category.lower(), title, content)]


def test_real_receipts_preserve_recovery_outcomes(db):
    from core.turn_recovery import call_outcome
    success = knowledge.save_knowledge("notes", "valid")
    refusal = knowledge.save_knowledge("notes", "x" * 4001)
    assert call_outcome("save_knowledge", "write_local", success, True) == "clean"
    assert call_outcome("save_knowledge", "write_local", refusal, False) == "unknown"
    assert call_outcome("save_knowledge", "write_local", refusal, True) == "unknown"


def test_database_acquisition_failure_has_no_success_or_private_exception_echo(monkeypatch):
    def broken():
        raise sqlite3.OperationalError("PRIVATE_DATABASE_CANARY")
    monkeypatch.setattr(knowledge, "get_db", broken)
    receipt = knowledge.save_knowledge("notes", "valid")
    assert receipt.startswith("[Tool error:")
    assert "could not be confirmed" in receipt
    assert "PRIVATE_DATABASE_CANARY" not in receipt
    assert "Knowledge saved" not in receipt


def test_insert_failure_rolls_back_and_closes(db, monkeypatch):
    conn = knowledge.get_db()
    conn.execute("CREATE TRIGGER reject_insert BEFORE INSERT ON knowledge BEGIN SELECT RAISE(ABORT, 'no'); END")
    conn.commit()
    monkeypatch.setattr(knowledge, "get_db", lambda: conn)
    receipt = knowledge.save_knowledge("notes", "valid")
    assert receipt.startswith("[Tool error:")
    assert rows(db) == []
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        conn.execute("SELECT 1")


def test_real_deferred_commit_failure_does_not_leave_a_row(db):
    with sqlite3.connect(db) as conn:
        conn.executescript("""
            CREATE TABLE deferred_parent(id INTEGER PRIMARY KEY);
            CREATE TABLE deferred_child(parent_id INTEGER REFERENCES deferred_parent(id)
                DEFERRABLE INITIALLY DEFERRED);
            CREATE TRIGGER fail_commit AFTER INSERT ON knowledge BEGIN
                INSERT INTO deferred_child VALUES(999);
            END;
        """)
    receipt = knowledge.save_knowledge("notes", "valid")
    assert receipt.startswith("[Tool error:")
    assert "Knowledge saved" not in receipt and rows(db) == []


def test_writer_lock_timeout_is_truthful_and_does_not_insert(db, monkeypatch):
    original = knowledge.get_db
    def short_timeout():
        conn = original()
        conn.execute("PRAGMA busy_timeout=20")
        return conn
    monkeypatch.setattr(knowledge, "get_db", short_timeout)
    with sqlite3.connect(db) as writer:
        writer.execute("BEGIN IMMEDIATE")
        receipt = knowledge.save_knowledge("notes", "valid")
        assert receipt.startswith("[Tool error:")
        assert "Knowledge saved" not in receipt
    assert rows(db) == []


def test_cancellation_after_insert_rolls_back_and_closes(db, monkeypatch):
    class CancelAfterInsert(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            result = super().execute(sql, *args, **kwargs)
            if sql.lstrip().startswith("INSERT INTO knowledge"):
                raise KeyboardInterrupt("synthetic cancellation")
            return result
    conn = sqlite3.connect(db, factory=CancelAfterInsert)
    monkeypatch.setattr(knowledge, "get_db", lambda: conn)
    with pytest.raises(KeyboardInterrupt, match="synthetic cancellation"):
        knowledge.save_knowledge("notes", "valid")
    assert rows(db) == []
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        conn.execute("SELECT 1")


def test_existing_long_rows_are_not_rewritten_or_rejected_on_read(db):
    content = "legacy" * 900 + "FINAL_SENTINEL"
    with sqlite3.connect(db) as conn:
        entry_id = conn.execute("INSERT INTO knowledge(category,content,created_at,updated_at) VALUES(?,?,?,?)",
                                ("legacy", content, "t", "t")).lastrowid
    assert knowledge.read_knowledge(entry_id).endswith(content)
    assert rows(db) == [(entry_id, "legacy", None, content)]


def test_batch_checks_actual_sqlite_receipts_and_stops_at_whitespace_chunk(db):
    from core.knowledge_batches import save_knowledge_batch
    content = "a" * 1800 + " " * 1800 + "b" * 400
    result = save_knowledge_batch("notes", content, "Reference", save=knowledge.save_knowledge)
    assert len(result.saved_ids) == 1 and result.failed_chunk == 2
    assert result.unattempted_chunks == 1 and not result.complete
    assert rows(db) == [(result.saved_ids[0], "notes", "Reference (part 1)", "a" * 1800)]
