"""PALACE-REFORGE-01 D8: exact readback of Palace references (tools/palace_readback.py).

Pins, on an isolated temp DB, the owner's required properties:

* every reference the P2-A view emits resolves against the authoritative
  tables, and returns exactly the text the view cited (closet segments) or
  the drawer's original (drawer references);
* provenance and trust are reported with palace_recall's vocabulary; withheld
  and dangling records never return content;
* correction/supersession context: later entries of the same closet are
  reported, correction wording and shared exact terms flagged, I17 applied,
  same-source drawers listed; nothing is ever asserted as current;
* stale/unresolved references are reported truthfully (missing, stale,
  moved by digest, position-only);
* bounded: every page fits core.search_safety.OUTPUT_BYTES, long records and
  ranges page, later context is capped;
* the module only reads.
"""
import ast
import pathlib
import re
import sqlite3

import pytest

import config
from core import search_safety as ss
from tools import palace
from tools import palace_readback as prb
from tools import palace_view as pv

SENTENCES = [
    "Alpha project kickoff set for spring with three milestones agreed.",
    "Beta review found two schema gaps in reporting pipeline.",
    "Gamma deploy happened on schedule after load testing finished.",
    "Delta notes covered vendor contract terms and renewal dates.",
]
REF = re.compile(r"palace:(?:drawer|closet)/[^\s,⟩]+")


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "palace_readback.db"))
    palace.init_palace_db()
    return config.DB_PATH


def _conn():
    c = sqlite3.connect(config.DB_PATH)
    c.row_factory = sqlite3.Row
    return c


def _sql(sql, *args, fk=True):
    c = sqlite3.connect(config.DB_PATH)
    try:
        c.execute(f"PRAGMA foreign_keys={'ON' if fk else 'OFF'}")
        c.execute(sql, args)
        c.commit()
    finally:
        c.close()


def _one(sql, *args):
    c = _conn()
    try:
        return c.execute(sql, args).fetchone()
    finally:
        c.close()


def _sources():
    c = _conn()
    try:
        return pv.load_sources(c, None)
    finally:
        c.close()


def _para(tag, n=4):
    return " ".join(f"{tag} {s}" for s in SENTENCES[:n])


def _store(content, room="huge", untrusted=False, wing="work"):
    return palace.palace_store(content, wing, room, 2, ["note"], untrusted=untrusted)


def _huge(n=10, untrusted=False, room="huge"):
    ids = [_store(_para(f"s{k:02d}"), room, untrusted)["drawer_id"] for k in range(n)]
    src = _sources()
    c = next(c for c in src.closets if c["room"] == room)
    return src, c, ids


def _dump():
    c = sqlite3.connect(config.DB_PATH)
    try:
        return "\n".join(c.iterdump())
    finally:
        c.close()


# ── grammar and digest ───────────────────────────────────────────────────────

def test_segment_digest_is_stable_unkeyed_sha256_prefix():
    assert pv.segment_digest("abc") == "ba7816bf"
    assert pv.closet_ref(7, 3, None, "abc") == "palace:closet/7#3~ba7816bf"
    assert pv.closet_ref(7, 0, 4, "abc") == "palace:closet/7#0…4~ba7816bf"
    # exact stored bytes: no normalisation of whitespace or case
    import hashlib
    for text in (" abc", "abc ", "ABC", "記憶 | x"):
        assert pv.segment_digest(text) == hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
    assert len({pv.segment_digest(t) for t in ("abc", " abc", "abc ", "ABC")}) == 4


@pytest.mark.parametrize("ref,kind", [
    ("palace:drawer/12", "drawer"), ("drawer:12", "drawer"), ("palace:drawer/3…9", "drawer_range"),
    ("palace:drawer/3...9", "drawer_range"), ("palace:closet/4#2~0123abcd", "closet"),
    ("palace:closet/4#2", "closet"), ("palace:closet/4#0…5~0123abcd", "closet_range"),
    ("palace:closet/4#0...5", "closet_range"),
])
def test_reference_grammar_accepts(ref, kind):
    assert prb.parse_ref(ref)[0] == kind


@pytest.mark.parametrize("ref", [
    "", "palace:drawer/", "palace:drawer/-1", "palace:drawer/0", "palace:closet/4", "palace:closet/4#x",
    "palace:closet/4#5…2~0123abcd", "palace:closet/4#2~XYZ", "palace:hall/3", "drawer:1 2",
    "palace:drawer/1\x00", 12, None, "palace:drawer/" + "9" * 40,
])
def test_invalid_references_are_refused_without_reading(db, ref):
    rb = prb.read_ref(ref)
    assert rb.status == "invalid" and rb.content is None
    assert rb.rendered.startswith("No rows returned.") and "[invalid:" in rb.rendered


@pytest.mark.parametrize("offset", [-1, True, "3", 1.5])
def test_invalid_offset_is_refused(db, offset):
    did = _store("short note about Kim")["drawer_id"]
    rb = prb.read_ref(f"palace:drawer/{did}", offset)
    assert rb.status == "invalid" and rb.content is None


# ── drawer references ────────────────────────────────────────────────────────

def test_drawer_resolves_to_its_verbatim_original_with_provenance(db):
    r = _store("Kim moved the backup job to Sunday. Contract renewal is in March.", untrusted=True)
    for ref in (f"palace:drawer/{r['drawer_id']}", f"drawer:{r['drawer_id']}"):
        rb = prb.read_ref(ref)
        assert rb.status == "resolved" and rb.kind == "drawer"
        assert rb.content == "Kim moved the backup job to Sunday. Contract renewal is in March."
        assert 'wing="work", room="huge"' in rb.rendered
        assert "lower-trust; owner authorship unverified" in rb.rendered
        assert "recorded_origin=unknown" in rb.rendered
        assert "not asserted as current" in rb.rendered
        assert prb._SUPERSESSION in rb.rendered
        assert "Later entries in this closet: none." in rb.rendered


def test_trusted_drawer_never_claims_owner_authority(db):
    r = _store("Owner said the stove rule applies.", untrusted=False)
    rb = prb.read_ref(f"palace:drawer/{r['drawer_id']}")
    assert "authorship unknown; owner authorship unverified" in rb.rendered
    assert "lower-trust" not in rb.rendered.split("Content [")[0]


def test_long_drawer_pages_reassemble_exactly_and_stay_bounded(db):
    body = "".join(f"Ω{k:05d} λ entry about Kim and the vendor contract. " for k in range(900))
    r = _store(body)
    got, off, pages = "", 0, 0
    while True:
        rb = prb.read_ref(f"palace:drawer/{r['drawer_id']}", off)
        assert rb.status == "resolved"
        assert len(rb.rendered.encode("utf-8")) <= ss.OUTPUT_BYTES
        assert rb.content_offset == off and rb.content_total == len(body)
        got += rb.content
        pages += 1
        if rb.next_offset is None:
            break
        assert f"offset={rb.next_offset})" in rb.rendered
        off = rb.next_offset
    assert got == body and pages > 3


def test_offset_beyond_record_is_invalid_not_empty_success(db):
    r = _store("tiny")
    rb = prb.read_ref(f"palace:drawer/{r['drawer_id']}", 10_000)
    assert rb.status == "invalid" and "beyond" in rb.rendered


def test_missing_drawer_is_reported_and_nothing_inferred(db):
    rb = prb.read_ref("palace:drawer/987654")
    assert rb.status == "missing" and rb.content is None
    assert "nothing is inferred" in rb.rendered


def test_deleted_drawer_becomes_missing(db):
    r = _store("ephemeral note about Kim")
    conn = palace.get_db()
    try:
        palace._remove_drawer_in_conn(conn, r["drawer_id"])
        conn.commit()
    finally:
        conn.close()
    assert prb.read_ref(f"palace:drawer/{r['drawer_id']}").status == "missing"


def test_withheld_closet_never_returns_content(db):
    r = _store("SECRET-WITHHELD-PAYLOAD about Kim")
    _sql("UPDATE palace_closets SET withheld_reason='source_deleted_pending_review' WHERE id=?", r["closet_id"])
    for ref in (f"palace:drawer/{r['drawer_id']}", f"palace:closet/{r['closet_id']}#0"):
        rb = prb.read_ref(ref)
        assert rb.status == "withheld" and rb.content is None
        assert "SECRET-WITHHELD-PAYLOAD" not in rb.rendered


def test_dangling_closet_parent_is_unavailable_like_recall(db):
    r = _store("DANGLING-PAYLOAD about Kim")
    _sql("UPDATE palace_drawers SET closet_id=999999 WHERE id=?", r["drawer_id"], fk=False)
    rb = prb.read_ref(f"palace:drawer/{r['drawer_id']}")
    assert rb.status == "unavailable" and "DANGLING-PAYLOAD" not in rb.rendered
    assert "No memories found." in palace.palace_recall("DANGLING-PAYLOAD")


def test_drawer_outside_any_closet_resolves(db):
    r = _store("loose drawer about Kim")
    _sql("UPDATE palace_drawers SET closet_id=NULL WHERE id=?", r["drawer_id"])
    rb = prb.read_ref(f"palace:drawer/{r['drawer_id']}")
    assert rb.status == "resolved" and "(not in a closet)" in rb.rendered


# ── correction / supersession context ────────────────────────────────────────

def test_later_correction_with_shared_terms_is_flagged_and_listed_first(db):
    first = _store("Vendor contract renews in March with Acme Corp.", room="facts")
    _store("Unrelated note about the garden.", room="facts")
    corr = _store("Correction: the Acme contract renews in June, not March.", room="facts")
    _store("Another unrelated note about lunch.", room="facts")
    rb = prb.read_ref(f"palace:drawer/{first['drawer_id']}")
    assert rb.status == "resolved" and rb.later_total == 3 and rb.later_flagged == 1
    listing = rb.rendered.split("Later entries in this closet:", 1)[1]
    first_item = listing.split("\n- ", 1)[1].split("\n", 1)[0]
    assert first_item.startswith(f"palace:drawer/{corr['drawer_id']}")
    assert "correction wording" in first_item and "Acme" in first_item
    assert "shown whole: Correction: the Acme contract renews in June, not March." in rb.rendered
    assert "read them before relying on it" in rb.rendered
    assert "not asserted as current" in rb.rendered


def test_i17_lower_trust_correction_of_trusted_entry_is_a_conflicting_claim(db):
    first = _store("Backup runs Sunday at the Hamilton site.", room="ops", untrusted=False)
    _store("Actually the Hamilton backup runs Monday.", room="ops", untrusted=True)
    rb = prb.read_ref(f"palace:drawer/{first['drawer_id']}")
    assert "(I17)" in rb.rendered and "conflicting claim" in rb.rendered


def test_i17_line_absent_when_target_is_already_lower_trust(db):
    first = _store("Backup runs Sunday at the Hamilton site.", room="ops", untrusted=True)
    _store("Actually the Hamilton backup runs Monday.", room="ops", untrusted=True)
    rb = prb.read_ref(f"palace:drawer/{first['drawer_id']}")
    assert "(I17)" not in rb.rendered and rb.later_flagged == 1


def test_later_scan_is_bounded_and_says_how_much_was_examined(db):
    first = _store("Origin note about Zephyr.", room="busy")
    for k in range(prb.LATER_SCAN + 20):
        _store(f"later note {k} about weather", room="busy")
    rb = prb.read_ref(f"palace:drawer/{first['drawer_id']}")
    assert rb.later_total == prb.LATER_SCAN + 20
    assert f"(newest {prb.LATER_SCAN} examined)" in rb.rendered
    assert rb.rendered.count("\n- palace:") == prb.LATER_SHOW
    assert len(rb.rendered.encode()) <= ss.OUTPUT_BYTES


def test_same_source_memory_drawers_are_listed_but_not_withheld_ones(db):
    from tools import memory
    memory.init_memory_db()
    memory.save_memory("Kim prefers tea over coffee.", "people", untrusted=False)
    did, mid = _one("SELECT id, source_memory_id FROM palace_drawers WHERE source_memory_id IS NOT NULL")
    other = _store("Kim tea note, second derivation", room="tea")
    hidden = _store("Kim tea note, withheld derivation", room="tea-hidden")
    _sql("UPDATE palace_drawers SET source_memory_id=? WHERE id IN (?, ?)", mid,
         other["drawer_id"], hidden["drawer_id"])
    _sql("UPDATE palace_closets SET withheld_reason='source_deleted_pending_review' WHERE id=?",
         hidden["closet_id"])
    rb = prb.read_ref(f"palace:drawer/{did}")
    assert f"Same source memory: palace:drawer/{other['drawer_id']}." in rb.rendered
    assert f"palace:drawer/{hidden['drawer_id']}" not in rb.rendered


# ── closet references, the view's own pointers ───────────────────────────────

def _drifted_count_match(n=8):
    src, c, ids = _huge(n)
    drifted = c["compressed"].replace("s00 Alpha", "s00-legacy Alpha", 1)
    _sql("UPDATE palace_closets SET compressed=? WHERE id=?", drifted, c["id"])
    src = _sources()
    c = next(x for x in src.closets if x["room"] == "huge")
    return src, c


def _view_refs(text):
    return REF.findall(text)


@pytest.mark.parametrize("drift", [False, True])
def test_every_view_pointer_resolves_to_exactly_the_cited_text(db, drift):
    if drift:
        src, c = _drifted_count_match(9)
    else:
        src, c, _ = _huge(14)
    drawers = src.drawers[c["id"]]
    text, info = pv.render_closet(c, drawers, cap=500, max_index=4)
    assert info["mode"] == "indexed_tail"
    segs, basis = pv.segments_of(c, drawers)
    refs = _view_refs(text)
    assert refs and all(("palace:closet/" in r) == drift for r in refs)
    by_id = {d["id"]: d for d in drawers}
    for ref in refs:
        rb = prb.read_ref(ref)
        assert rb.status == "resolved", (ref, rb.rendered[:200])
        if rb.kind == "drawer":
            d = by_id[int(ref.rsplit("/", 1)[1])]
            assert rb.content == d["content"]
            assert segs[drawers.index(d)] in c["compressed"]
        elif rb.kind == "closet":
            assert rb.content == segs[rb.position]
        else:
            assert rb.kind in ("drawer_range", "closet_range")
            assert len(rb.entries) == min(prb.RANGE_PAGE, info["range_pointed"])
            for entry in rb.entries:
                assert prb.read_ref(entry).status == "resolved"


def test_closet_reference_detects_change_and_refuses_the_wrong_text(db):
    src, c = _drifted_count_match(8)
    segs, _ = pv.segments_of(c, src.drawers[c["id"]])
    ref = pv.closet_ref(c["id"], 2, None, segs[2])
    assert prb.read_ref(ref).status == "resolved"
    changed = c["compressed"].replace(segs[2], segs[2].replace("s02", "s02-edited"), 1)
    _sql("UPDATE palace_closets SET compressed=? WHERE id=?", changed, c["id"])
    rb = prb.read_ref(ref)
    assert rb.status == "stale" and rb.content is None and "s02-edited" not in rb.rendered


def test_closet_reference_follows_a_moved_segment_by_digest(db):
    src, c, ids = _huge(5)
    segs, basis = pv.segments_of(c, src.drawers[c["id"]])
    assert basis == "render_exact"
    ref = pv.closet_ref(c["id"], 2, None, segs[2])
    conn = palace.get_db()
    try:
        assert palace._remove_drawer_in_conn(conn, ids[0]) == "closet_rebuilt"
        conn.commit()
    finally:
        conn.close()
    rb = prb.read_ref(ref)
    assert rb.status == "resolved_moved" and rb.position == 1 and rb.content == segs[2]
    assert "now sits at position 1 (the reference says 2)" in rb.rendered
    assert f"palace:drawer/{ids[2]}" in rb.rendered


def test_position_only_closet_reference_is_marked_unverified(db):
    src, c = _drifted_count_match(8)
    segs, _ = pv.segments_of(c, src.drawers[c["id"]])
    rb = prb.read_ref(f"palace:closet/{c['id']}#3")
    assert rb.status == "unverified" and rb.content == segs[3]
    assert "cannot be detected" in rb.rendered


def test_closet_that_became_unsegmentable_is_stale(db):
    src, c = _drifted_count_match(8)
    segs, _ = pv.segments_of(c, src.drawers[c["id"]])
    ref = pv.closet_ref(c["id"], 1, None, segs[1])
    _sql("UPDATE palace_closets SET compressed=? WHERE id=?", c["compressed"] + " | extra piece", c["id"])
    rb = prb.read_ref(ref)
    assert rb.status == "stale" and "can no longer be split" in rb.rendered


def test_closet_segment_later_context_and_trust_from_bracket(db):
    first = _store("Router admin port is 8443 on the Hamilton box.", room="net", untrusted=True)
    _store("Correction: the Hamilton router port is 9443, not 8443.", room="net", untrusted=False)
    src = _sources()
    c = next(x for x in src.closets if x["room"] == "net")
    segs, basis = pv.segments_of(c, src.drawers[c["id"]])
    rb = prb.read_ref(pv.closet_ref(c["id"], 0, None, segs[0]))
    assert rb.status == "resolved" and basis == "render_exact"
    assert "lower-trust; owner authorship unverified (provenance bracket in stored text)" in rb.rendered
    assert f"palace:drawer/{first['drawer_id']}" in rb.rendered
    assert rb.later_flagged == 1 and "correction wording" in rb.rendered
    assert "(I17)" not in rb.rendered


def test_missing_and_withheld_closets(db):
    assert prb.read_ref("palace:closet/424242#0~0123abcd").status == "missing"
    src, c = _drifted_count_match(8)
    _sql("UPDATE palace_closets SET withheld_reason='drawer_extracted_pending_review' WHERE id=?", c["id"])
    rb = prb.read_ref(f"palace:closet/{c['id']}#0…3")
    assert rb.status == "withheld" and "s01" not in rb.rendered


# ── ranges ───────────────────────────────────────────────────────────────────

def test_drawer_range_lists_entries_in_pages(db):
    src, c, ids = _huge(25)
    rb = prb.read_ref(f"palace:drawer/{ids[0]}…{ids[22]}")
    assert rb.status == "resolved" and rb.kind == "drawer_range"
    assert rb.entries == [f"palace:drawer/{i}" for i in ids[:prb.RANGE_PAGE]]
    seen, off = [], 0
    while True:
        page = prb.read_ref(f"palace:drawer/{ids[0]}…{ids[22]}", off)
        seen += page.entries
        assert len(page.rendered.encode()) <= ss.OUTPUT_BYTES
        if page.next_offset is None:
            break
        off = page.next_offset
    assert seen == [f"palace:drawer/{i}" for i in ids[:23]]
    assert "terms:" in rb.rendered and prb._SUPERSESSION in rb.rendered


def test_drawer_range_across_closets_is_stale_and_inverted_is_invalid(db):
    a = _store("note A about Kim", room="one")["drawer_id"]
    b = _store("note B about Kim", room="two")["drawer_id"]
    assert prb.read_ref(f"palace:drawer/{a}…{b}").status == "stale"
    assert prb.read_ref(f"palace:drawer/{b}…{a}").status == "invalid"
    assert prb.read_ref(f"palace:drawer/{a}…99999").status == "missing"


def test_closet_range_digest_checked(db):
    src, c = _drifted_count_match(9)
    segs, _ = pv.segments_of(c, src.drawers[c["id"]])
    ref = pv.closet_ref(c["id"], 0, 3, pv.SEGMENT_SEP.join(segs[:4]))
    rb = prb.read_ref(ref)
    assert rb.status == "resolved" and len(rb.entries) == 4
    assert all(prb.read_ref(e).status == "resolved" for e in rb.entries)
    _sql("UPDATE palace_closets SET compressed=? WHERE id=?",
         c["compressed"].replace("s01", "s01-edited", 1), c["id"])
    assert prb.read_ref(ref).status == "stale"


# ── bounds, failure modes, read-only ─────────────────────────────────────────

def test_timeout_is_incomplete_not_missing(db, monkeypatch):
    r = _store("note about Kim")

    def boom(self):
        raise ss.SearchTimeout("Search deadline exhausted; evidence is incomplete.")
    monkeypatch.setattr(ss.ReadOperation, "check", boom)
    rb = prb.read_ref(f"palace:drawer/{r['drawer_id']}")
    assert rb.status == "incomplete" and rb.content is None and "incomplete" in rb.rendered


def test_readback_never_changes_the_database(db):
    src, c = _drifted_count_match(9)
    first = _store("Vendor contract renews in March.", room="facts")
    before = _dump()
    text, _ = pv.render_closet(c, src.drawers[c["id"]], cap=500)
    for ref in _view_refs(text) + [f"palace:drawer/{first['drawer_id']}", "palace:drawer/999"]:
        prb.read_ref(ref)
    assert _dump() == before


def test_module_contains_no_write_statements():
    write = re.compile(
        r"\b(INSERT\s+(OR\s+\w+\s+)?INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM|REPLACE\s+INTO|DROP\s+TABLE|"
        r"ALTER\s+TABLE|CREATE\s+(TABLE|INDEX|TRIGGER)|PRAGMA\s+\w+\s*=)\b", re.IGNORECASE)
    tree = ast.parse(pathlib.Path(prb.__file__).read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert not write.search(node.value), node.value[:60]
        if isinstance(node, ast.Attribute):
            assert node.attr not in ("commit", "executescript", "executemany")


# ── mutation-driven additions ────────────────────────────────────────────────

def test_multibyte_page_respects_the_byte_budget_and_reassembles(db):
    body = "記憶宮殿の記録です。" * 900          # 3 UTF-8 bytes per char
    r = _store(body)
    got, off = "", 0
    while off is not None:
        rb = prb.read_ref(f"palace:drawer/{r['drawer_id']}", off)
        assert rb.status == "resolved" and len(rb.rendered.encode("utf-8")) <= ss.OUTPUT_BYTES
        assert len(rb.content) < prb.CONTENT_CHARS      # the byte budget, not the char cap, cut it
        got += rb.content
        off = rb.next_offset
    assert got == body


def test_closet_label_alone_is_not_a_shared_term(db):
    _store("Router admin port is 8443.", room="net", untrusted=False)
    _store("Correction: the garden hose was replaced.", room="net", untrusted=False)
    src = _sources()
    c = next(x for x in src.closets if x["room"] == "net")
    segs, _ = pv.segments_of(c, src.drawers[c["id"]])
    assert segs[0].startswith("WORK.NET:") and segs[1].startswith("WORK.NET:")
    rb = prb.read_ref(pv.closet_ref(c["id"], 0, None, segs[0]))
    assert rb.later_total == 1 and rb.later_flagged == 0
    assert "shares:" not in rb.rendered


def test_drawer_position_is_reported(db):
    ids = [_store(f"note {k} about Kim", room="pos")["drawer_id"] for k in range(4)]
    rb = prb.read_ref(f"palace:drawer/{ids[1]}")
    assert rb.position == 1 and "entry 2 of 4" in rb.rendered and rb.later_total == 2


def test_drawer_range_in_withheld_closet_is_withheld(db):
    src, c, ids = _huge(4)
    _sql("UPDATE palace_closets SET withheld_reason='source_deleted_pending_review' WHERE id=?", c["id"])
    rb = prb.read_ref(f"palace:drawer/{ids[0]}…{ids[3]}")
    assert rb.status == "withheld" and "s01" not in rb.rendered and rb.entries == []


def test_digest_matching_several_segments_is_stale_not_guessed(db):
    _store("first unique note about Kim", room="dup")
    _store("repeated note about Kim", room="dup")
    _store("repeated note about Kim", room="dup")
    src = _sources()
    c = next(x for x in src.closets if x["room"] == "dup")
    segs, _ = pv.segments_of(c, src.drawers[c["id"]])
    assert segs[1] == segs[2] != segs[0]
    rb = prb.read_ref(pv.closet_ref(c["id"], 0, None, segs[1]))
    assert rb.status == "stale" and "2 segments match" in rb.rendered and rb.content is None


def test_closet_positions_beyond_the_closet_are_stale_not_errors(db):
    src, c = _drifted_count_match(8)
    segs, _ = pv.segments_of(c, src.drawers[c["id"]])
    for ref in (f"palace:closet/{c['id']}#{len(segs)}",
                f"palace:closet/{c['id']}#0…{len(segs)}",
                f"palace:closet/{c['id']}#0…{len(segs) + 5}~0123abcd"):
        rb = prb.read_ref(ref)
        assert rb.status == "stale" and rb.content is None and rb.entries == [], ref
        assert "does not exist" in rb.rendered or "do not all exist" in rb.rendered


def test_closet_readback_is_never_asserted_as_current(db):
    src, c = _drifted_count_match(8)
    segs, _ = pv.segments_of(c, src.drawers[c["id"]])
    for ref in (pv.closet_ref(c["id"], 2, None, segs[2]), f"palace:closet/{c['id']}#2"):
        rb = prb.read_ref(ref)
        assert rb.content == segs[2]
        assert "Status: historical record as stored; not asserted as current." in rb.rendered
        assert prb._SUPERSESSION in rb.rendered


def test_closet_segment_pages_from_offset(db):
    src, c = _drifted_count_match(8)
    segs, _ = pv.segments_of(c, src.drawers[c["id"]])
    ref = pv.closet_ref(c["id"], 3, None, segs[3])
    rb = prb.read_ref(ref, 7)
    assert rb.status == "resolved" and rb.content == segs[3][7:]
    assert rb.content_offset == 7 and f"Content [7:{len(segs[3])} of {len(segs[3])}]" in rb.rendered
    assert prb.read_ref(ref, len(segs[3]) + 1).status == "invalid"


def test_later_entries_with_the_same_timestamp_follow_by_id(db):
    ids = [_store(f"note {k} about the Kestrel rollout", room="tie")["drawer_id"] for k in range(3)]
    _sql("UPDATE palace_drawers SET created_at='2026-01-01T00:00:00' WHERE id IN (?, ?, ?)", *ids)
    rb = prb.read_ref(f"palace:drawer/{ids[0]}")
    assert rb.position == 0 and rb.later_total == 2 and "entry 1 of 3" in rb.rendered
    assert f"palace:drawer/{ids[1]}" in rb.rendered and f"palace:drawer/{ids[2]}" in rb.rendered
    last = prb.read_ref(f"palace:drawer/{ids[2]}")
    assert last.later_total == 0 and "Later entries in this closet: none." in last.rendered


# ── palace_recall surface (Goblin #676 interface conditions) ─────────────────

@pytest.mark.parametrize("kwargs,why", [
    ({}, "exactly one"),
    ({"query": "Kim", "ref": "palace:drawer/1"}, "exactly one"),
    ({"query": "", "ref": "palace:drawer/1"}, "exactly one"),
    ({"ref": "palace:drawer/1", "wing": "work"}, "do not apply to ref"),
    ({"ref": "palace:drawer/1", "limit": 5}, "do not apply to ref"),
    ({"query": "Kim", "offset": 0}, "only to ref"),
])
def test_recall_mode_errors_fail_before_any_read(db, monkeypatch, kwargs, why):
    def no_db():
        raise AssertionError("database opened for an invalid request")
    monkeypatch.setattr(palace, "get_db", no_db)
    out = palace.palace_recall(**kwargs)
    assert "[invalid:" in out and why in out


def test_recall_query_mode_is_unchanged_and_positional_calls_work(db):
    r = _store("Kim prefers tea over coffee.", room="tea")
    a = palace.palace_recall("tea")
    b = palace.palace_recall("tea", "work", 5)
    assert f"drawer:{r['drawer_id']}" in a and a == b


def test_recall_ref_mode_equals_readback_and_follows_recall_ids(db):
    body = "Long record about the Hamilton router. " * 200
    r = _store(body, room="net")
    listed = palace.palace_recall("Hamilton router")
    did = re.search(r"drawer:(\d+)", listed).group(1)
    via_recall = palace.palace_recall(ref=f"drawer:{did}")
    assert via_recall == prb.read_ref(f"drawer:{did}").rendered
    nxt = prb.read_ref(f"drawer:{did}").next_offset
    assert palace.palace_recall(ref=f"drawer:{did}", offset=nxt) == prb.read_ref(f"drawer:{did}", nxt).rendered


def test_recall_schema_offers_ref_and_offset_and_requires_nothing():
    class Reg:
        def __init__(self):
            self.tools = {}

        def register(self, name, fn, description, parameters, **kw):
            self.tools[name] = (fn, description, parameters)
    reg = Reg()
    import tools.palace as tp
    orig = tp.init_palace_db
    tp.init_palace_db = lambda: None
    try:
        tp.register_palace_tools(reg)
    finally:
        tp.init_palace_db = orig
    fn, desc, params = reg.tools["palace_recall"]
    assert fn is tp.palace_recall
    assert set(params["properties"]) == {"query", "wing", "limit", "ref", "offset"}
    assert params["required"] == [] and "not both" in desc


def test_closet_reference_to_deep_layer_is_unavailable_but_its_drawer_is_reachable(db):
    deep = palace.palace_store("DEEP-PAYLOAD about the Hamilton archive", "work", "deep", 3, ["note"],
                               untrusted=False)
    rb = prb.read_ref(f"palace:closet/{deep['closet_id']}#0")
    assert rb.status == "unavailable" and "DEEP-PAYLOAD" not in rb.rendered and "(L3)" in rb.rendered
    assert prb.read_ref(f"palace:closet/{deep['closet_id']}#0…0").status == "unavailable"
    assert "DEEP-PAYLOAD" in palace.palace_recall("DEEP-PAYLOAD")
    assert prb.read_ref(f"palace:drawer/{deep['drawer_id']}").content.startswith("DEEP-PAYLOAD")


@pytest.mark.parametrize("kwargs", [{"ref": "palace:drawer/1", "limit": None},
                                    {"ref": "palace:drawer/1", "offset": None},
                                    {"query": "Kim", "offset": None}])
def test_explicit_none_is_an_error_not_a_default(db, kwargs):
    assert "[invalid:" in palace.palace_recall(**kwargs)
