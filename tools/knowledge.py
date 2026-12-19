"""
Knowledge Tools — persistent knowledge base for people, projects, notes.
"""

import sqlite3
import json
from contextlib import closing
from datetime import datetime
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config
from core import search_safety as ss


MAX_KNOWLEDGE_CHARS = 4000


def get_db():
    from core.db import connect
    return connect()


def init_knowledge_db():
    conn = get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS knowledge (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category TEXT NOT NULL,
            title TEXT,
            content TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS people (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            info TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    conn.commit()
    conn.close()


def save_knowledge(category: str, content: str, title: str = None) -> str:
    """Insert the entire supplied text or refuse before opening the database.

    The existing 4,000-character content boundary is retained; it is no
    longer a lossy slice. Retries are new inserts, not idempotent updates.
    Existing/directly imported rows and their readback are unchanged.
    """
    if not isinstance(category, str) or not category.strip():
        return "[Tool error: Knowledge save refused: category must be a non-empty string.]"
    if not isinstance(content, str):
        return "[Tool error: Knowledge save refused: content must be a string.]"
    if len(content) > MAX_KNOWLEDGE_CHARS:
        return (
            f"[Tool error: Knowledge save refused: received {len(content)} characters; "
            f"maximum {MAX_KNOWLEDGE_CHARS} Python Unicode characters per entry. "
            "Nothing was written. Split the text into separate entries, or add it "
            "through the Knowledge Base UI, which splits larger text.]"
        )
    if not content.strip():
        return "[Tool error: Knowledge save refused: content must contain non-whitespace text.]"
    if title is not None and not isinstance(title, str):
        return "[Tool error: Knowledge save refused: title must be a string or omitted.]"
    try:
        category = category.lower()
        category.encode("utf-8")
        content_bytes = len(content.encode("utf-8"))
        if title is not None:
            title.encode("utf-8")
    except UnicodeError:
        return "[Tool error: Knowledge save refused: text must be valid UTF-8 Unicode.]"
    now = datetime.now().isoformat()
    try:
        # The transaction rolls back on failed insertion/commit or cancellation;
        # closing also releases the connection on every exit path. A success
        # receipt is constructed only after the commit has returned successfully.
        with closing(get_db()) as conn:
            with conn:
                cursor = conn.execute(
                    "INSERT INTO knowledge (category, title, content, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (category, title, content, now, now),
                )
                entry_id = cursor.lastrowid
    except (sqlite3.Error, OSError) as exc:
        # Do not echo database paths, trigger text or record contents. A failed
        # confirmation is not permission to repeat an insert automatically.
        return (
            f"[Tool error: Knowledge save could not be confirmed ({type(exc).__name__}). "
            "Check list_knowledge/read_knowledge before retrying; each successful "
            "call creates a new entry.]"
        )
    # Preserve turn recovery's established success prefix. Do not reflect
    # unbounded category/title/content into this machine-grounded receipt.
    return (
        f"Knowledge saved to 'Knowledge Base': id={entry_id}; saved_chars={len(content)}; "
        f"saved_utf8_bytes={content_bytes}; complete=true. "
        f"Read with read_knowledge(entry_id={entry_id})."
    )


def list_knowledge(category: str = None, limit: int = 20) -> str:
    """List Knowledge Base entries without needing a search keyword.

    Bounded discovery: id/category/title/preview only, newest first. Use
    read_knowledge(entry_id) to fetch a listed entry's full content.
    """
    limit = max(1, min(int(limit), 50))
    conn = get_db()
    if category:
        rows = conn.execute(
            "SELECT id, category, title, content, updated_at FROM knowledge WHERE category=? ORDER BY updated_at DESC LIMIT ?",
            (category.lower(), limit)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT id, category, title, content, updated_at FROM knowledge ORDER BY updated_at DESC LIMIT ?",
            (limit,)
        ).fetchall()
    conn.close()
    if not rows:
        if category:
            return f"The knowledge base has no entries in category '{category}'."
        return "The knowledge base is empty."
    results = []
    for r in rows:
        label = f"[{r['title']}] " if r['title'] else ""
        preview = r['content'][:100] + ("..." if len(r['content']) > 100 else "")
        results.append(f"[{r['id']}] ({r['category']}) {label}{preview} (updated {r['updated_at'][:10]})")
    return "\n".join(results)


def read_knowledge(entry_id: int) -> str:
    """Read the full content of one Knowledge Base entry by its stable numeric ID
    (from search_knowledge or list_knowledge). Not a filesystem path."""
    conn = get_db()
    row = conn.execute(
        "SELECT id, category, title, content, created_at, updated_at FROM knowledge WHERE id=?",
        (entry_id,)
    ).fetchone()
    conn.close()
    if not row:
        return f"Knowledge entry {entry_id} not found."
    label = f" — {row['title']}" if row['title'] else ""
    return (
        f"[{row['id']}] ({row['category']}){label}\n"
        f"Updated: {row['updated_at']}\n"
        f"---\n"
        f"{row['content']}"
    )


def search_knowledge(query: str, category: str = None) -> str:
    """Bounded literal title/content search over the existing stored text."""
    try:
        query = ss.query_text(query)
        category = ss.optional_filter(category, 'category')
        clause = "(content LIKE ? ESCAPE '\\' OR title LIKE ? ESCAPE '\\')"
        parameters = [ss.literal_pattern(query), ss.literal_pattern(query)]
        if category is not None:
            clause += ' AND category=?'
            parameters.append(category.lower())
        with ss.read_operation(get_db) as op:
            raw = op.rows(f"""SELECT id,substr(category,1,129) AS category,
                          substr(title,1,129) AS title,substr(content,1,201) AS content
                          FROM knowledge WHERE {clause} ORDER BY updated_at DESC,id DESC LIMIT 11""", parameters)
            rows = [ss.source_row(r, {'category':128,'title':128,'content':200}) for r in raw]
            result = ss.result_rows(rows[:10],
                lambda r: (f"[{r['id']}] knowledge:{r['id']}; category={ss.meta(r['category'])}; "
                           f"title={ss.meta(r['title'])}; authorship unknown\n" + ss.excerpt(r)),
                empty='No knowledge found.', more=len(rows)>10)
            op.check()
            return result.rendered
    except (ss.SearchInputError, ss.SearchTimeout, sqlite3.Error, UnicodeError) as exc:
        return ss.failed_result(exc).rendered


def save_person(name: str, info: str) -> str:
    """Save or update a person's info. Upserts by name."""
    if len(info) > 2000:
        info = info[:2000]
    now = datetime.now().isoformat()
    conn = get_db()
    conn.execute(
        "INSERT INTO people (name, info, updated_at) VALUES (?, ?, ?) ON CONFLICT(name) DO UPDATE SET info=excluded.info, updated_at=excluded.updated_at",
        (name, info, now)
    )
    conn.commit()
    conn.close()
    return f"Person saved: {name}"


def search_people(query: str) -> str:
    """Search people by name or info."""
    conn = get_db()
    rows = conn.execute(
        "SELECT id, name, info FROM people WHERE name LIKE ? OR info LIKE ? ORDER BY name LIMIT 10",
        (f"%{query}%", f"%{query}%")
    ).fetchall()
    conn.close()
    if not rows:
        return f"No people found matching '{query}'."
    return "\n".join(f"[{r['id']}] {r['name']}: {r['info'][:200]}" for r in rows)


def _delete_knowledge_direct(entry_id: int = None, category: str = None) -> str:
    conn = get_db()
    if entry_id:
        cur = conn.execute("DELETE FROM knowledge WHERE id=?", (entry_id,))
        conn.commit()
        conn.close()
        return f"Entry {entry_id} deleted." if cur.rowcount else f"Entry {entry_id} not found."
    elif category:
        cur = conn.execute("DELETE FROM knowledge WHERE category=?", (category.lower(),))
        conn.commit()
        conn.close()
        return f"Deleted {cur.rowcount} entries from category '{category}'."
    conn.close()
    return "Specify entry_id or category."


def delete_knowledge(entry_id: int = None, category: str = None) -> str:
    """Stages a knowledge deletion for approval — does not delete directly."""
    from tools.pending_actions import stage_action
    payload = {}
    if entry_id:
        payload["entry_id"] = entry_id
    if category:
        payload["category"] = category
    return stage_action("delete_knowledge", payload)


def register_knowledge_tools(registry):
    init_knowledge_db()

    registry.register(
        "save_knowledge", save_knowledge,
        "Save non-empty text in full under a category, or refuse without writing. "
        "Maximum 4000 Python Unicode characters; split longer text into separate "
        "entries or use the Knowledge Base UI. Success returns the entry ID and "
        "exact character/UTF-8 byte counts. Retrying creates a new entry.",
        {
            "type": "object",
            "properties": {
                "category": {"type": "string", "description": "e.g. 'projects', 'recipes', 'research'"},
                "content": {"type": "string", "minLength": 1, "maxLength": MAX_KNOWLEDGE_CHARS},
                "title": {"type": "string"}
            },
            "required": ["category", "content"]
        }
    )

    registry.register(
        "search_knowledge", search_knowledge,
        "Search the knowledge base by literal title/content substring, optionally narrowed by category. Bounded excerpts with IDs for read_knowledge.",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "category": {"type": "string"}
            },
            "required": ["query"]
        }
    )

    registry.register(
        "list_knowledge", list_knowledge,
        "List entries stored in the knowledge base (a database, not the filesystem) "
        "without needing to guess a search keyword first. Returns bounded id/category/"
        "title/preview rows, newest first. Optionally filter by category. Follow up "
        "with read_knowledge(entry_id) for an entry's full content.",
        {
            "type": "object",
            "properties": {
                "category": {"type": "string", "description": "Optional category filter."},
                "limit": {"type": "integer", "description": "Max entries to return (default 20, max 50)."}
            },
            "required": []
        }
    )

    registry.register(
        "read_knowledge", read_knowledge,
        "Read the full content of one knowledge base entry by its stable numeric ID "
        "(from search_knowledge or list_knowledge). The ID is a database row id, not "
        "a filesystem path.",
        {
            "type": "object",
            "properties": {
                "entry_id": {"type": "integer", "description": "The knowledge entry's numeric ID."}
            },
            "required": ["entry_id"]
        }
    )

    registry.register(
        "save_person", save_person,
        "Save or update a person's contact/info. Upserts by name.",
        {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "info": {"type": "string"}
            },
            "required": ["name", "info"]
        }
    )

    registry.register(
        "search_people", search_people,
        "Search people by name or info.",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string"}
            },
            "required": ["query"]
        }
    )

    registry.register(
        "delete_knowledge", delete_knowledge,
        "Delete a knowledge entry by ID or entire category.",
        {
            "type": "object",
            "properties": {
                "entry_id": {"type": "integer"},
                "category": {"type": "string"}
            },
            "required": []
        }
    )
