"""SEARCH-REFORGE-01 C0: bounded reads over existing authoritative stores.

No database initialization, index maintenance, exposure policy or source writes.
"""
from contextlib import contextmanager
import json
import re
import sqlite3
import time
import unicodedata

QUERY_CHARS = 256
QUERY_BYTES = 1024
QUERY_TERMS = 32
OUTPUT_BYTES = 8192
FOOTER_BYTES = 1024
SQL_SECONDS = 0.250
OPERATION_SECONDS = 6.0
METADATA_CHARS = 128
STOPWORDS = frozenset('how do i a an the to and or in on at is it of for with my what when where did we was that this'.split())


class SearchInputError(ValueError):
    pass


class SearchTimeout(Exception):
    pass


def validate_text(value, name='query'):
    if not isinstance(value, str):
        raise SearchInputError(f'{name} must be a nonempty string.')
    if len(value) > QUERY_CHARS:
        raise SearchInputError(f'{name} exceeds {QUERY_CHARS} characters.')
    if any(unicodedata.category(c) in {'Cc', 'Cf', 'Cs'} for c in value):
        raise SearchInputError(f'{name} contains unsupported control or format characters.')
    if len(value.encode('utf-8')) > QUERY_BYTES:
        raise SearchInputError(f'{name} exceeds {QUERY_BYTES} UTF-8 bytes.')
    value = unicodedata.normalize('NFC', value.strip())
    if not value:
        raise SearchInputError(f'{name} must be nonempty.')
    if len(value) > QUERY_CHARS or len(value.encode('utf-8')) > QUERY_BYTES:
        raise SearchInputError(f'{name} exceeds the normalized query budget.')
    return value


def query_text(value):
    value = validate_text(value)
    # Validate phrase syntax and term count for every search before DB access.
    query_terms(value)
    return value


def query_terms(value):
    if value.count('"') % 2:
        raise SearchInputError('Query has an unmatched double quote.')
    terms, all_words = [], []
    for i, part in enumerate(value.split('"')):
        if i % 2:
            if not part.strip():
                raise SearchInputError('Quoted phrases must be nonempty.')
            terms.append(part.casefold())
            all_words.append(part.casefold())
        else:
            # Preserve literal LIKE wildcard/escape characters within a term.
            words = re.findall(r'[\w%\\]+', part.casefold(), flags=re.UNICODE)
            all_words.extend(words)
            terms.extend(w for w in words if w not in STOPWORDS)
    if len(all_words) > QUERY_TERMS:
        raise SearchInputError(f'Query exceeds {QUERY_TERMS} terms.')
    # Stopword-only and punctuation-only requests never become raw MATCH syntax.
    return terms or all_words or [value.casefold()]


def match_expression(terms):
    return ' OR '.join('"' + term.replace('"', '""') + '"' for term in terms)


def literal_pattern(value):
    return '%' + value.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'


def optional_filter(value, name):
    if value is not None:
        validate_text(value, name)
    # Validation must not strip/normalize an exact narrowing into another one.
    return value


def limit_value(value, maximum):
    if isinstance(value, bool) or not isinstance(value, int):
        raise SearchInputError('Limit must be an integer (not bool).')
    return max(1, min(value, maximum))


def identifier(value, name, *, zero=False):
    maximum = 2**63 - (2 if zero else 1)  # offsets also need a safe +1 for substr
    if isinstance(value, bool) or not isinstance(value, int) or not (int(not zero) <= value <= maximum):
        raise SearchInputError(f'{name} must be a {"nonnegative" if zero else "positive"} SQLite integer.')
    return value


class ReadOperation:
    def __init__(self, conn, deadline):
        self.conn = conn
        self.deadline = min(deadline, time.monotonic() + SQL_SECONDS)

    def expired(self):
        return time.monotonic() >= self.deadline

    def check(self):
        if self.expired():
            raise SearchTimeout('Search deadline exhausted; evidence is incomplete.')

    def execute(self, sql, parameters=()):
        self.check()
        try:
            cursor = self.conn.execute(sql, parameters)
            self.check()
            return cursor
        except sqlite3.Error as exc:
            if self.expired() or any(w in str(exc).lower() for w in ('interrupt', 'locked', 'busy')):
                raise SearchTimeout('Search interrupted or busy; evidence is incomplete.') from None
            raise

    def rows(self, sql, parameters=()):
        try:
            rows = self.execute(sql, parameters).fetchall()
            self.check()
            return rows
        except sqlite3.Error as exc:
            if self.expired() or any(w in str(exc).lower() for w in ('interrupt', 'locked', 'busy')):
                raise SearchTimeout('Search interrupted or busy; evidence is incomplete.') from None
            raise


@contextmanager
def read_operation(opener):
    deadline = time.monotonic() + OPERATION_SECONDS
    conn = None
    try:
        conn = opener()
        if time.monotonic() >= deadline:
            raise SearchTimeout('Connection budget exhausted; evidence is incomplete.')
        op = ReadOperation(conn, deadline)
        conn.set_progress_handler(lambda: int(op.expired()), 1000)
        op.execute(f'PRAGMA busy_timeout={max(1, int((op.deadline - time.monotonic()) * 1000))}')
        op.execute('BEGIN')
        yield op
        op.check()
    except sqlite3.Error as exc:
        if any(w in str(exc).lower() for w in ('interrupt', 'locked', 'busy')):
            raise SearchTimeout('Search interrupted or busy; evidence is incomplete.') from None
        raise
    finally:
        if conn is not None:
            try:
                conn.set_progress_handler(None, 0)
                if conn.in_transaction:
                    conn.rollback()
            finally:
                conn.close()


def source_row(row, fields):
    """SQL must project at most field_cap+1 characters before this is called."""
    result = dict(row)
    for field, cap in fields.items():
        value = result.get(field)
        if value is not None and not isinstance(value, str):
            raise sqlite3.DatabaseError('Source text has an unsupported storage type.')
        result[field + '_truncated'] = value is not None and len(value) > cap
        result[field] = value[:cap] if value is not None else None
    return result


def meta(value):
    """Quote metadata, including newlines; never infer authority from its text."""
    return json.dumps(value, ensure_ascii=False)


def excerpt(row):
    offset = row.get('content_offset', 0)
    text = row.get('content') or ''
    end = offset + len(text)
    suffix = '; truncated' if row.get('content_truncated') else ''
    return f'Excerpt [{offset}:{end}{suffix}]:\n{text}'


class SearchRows(list):
    """A list with explicit completion status, including when no rows exist."""
    def __init__(self, rows=(), *, status='complete', detail='', more=False):
        super().__init__(rows)
        self.status = status
        self.detail = detail
        self.more = more
        self.next_after_message_id = None
        self.next_content_offset = None
        self.choices = []
        self.rendered = ''


def result_rows(rows, render, *, heading='', empty='No rows returned.', status='complete',
                detail='', more=False, page=False, exact=False, choices=()):
    """Fit native rows and their presentation together, reserving the footer."""
    result = SearchRows(status=status, detail=detail, more=more)
    result.choices = list(choices)
    parts = [heading] if heading else []
    used = len(('\n'.join(parts) + '\n').encode('utf-8')) if parts else 0
    for row in rows:
        text = render(row)
        size = len((text + '\n').encode('utf-8'))
        if used + size > OUTPUT_BYTES - FOOTER_BYTES:
            result.more = True
            break
        result.append(row)
        parts.append(text)
        used += size
    if not result:
        parts.append(empty if status == 'complete' else 'No rows returned.')
    if choices:
        # Choices are content, not an arbitrarily large continuation footer.
        parts.append('Choose chat_id: ' + ', '.join(f"{r['id']} {meta(r['name'])}" for r in choices))
    footer = []
    if status != 'complete':
        footer.append(f'[{status}: {detail}]')
    elif detail:
        footer.append(f'[{detail}]')
    if page and result and result.more:
        last = result[-1]
        result.next_after_message_id = last['message_id']
        footer.append(f"[More messages: get_chat_session(chat_id={last['chat_id']}, after_message_id={last['message_id']}).]")
    elif result.more:
        footer.append('[More results exist; refine the query or request a bounded page.]')
    if exact and result and result[0].get('content_truncated'):
        row = result[0]
        result.next_content_offset = row.get('content_offset', 0) + len(row['content'])
        footer.append(f"[Continue this message: get_chat_session(chat_id={row['chat_id']}, message_id={row['message_id']}, content_offset={result.next_content_offset}).]")
    if any(any(v for k, v in row.items() if k.endswith('_truncated') and k != 'content_truncated') for row in result):
        footer.append('[Some source metadata is truncated.]')
    footer_text = '\n'.join(footer)
    # All footer components are bounded by construction; do not silently clip it.
    if len(footer_text.encode('utf-8')) > FOOTER_BYTES:
        raise ValueError('Search footer exceeds its reserved budget.')
    result.rendered = '\n'.join(parts + ([footer_text] if footer_text else []))
    if len(result.rendered.encode('utf-8')) > OUTPUT_BYTES:
        raise ValueError('Search response exceeds its budget.')
    return result


def failed_result(exc):
    if isinstance(exc, SearchInputError):
        status, detail = 'invalid', str(exc)
    elif isinstance(exc, SearchTimeout):
        status, detail = 'incomplete', str(exc)
    else:
        status, detail = 'unavailable', 'Database search unavailable; no conclusion about missing evidence.'
    return result_rows([], str, status=status, detail=detail)
