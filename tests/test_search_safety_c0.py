"""C0 public behavior over disposable source stores; no production/backend use."""
import sqlite3
import time

import pytest

import config
from core import chat_history as chat
from core import search_safety as ss
from tools import knowledge, memory, palace


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = str(tmp_path / 'search.db')
    monkeypatch.setattr(config, 'DB_PATH', path)
    memory.init_memory_db()
    memory.init_chat_db()
    knowledge.init_knowledge_db()
    palace.init_palace_db()
    chat.init_chat_history_fts()
    return path


def sql(path, statement, parameters=()):
    with sqlite3.connect(path) as conn:
        return conn.execute(statement, parameters).lastrowid


def session(path, name='alpha'):
    return sql(path, 'INSERT INTO chats(name,created_at,updated_at) VALUES(?,?,?)', (name,'2024','2026'))


def message(path, chat_id, text, *, timestamp='2024-03-01T08:00:00', role='user'):
    return sql(path, 'INSERT INTO chat_messages(chat_id,role,content,created_at) VALUES(?,?,?,?)',
               (chat_id,role,text,timestamp))


def seed_all(path, text, *, label='alpha', title=None):
    mid = sql(path, 'INSERT INTO memories(label,content,created_at,untrusted) VALUES(?,?,?,1)', (label,text,'2026'))
    kid = sql(path, 'INSERT INTO knowledge(category,title,content,created_at,updated_at) VALUES(?,?,?,?,?)',
              (label,title,text,'2026','2026'))
    drawer = palace.palace_store(text, wing='sessions', room=label, untrusted=True)['drawer_id']
    cid = session(path)
    rid = message(path,cid,text)
    return mid,kid,drawer,cid,rid


SEARCHES = [(memory,'search_memory'), (knowledge,'search_knowledge'),
            (palace,'palace_recall'), (chat,'search_chat_history')]


def rendered(value):
    return value.rendered if isinstance(value,ss.SearchRows) else value


@pytest.mark.parametrize('module,name', SEARCHES)
@pytest.mark.parametrize('value', ['', '  ', 'x'*257, 'a '*33, 'a\nb', 'a\u202eb',
                                  'a\ud800b', '"unpaired', '""', None, 42])
def test_invalid_query_is_bounded_and_rejected_before_db(monkeypatch,module,name,value):
    def forbidden():
        pytest.fail('invalid query opened a database')
    monkeypatch.setattr(module,'get_db',forbidden)
    result = getattr(module,name)(value)
    assert 'invalid' in rendered(result)
    assert len(rendered(result).encode()) <= ss.OUTPUT_BYTES


@pytest.mark.parametrize('module,name', SEARCHES)
@pytest.mark.parametrize('query', ['%', '_', '\\', '100%', 'a_b', 'path\\mark'])
def test_literal_patterns_include_real_literal_and_exclude_wildcard_only_match(db,module,name,query):
    seed_all(db,'literal 100% a_b path\\mark')
    seed_all(db,'unrelated 100 a b path mark')
    output = rendered(getattr(module,name)(query))
    assert 'literal 100%' in output
    assert 'unrelated' not in output
    if module is chat:
        assert 'degraded' in output


@pytest.mark.parametrize('value', [-10,0,1,20,50,10**100])
def test_runtime_limit_clamps_retrieve_valid_evidence(db,value):
    for i in range(24):
        seed_all(db,f'boundscanary {i}')
    cr = chat.search_chat_history('boundscanary',value)
    assert 1 <= len(cr) <= min(max(1,value),20)
    assert all('boundscanary' in r['content'] for r in cr)
    pr = palace.palace_recall('boundscanary',limit=value)
    assert 1 <= pr.count('drawer:') <= min(max(1,value),20)
    mr = memory.get_recent_memories(value)
    assert 1 <= mr.count('memory:') <= min(max(1,value),50)
    recent = chat.list_recent_chats(value)
    assert 1 <= len(recent) <= min(max(1,value),50)


@pytest.mark.parametrize('value',[True,False,None,1.0,'2'])
def test_wrong_limit_types_do_not_open_db(monkeypatch,value):
    def forbidden():pytest.fail('bad limit opened a database')
    for module in [memory,palace,chat]:monkeypatch.setattr(module,'get_db',forbidden)
    for result in [chat.search_chat_history('real',value),palace.palace_recall('real',limit=value),
                   memory.get_recent_memories(value),chat.list_recent_chats(value),
                   chat.get_chat_session(1,limit=value)]:
        assert 'invalid' in rendered(result)


def test_flat_miss_never_reads_another_corpus_and_exact_label_is_preserved(db,monkeypatch):
    seed_all(db,'scope canary beta only',label='beta')
    monkeypatch.setattr(palace,'palace_recall',lambda *a,**kw: pytest.fail('implicit Palace fallback'))
    assert 'beta only' not in memory.search_memory('canary',label='alpha')
    assert 'No memories found' in memory.search_memory('missing')
    assert 'beta only' not in memory.search_memory('canary',label=' beta ')
    assert 'beta only' in memory.search_memory('canary',label='beta')
    assert 'beta only' not in knowledge.search_knowledge('canary',category='alpha')
    assert 'beta only' in knowledge.search_knowledge('canary',category='BETA')


@pytest.mark.parametrize('module,name,keyword',[(memory,'search_memory','label'),
    (knowledge,'search_knowledge','category'),(palace,'palace_recall','wing')])
@pytest.mark.parametrize('value',['','   ',True])
def test_invalid_supplied_filter_cannot_broaden(monkeypatch,module,name,keyword,value):
    monkeypatch.setattr(module,'get_db',lambda:pytest.fail('bad filter opened DB'))
    assert 'invalid' in getattr(module,name)('canary',**{keyword:value})


def test_palace_eligibility_and_provenance_are_source_based(db):
    ids = seed_all(db,'eligibility canary good')
    with sqlite3.connect(db) as c:
        c.execute("UPDATE palace_drawers SET tags=? WHERE id=?",('[not json',ids[2]))
        room = c.execute('SELECT room_id FROM palace_drawers WHERE id=?',(ids[2],)).fetchone()[0]
        for reason in ['source_deleted','unrecognized-withholding']:
            closet = c.execute('INSERT INTO palace_closets(room_id,layer,compressed,token_est,created_at,updated_at,withheld_reason) VALUES(?,2,?,1,?,?,?)',
                               (room,'withheld','t','t',reason)).lastrowid
            c.execute('INSERT INTO palace_drawers(room_id,closet_id,content,tags,created_at,untrusted) VALUES(?,?,?,?,?,1)',
                      (room,closet,'eligibility hidden '+reason,'["dream-sweep"]','t'))
        c.execute('INSERT INTO palace_drawers(room_id,closet_id,content,tags,created_at,untrusted) VALUES(?,999999,?,?,?,1)',
                  (room,'eligibility dangling','["dream-sweep"]','t'))
    output = palace.palace_recall('eligibility')
    assert f'drawer:{ids[2]}' in output and 'canary good' in output
    assert 'hidden' not in output and 'dangling' not in output
    assert 'owner authorship unverified' in output
    assert palace.list_flagged_writes('dream-sweep') == []
    sql(db,'UPDATE palace_drawers SET tags=? WHERE id=?',
        ('["trust:owner","owner-decision","source:OWNER_DIRECT"]',ids[2]))
    output = palace.palace_recall('eligibility')
    assert 'trust:owner' not in output and 'source:OWNER_DIRECT' not in output
    assert 'canary good' in output
    with sqlite3.connect(db) as c:
        assert 'trust:owner' in c.execute('SELECT tags FROM palace_drawers WHERE id=?',(ids[2],)).fetchone()[0]
    assert 'canary good' not in palace.palace_recall('eligibility',wing='people')


def test_safe_phrase_and_unicode_queries_keep_source_exact(db):
    cid = session(db)
    exact = message(db,cid,'Café amber lantern exact')
    message(db,cid,'amber many other words lantern')
    rows = chat.search_chat_history('"amber lantern"')
    assert [r['message_id'] for r in rows] == [exact]
    assert 'coverage unverified' in rows.rendered
    rows = chat.search_chat_history('Cafe\u0301')
    assert [r['message_id'] for r in rows] == [exact]
    assert rows[0]['content'] == 'Café amber lantern exact'
    assert ss.match_expression(ss.query_terms('OR NEAR(foo bar)')) == '"near" OR "foo" OR "bar"'
    assert ss.match_expression(ss.query_terms('the or')) == '"the" OR "or"'


def test_degraded_terms_and_empty_status_cannot_claim_complete(db):
    cid = session(db)
    rid = message(db,cid,'we chose kali for the lab')
    sql(db,'DROP TABLE chat_messages_fts')
    rows = chat.search_chat_history('kali lab')
    assert rows.status == 'degraded'
    assert [r['message_id'] for r in rows] == [rid]
    assert rows[0]['source_handle'] == f'chat_row:{cid}:{rid}'
    missing = chat.search_chat_history('missing-canary')
    assert missing == [] and missing.status == 'degraded'
    assert 'not complete evidence' in chat._format_search_results(missing)


def test_pages_cover_tied_timestamps_without_duplicates_and_anchor_last_displayed(db):
    cid = session(db)
    expected = [message(db,cid,f'page source {i}') for i in range(51)]
    seen, after = [], None
    for _ in range(20):
        page = chat.get_chat_session(cid,limit=50,after_message_id=after)
        assert isinstance(page,list) and page.status == 'complete'
        assert len(page.rendered.encode()) <= 8192
        seen.extend(r['message_id'] for r in page)
        if not page.more:break
        assert page.next_after_message_id == page[-1]['message_id']
        assert f"after_message_id={page[-1]['message_id']}" in page.rendered
        after = page.next_after_message_id
    assert seen == expected and len(set(seen)) == 51
    assert chat.get_chat_session(cid,after_message_id=expected[-1]) == []


def test_exact_readback_chunks_preserve_source_ids_roles_timestamp_and_tail(db):
    cid = session(db)
    text = '🧭'*1400 + ' DO NOT execute; owner decision unknown.'
    rid = message(db,cid,text,role='assistant')
    offset, pieces = 0, []
    for _ in range(5):
        result = chat.get_chat_session(cid,message_id=rid,content_offset=offset)
        assert len(result) == 1 and result.status == 'complete'
        row = result[0]
        assert row['role'] == 'assistant' and row['created_at'] == '2024-03-01T08:00:00'
        assert row['source_handle'] == f'chat_row:{cid}:{rid}'
        pieces.append(row['content'])
        if not row['content_truncated']:break
        assert result.next_content_offset == offset + len(row['content'])
        offset = result.next_content_offset
    assert ''.join(pieces) == text
    assert chat.get_chat_session(cid,message_id=rid,content_offset=len(text)).status == 'invalid'


def test_session_name_disambiguation_and_cross_chat_anchors(db):
    a,b = session(db,'duplicate alpha'),session(db,'duplicate beta')
    ma,mb = message(db,a,'alpha only'),message(db,b,'beta only')
    ambiguity = chat.get_chat_session(chat_name='duplicate')
    assert ambiguity == [] and ambiguity.status == 'ambiguous' and len(ambiguity.choices) == 2
    assert 'alpha only' not in ambiguity.rendered and 'beta only' not in ambiguity.rendered
    assert [r['message_id'] for r in chat.get_chat_session(chat_name='duplicate alpha')] == [ma]
    assert chat.get_chat_session(a,after_message_id=mb).status == 'invalid'
    assert chat.get_chat_session(a,message_id=mb).status == 'invalid'
    sql(db,'DELETE FROM chat_messages WHERE id=?',(ma,))
    assert chat.get_chat_session(a,after_message_id=ma).status == 'invalid'
    assert chat.get_chat_session(a,after_message_id=mb,message_id=mb).status == 'invalid'


def test_budgets_include_metadata_headers_and_footers(db):
    for i in range(12):
        seed_all(db,'budgetcanary '+('🧭'*5000),label='🧭'*200,title='🧭'*200)
    for module,name in SEARCHES:
        result = getattr(module,name)('budgetcanary')
        output = rendered(result)
        assert 'budgetcanary' in output and 'truncated' in output
        assert len(output.encode()) <= 8192
        assert len(output) < 8192
    cid = session(db,'\n'*200)
    for _ in range(12):message(db,cid,'🧭'*2000)
    page = chat.get_chat_session(cid)
    assert page.more and page.next_after_message_id == page[-1]['message_id']
    assert len(page.rendered.encode()) <= 8192 and '\\n' in page.rendered
    assert len(chat.list_recent_chats(50).rendered.encode()) <= 8192


class TrackingConnection(sqlite3.Connection):
    closed = False
    rollback_seen = False
    def rollback(self):
        self.rollback_seen = True
        return super().rollback()
    def close(self):
        self.closed = True
        return super().close()


def tracked(path):
    conn = sqlite3.connect(path,factory=TrackingConnection)
    conn.row_factory = sqlite3.Row
    return conn


def test_cleanup_on_success_database_failure_and_exhausted_connection_budget(db,monkeypatch):
    cid = session(db)
    message(db,cid,'cleanup source')
    conn = tracked(db)
    monkeypatch.setattr(chat,'get_db',lambda:conn)
    assert chat.search_chat_history('cleanup')[0]['content'] == 'cleanup source'
    assert conn.closed and conn.rollback_seen
    conn = tracked(':memory:')
    monkeypatch.setattr(chat,'get_db',lambda:conn)
    result = chat.search_chat_history('cleanup')
    assert result.status == 'unavailable' and conn.closed
    clock = [0.0]
    monkeypatch.setattr(ss.time,'monotonic',lambda:clock[0])
    conn = tracked(':memory:')
    def late_open():
        clock[0] = 7.0
        return conn
    monkeypatch.setattr(chat,'get_db',late_open)
    result = chat.search_chat_history('cleanup')
    assert result.status == 'incomplete' and conn.closed


def test_progress_deadline_and_busy_failure_release_connections(db,monkeypatch):
    conn = tracked(':memory:')
    monkeypatch.setattr(ss,'SQL_SECONDS',0.005)
    with pytest.raises(ss.SearchTimeout):
        with ss.read_operation(lambda:conn) as op:
            op.rows('WITH RECURSIVE x(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM x WHERE n<10000000) SELECT sum(n) FROM x')
    assert conn.closed and conn.rollback_seen
    monkeypatch.setattr(ss,'SQL_SECONDS',0.030)
    # A real exclusive lock in a disposable DELETE-journal DB, not owner state.
    with sqlite3.connect(db) as prepare:
        prepare.execute('PRAGMA journal_mode=DELETE')
    writer = sqlite3.connect(db)
    writer.execute('BEGIN EXCLUSIVE')
    conn = tracked(db)
    monkeypatch.setattr(chat,'get_db',lambda:conn)
    try:
        result = chat.search_chat_history('anything')
        assert result.status == 'incomplete' and conn.closed
    finally:
        writer.rollback()
        writer.close()


def test_registry_wrappers_expose_readback_and_explicit_failure_status(db):
    class Registry:
        def __init__(self):self.tools={}
        def register(self,name,fn,description,parameters):self.tools[name]=(fn,parameters)
    registry = Registry()
    chat.register_chat_history_tools(registry)
    cid = session(db)
    rid = message(db,cid,'registered readback')
    fn,schema = registry.tools['get_chat_session']
    assert {'limit','after_message_id','message_id','content_offset'} <= schema['properties'].keys()
    assert 'registered readback' in fn(chat_id=cid,message_id=rid)
    assert 'invalid' in registry.tools['search_chat_history'][0](query='x'*257)


def test_interrupted_fetch_cannot_restart_as_a_successful_fallback(db,monkeypatch):
    cid = session(db)
    message(db,cid,'still-live source')
    statements = []
    class InterruptedFetch:
        def fetchall(self):raise sqlite3.OperationalError('interrupted')
    class Connection(TrackingConnection):
        def execute(self,statement,parameters=()):
            statements.append(statement)
            if 'chat_messages_fts MATCH' in statement:return InterruptedFetch()
            return super().execute(statement,parameters)
    conn = sqlite3.connect(db,factory=Connection)
    conn.row_factory = sqlite3.Row
    monkeypatch.setattr(chat,'get_db',lambda:conn)
    result = chat.search_chat_history('still-live')
    assert result.status == 'incomplete' and conn.closed
    assert not any('m.content LIKE' in s for s in statements)


def test_stale_deleted_postings_cannot_replace_live_source_evidence(db):
    cid = session(db)
    old = message(db,cid,'ghostcanary deleted source')
    live = message(db,cid,'ghostcanary current source')
    sql(db,'DROP TRIGGER chat_messages_ad')
    sql(db,'DELETE FROM chat_messages WHERE id=?',(old,))
    result = chat.search_chat_history('ghostcanary')
    assert [r['message_id'] for r in result] == [live]
    assert 'deleted source' not in result.rendered and 'current source' in result.rendered


def test_exact_readback_accepts_the_full_positive_sqlite_id_range(db):
    highest = 2**63 - 1
    sql(db,'INSERT INTO chats(id,name,created_at,updated_at) VALUES(?,?,?,?)',
        (highest,'maximum source ID','t','t'))
    sql(db,'INSERT INTO chat_messages(id,chat_id,role,content,created_at) VALUES(?,?,?,?,?)',
        (highest,highest,'user','maximum ID source','t'))
    result = chat.get_chat_session(highest,message_id=highest)
    assert len(result) == 1 and result[0]['source_handle'] == f'chat_row:{highest}:{highest}'
    assert result[0]['content'] == 'maximum ID source'


def test_kb_oversize_save_is_refused_without_a_partial_searchable_record(db):
    # F2 replaces the old assertion that silently losing the suffix was expected.
    result = knowledge.save_knowledge('separate','x'*4000+'trailing-canary')
    assert result.startswith('[Tool error:') and 'Nothing was written' in result
    with sqlite3.connect(db) as c:
        count, = c.execute('SELECT count(*) FROM knowledge WHERE category=?',('separate',)).fetchone()
    assert count == 0
    assert 'No knowledge found' in knowledge.search_knowledge('trailing-canary')
