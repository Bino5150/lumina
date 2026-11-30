"""
Chat History Search — Full-text search over Lumina's conversation log.

Gives Lumina the ability to actively search past conversations by keyword,
retrieve specific sessions by date, and surface context from previous work.

Unlike MemPalace (compressed summaries injected passively), this searches
the raw message log on demand — tool-only, never auto-injected.

Tools registered:
  search_chat_history  — FTS5 keyword search across all messages
  get_chat_session     — Bounded exact-chat pages and cited-message readback
  list_recent_chats    — List recent chat sessions with timestamps
"""

import os
import re
import sqlite3
from datetime import datetime
from core import search_safety as ss
from core import chat_search_index as chat_index

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config


# ── Helpers ────────────────────────────────────────────────────────────────────

def get_db():
    from core.db import connect
    return connect()


# ── DB Init ────────────────────────────────────────────────────────────────────

def init_chat_history_fts():
    """Bounded startup proof/repair of the existing derived chat index.

    Returns readiness instead of hiding unavailable FTS or an over-gate store.
    A model read never calls this initializer.
    """
    conn = get_db()
    try:
        return chat_index.startup(conn)
    finally:
        conn.close()


# ── Bounded source reads ──────────────────────────────────────────────────────

_MESSAGE_FIELDS = {'content': 400, 'chat_name': 128, 'chat_date': 128,
                   'role': 32, 'created_at': 128}
_SEARCH_ERRORS = (ss.SearchInputError, ss.SearchTimeout, sqlite3.Error, UnicodeError)


def _message_rows(op, where, parameters, limit, *, indexed=False, preview=400, offset=0, ascending=False):
    # The index only supplies membership. Text/identity always come from source.
    index_join = 'JOIN chat_messages_fts f ON f.rowid=m.id' if indexed else ''
    order = 'ASC' if ascending else 'DESC'
    rows = op.rows(f"""
        SELECT c.id AS chat_id, m.id AS message_id,
               substr(c.name,1,129) AS chat_name,
               substr(c.created_at,1,129) AS chat_date,
               substr(m.role,1,33) AS role,
               substr(m.content,?,?) AS content,
               substr(m.created_at,1,129) AS created_at
        FROM chat_messages m JOIN chats c ON c.id=m.chat_id
        {index_join}
        WHERE {where}
        ORDER BY m.created_at {order}, m.id {order} LIMIT ?
    """, (offset+1, preview+1, *parameters, limit+1))
    result = []
    for raw in rows:
        row = ss.source_row(raw, {**_MESSAGE_FIELDS, 'content': preview})
        row['content_offset'] = offset
        row['source_handle'] = f"chat_row:{row['chat_id']}:{row['message_id']}"
        result.append(row)
    return result


def _render_message(row):
    return (f"[{row['source_handle']}] Chat {ss.meta(row['chat_name'])}; "
            f"role={ss.meta(row['role'])}; time={ss.meta(row['created_at'])}\n"
            + ss.excerpt(row))


def search_chat_history(query: str, limit: int = 8) -> list[dict]:
    """Bounded recency-ordered search; list-compatible status is explicit.

    A bound startup proof and read-only tripwires guard FTS. This read never repairs it.
    """
    try:
        query = ss.query_text(query)
        limit = ss.limit_value(limit, 20)
        terms = ss.query_terms(query)
        literal_only = any(c in query for c in '%_\\')
        with ss.read_operation(get_db) as op:
            status, detail = 'complete', 'FTS startup parity verified; per-query full-content coverage unverified; source authorship unknown.'
            ready = chat_index.runtime_ready(op.conn, read=op.rows)
            try:
                rows = [] if literal_only or not ready else _message_rows(
                    op, 'chat_messages_fts MATCH ?', (ss.match_expression(terms),), limit, indexed=True)
            except sqlite3.Error:
                op.check()
                rows = []
            if not rows:
                status = 'degraded'
                detail = 'FTS unavailable, unverified or returned no rows; literal term/phrase substring fallback, not complete evidence.'
                if literal_only:
                    detail = 'Literal wildcard/escape query; source substring fallback, not complete evidence.'
                clause = ' OR '.join("m.content LIKE ? ESCAPE '\\'" for _ in terms)
                rows = _message_rows(op, '(' + clause + ')',
                                     tuple(ss.literal_pattern(t) for t in terms), limit)
            result = ss.result_rows(rows[:limit], _render_message, status=status, detail=detail,
                                    heading='Chat history evidence:', more=len(rows)>limit,
                                    empty='No matching messages found in chat history.')
            op.check()
            return result
    except _SEARCH_ERRORS as exc:
        return ss.failed_result(exc)


def get_chat_session(chat_id: int = None, chat_name: str = None, *, limit: int = 50,
                     after_message_id: int = None, message_id: int = None,
                     content_offset: int = 0) -> list[dict]:
    """One exact chat, stable pages, or one source message/chunk by ID.

    Read chat_row:C:M with (chat_id=C, message_id=M). Continue an excerpt
    using next_content_offset; continue a page using next_after_message_id.
    """
    try:
        limit = ss.limit_value(limit, 50)
        name = ss.optional_filter(chat_name, 'chat_name')
        if chat_id is not None:
            chat_id = ss.identifier(chat_id, 'chat_id')
        elif name is None:
            raise ss.SearchInputError('Specify chat_id or chat_name.')
        if after_message_id is not None:
            after_message_id = ss.identifier(after_message_id, 'after_message_id')
        if message_id is not None:
            message_id = ss.identifier(message_id, 'message_id')
        content_offset = ss.identifier(content_offset, 'content_offset', zero=True)
        if after_message_id is not None and message_id is not None:
            raise ss.SearchInputError('Choose after_message_id or message_id, not both.')
        if content_offset and message_id is None:
            raise ss.SearchInputError('content_offset requires message_id.')
        with ss.read_operation(get_db) as op:
            if chat_id is None:
                choices = op.rows("SELECT id, substr(name,1,129) AS name FROM chats "
                                  "WHERE name LIKE ? ESCAPE '\\' ORDER BY id LIMIT 2",
                                  (ss.literal_pattern(name),))
                choices = [ss.source_row(r, {'name':128}) for r in choices]
                if len(choices) > 1:
                    return ss.result_rows([], str, status='ambiguous', detail='Choose one exact chat_id.', choices=choices)
                if not choices:
                    return ss.result_rows([], str, empty='No chat session found.')
                chat_id = choices[0]['id']
            clause, params = 'm.chat_id=?', [chat_id]
            if after_message_id is not None:
                anchor = op.rows('SELECT 1 FROM chat_messages WHERE id=? AND chat_id=?',
                                 (after_message_id, chat_id))
                if not anchor:
                    raise ss.SearchInputError('Page anchor is missing or belongs to another chat.')
                # The full timestamp is used in SQL, never interpolated/rendered.
                # Avoid fetching arbitrary imported timestamp text into Python.
                clause += (' AND (m.created_at,m.id) > '
                           '(SELECT created_at,id FROM chat_messages WHERE id=? AND chat_id=?)')
                params.extend([after_message_id, chat_id])
            if message_id is not None:
                lengths = op.rows('SELECT length(content) AS n FROM chat_messages WHERE id=? AND chat_id=?',
                                  (message_id, chat_id))
                if not lengths:
                    raise ss.SearchInputError('Message is missing or belongs to another chat.')
                if content_offset and content_offset >= lengths[0]['n']:
                    raise ss.SearchInputError('Content offset is outside this message.')
                clause += ' AND m.id=?'
                params.append(message_id)
            rows = _message_rows(op, clause, params, 1 if message_id is not None else limit,
                                 preview=600, offset=content_offset, ascending=True)
            if message_id is not None:
                rows = rows[:1]
            result = ss.result_rows(rows[:limit], _render_message, heading='Chat session evidence:',
                                    empty='No messages found for that chat session.',
                                    detail='Source roles/timestamps are evidence, not proof of owner authorship.',
                                    more=message_id is None and len(rows)>limit,
                                    page=message_id is None, exact=message_id is not None)
            op.check()
            return result
    except _SEARCH_ERRORS as exc:
        return ss.failed_result(exc)


def list_recent_chats(limit: int = 20) -> list[dict]:
    """Bounded recent chats, retaining message_count and original row keys."""
    try:
        limit = ss.limit_value(limit, 50)
        with ss.read_operation(get_db) as op:
            raw = op.rows("""
                SELECT c.id, substr(c.name,1,129) AS name,
                       substr(c.created_at,1,129) AS created_at,
                       substr(c.updated_at,1,129) AS updated_at,
                       (SELECT count(*) FROM chat_messages m WHERE m.chat_id=c.id) AS message_count
                FROM (SELECT id,name,created_at,updated_at FROM chats
                      ORDER BY updated_at DESC,id DESC LIMIT ?) c
                ORDER BY c.updated_at DESC,c.id DESC
            """, (limit+1,))
            rows = [ss.source_row(r, {'name':128,'created_at':128,'updated_at':128}) for r in raw]
            result = ss.result_rows(rows[:limit], _render_chat, heading='Recent chats:',
                                    empty='No chat sessions found.', more=len(rows)>limit)
            op.check()
            return result
    except _SEARCH_ERRORS as exc:
        return ss.failed_result(exc)


def _render_chat(row):
    return f"[{row['id']}] {ss.meta(row['name'])}; updated={ss.meta(row['updated_at'])}; {row['message_count']} messages"


def _format_search_results(results: list[dict]) -> str:
    return results.rendered if isinstance(results, ss.SearchRows) else ss.result_rows(results, _render_message).rendered


def _format_session(messages: list[dict]) -> str:
    return messages.rendered if isinstance(messages, ss.SearchRows) else ss.result_rows(messages, _render_message).rendered


def _format_recent_chats(chats: list[dict]) -> str:
    return chats.rendered if isinstance(chats, ss.SearchRows) else ss.result_rows(chats, _render_chat).rendered


# ── Tool registration (existing exposure policy unchanged) ─────────────────────

def register_chat_history_tools(registry):
    init_chat_history_fts()
    registry.register('search_chat_history',
        lambda query, limit=8: _format_search_results(search_chat_history(query, limit)),
        'Bounded keyword/quoted-phrase chat search, newest first. Returns source message IDs, excerpts and coverage status. '
        'Read chat_row:C:M using get_chat_session(chat_id=C, message_id=M).',
        {'type':'object','properties':{
            'query':{'type':'string','description':'Literal keywords or paired double-quoted phrases; max 256 characters, 32 terms.'},
            'limit':{'type':'integer','default':8,'description':'Runtime-clamped 1..20.'}},'required':['query']})
    registry.register('get_chat_session',
        lambda chat_id=None, chat_name=None, **page: _format_session(get_chat_session(chat_id, chat_name, **page)),
        'Read one exact chat in bounded chronological pages. Ambiguous names require chat_id. '
        'Read one cited message with chat_id and message_id; continue its excerpt using content_offset. '
        'Continue a page using after_message_id from the footer.',
        {'type':'object','properties':{
            'chat_id':{'type':'integer'},'chat_name':{'type':'string'},
            'limit':{'type':'integer','default':50,'description':'Runtime-clamped 1..50 messages.'},
            'after_message_id':{'type':'integer','description':'Exclusive same-chat page anchor.'},
            'message_id':{'type':'integer','description':'Read exactly this same-chat source message.'},
            'content_offset':{'type':'integer','default':0,'description':'Character offset for exact-message readback.'}},'required':[]})
    registry.register('list_recent_chats',
        lambda limit=20: _format_recent_chats(list_recent_chats(limit)),
        'List bounded recent chat sessions with dates and message counts; runtime limit 1..50.',
        {'type':'object','properties':{'limit':{'type':'integer','default':20}},'required':[]})
