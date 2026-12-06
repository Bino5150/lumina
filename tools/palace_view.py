"""PALACE-REFORGE-01 P2-A -- derived resident view of the Memory Palace.

A *derived*, discardable, rebuildable representation of what
`tools.palace.build_context_block()` injects. Authoritative records
(closets, drawers, halls) are only ever READ here; nothing in this module
writes to the database. Implements the Palace side of the frozen shared
manifest `context.assembly.v1.0.0` (sha256 34c6d8eb...). Wired in P2-B:
tools.palace.build_resident_block() renders it for the owner's system
prompt (core/context.py), with the legacy block as switch-off and fallback.

Representation rules (deterministic; no model call, no paraphrase):

* Selection is IDENTICAL to legacy build_context_block(): same layers,
  same withheld exclusion, same pin handling, same decay order, same
  inject_limit (75 in production) and the same max_tokens accounting on
  each closet's stored token_est. The view never adds or drops a source.
* Protected sources render byte-for-byte: every L0/L1 closet, every pinned
  (active-session) closet, every hall, and every L2 closet whose stored
  text is <= CLOSET_CAP_CHARS.
* An oversized L2 closet renders as: a one-line header, then its NEWEST
  segments verbatim (up to the cap), then a bounded index of older
  segments (exact sentence-complete leads or pointer-only), then one range
  pointer for anything beyond the index. Every character shown is an exact
  substring of stored text, in original order; nothing is reworded.
* I20 legacy-text preservation: text always comes from the stored closet
  (never re-rendered from drawers). A closet is split into segments only
  when that is unambiguous: stored text == render_closet_text(drawers)
  (segments = per-drawer renders), or the " | " split count equals the
  drawer count. Otherwise the closet renders verbatim whole.
* Provenance: a lead of a framed (lower-trust) segment always carries the
  segment's full provenance bracket line. A segment whose omitted text
  holds correction/negation/scope/uncertainty markers gets NO lead
  (pointer only) -- a truncated excerpt must never present a claim that
  the omitted text qualifies or corrects -- and neither does any OLDER
  index entry of that closet (qualifier shadow: hidden newer text may
  supersede older claims). This lexical guard covers explicit markers
  only (see A1 limits in the R1 addendum).
* Associative breadth: every older segment that is not shown in full keeps
  a bounded recall cue -- up to TERMS_PER_ENTRY exact key terms per index
  entry and TERMS_PER_RANGE for the range -- chosen deterministically by
  distinctiveness within the closet, verbatim, in source order. Terms
  assert nothing (a negation cannot flip a term list), and cues from framed
  segments say "lower-trust source". Per closet the cue size is bounded by
  constants, so the whole view stays bounded by inject_limit.
* References (D8): a segment of a render-exact closet is cited by its drawer,
  palace:drawer/<id> (drawer content is immutable in source). Any other
  segment is cited by position plus a content digest,
  palace:closet/<id>#<i>~<h8>, so tools.palace_readback can tell a moved or
  changed segment from the one that was cited instead of returning the wrong
  text. Ranges carry the digest of the joined span.

Publication (R1 D18, manifest section 3): durable writes are untouched;
ResidentViewPublisher only decides when a rebuilt view is published.
Safety-class and unexplained changes publish before the next use;
ordinary inserts that the journal fully explains may wait until the next
ROOT turn. Authorization is never carried by a published view.
"""
from __future__ import annotations

import collections
import hashlib
import hmac
import math
import re
import secrets
import threading
from dataclasses import dataclass, field

BUILDER_VERSION = "palace_view.p2a.3"
REPRESENTATION_VERSION = "palace.resident.v1"
MANIFEST_VERSION = "context.assembly.v1.0.0"

CLOSET_CAP_CHARS = 6000        # verbatim budget per oversized L2 closet
INDEX_MAX_ENTRIES = 12         # older-segment index lines per closet
LEAD_MAX_CHARS = 200           # sentence-complete lead, excluding bracket
TERMS_PER_ENTRY = 8            # exact key terms per index entry
TERMS_PER_RANGE = 12           # exact key terms for the range-pointed span
TERM_MAX_CHARS = 32

SEGMENT_SEP = " | "
LAYER_LABELS = ("L0:Identity", "L1:Critical", "L2:Recent")
RESIDENT_LAYERS = frozenset({0, 1, 2})   # layers whose closets may be resident

REASONS = ("ordinary_publication", "correction", "authority", "deletion",
           "withholding", "restore", "soul_switch", "other_safety")

# Markers that make a truncated lead unsafe (explicit markers only).
_QUALIFIERS = re.compile(
    r"(?<![\w'])(no longer|not|never|no|none|nobody|nothing|neither|nor|without|"
    r"cannot|can't|don't|doesn't|didn't|won't|isn't|aren't|wasn't|weren't|"
    r"only|all|every|always|except|unless|but|however|instead|rather than|"
    r"correction|corrected|actually|update[ds]?|wrong|mistaken|retract\w*|"
    r"supersed\w*|replac\w*|might|may|maybe|possibly|perhaps|reportedly|"
    r"allegedly|unconfirmed|not confirmed|unclear|unknown|likely)(?![\w'])",
    re.IGNORECASE)
_SENTENCE_END = re.compile(r"[.!?;](?=\s)|\n")
_TERM = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@/+'-]*")
_STOP = frozenset("""about above after again against also among and another because before being
below between both could did does doing down during each from further have having here into itself
more most much other ought over same should since such than their them then there these they those
through under until upon very what when where which while whom with within would your yours that
this were will shall been just some like said says""".split())

_KEY = secrets.token_bytes(32)   # process-local; generations never persist


def _fp(*parts) -> str:
    h = hmac.new(_KEY, digestmod=hashlib.sha256)
    for p in parts:
        b = p if isinstance(p, bytes) else str(p).encode("utf-8")
        h.update(len(b).to_bytes(8, "big"))
        h.update(b)
    return h.hexdigest()[:32]


REF_DIGEST_HEX = 8


def segment_digest(text: str) -> str:
    """Stable (unkeyed) short content digest used in closet references, so a
    reference stays checkable across processes. Not a secret, not an
    identity, not authority and not a freshness proof: a mismatch proves the
    text changed; a match (32 bits) is only a hint that it did not, and
    current state is always checked at read time anyway."""
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:REF_DIGEST_HEX]


def closet_ref(closet_id: int, first: int, last: int | None, text: str) -> str:
    """palace:closet/<id>#<i>~<h8>, or #<i>…<j>~<h8> for a span (digest of the
    span's segments joined with SEGMENT_SEP, exactly as stored)."""
    pos = f"{first}" if last is None else f"{first}…{last}"
    return f"palace:closet/{closet_id}#{pos}~{segment_digest(text)}"


def _est(text: str) -> int:
    return max(1, len(text) // 4)


# ── sources ──────────────────────────────────────────────────────────────────

@dataclass
class Sources:
    """A read-only snapshot of everything the view may consult."""
    closets: list            # dicts: id, layer, compressed, token_est, updated_at,
                             #        ever_had_untrusted_merge, wing, room, withheld_reason
    halls: list              # dicts: id, hall, layer, compressed, untrusted, created_at
    drawers: dict            # closet_id -> [dict(id, content, untrusted, created_at)] in (created_at, id)
    pinned_ids: set = field(default_factory=set)
    layer_order: dict = field(default_factory=dict)   # layer -> closet ids in legacy load_layer() order
    hall_order: dict = field(default_factory=dict)    # layer -> hall ids in legacy load_halls() order


# The ordering queries are the legacy load_layer()/load_halls() statements
# verbatim (plus id), so SQLite returns ties in exactly the order legacy sees.
_LAYER_SQL = """
        SELECT c.id, c.compressed, c.token_est, c.updated_at,
               c.ever_had_untrusted_merge,
               r.name as room, w.name as wing
        FROM palace_closets c
        JOIN palace_rooms r ON c.room_id = r.id
        JOIN palace_wings w ON r.wing_id = w.id
        WHERE c.layer = ? AND c.withheld_reason IS NULL
        ORDER BY w.name, r.name
    """
_HALL_SQL = ("SELECT id, hall, compressed, untrusted FROM palace_halls WHERE layer = ? "
             "ORDER BY created_at DESC LIMIT 30")


def load_sources(conn, pin_tag: str | None = None) -> Sources:
    """SELECT-only loader over an existing connection (row_factory=Row)."""
    closets = [dict(r) for r in conn.execute(
        "SELECT c.id, c.layer, c.compressed, c.token_est, c.updated_at, "
        "c.ever_had_untrusted_merge, c.withheld_reason, r.name AS room, w.name AS wing "
        "FROM palace_closets c JOIN palace_rooms r ON c.room_id = r.id "
        "JOIN palace_wings w ON r.wing_id = w.id ORDER BY c.id")]
    halls = [dict(r) for r in conn.execute(
        "SELECT id, hall, layer, compressed, untrusted, created_at FROM palace_halls ORDER BY id")]
    drawers = collections.defaultdict(list)
    for r in conn.execute("SELECT id, closet_id, content, untrusted, created_at FROM palace_drawers "
                          "WHERE closet_id IS NOT NULL ORDER BY created_at, id"):
        drawers[r["closet_id"]].append(dict(r))
    layer_order = {layer: [r["id"] for r in conn.execute(_LAYER_SQL, (layer,))] for layer in (0, 1, 2)}
    hall_order = {layer: [r["id"] for r in conn.execute(_HALL_SQL, (layer,))] for layer in (0, 1, 2)}
    pinned = set()
    if pin_tag:
        pinned = {r[0] for r in conn.execute(
            "SELECT DISTINCT d.closet_id FROM palace_drawers d "
            "JOIN palace_closets c ON c.id = d.closet_id "
            "WHERE d.tags LIKE ? AND c.withheld_reason IS NULL", (f'%"{pin_tag}"%',))}
    return Sources(closets, halls, dict(drawers), pinned, layer_order, hall_order)


# ── legacy-identical selection ───────────────────────────────────────────────

def _decay_sort(closets):
    from tools.temporal_decay import decay_engine
    return decay_engine.sort_by_recency(closets)


def select(src: Sources, max_tokens: int, inject_limit: int | None):
    """Mirror of build_context_block()'s selection. Returns per layer
    (closets, halls) exactly as legacy would include them."""
    by_c = {c["id"]: c for c in src.closets}
    by_h = {h["id"]: h for h in src.halls}
    used = 4
    out = []
    for layer in (0, 1, 2):
        cs = [by_c[i] for i in src.layer_order.get(layer, [])]
        hs = [by_h[i] for i in src.hall_order.get(layer, [])]
        if layer == 2:
            pinned = [c for c in cs if c["id"] in src.pinned_ids]
            rest = _decay_sort([c for c in cs if c["id"] not in src.pinned_ids])
            if inject_limit is not None:
                rest = rest[:inject_limit]
            cs = pinned + rest
        take_c, take_h = [], []
        for c in cs:
            tok = c["token_est"] or _est(c["compressed"])
            if used + tok > max_tokens:
                break
            take_c.append(c)
            used += tok
        for h in hs:
            tok = _est(h["compressed"])
            if used + tok > max_tokens:
                break
            take_h.append(h)
            used += tok
        out.append((take_c, take_h))
        if used >= max_tokens:
            break
    return out


# ── segmentation (I20) ───────────────────────────────────────────────────────

def _render_segments(closet, drawers):
    """Per-drawer renders exactly as render_closet_text() would make them."""
    from tools.palace import aaak_compress
    from core.context import tag_untrusted
    label = f"{closet['wing']}.{closet['room']}"
    segs = []
    for d in drawers:
        raw = aaak_compress(d["content"], label=label)
        segs.append(tag_untrusted(label, raw) if d["untrusted"] else raw)
    return segs


def segments_of(closet, drawers):
    """Return (segments, basis) or (None, reason) when splitting is ambiguous.
    Segments always concatenate (with SEGMENT_SEP) back to the stored text."""
    text = closet["compressed"]
    if drawers:
        rendered = _render_segments(closet, drawers)
        if SEGMENT_SEP.join(rendered) == text:
            return rendered, "render_exact"
        pieces = text.split(SEGMENT_SEP)
        if len(pieces) == len(drawers):
            return pieces, "legacy_split_count_match"
        return None, "legacy_ambiguous_split"
    return None, "drawerless"


def _bracket_prefix(seg: str, label: str) -> str:
    from core.context import _provenance_bracket
    b = _provenance_bracket(label) + "\n"
    return b if seg.startswith(b) else ""


def lead_of(seg: str, label: str):
    """Return (lead, omitted_qualified).

    lead is the whole segment when it is short, else a sentence-complete
    exact prefix that keeps the full provenance bracket, else None
    (pointer only). omitted_qualified is True when any OMITTED text carries
    a correction/negation/scope/uncertainty marker; then lead is None too,
    because a truncated excerpt must never present a claim the hidden text
    qualifies. Explicit markers only."""
    bracket = _bracket_prefix(seg, label)
    body = seg[len(bracket):]
    if len(body) <= LEAD_MAX_CHARS:
        return seg, False
    cut = None
    for m in _SENTENCE_END.finditer(body):
        if m.end() > LEAD_MAX_CHARS:
            break
        cut = m.end()
    omitted = body[cut:] if cut else body
    if _QUALIFIERS.search(omitted):
        return None, True
    if not cut:
        return None, False
    return bracket + body[:cut].rstrip(), False


def _terms_in(body: str):
    """Candidate exact terms of a segment body, in order of appearance.
    Each is a verbatim substring; trailing punctuation is trimmed."""
    out = []
    for m in _TERM.finditer(body):
        t = m.group(0).rstrip(".'-/+@_")
        if not t or len(t) > TERM_MAX_CHARS or t.endswith(":"):
            continue
        low = t.lower()
        if low in _STOP or _QUALIFIERS.fullmatch(t):
            continue
        if len(t) < 4 and not any(ch.isdigit() for ch in t) and not t[:1].isupper():
            continue
        out.append((m.start(), t))
    return out


def key_terms(bodies, which, limit, label, cache=None):
    """Exact, order-preserving key terms for the segments `which`. Ranked by
    a closet-local tf-idf: (segments of `which` containing the term) x
    log((segments+1)/segments containing it), then first appearance. A range
    cue surfaces the shared topics of that range; a single-entry cue its
    most distinctive words. A term list asserts nothing, so negation or
    correction elsewhere cannot flip it; it is a recall cue, not a claim.
    `cache` (a dict owned by the caller, for one unchanged `bodies` list)
    reuses the per-segment terms and document frequencies across calls, so
    listing many entries of one closet stays linear (D8 readback ranges)."""
    lab = {label.upper(), label.lower(), label}
    if cache is not None and "df" in cache:
        per, df = cache["per"], cache["df"]
    else:
        df = collections.Counter()
        per = {}
        for i, b in enumerate(bodies):
            ts = _terms_in(b)
            per[i] = ts
            df.update({t.lower() for _, t in ts})
        if cache is not None:
            cache["per"], cache["df"] = per, df
    inside = collections.Counter()
    first = {}
    for rank, i in enumerate(which):
        for pos, t in per[i]:
            k = t.lower()
            if t in lab or t.rstrip(":") in lab:
                continue
            if k not in first:
                first[k] = (rank, pos, t)
        inside.update({t.lower() for _, t in per[i]})
    n = len(bodies) + 1
    ranked = sorted(first, key=lambda k: (-round(inside[k] * math.log(n / df[k]), 9), first[k][0], first[k][1]))
    chosen = ranked[:limit]
    return [first[k][2] for k in sorted(chosen, key=lambda k: first[k][:2])]


_RENDER_MEMO = collections.OrderedDict()
_RENDER_MEMO_MAX = 1024
_RENDER_MEMO_LOCK = threading.Lock()


def _render_key(closet, drawers, cap, max_index) -> str:
    """Digest of every input render_closet reads, so a memo hit can only
    return what a fresh render would."""
    h = hashlib.sha256()
    for part in (BUILDER_VERSION, cap, max_index, closet["id"], closet["wing"], closet["room"],
                 closet["compressed"]):
        h.update(repr(part).encode("utf-8", "surrogatepass")); h.update(b"\x00")
    for d in drawers:
        for part in (d["id"], d["untrusted"], d["created_at"], d["content"]):
            h.update(repr(part).encode("utf-8", "surrogatepass")); h.update(b"\x00")
    return h.hexdigest()


def render_closet(closet, drawers, cap=None, max_index=None):
    """Returns (text, info). text is byte-identical to stored text unless
    the closet is an oversized, unambiguously segmentable L2 closet.
    Memoized per closet on a digest of all its inputs (bounded), so a
    rebuild after one write re-renders only the closets that changed."""
    cap = CLOSET_CAP_CHARS if cap is None else cap
    max_index = INDEX_MAX_ENTRIES if max_index is None else max_index
    if len(closet["compressed"]) <= cap:
        return _render_closet(closet, drawers, cap, max_index)
    key = _render_key(closet, drawers, cap, max_index)
    with _RENDER_MEMO_LOCK:
        hit = _RENDER_MEMO.get(key)
        if hit is not None:
            _RENDER_MEMO.move_to_end(key)
            return hit[0], dict(hit[1])
    text, info = _render_closet(closet, drawers, cap, max_index)
    with _RENDER_MEMO_LOCK:
        _RENDER_MEMO[key] = (text, dict(info))
        while len(_RENDER_MEMO) > _RENDER_MEMO_MAX:
            _RENDER_MEMO.popitem(last=False)
    return text, info


def _render_closet(closet, drawers, cap, max_index):
    text = closet["compressed"]
    info = {"closet_id": closet["id"], "mode": "verbatim", "segments": None,
            "verbatim_segments": None, "indexed": 0, "pointer_only": 0, "range_pointed": 0}
    if len(text) <= cap:
        return text, info
    segs, basis = segments_of(closet, drawers)
    info["basis"] = basis
    if segs is None:
        info["mode"] = "verbatim_unsegmentable"
        return text, info
    label = f"{closet['wing']}.{closet['room']}"
    # newest segments verbatim, at least one
    tail, size = [], 0
    for i in range(len(segs) - 1, -1, -1):
        add = len(segs[i]) + (len(SEGMENT_SEP) if tail else 0)
        if tail and size + add > cap:
            break
        tail.insert(0, i)
        size += add
    older = list(range(tail[0]))
    indexed = older[-max_index:] if max_index > 0 else []
    ranged = older[:len(older) - len(indexed)]
    use_drawer_ids = basis == "render_exact"
    ids = [d["id"] for d in drawers] if use_drawer_ids else None

    def ptr(i):
        return (f"palace:drawer/{ids[i]}" if use_drawer_ids
                else closet_ref(closet["id"], i, None, segs[i]))

    # Leads newest-first. Qualifier shadow: once a newer index entry hides
    # qualified text, no OLDER entry may show an excerpt (the hidden newer
    # text may correct or supersede it). Shown-in-full text needs no shadow:
    # the model sees it.
    entries, shadow = {}, False
    for i in reversed(indexed):
        lead, qualified = (None, False) if shadow else lead_of(segs[i], label)
        if qualified:
            shadow = True
        entries[i] = lead
    brackets = [_bracket_prefix(sg, label) for sg in segs]
    bodies = [sg[len(br):] for sg, br in zip(segs, brackets)]

    term_cache = {}

    def cue(which, limit):
        ts = key_terms(bodies, which, limit, label, cache=term_cache)
        trust = " · lower-trust source" if any(brackets[i] for i in which) else ""
        return (f" · terms: {', '.join(ts)}" if ts else "") + trust

    lines = [f"⟨{label} · closet {closet['id']} · {len(segs)} segments: newest {len(tail)} in full, "
             f"{len(indexed)} indexed, {len(ranged)} older by reference⟩"]
    if ranged:
        n = sum(len(segs[i]) for i in ranged)
        span = (f"palace:drawer/{ids[0]}…{ids[ranged[-1]]}" if use_drawer_ids
                else closet_ref(closet["id"], 0, ranged[-1],
                                SEGMENT_SEP.join(segs[i] for i in ranged)))
        lines.append(f"⟨older segments 0–{ranged[-1]} ({n} chars): {span}{cue(ranged, TERMS_PER_RANGE)}⟩")
        info["range_terms"] = len(key_terms(bodies, ranged, TERMS_PER_RANGE, label, cache=term_cache))
    for i in indexed:
        lead = entries[i]
        when = f" {drawers[i]['created_at'][:10]}" if use_drawer_ids else ""
        if lead is None:
            lines.append(f"⟨earlier{when}: {ptr(i)} ({len(segs[i])} chars){cue([i], TERMS_PER_ENTRY)}⟩")
            info["pointer_only"] += 1
        else:
            more = "" if lead == segs[i] else f" ⟨…{ptr(i)}, {len(segs[i])} chars⟩"
            lines.append(f"⟨earlier{when}⟩ {lead}{more}")
            info["indexed"] += 1
    lines.append(SEGMENT_SEP.join(segs[i] for i in tail))
    out = "\n".join(lines)
    if len(out) >= len(text):          # never larger than the legacy rendering
        info.update(mode="verbatim_no_gain", indexed=0, pointer_only=0)
        return text, info
    info.update(mode="indexed_tail", segments=len(segs), verbatim_segments=len(tail),
                range_pointed=len(ranged))
    return out, info


# ── view ─────────────────────────────────────────────────────────────────────

@dataclass
class ResidentView:
    text: str
    any_untrusted: bool
    generation_id: str
    inventory_revision: str
    projection_state: str
    counts: dict
    closet_info: list
    component: dict


def inventory_revision(src: Sources, scope: tuple) -> str:
    """Keyed digest over every source field the view can depend on."""
    parts = [BUILDER_VERSION, REPRESENTATION_VERSION, CLOSET_CAP_CHARS, INDEX_MAX_ENTRIES,
             LEAD_MAX_CHARS, TERMS_PER_ENTRY, TERMS_PER_RANGE, REF_DIGEST_HEX, repr(scope)]
    for c in sorted(src.closets, key=lambda c: c["id"]):
        parts.append(f"c{c['id']}|{c['layer']}|{c['updated_at']}|{c['withheld_reason']}|"
                     f"{c['token_est']}|{c['ever_had_untrusted_merge']}|{c['wing']}.{c['room']}")
        parts.append(c["compressed"])
    for h in sorted(src.halls, key=lambda h: h["id"]):
        parts.append(f"h{h['id']}|{h['layer']}|{h['untrusted']}|{h['created_at']}")
        parts.append(h["compressed"])
    for cid in sorted(src.drawers):
        for d in src.drawers[cid]:
            parts.append(f"d{d['id']}|{cid}|{d['untrusted']}|{d['created_at']}")
            parts.append(d["content"])
    parts.append("pins:" + ",".join(map(str, sorted(src.pinned_ids))))
    return _fp(*parts)


def build_view(src: Sources, max_tokens: int, inject_limit: int | None, *, scope: tuple = ()) -> ResidentView:
    lines = ["## Memory Palace"]
    any_untrusted = False
    infos = []
    counts = collections.Counter()
    for layer, (cs, hs) in enumerate(select(src, max_tokens, inject_limit)):
        layer_lines = []
        for c in cs:
            protected = layer < 2 or c["id"] in src.pinned_ids
            if protected:
                layer_lines.append(c["compressed"])
                counts["protected"] += 1
            else:
                text, info = render_closet(c, src.drawers.get(c["id"], []))
                layer_lines.append(text)
                infos.append(info)
                counts["associative_" + info["mode"]] += 1
                if info["mode"] == "indexed_tail":
                    # Capped closet: original vs resident size, both from text
                    # already in hand (no legacy rebuild). Characters, not tokens.
                    counts["capped_closets"] += 1
                    counts["capped_original_chars"] += len(c["compressed"])
                    counts["capped_resident_chars"] += len(text)
                counts["indexed_segments"] += info["indexed"]
                counts["pointer_only_segments"] += info["pointer_only"]
                counts["range_pointed_segments"] += info["range_pointed"]
            if c.get("ever_had_untrusted_merge"):
                any_untrusted = True
        for h in hs:
            layer_lines.append(h["compressed"])
            counts["halls"] += 1
            if h.get("untrusted"):
                any_untrusted = True
        if layer_lines:
            lines.append(f"[{LAYER_LABELS[layer]}]")
            lines.extend(layer_lines)
    text = "\n".join(lines) if len(lines) > 1 else ""
    inv = inventory_revision(src, scope)
    gen = _fp("generation", inv)
    resident = counts["protected"] + sum(v for k, v in counts.items() if k.startswith("associative_"))
    component = {
        "manifest": MANIFEST_VERSION, "component_class": "palace", "role": "system",
        "projection_state": "current", "projection_generation": gen,
        "representation_version": REPRESENTATION_VERSION, "builder_version": BUILDER_VERSION,
        "source_revision_state": "known", "source_inventory_revision": inv,
        "source_provenance": {"producer": "palace", "framing": "per-segment, as stored",
                              "any_lower_trust_resident": any_untrusted},
        "render_characters": len(text), "render_utf8_bytes": len(text.encode("utf-8")),
        "estimator": "chars4", "estimated_tokens": len(text) // 4,
        "render_revision": _fp("render", text),
        "counts": {"eligible": sum(1 for c in src.closets if c["layer"] < 3 and c["withheld_reason"] is None),
                   # indexed = older segments with their own index entry (lead or
                   # pointer + exact-term cue); overflowed = covered only by the
                   # range pointer and its range cue.
                   "resident": resident,
                   "indexed": counts["indexed_segments"] + counts["pointer_only_segments"],
                   "overflowed": counts["range_pointed_segments"],
                   "quarantined": 0, "superseded_suppressed": 0},
    }
    return ResidentView(text, any_untrusted, gen, inv, "current", dict(counts), infos, component)


# ── publication (R1 D18) ─────────────────────────────────────────────────────

def _inventory_map(src: Sources) -> dict:
    m = {}
    for c in src.closets:
        m[("c", c["id"])] = (c["layer"], c["updated_at"], c["withheld_reason"], c["compressed"],
                             c["ever_had_untrusted_merge"], c["wing"], c["room"])
    for h in src.halls:
        m[("h", h["id"])] = (h["layer"], h["untrusted"], hashlib.sha256(h["compressed"].encode()).hexdigest())
    for cid, ds in src.drawers.items():
        for d in ds:
            m[("d", d["id"])] = (cid, d["untrusted"], hashlib.sha256(d["content"].encode()).hexdigest())
    m[("pins",)] = tuple(sorted(src.pinned_ids))
    return m


class ResidentViewPublisher:
    """Decides WHEN a rebuilt view becomes the resident one. Never writes
    memory, never grants authority. Thread-safe.

    Each scope keeps its own published view and its own journal cursor, so
    one scope publishing never consumes another scope's explanation. The
    number of cached scopes is bounded (least recently used is dropped; a
    dropped scope simply publishes afresh on its next use)."""

    MAX_SCOPES = 8

    def __init__(self, emit=None, max_scopes=None):
        self._lock = threading.Lock()
        # scope -> (view, inventory_map, boundary_id, retire_reason, journal_seq)
        self._views = collections.OrderedDict()
        self._journal = []        # (seq, entry): explained ordinary inserts
        self._seq = 0
        self._max_scopes = max_scopes or self.MAX_SCOPES
        self._emit = emit or (lambda event: None)

    def note_ordinary_write(self, *, closet_id=None, drawer_id=None, hall_id=None, new_closet=False):
        """Called by the Palace write path AFTER a successful commit of an
        ordinary insert (new drawer appended to a closet, or a new hall row).
        Anything not explained here is treated as safety-class."""
        with self._lock:
            self._seq += 1
            self._journal.append((self._seq, {"closet_id": closet_id, "drawer_id": drawer_id,
                                              "hall_id": hall_id, "new_closet": new_closet}))

    def note_safety_event(self, reason: str):
        if reason not in REASONS or reason == "ordinary_publication":
            reason = "other_safety"
        with self._lock:
            for scope in list(self._views):
                self._views[scope] = (None, None, None, reason, self._seq)
            self._journal.clear()

    def _explained(self, old: dict, new: dict, since: int) -> bool:
        changed = {k for k in set(old) | set(new) if old.get(k) != new.get(k)}
        if not changed:
            return True
        allowed = set()
        for seq, j in self._journal:
            if seq <= since:
                continue
            if j["drawer_id"] is not None:
                allowed.add(("d", j["drawer_id"]))
            if j["hall_id"] is not None:
                allowed.add(("h", j["hall_id"]))
            if j["closet_id"] is not None:
                allowed.add(("c", j["closet_id"]))
        for k in changed:
            if k not in allowed:
                return False
            if k[0] == "d" and k in old:          # existing drawer changed: not an insert
                return False
            if k[0] == "h" and k in old:
                return False
            if k[0] == "c" and k in old:          # append only: same layer/location, not withheld, prefix kept
                o, n = old[k], new.get(k)
                if (n is None or o[0] != n[0] or n[2] is not None or o[2] is not None
                        or o[5:] != n[5:] or not n[3].startswith(o[3] + SEGMENT_SEP)):
                    return False
            if k[0] == "c" and k not in old and new[k][2] is not None:
                return False
            if k == ("pins",):
                return False
        return True

    def _trim(self):
        """Drop journal entries every cached scope has already published past."""
        if not self._views:
            self._journal.clear()
            return
        floor = min(v[4] for v in self._views.values())
        self._journal = [(q, j) for q, j in self._journal if q > floor]

    def get(self, src: Sources, *, scope: tuple, root_turn_id, max_tokens: int, inject_limit):
        """Return (view, event|None). Authorization (owner/channel/soul scope,
        withheld) must still be checked by the caller on every request;
        the scope key only partitions cached views. root_turn_id is the
        publication boundary key: explained inserts wait while it is
        unchanged, and None never defers."""
        new_map = _inventory_map(src)
        with self._lock:
            cur = self._views.get(scope)
            if cur is not None:
                self._views.move_to_end(scope)
            old_view = cur[0] if cur else None
            if cur is None:
                reason, immediate = "ordinary_publication", True        # first publication for scope
            elif cur[0] is None:
                reason, immediate = cur[3], True                        # safety event / retire
            else:
                view, old_map, published_turn, _, since = cur
                if old_map == new_map:
                    return view, None
                if self._explained(old_map, new_map, since):
                    if root_turn_id is not None and published_turn == root_turn_id:
                        # Deferral: the write is already durable and retrievable;
                        # resident publication waits for the next turn boundary.
                        pending = sum(1 for q, _ in self._journal if q > since)
                        return view, {"kind": "deferred", "reason": "ordinary_publication",
                                      "immediate": False, "pending": pending}
                    reason, immediate = "ordinary_publication", False
                else:
                    reason, immediate = "other_safety", True            # unexplained: fail closed
            view = build_view(src, max_tokens, inject_limit, scope=scope)
            self._views[scope] = (view, new_map, root_turn_id, None, self._seq)
            self._views.move_to_end(scope)
            while len(self._views) > self._max_scopes:
                self._views.popitem(last=False)
            self._trim()
            event = invalidation_event(old_view, view, reason, immediate)
            self._emit(event)
            return view, event

    def forget_family(self, family: tuple) -> None:
        """Drop the published view of EVERY scope that starts with `family`
        (e.g. ("owner", pin_tag): all budget and inject-limit variants of one
        logical owner view) while that view is shown as the legacy block. The
        budget is part of the scope key and moves when the tool set changes
        (disabling palace_recall shrinks the tool schemas), so forgetting only
        the current key would leave an older budget's view, and its deferral,
        cached. The next get() of any variant is a fresh publication, so nothing
        the legacy block already showed is re-hidden. Other families (another
        pin) and the journal are untouched."""
        n = len(family)
        with self._lock:
            for scope in [s for s in self._views if s[:n] == family]:
                del self._views[scope]
            self._trim()

    def retire_all(self, reason: str):
        """Restore / soul switch: every scope loses its view atomically."""
        if reason not in ("restore", "soul_switch"):
            reason = "other_safety"
        with self._lock:
            for scope in list(self._views):
                self._views[scope] = (None, None, None, reason, self._seq)
            self._journal.clear()


def invalidation_event(old: ResidentView | None, new: ResidentView, reason: str, immediate: bool) -> dict:
    """Manifest section 3 event. affected prefix = first differing byte;
    the token figure is an ESTIMATE (chars/4), never a cache claim."""
    if reason not in REASONS:
        reason = "other_safety"
    if reason != "ordinary_publication":
        immediate = True
    ev = {"generation_from": old.generation_id if old else None, "generation_to": new.generation_id,
          "reason": reason, "immediate": immediate, "palace_section": None}
    if old is None:
        ev.update(affected_prefix_state="unavailable", affected_prefix_byte_offset=None,
                  affected_suffix_utf8_bytes=None, affected_suffix_estimated_tokens=None)
        return ev
    a, b = old.text.encode("utf-8"), new.text.encode("utf-8")
    n = min(len(a), len(b))
    off = next((i for i in range(n) if a[i] != b[i]), n)
    ev.update(affected_prefix_state="measured_proxy", affected_prefix_byte_offset=off,
              affected_suffix_utf8_bytes=len(b) - off,
              affected_suffix_estimated_tokens=(len(b) - off) // 4,
              estimate_note="UTF-8 bytes/4 proxy of the changed suffix; not a provider cache measurement")
    return ev
