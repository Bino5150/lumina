"""PALACE-REFORGE-01 D8 -- exact, bounded readback of Palace references.

Resolves the references that the derived resident view (tools.palace_view)
and palace_recall print, against the authoritative Palace tables, and returns
the stored text verbatim in bounded pages with its recorded provenance. One
SELECT-only read transaction per call (core.search_safety.read_operation),
rolled back on exit: nothing here writes, repairs, re-renders or re-links.

Reference forms
  palace:drawer/<id>                 one drawer; drawer:<id> (palace_recall's
                                     own form) is accepted too
  palace:drawer/<a>…<b>              drawers a..b of a's current closet
  palace:closet/<id>#<i>~<h8>        segment i of a closet, digest-checked
  palace:closet/<id>#<i>…<j>~<h8>    segments i..j, digest of the joined span
"..." is accepted for "…". A closet reference without ~<h8> resolves by
position only and says that a change cannot be detected.

Every outcome is stated, never guessed:
  resolved        the cited record, verbatim
  resolved_moved  the cited closet segment now sits at another position
                  (found by its digest); that segment is returned
  unverified      a position-only closet reference, returned with a warning
  withheld        the record is withheld pending owner review; no content
  unavailable     the record's closet parent is missing (excluded exactly as
                  palace_recall excludes it), or a closet reference names a
                  deep-layer (L3) closet; no content
  missing         no such record; nothing is inferred about what it said
  stale           the cited text is no longer where, or what, the reference
                  says; it is not returned
  invalid         the reference or offset is malformed
  incomplete      the read hit its time budget; no conclusion is drawn
  error           the database could not be read; no conclusion is drawn

Visibility is never wider than palace_recall's: a drawer reference reaches
exactly the drawers a search can (not withheld, closet parent present), and a
closet reference reaches only closets eligible for resident context
(layers 0-2, not withheld), i.e. text the Memory Palace view itself may show.
Current state is checked at read time on every call. The ~<h8> digest is a
bounded stale-pointer hint: it can refuse text that changed, but it is never
authority, never a freshness proof, and never a substitute for those checks.

A readback is a historical record, never a statement of current fact. The
Palace has no correction primitive yet (R1 addendum A2), so no entry
supersedes another by authority; readback instead reports the LATER entries
of the same closet, flags the ones with explicit correction wording (text,
not authority) and shared exact terms, applies I17 (a lower-trust entry
cannot supersede one of higher or unknown trust), and lists other drawers
derived from the same source memory. Output is bounded by
core.search_safety.OUTPUT_BYTES; long records page by character offset,
ranges page by entry.
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field

from core import search_safety as ss
from tools import palace_view as pv

CONTENT_CHARS = 3000      # verbatim characters per page (byte budget may cut it)
RANGE_PAGE = 10           # entries listed per range page
LATER_SCAN = 64           # newest later entries examined per readback
LATER_SCAN_CHARS = 1500   # prefix of each later entry examined for terms/wording
LATER_SHOW = 3            # later entries listed
LATER_WHOLE_CHARS = 280   # a listed later entry this short is shown whole
SHARED_TERMS_SHOWN = 4
LINEAGE_SHOWN = 5
TERMS_SHOWN = 8

# Explicit correction wording. A flag on text, never authority (A2): free-text
# "correction" cannot supersede anything until an owner-confirmed correction
# record exists.
_CORRECTION = re.compile(
    r"(?<![\w'])(no longer|correction|corrected|correcting|actually|update[ds]?|"
    r"wrong|mistaken|retract\w*|supersed\w*|replac\w*|instead|rather than|"
    r"not anymore|any more|anymore)(?![\w'])", re.IGNORECASE)

_ELLIPSIS = r"(?:…|\.\.\.)"
_ID = r"(\d{1,19})"
_DRAWER = re.compile(rf"^(?:palace:drawer/|drawer:){_ID}(?:{_ELLIPSIS}{_ID})?$")
_CLOSET = re.compile(rf"^palace:closet/{_ID}#(\d{{1,9}})(?:{_ELLIPSIS}(\d{{1,9}}))?(?:~([0-9a-f]{{8}}))?$")

STATUSES = ("resolved", "resolved_moved", "unverified", "withheld", "unavailable",
            "missing", "stale", "invalid", "incomplete", "error")


@dataclass
class Readback:
    ref: str
    status: str
    rendered: str = ""
    kind: str = ""                 # drawer | drawer_range | closet | closet_range
    content: str | None = None     # the verbatim page shown (single entries)
    content_offset: int = 0
    content_total: int | None = None
    next_offset: int | None = None
    position: int | None = None    # resolved closet segment position
    entries: list = field(default_factory=list)   # range page: resolved refs
    later_total: int = 0
    later_flagged: int = 0


class _Stale(Exception):
    pass


# ── parsing ──────────────────────────────────────────────────────────────────

def parse_ref(ref):
    """Return (kind, a, b, i, j, digest) or raise SearchInputError."""
    ref = ss.validate_text(ref, "ref")
    m = _DRAWER.match(ref)
    if m:
        a = ss.identifier(int(m.group(1)), "drawer id")
        if m.group(2) is None:
            return "drawer", a, None, None, None, None
        b = ss.identifier(int(m.group(2)), "drawer id")
        return "drawer_range", a, b, None, None, None
    m = _CLOSET.match(ref)
    if m:
        cid = ss.identifier(int(m.group(1)), "closet id")
        i = int(m.group(2))
        j = int(m.group(3)) if m.group(3) is not None else None
        if j is not None and j < i:
            raise ss.SearchInputError("ref range must run from lower to higher position.")
        kind = "closet" if j is None else "closet_range"
        return kind, cid, None, i, j, m.group(4)
    raise ss.SearchInputError(
        "ref must be palace:drawer/<id>, drawer:<id>, palace:drawer/<a>…<b>, "
        "palace:closet/<id>#<i>~<h8> or palace:closet/<id>#<i>…<j>~<h8>.")


# ── shared rendering helpers ─────────────────────────────────────────────────

def _origin(value):
    from tools.palace import SYNTHESIZED_ORIGINS
    return value if value in SYNTHESIZED_ORIGINS else "unknown"


def _trust(lower):
    return ("lower-trust" if lower else "authorship unknown") + "; owner authorship unverified"


def _cut_bytes(text, budget):
    """Longest prefix of text whose UTF-8 encoding fits budget bytes."""
    if budget <= 0:
        return ""
    raw = text.encode("utf-8", "surrogatepass")
    if len(raw) <= budget:
        return text
    return raw[:budget].decode("utf-8", "ignore")


def _fit(head_lines, content, offset, total, cont_ref, tail_lines=()):
    """Assemble a page: head, content page, footer; never over OUTPUT_BYTES."""
    head = "\n".join(head_lines)
    tail = "\n".join(tail_lines)
    reserve = len((head + "\n").encode()) + (len((tail + "\n").encode()) if tail else 0)
    footer_room = ss.FOOTER_BYTES
    label_room = 96
    budget = ss.OUTPUT_BYTES - reserve - footer_room - label_room
    if budget < 0:
        raise ValueError("readback header exceeds its budget")
    shown = _cut_bytes(content, budget)
    end = offset + len(shown)
    more = end < total
    label = f"Content [{offset}:{end} of {total}{'; continues' if more else ''}]:"
    parts = [head, label, shown]
    nxt = None
    if more:
        nxt = end
        parts.append(f"[Continue: palace_recall(ref={ss.meta(cont_ref)}, offset={end}).]")
    if tail:
        parts.append(tail)
    out = "\n".join(parts)
    if len(out.encode("utf-8", "surrogatepass")) > ss.OUTPUT_BYTES:
        raise ValueError("readback response exceeds its budget")
    return out, shown, nxt


def _target_terms(text, exclude=frozenset()):
    return {t.casefold() for _, t in pv._terms_in(text)} - exclude


def _label_terms(label):
    """A closet segment starts with its AAAK label (e.g. WORK.NET:); it is
    shared by every segment of the closet, so it is never evidence."""
    return frozenset(t.casefold() for _, t in pv._terms_in(label))


def _later_lines(target_text, target_lower, later, later_total, examined, exclude=frozenset()):
    """later: list of dicts {ref, when, chars, text, lower} newest first.
    Returns (lines, flagged_count)."""
    if later_total == 0:
        return ["Later entries in this closet: none."], 0
    terms = _target_terms(target_text, exclude)
    scored = []
    for rank, e in enumerate(later):
        shared, seen = [], set()
        for _, t in pv._terms_in(e.get("body", e["text"])):
            k = t.casefold()
            if k in terms and k not in seen:
                seen.add(k)
                shared.append(t)
        corr = bool(_CORRECTION.search(e.get("body", e["text"])))
        scored.append((0 if corr and shared else 1 if shared else 2 if corr else 3, rank, e, shared, corr))
    flagged = sum(1 for s in scored if s[0] == 0)
    lines = [f"Later entries in this closet: {later_total} (newest {examined} examined); "
             f"{flagged} contain correction wording and share exact terms with this entry"
             + ("; read them before relying on it:" if flagged else ".")]
    i17 = False
    for pri, _, e, shared, corr in sorted(scored, key=lambda s: (s[0], s[1]))[:LATER_SHOW]:
        flags = [f"{e['chars']} chars"]
        if corr:
            flags.append("correction wording")
        if e["lower"]:
            flags.append("lower-trust")
            if corr and not target_lower:
                i17 = True
        if shared:
            flags.append("shares: " + ", ".join(shared[:SHARED_TERMS_SHOWN]))
        when = f" · time={ss.meta(e['when'])}" if e.get("when") else ""
        lines.append(f"- {e['ref']}{when} · " + " · ".join(flags))
        if e["chars"] <= LATER_WHOLE_CHARS and e["full"]:
            lines.append("  shown whole: " + e["text"])
    if i17:
        lines.append("A lower-trust entry cannot supersede an entry of higher or unknown trust (I17): "
                     "treat its wording as a conflicting claim, not a correction.")
    return lines, flagged


_SUPERSESSION = ("Supersession: no correction record exists (the Palace has no correction "
                 "primitive yet), so nothing supersedes this entry by authority; correction "
                 "wording in any entry is text, not authority.")


# ── resolution ───────────────────────────────────────────────────────────────

_DRAWER_SQL = """
SELECT d.id, d.closet_id, length(d.content) AS total,
       substr(d.content, ?, ?) AS content, d.untrusted,
       substr(d.origin,1,129) AS origin, substr(d.created_at,1,129) AS created_at,
       d.created_at AS created_raw,
       d.source_memory_id, substr(r.name,1,129) AS room, substr(w.name,1,129) AS wing,
       c.id AS cid, c.layer, c.withheld_reason
FROM palace_drawers d
JOIN palace_rooms r ON d.room_id = r.id JOIN palace_wings w ON r.wing_id = w.id
LEFT JOIN palace_closets c ON c.id = d.closet_id
WHERE d.id = ?"""

_CLOSET_SQL = """
SELECT c.id, c.layer, c.compressed, c.withheld_reason, c.ever_had_untrusted_merge,
       substr(c.created_at,1,129) AS created_at, substr(c.updated_at,1,129) AS updated_at,
       r.name AS room, w.name AS wing
FROM palace_closets c
JOIN palace_rooms r ON c.room_id = r.id JOIN palace_wings w ON r.wing_id = w.id
WHERE c.id = ?"""

_CLOSET_DRAWERS_SQL = ("SELECT id, content, untrusted, substr(created_at,1,129) AS created_at "
                       "FROM palace_drawers WHERE closet_id = ? ORDER BY created_at, id")


def _withheld(rb, what, reason):
    rb.status = "withheld"
    rb.rendered = (f"Palace readback {rb.ref} -- withheld\n"
                   f"{what} sits in a closet withheld pending owner review "
                   f"(reason={ss.meta(reason)}). Its content is not available here.")
    return rb


def _missing(rb, what):
    rb.status = "missing"
    rb.rendered = (f"Palace readback {rb.ref} -- missing\n"
                   f"No {what} exists: it was deleted, or the reference is wrong. Nothing is "
                   "returned, and nothing is inferred about what it said.")
    return rb


def _stale(rb, why):
    rb.status = "stale"
    rb.rendered = (f"Palace readback {rb.ref} -- stale\n{why} The cited text is not returned; "
                   "take a current reference from the present Memory Palace view or palace_recall.")
    return rb


def _read_drawer(op, rb, did, offset):
    row = op.rows(_DRAWER_SQL, (offset + 1, CONTENT_CHARS, did))
    if not row:
        return _missing(rb, f"drawer {did}")
    d = ss.source_row(row[0], {"origin": 128, "created_at": 128, "room": 128, "wing": 128})
    if d["closet_id"] is not None and d["cid"] is None:
        rb.status = "unavailable"
        rb.rendered = (f"Palace readback {rb.ref} -- unavailable\nDrawer {did} points at a closet that "
                       "no longer exists (pending integrity review); it is excluded exactly as "
                       "palace_recall excludes it. Its content is not available here.")
        return rb
    if d["withheld_reason"] is not None:
        return _withheld(rb, f"Drawer {did}", d["withheld_reason"])
    total = d["total"] or 0
    if offset > total:
        raise ss.SearchInputError(f"offset {offset} is beyond the record's {total} characters.")
    lower = bool(d["untrusted"])
    where = f"drawer {did}"
    later, later_total, examined, position = [], 0, 0, None
    if d["cid"] is not None:
        pos = op.rows("SELECT COUNT(*) AS n FROM palace_drawers WHERE closet_id=? AND "
                      "(created_at < ? OR (created_at = ? AND id <= ?))",
                      (d["cid"], d["created_raw"], d["created_raw"], did))[0]["n"]
        n_all = op.rows("SELECT COUNT(*) AS n FROM palace_drawers WHERE closet_id=?", (d["cid"],))[0]["n"]
        position = pos - 1
        later_total = n_all - pos
        where += f" in closet {d['cid']} (L{d['layer']}), entry {pos} of {n_all}"
        if later_total:
            rows = op.rows(
                "SELECT id, substr(content,1,?) AS text, length(content) AS chars, untrusted, "
                "substr(created_at,1,129) AS created_at FROM palace_drawers WHERE closet_id=? AND "
                "(created_at > ? OR (created_at = ? AND id > ?)) ORDER BY created_at DESC, id DESC LIMIT ?",
                (LATER_SCAN_CHARS, d["cid"], d["created_raw"], d["created_raw"], did, LATER_SCAN))
            examined = len(rows)
            later = [{"ref": f"palace:drawer/{r['id']}", "when": (r["created_at"] or "")[:128],
                      "chars": r["chars"], "text": r["text"] or "", "lower": bool(r["untrusted"]),
                      "full": (r["chars"] or 0) <= LATER_SCAN_CHARS} for r in rows]
    else:
        where += " (not in a closet)"
    head = [f"Palace readback {rb.ref} -- resolved",
            f"Source: wing={ss.meta(d['wing'])}, room={ss.meta(d['room'])}; {where}; "
            f"time={ss.meta(d['created_at'])}; recorded_origin={_origin(d['origin'])}; {_trust(lower)}.",
            f"Status: historical record as stored at time={ss.meta(d['created_at'])}; "
            "not asserted as current.",
            _SUPERSESSION]
    if d["cid"] is not None:
        target_prefix = op.rows("SELECT substr(content,1,?) AS t FROM palace_drawers WHERE id=?",
                                (LATER_SCAN_CHARS, did))[0]["t"] or ""
        lines, flagged = _later_lines(target_prefix, lower, later, later_total, examined)
        head += lines
        rb.later_total, rb.later_flagged = later_total, flagged
    if d["source_memory_id"] is not None:
        sib = op.rows(
            "SELECT d.id, d.closet_id FROM palace_drawers d LEFT JOIN palace_closets c ON c.id=d.closet_id "
            "WHERE d.source_memory_id=? AND d.id<>? AND (d.closet_id IS NULL OR "
            "(c.id IS NOT NULL AND c.withheld_reason IS NULL)) ORDER BY d.id LIMIT ?",
            (d["source_memory_id"], did, LINEAGE_SHOWN + 1))
        if sib:
            shown = ", ".join(f"palace:drawer/{s['id']}" for s in sib[:LINEAGE_SHOWN])
            more = " (and more)" if len(sib) > LINEAGE_SHOWN else ""
            head.append(f"Same source memory: {shown}{more}.")
    if any(d.get(k + "_truncated") for k in ("origin", "created_at", "room", "wing")):
        head.append("[Some source metadata is truncated.]")
    rb.kind, rb.status, rb.position = "drawer", "resolved", position
    rb.rendered, rb.content, nxt = _fit(head, d["content"] or "", offset, total, rb.ref)
    rb.content_offset, rb.content_total, rb.next_offset = offset, total, nxt
    return rb


def _load_closet(op, cid):
    row = op.rows(_CLOSET_SQL, (cid,))
    if not row:
        return None, None
    closet = dict(row[0])
    drawers = [dict(r) for r in op.rows(_CLOSET_DRAWERS_SQL, (cid,))]
    return closet, drawers


def _closet_segments(closet, drawers):
    segs, basis = pv.segments_of(closet, drawers)
    return segs, basis


def _deep(rb, cid):
    rb.status = "unavailable"
    rb.rendered = (f"Palace readback {rb.ref} -- unavailable\nCloset {cid} is in the deep layer (L3), "
                   "which is never resident; its records are reached through their drawers "
                   "(palace_recall query, or palace:drawer/<id>). No content is returned.")
    return rb


def _read_closet(op, rb, cid, i, digest, offset):
    closet, drawers = _load_closet(op, cid)
    if closet is None:
        return _missing(rb, f"closet {cid}")
    if closet["withheld_reason"] is not None:
        return _withheld(rb, f"Closet {cid}", closet["withheld_reason"])
    if closet["layer"] not in pv.RESIDENT_LAYERS:
        return _deep(rb, cid)
    segs, basis = _closet_segments(closet, drawers)
    if segs is None:
        return _stale(rb, f"Closet {cid} can no longer be split into segments ({basis}).")
    note = None
    if digest is None:
        if i >= len(segs):
            return _stale(rb, f"Closet {cid} has {len(segs)} segments; position {i} does not exist.")
        rb.status, pos = "unverified", i
        note = ("Position-only reference: it carries no digest, so a change since it was "
                "issued cannot be detected.")
    elif i < len(segs) and pv.segment_digest(segs[i]) == digest:
        rb.status, pos = "resolved", i
    else:
        hits = [k for k, s in enumerate(segs) if pv.segment_digest(s) == digest]
        if len(hits) != 1:
            why = ("no segment matches its digest" if not hits
                   else f"{len(hits)} segments match its digest")
            return _stale(rb, f"Closet {cid} has changed since this reference was issued: {why}.")
        rb.status, pos = "resolved_moved", hits[0]
        note = f"The cited segment now sits at position {pos} (the reference says {i})."
    label = f"{closet['wing']}.{closet['room']}"
    seg = segs[pos]
    bracket = pv._bracket_prefix(seg, label)
    lower = bool(bracket)
    if basis == "render_exact":
        when = drawers[pos]["created_at"]
        src = (f"segment {pos} of {len(segs)} in closet {cid} (L{closet['layer']}); the stored "
               f"rendering of palace:drawer/{drawers[pos]['id']} (read that reference for the "
               f"original); time={ss.meta(when)}")
    else:
        when = None
        src = (f"segment {pos} of {len(segs)} in closet {cid} (L{closet['layer']}), split basis "
               f"{basis}; legacy closet text, the only stored form of this segment; closet "
               f"time={ss.meta(closet['created_at'])}…{ss.meta(closet['updated_at'])}")
    head = [f"Palace readback {rb.ref} -- {rb.status}",
            f"Source: wing={ss.meta(closet['wing'][:128])}, room={ss.meta(closet['room'][:128])}; {src}; "
            f"{_trust(lower)}{' (provenance bracket in stored text)' if lower else ''}."]
    if note:
        head.append(note)
    head += ["Status: historical record as stored; not asserted as current.", _SUPERSESSION]
    later = []
    for k in range(len(segs) - 1, pos, -1):
        if len(later) >= LATER_SCAN:
            break
        if basis == "render_exact":
            r = f"palace:drawer/{drawers[k]['id']}"
            w = drawers[k]["created_at"]
        else:
            r, w = pv.closet_ref(cid, k, None, segs[k]), None
        br = pv._bracket_prefix(segs[k], label)
        later.append({"ref": r, "when": w, "chars": len(segs[k]), "text": segs[k][:LATER_SCAN_CHARS],
                      "body": segs[k][len(br):][:LATER_SCAN_CHARS], "lower": bool(br), "full": True})
    later_total = len(segs) - 1 - pos
    lines, flagged = _later_lines(seg[len(bracket):], lower, later, later_total, len(later),
                                  _label_terms(label))
    head += lines
    rb.kind, rb.position = "closet", pos
    rb.later_total, rb.later_flagged = later_total, flagged
    if offset > len(seg):
        raise ss.SearchInputError(f"offset {offset} is beyond the segment's {len(seg)} characters.")
    page = seg[offset:offset + CONTENT_CHARS]
    rb.rendered, rb.content, nxt = _fit(head, page, offset, len(seg), rb.ref)
    rb.content_offset, rb.content_total, rb.next_offset = offset, len(seg), nxt
    return rb


def _range_page(rb, header, refs, flags_of, offset):
    """refs: every reference of the range, in order; flags_of(n) describes
    entry n. Only the requested page is described (bounded work)."""
    if offset > len(refs):
        raise ss.SearchInputError(f"offset {offset} is beyond the range's {len(refs)} entries.")
    page = [(refs[n], flags_of(n)) for n in range(offset, min(len(refs), offset + RANGE_PAGE))]
    lines = list(header) + [f"Entries [{offset}:{offset + len(page)} of {len(refs)}] "
                            "(each is a historical record; read one by its reference):"]
    for ref, flags in page:
        lines.append(f"- {ref} · " + " · ".join(flags))
    nxt = offset + len(page) if offset + len(page) < len(refs) else None
    if nxt is not None:
        lines.append(f"[Continue: palace_recall(ref={ss.meta(rb.ref)}, offset={nxt}).]")
    out = "\n".join(lines)
    if len(out.encode("utf-8", "surrogatepass")) > ss.OUTPUT_BYTES:
        raise ValueError("readback range page exceeds its budget")
    rb.rendered, rb.next_offset = out, nxt
    rb.entries = [r for r, _ in page]
    return rb


def _entry_flags(text, lower, bodies, k, label, when=None, cache=None):
    flags = []
    if when:
        flags.append(f"time={ss.meta(when)}")
    flags.append(f"{len(text)} chars")
    if _CORRECTION.search(text):
        flags.append("correction wording")
    if lower:
        flags.append("lower-trust")
    ts = pv.key_terms(bodies, [k], TERMS_SHOWN, label, cache)
    if ts:
        flags.append("terms: " + ", ".join(ts))
    return flags


def _read_drawer_range(op, rb, a, b, offset):
    if b < a:
        raise ss.SearchInputError("ref range must run from lower to higher drawer id.")
    ends = op.rows("SELECT id, closet_id FROM palace_drawers WHERE id IN (?, ?)", (a, b))
    found = {r["id"]: r["closet_id"] for r in ends}
    if a not in found or b not in found:
        gone = [str(x) for x in (a, b) if x not in found]
        return _missing(rb, "drawer " + " or ".join(gone))
    if found[a] is None or found[a] != found[b]:
        return _stale(rb, f"Drawers {a} and {b} no longer share one closet.")
    cid = found[a]
    closet, drawers = _load_closet(op, cid)
    if closet is None:
        rb.status = "unavailable"
        rb.rendered = (f"Palace readback {rb.ref} -- unavailable\nThe closet of drawers {a}…{b} no "
                       "longer exists (pending integrity review). Nothing is returned.")
        return rb
    if closet["withheld_reason"] is not None:
        return _withheld(rb, f"The closet of drawers {a}…{b}", closet["withheld_reason"])
    ids = [d["id"] for d in drawers]
    ia, ib = ids.index(a), ids.index(b)
    if ib < ia:
        return _stale(rb, f"Drawer {b} no longer follows drawer {a} in their closet.")
    label = f"{closet['wing']}.{closet['room']}"
    bodies = [d["content"] for d in drawers]
    cache = {}
    span = drawers[ia:ib + 1]
    refs = [f"palace:drawer/{d['id']}" for d in span]

    def flags_of(n):
        d = span[n]
        return _entry_flags(d["content"], bool(d["untrusted"]), bodies, ia + n, label, d["created_at"], cache)
    header = [f"Palace readback {rb.ref} -- resolved",
              f"Source: wing={ss.meta(closet['wing'][:128])}, room={ss.meta(closet['room'][:128])}; "
              f"drawers {a}…{b}: entries {ia + 1}–{ib + 1} of {len(ids)} in closet {cid} (L{closet['layer']}).",
              _SUPERSESSION]
    rb.kind, rb.status = "drawer_range", "resolved"
    return _range_page(rb, header, refs, flags_of, offset)


def _read_closet_range(op, rb, cid, i, j, digest, offset):
    closet, drawers = _load_closet(op, cid)
    if closet is None:
        return _missing(rb, f"closet {cid}")
    if closet["withheld_reason"] is not None:
        return _withheld(rb, f"Closet {cid}", closet["withheld_reason"])
    if closet["layer"] not in pv.RESIDENT_LAYERS:
        return _deep(rb, cid)
    segs, basis = _closet_segments(closet, drawers)
    if segs is None:
        return _stale(rb, f"Closet {cid} can no longer be split into segments ({basis}).")
    if j >= len(segs):
        return _stale(rb, f"Closet {cid} has {len(segs)} segments; positions {i}…{j} do not all exist.")
    span = pv.SEGMENT_SEP.join(segs[i:j + 1])
    note = None
    if digest is None:
        rb.status = "unverified"
        note = ("Position-only reference: it carries no digest, so a change since it was "
                "issued cannot be detected.")
    elif pv.segment_digest(span) != digest:
        return _stale(rb, f"Closet {cid} has changed since this reference was issued: segments "
                          f"{i}…{j} no longer match its digest.")
    else:
        rb.status = "resolved"
    label = f"{closet['wing']}.{closet['room']}"
    brackets = [pv._bracket_prefix(s, label) for s in segs]
    bodies = [s[len(br):] for s, br in zip(segs, brackets)]
    exact = basis == "render_exact"
    cache = {}
    refs = [f"palace:drawer/{drawers[k]['id']}" if exact else pv.closet_ref(cid, k, None, segs[k])
            for k in range(i, j + 1)]

    def flags_of(n):
        k = i + n
        when = drawers[k]["created_at"] if exact else None
        return _entry_flags(segs[k], bool(brackets[k]), bodies, k, label, when, cache)
    header = [f"Palace readback {rb.ref} -- {rb.status}",
              f"Source: wing={ss.meta(closet['wing'][:128])}, room={ss.meta(closet['room'][:128])}; "
              f"segments {i}…{j} of {len(segs)} in closet {cid} (L{closet['layer']}), split basis {basis}."]
    if note:
        header.append(note)
    header.append(_SUPERSESSION)
    rb.kind = "closet_range"
    return _range_page(rb, header, refs, flags_of, offset)


def read_ref(ref, offset=0, *, opener=None) -> Readback:
    """Resolve one reference. Never raises for bad input or a busy database:
    the outcome is in .status and .rendered."""
    rb = Readback(ref=ref if isinstance(ref, str) else repr(ref), status="invalid")
    try:
        kind, a, b, i, j, digest = parse_ref(ref)
        rb.ref = ss.validate_text(ref, "ref")
        offset = ss.identifier(offset, "offset", zero=True)
        if opener is None:
            from tools.palace import get_db as opener
        with ss.read_operation(opener) as op:
            if kind == "drawer":
                _read_drawer(op, rb, a, offset)
            elif kind == "drawer_range":
                _read_drawer_range(op, rb, a, b, offset)
            elif kind == "closet":
                _read_closet(op, rb, a, i, digest, offset)
            else:
                _read_closet_range(op, rb, a, i, j, digest, offset)
            op.check()
        return rb
    except (ss.SearchInputError, ss.SearchTimeout, sqlite3.Error, UnicodeError) as exc:
        failed = ss.failed_result(exc)
        rb.status = ("invalid" if isinstance(exc, ss.SearchInputError)
                     else "incomplete" if isinstance(exc, ss.SearchTimeout) else "error")
        rb.rendered, rb.content, rb.next_offset = failed.rendered, None, None
        return rb


def palace_readback(ref, offset=0) -> str:
    return read_ref(ref, offset).rendered
