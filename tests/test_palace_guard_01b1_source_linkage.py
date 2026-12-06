"""PALACE-GUARD-01B-1 -- source linkage + atomic save.

palace_drawers / palace_halls gain a nullable source_memory_id FK to
memories(id). Only tools.memory.save_memory() sets it, and it now writes the
flat row and every Palace derivative in ONE transaction. Everything else --
model-native palace_remember / palace_hall, Dreaming, compaction, and every
pre-existing row -- stays NULL. No legacy row is ever linked after the fact.

Deletion propagation is deliberately NOT part of this slice (01B-2): until
then, deleting a linked memory directly fails under FK enforcement, which is
exactly the guarantee these tests pin down.
"""
import ast
import inspect
import json
import os
import re
import sqlite3
import threading

import pytest

import config
from core import db as core_db
# Structural guards judge product code only -- tracked OR untracked-but-not-
# ignored (a tracked-only scan is blind to a not-yet-committed module, which is
# how this file's old substring scan passed locally and failed in CI).
from palace_source_scan import REPO, product_py, scan, where
from tools import memory, palace


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = str(tmp_path / "linkage.db")
    monkeypatch.setattr(config, "DB_PATH", path)
    palace.init_palace_db()      # also guarantees memories exists (FK parent)
    memory.init_chat_db()
    return path


def _raw(path, fk=True):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA foreign_keys={'ON' if fk else 'OFF'}")
    return conn


def _counts(path):
    c = _raw(path)
    out = {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
           for t in ("memories", "palace_drawers", "palace_closets", "palace_halls")}
    c.close()
    return out


def _latest_memory_id(path):
    c = _raw(path)
    mid = c.execute("SELECT MAX(id) FROM memories").fetchone()[0]
    c.close()
    return mid


def _derived(path, memory_id):
    c = _raw(path)
    drawers = c.execute("SELECT id, closet_id, untrusted FROM palace_drawers "
                        "WHERE source_memory_id=?", (memory_id,)).fetchall()
    halls = c.execute("SELECT id, untrusted FROM palace_halls WHERE source_memory_id=?",
                      (memory_id,)).fetchall()
    c.close()
    return drawers, halls


# ── Schema / migration ────────────────────────────────────────────────────────

LEGACY_SCHEMA = """
CREATE TABLE memories (id INTEGER PRIMARY KEY AUTOINCREMENT, label TEXT DEFAULT 'general',
    content TEXT NOT NULL, created_at TEXT NOT NULL, untrusted INTEGER NOT NULL DEFAULT 0);
CREATE TABLE palace_wings (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE,
    description TEXT);
CREATE TABLE palace_rooms (id INTEGER PRIMARY KEY AUTOINCREMENT, wing_id INTEGER NOT NULL,
    name TEXT NOT NULL, UNIQUE(wing_id, name),
    FOREIGN KEY (wing_id) REFERENCES palace_wings(id) ON DELETE CASCADE);
CREATE TABLE palace_closets (id INTEGER PRIMARY KEY AUTOINCREMENT, room_id INTEGER NOT NULL,
    layer INTEGER NOT NULL DEFAULT 2, compressed TEXT NOT NULL, token_est INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    ever_had_untrusted_merge INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (room_id) REFERENCES palace_rooms(id) ON DELETE CASCADE);
CREATE TABLE palace_drawers (id INTEGER PRIMARY KEY AUTOINCREMENT, closet_id INTEGER,
    room_id INTEGER NOT NULL, content TEXT NOT NULL, tags TEXT,
    untrusted INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL,
    FOREIGN KEY (room_id) REFERENCES palace_rooms(id) ON DELETE CASCADE,
    FOREIGN KEY (closet_id) REFERENCES palace_closets(id) ON DELETE SET NULL);
CREATE TABLE palace_halls (id INTEGER PRIMARY KEY AUTOINCREMENT, hall TEXT NOT NULL,
    compressed TEXT NOT NULL, layer INTEGER NOT NULL DEFAULT 2, created_at TEXT NOT NULL,
    untrusted INTEGER NOT NULL DEFAULT 0);
INSERT INTO memories (label, content, created_at, untrusted)
    VALUES ('people', 'legacy exact twin', '2026-08-01T00:00:00', 0);
INSERT INTO palace_wings (name) VALUES ('people');
INSERT INTO palace_rooms (wing_id, name) VALUES (1, 'people');
INSERT INTO palace_closets (room_id, layer, compressed, token_est, created_at, updated_at)
    VALUES (1, 2, 'people.people: legacy exact twin', 5, '2026-08-01T00:00:00', '2026-08-01T00:00:00');
INSERT INTO palace_drawers (closet_id, room_id, content, tags, untrusted, created_at)
    VALUES (1, 1, 'legacy exact twin', '[]', 1, '2026-08-01T00:00:00');
INSERT INTO palace_halls (hall, compressed, layer, created_at, untrusted)
    VALUES ('facts', 'FACTS: legacy exact twin', 2, '2026-08-01T00:00:00', 0);
"""


def test_migration_adds_nullable_links_and_never_links_legacy_rows(tmp_path, monkeypatch):
    path = str(tmp_path / "legacy.db")
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_SCHEMA)
    conn.close()
    monkeypatch.setattr(config, "DB_PATH", path)

    palace.init_palace_db()
    palace.init_palace_db()  # idempotent

    c = _raw(path)
    for table in ("palace_drawers", "palace_halls"):
        cols = {r["name"]: r for r in c.execute(f"PRAGMA table_info({table})")}
        assert "source_memory_id" in cols and cols["source_memory_id"]["notnull"] == 0
        fks = [tuple(r) for r in c.execute(f"PRAGMA foreign_key_list({table})")
               if r["from"] == "source_memory_id"]
        assert fks and fks[0][2] == "memories" and fks[0][4] == "id"
        assert fks[0][6] == "NO ACTION"  # deliberately not CASCADE
        idx = {r["name"] for r in c.execute(f"PRAGMA index_list({table})")}
        assert f"idx_{table}_source_memory_id" in idx
    # The legacy drawer and hall have an exact-content twin in memories, and
    # still stay unlinked: no content matching, no inferred provenance.
    assert c.execute("SELECT source_memory_id FROM palace_drawers").fetchall()[0][0] is None
    assert c.execute("SELECT source_memory_id FROM palace_halls").fetchall()[0][0] is None
    assert c.execute("SELECT COUNT(*) FROM palace_drawers WHERE source_memory_id IS NOT NULL"
                     ).fetchone()[0] == 0
    c.close()


def test_palace_only_init_creates_the_fk_parent_so_palace_writes_work(tmp_path, monkeypatch):
    """With FKs on, SQLite refuses any insert into a table whose FK parent
    table doesn't exist -- even with a NULL key. init_palace_db() alone must
    therefore leave the Palace usable."""
    path = str(tmp_path / "palace_only.db")
    monkeypatch.setattr(config, "DB_PATH", path)
    palace.init_palace_db()
    r = palace.palace_store("works", wing="people", room="x", untrusted=True)
    assert r["drawer_id"]
    assert palace.palace_store_hall("works too", hall="facts", untrusted=True)


# ── Correct links on every save_memory path ───────────────────────────────────

def test_settings_add_shape_links_drawer_and_keeps_trust(db):
    result = memory.save_memory("owner typed fact", "people", untrusted=False)  # _add_memory()
    assert result.startswith("Memory saved")
    mid = _latest_memory_id(db)
    drawers, halls = _derived(db, mid)
    assert len(drawers) == 1 and drawers[0]["untrusted"] == 0 and drawers[0]["closet_id"]
    assert halls == []  # "people" maps to no hall


def test_paste_import_shape_links_as_lower_trust(db):
    memory.save_memory("pasted line", "imported", untrusted=True)  # _paste_import()
    drawers, _ = _derived(db, _latest_memory_id(db))
    assert len(drawers) == 1 and drawers[0]["untrusted"] == 1


def test_model_save_memory_tool_links_drawer_and_hall(db):
    tools = {}

    class Reg:
        def register(self, name, fn, *a, **k):
            tools[name] = fn

    memory.register_memory_tools(Reg())
    tools["save_memory"](content="a discovered fact", label="fact")  # fact -> sessions + facts hall
    mid = _latest_memory_id(db)
    drawers, halls = _derived(db, mid)
    assert len(drawers) == 1 and drawers[0]["untrusted"] == 1
    assert len(halls) == 1 and halls[0]["untrusted"] == 1


def test_each_save_links_only_its_own_derivatives(db):
    memory.save_memory("first", "fact", untrusted=True)
    first = _latest_memory_id(db)
    memory.save_memory("second", "fact", untrusted=True)
    second = _latest_memory_id(db)
    d1, h1 = _derived(db, first)
    d2, h2 = _derived(db, second)
    assert len(d1) == len(d2) == len(h1) == len(h2) == 1
    assert d1[0]["id"] != d2[0]["id"] and h1[0]["id"] != h2[0]["id"]
    assert d1[0]["closet_id"] == d2[0]["closet_id"]  # same rolling closet, separate links


# ── Unlinked writers stay unlinked ────────────────────────────────────────────

def test_model_native_palace_tools_stay_unlinked(db):
    tools = {}

    class Reg:
        def register(self, name, fn, *a, **k):
            tools[name] = fn

    palace.register_palace_tools(Reg())
    tools["palace_remember"](content="model note", wing="people", room="people")
    tools["palace_hall"](content="model hall fact", hall="facts")
    c = _raw(db)
    assert c.execute("SELECT COUNT(*) FROM palace_drawers WHERE source_memory_id IS NOT NULL"
                     ).fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM palace_halls WHERE source_memory_id IS NOT NULL"
                     ).fetchone()[0] == 0
    c.close()


def test_dreaming_write_stays_unlinked(db, monkeypatch):
    from core import dreaming
    chat_id = memory.create_chat("idle")
    monkeypatch.setattr(dreaming.config, "DREAM_SWEEP_ENABLED", True)
    monkeypatch.setattr(dreaming.config, "DREAM_MIN_TOKENS", 1)
    monkeypatch.setattr(dreaming.config, "HUMAN_PROFILE_CURATION_ENABLED", False, raising=False)
    monkeypatch.setattr(dreaming, "load_chat_messages", lambda cid: [
        {"role": "user", "content": "x" * 50, "created_at": "2026-07-09T00:00:00"}])
    monkeypatch.setattr(dreaming, "run_summarization_call", lambda *a, **k: "- did a thing")
    dreaming._last_dream_sweep.pop(chat_id, None)

    assert dreaming._run_session_idle_sweep(chat_id) == dreaming.DREAM_COMPLETED

    c = _raw(db)
    rows = c.execute("SELECT source_memory_id FROM palace_drawers WHERE tags LIKE '%dream-sweep%'"
                     ).fetchall()
    c.close()
    assert rows and all(r[0] is None for r in rows)


def test_only_save_memory_can_set_a_source_link():
    """Structural: only the flat-memory save lifecycle can CREATE a source
    link. The public Palace write API has no source parameter; only
    tools/memory.py's save_memory() reaches the connection-aware helpers; and
    the sole code that writes the column is that helper chain -- so Dreaming,
    compaction, palace_remember, palace_hall and (01B-4) owner promotion
    cannot link, whatever arguments they pass.

    Owner promotion legitimately READS the link -- it is bound into the
    approval digest and shown to the owner -- and preserves it untouched while
    changing only layer/location. So the promotion module may mention the
    column, but only as a read (a SELECT or a row key); see also the
    behavioural proofs in test_palace_guard_01b4_owner_promotion.py.

    Restore (AGENT-BACKUP-RESTORE-02) must NAME the column too: a restored
    database may keep only the foreign keys the runtime declares, and two of
    them are the source links. So the restore engine may mention it, but only
    as data in its _SHIPPED_FOREIGN_KEYS allow-list (or in a comment) -- never
    in SQL, a call or anything that writes.

    Palace readback (PALACE-REFORGE-01 D8) READS the link to list other
    drawers derived from the same source memory. Like promotion, every
    mention is a read: a SELECT or a row key."""
    assert "source_memory_id" not in inspect.signature(palace.palace_store).parameters
    assert "source_memory_id" not in inspect.signature(palace.palace_store_hall).parameters

    # (1) Nothing but the lifecycle chain reaches the connection-aware helpers.
    helpers = {"_store_in_conn", "_store_hall_in_conn"}
    assert where(lambda n: (isinstance(n, ast.Name) and n.id in helpers)
                 or (isinstance(n, ast.Attribute) and n.attr in helpers)
                 or (isinstance(n, ast.ImportFrom) and any(a.name in helpers for a in n.names))
                 ) == {("tools/memory.py", "save_memory"),
                       ("tools/palace.py", "palace_store"),
                       ("tools/palace.py", "palace_store_hall")}

    # (2) Nothing but the lifecycle chain passes a source link along...
    assert where(lambda n: isinstance(n, ast.Call)
                 and any(k.arg == "source_memory_id" for k in n.keywords)
                 ) == {("tools/memory.py", "save_memory"),
                       ("tools/palace.py", "_store_hall_in_conn")}
    # ...or builds it into an INSERT column list...
    assert where(lambda n: isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                 and n.func.attr in ("append", "extend", "insert", "add")
                 and any(isinstance(a, ast.Constant) and a.value == "source_memory_id"
                         for a in n.args)
                 ) == {("tools/palace.py", "_store_in_conn"),
                       ("tools/palace.py", "_insert_hall_row")}
    # ...and no SQL anywhere spells out an INSERT/UPDATE of the column.
    assert where(lambda n: isinstance(n, ast.Constant) and isinstance(n.value, str)
                 and "source_memory_id" in n.value
                 and re.search(r"\b(INSERT|UPDATE)\b", n.value, re.I)) == set()

    # (3) Outside the two lifecycle modules, exactly three modules may mention
    # the column at all -- owner promotion and Palace readback, where every
    # mention is a read, and restore, where every mention is allow-list data.
    mentioning = sorted(
        py.relative_to(REPO).as_posix() for py in product_py()
        if py.relative_to(REPO).as_posix() not in ("tools/palace.py", "tools/memory.py")
        and any(t in py.read_text(encoding="utf-8", errors="replace")
                for t in ("_store_in_conn", "_store_hall_in_conn", "source_memory_id")))
    assert mentioning == ["core/agent_backup_restore.py", "core/palace_promotion.py",
                          "tools/palace_readback.py"]

    restore_rel = "core/agent_backup_restore.py"
    restore_src = (REPO / restore_rel).read_text(encoding="utf-8")
    assert "_store_in_conn" not in restore_src and "_store_hall_in_conn" not in restore_src
    allow_list = [n for n in ast.parse(restore_src).body
                  if isinstance(n, ast.Assign) and len(n.targets) == 1
                  and isinstance(n.targets[0], ast.Name)
                  and n.targets[0].id == "_SHIPPED_FOREIGN_KEYS"]
    assert len(allow_list) == 1
    span = range(allow_list[0].lineno, allow_list[0].end_lineno + 1)
    # Every line that names the column is a comment or inside the allow-list...
    for lineno, line in enumerate(restore_src.splitlines(), 1):
        if "source_memory_id" in line:
            assert line.lstrip().startswith("#") or lineno in span, (lineno, line)
    # ...where it is a bare string in an FK tuple, never SQL...
    data = [(fn, n) for rel, fn, n in scan(
        lambda n: isinstance(n, ast.Constant) and isinstance(n.value, str)
        and "source_memory_id" in n.value) if rel == restore_rel]
    assert len(data) == 2
    for fn, n in data:
        assert fn == "<module>" and n.value == "source_memory_id" and n.lineno in span
    # ...naming exactly the two shipped source links, as the migration declares them.
    from core import agent_backup_restore
    assert {fk for fk in agent_backup_restore._SHIPPED_FOREIGN_KEYS if "source_memory_id" in fk} == {
        ("palace_drawers", "source_memory_id", "memories", "id", "NO ACTION", "NO ACTION"),
        ("palace_halls", "source_memory_id", "memories", "id", "NO ACTION", "NO ACTION")}

    reads = [(fn, n.value) for rel, fn, n in scan(
        lambda n: isinstance(n, ast.Constant) and isinstance(n.value, str)
        and "source_memory_id" in n.value) if rel == "core/palace_promotion.py"]
    assert reads, "promotion is expected to read the link (digest binding + owner display)"
    for fn, value in reads:
        assert value == "source_memory_id" or value.lstrip().upper().startswith("SELECT"), (fn, value)

    readback = [(fn, n.value) for rel, fn, n in scan(
        lambda n: isinstance(n, ast.Constant) and isinstance(n.value, str)
        and "source_memory_id" in n.value) if rel == "tools/palace_readback.py"]
    assert readback, "readback is expected to read the link (same-source lineage)"
    for fn, value in readback:
        assert value == "source_memory_id" or value.lstrip().upper().startswith("SELECT"), (fn, value)
    readback_src = (REPO / "tools" / "palace_readback.py").read_text(encoding="utf-8")
    assert "_store_in_conn" not in readback_src and "_store_hall_in_conn" not in readback_src

    # (4) The promotion WRITE primitives (which live in tools/palace.py, a file
    # the old test never looked inside) do not so much as name the column.
    tree = ast.parse((REPO / "tools" / "palace.py").read_text(encoding="utf-8"))
    src = (REPO / "tools" / "palace.py").read_text(encoding="utf-8")
    primitives = {"_promote_drawer_in_conn", "_promote_hall_in_conn",
                  "_extract_drawer_in_conn", "_remove_drawer_in_conn", "_insert_closet_row"}
    found = {n.name for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in primitives}
    assert found == primitives
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in primitives:
            assert "source_memory_id" not in ast.get_source_segment(src, node), node.name


# ── FK enforcement ────────────────────────────────────────────────────────────

def test_derivative_cannot_reference_a_missing_memory(db):
    conn = core_db.connect(db)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            palace._store_in_conn(conn, "x", "people", "p", 2, None, True, True,
                                  source_memory_id=987654)
        conn.rollback()
        with pytest.raises(sqlite3.IntegrityError):
            palace._store_hall_in_conn(conn, "x", "facts", 2, True, source_memory_id=987654)
        conn.rollback()
    finally:
        conn.close()


def test_deleting_a_linked_memory_directly_fails(db):
    memory.save_memory("keep my derivatives honest", "fact", untrusted=True)
    mid = _latest_memory_id(db)
    conn = core_db.connect(db)
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        conn.execute("DELETE FROM memories WHERE id=?", (mid,))  # any raw, non-lifecycle delete
    conn.close()
    # (01B-2 routes Settings and the approved action through
    # delete_memory_with_derivatives(); see test_palace_guard_01b2_*.)
    drawers, halls = _derived(db, mid)
    assert _latest_memory_id(db) == mid and drawers and halls


def test_unlinked_legacy_memory_still_deletes(db):
    c = _raw(db)
    c.execute("INSERT INTO memories (label, content, created_at) VALUES ('general','old','2026-08-01')")
    c.commit()
    mid = c.execute("SELECT MAX(id) FROM memories").fetchone()[0]
    c.close()
    result = memory._delete_memory_direct(mid)
    assert result.startswith(f"Memory {mid} deleted.")
    assert "predates deterministic Palace linkage" in result  # 01B-2 legacy notice


# ── Atomicity ─────────────────────────────────────────────────────────────────

def test_failed_drawer_write_rolls_back_the_flat_memory(db, monkeypatch):
    before = _counts(db)
    real = palace._store_in_conn

    def fails_after_writing(conn, *a, **k):
        real(conn, *a, **k)  # drawer + closet really written inside the txn...
        raise RuntimeError("disk on fire")  # ...then the write-through fails

    monkeypatch.setattr(palace, "_store_in_conn", fails_after_writing)
    result = memory.save_memory("doomed", "people", untrusted=True)
    assert result.startswith("[Error") and "not saved" in result
    assert "doomed" not in result
    assert _counts(db) == before


def test_failed_hall_write_rolls_back_flat_drawer_and_closet(db, monkeypatch):
    before = _counts(db)

    def hall_fails(*a, **k):
        raise sqlite3.OperationalError("hall table unavailable")

    monkeypatch.setattr(palace, "_store_hall_in_conn", hall_fails)
    result = memory.save_memory("doomed fact", "fact", untrusted=True)  # fact maps to a hall
    assert result.startswith("[Error")
    assert _counts(db) == before


def test_failed_flat_write_creates_no_palace_derivative(db):
    c = _raw(db)
    c.execute("CREATE TRIGGER no_flat BEFORE INSERT ON memories "
              "BEGIN SELECT RAISE(ABORT, 'flat write refused'); END")
    c.commit()
    c.close()
    before = _counts(db)
    result = memory.save_memory("never lands", "fact", untrusted=True)
    assert result.startswith("[Error")
    assert _counts(db) == before


def test_concurrent_saves_and_deletes_never_orphan_a_derivative(db):
    c = _raw(db)
    for i in range(10):  # unlinked legacy rows the deleters may legitimately remove
        c.execute("INSERT INTO memories (label, content, created_at) VALUES ('general', ?, '2026-08-01')",
                  (f"legacy {i}",))
    c.commit()
    c.close()
    errors = []

    def saver(n):
        for i in range(8):
            r = memory.save_memory(f"saver {n} item {i}", "fact", untrusted=True)
            if not r.startswith("Memory saved"):
                errors.append(r)

    def deleter():
        for _ in range(40):
            conn = core_db.connect(db)
            try:
                mid = conn.execute("SELECT id FROM memories ORDER BY RANDOM() LIMIT 1").fetchone()
                if mid:
                    try:
                        conn.execute("DELETE FROM memories WHERE id=?", (mid[0],))
                        conn.commit()
                    except sqlite3.IntegrityError:
                        conn.rollback()  # linked: refused, never orphaned
            finally:
                conn.close()

    threads = [threading.Thread(target=saver, args=(n,)) for n in range(3)]
    threads += [threading.Thread(target=deleter) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert errors == []
    c = _raw(db)
    assert c.execute("PRAGMA foreign_key_check").fetchall() == []
    assert c.execute("""SELECT COUNT(*) FROM palace_drawers d WHERE d.source_memory_id IS NOT NULL
                        AND NOT EXISTS (SELECT 1 FROM memories m WHERE m.id=d.source_memory_id)"""
                     ).fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM palace_drawers WHERE source_memory_id IS NOT NULL"
                     ).fetchone()[0] == 24  # every save survived with its link
    c.close()


def test_delete_blocked_behind_an_open_save_cannot_orphan(db, monkeypatch):
    """A delete that arrives while save_memory's transaction is open waits on
    the write lock, then meets the committed link and is refused."""
    release, entered = threading.Event(), threading.Event()
    real = palace._store_in_conn

    def slow(conn, *a, **k):
        out = real(conn, *a, **k)
        entered.set()
        assert release.wait(10)
        return out

    monkeypatch.setattr(palace, "_store_in_conn", slow)
    saver = threading.Thread(target=memory.save_memory, args=("racy", "people"),
                             kwargs={"untrusted": True})
    saver.start()
    assert entered.wait(10)
    outcome = {}

    def delete_everything():
        conn = core_db.connect(db)
        try:
            conn.execute("DELETE FROM memories")
            conn.commit()
            outcome["deleted"] = True
        except sqlite3.IntegrityError:
            conn.rollback()
            outcome["deleted"] = False
        finally:
            conn.close()

    deleter = threading.Thread(target=delete_everything)
    deleter.start()
    release.set()
    saver.join(10)
    deleter.join(10)
    assert outcome == {"deleted": False}
    c = _raw(db)
    assert c.execute("PRAGMA foreign_key_check").fetchall() == []
    assert c.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 1
    c.close()


# ── Unchanged in B1 ───────────────────────────────────────────────────────────

def test_model_native_palace_write_stays_unlinked_and_l1_request_lands_at_l2(db, tmp_path,
                                                                            monkeypatch):
    """B1's invariant: a model-native palace_remember never carries a source
    link. (It originally also pinned "L1 is still L1"; 01B-3 deliberately
    changed that -- a request for L1 is stored at L2 and staged as a promotion
    request -- so the layer expectation moved, the unlinked-ness one did not.)"""
    from tools import pending_actions
    monkeypatch.setattr(pending_actions, "QUEUE_PATH", str(tmp_path / "pending_actions.json"))
    monkeypatch.setattr(pending_actions, "AUDIT_LOG_PATH", str(tmp_path / "audit.log"))
    tools = {}

    class Reg:
        def register(self, name, fn, *a, **k):
            tools[name] = fn

    palace.register_palace_tools(Reg())
    tools["palace_remember"](content="still unlinked", wing="identity", room="self", layer=1)
    c = _raw(db)
    row = c.execute("SELECT c.layer, d.source_memory_id FROM palace_closets c "
                    "JOIN palace_drawers d ON d.closet_id=c.id WHERE d.content='still unlinked'"
                    ).fetchone()
    c.close()
    assert row["layer"] == 2 and row["source_memory_id"] is None


def test_tests_never_touch_owner_data(db):
    assert os.environ.get("LUMINA_TESTING")
    real_home = os.path.realpath(os.path.expanduser("~/.local/share/lumina"))
    assert not os.path.realpath(db).startswith(real_home)
    from core.test_isolation import refuse_if_production_path
    with pytest.raises(RuntimeError):
        refuse_if_production_path(os.path.join(real_home, "memory", "lumina.db"))


# ── Settings reporting (Qt; skipped where PySide6 is absent) ─────────────────

def test_settings_add_and_paste_import_report_failures(db, monkeypatch):
    pytest.importorskip("PySide6")
    from ui.main_window import COLORS
    from ui.settings import memory_tab

    shown = []
    monkeypatch.setattr(memory_tab.QMessageBox, "warning",
                        lambda *a: shown.append(("warning", a[-1])))
    monkeypatch.setattr(memory_tab.QMessageBox, "information",
                        lambda *a: shown.append(("info", a[-1])))
    def palace_write_fails(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(palace, "_store_in_conn", palace_write_fails)
    tab = memory_tab.MemoryTab(None, COLORS)
    tab.new_content.setText("typed but failing")
    tab._add_memory()
    assert shown[-1][0] == "warning" and tab.new_content.text() == "typed but failing"

    monkeypatch.setattr(memory_tab.QInputDialog, "getMultiLineText",
                        lambda *a, **k: ("one\ntwo", True))
    tab._paste_import()
    assert shown[-1] == ("info", "Imported 0 memories. 2 could not be saved.")
