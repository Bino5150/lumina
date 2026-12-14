"""
Dreaming — idle-triggered memory sweep for the main build.
Fires on session idle, summarizes what's happened since the last sweep,
writes to the nightstand wing (isolated from curated Palace content).
"""
import threading

from tools.memory import load_chat_messages
from tools.palace import palace_store
from core.context import estimate_tokens
from core.backends.loader import get_llm_backend
import config

# DREAM-LIFECYCLE-01: structured sweep outcomes. The UI layer maps only
# DREAM_COMPLETED to "idle window consumed"; ineligible/failed/cancelled
# probes must remain admit-able on a later timer tick in the same window.
DREAM_COMPLETED = "completed"
DREAM_INELIGIBLE = "ineligible"
DREAM_FAILED = "failed"
DREAM_CANCELLED = "cancelled"

# DREAM-SWEEP-WATERMARK-01: how much conversation one sweep may put in front of the
# model. DREAM_INPUT_BUDGET_CHARS is the cut that run_summarization_call() and
# curate_human_profile() apply to their text; the sweep chooses its rows to fit it, so
# that cut never silently drops a row the sweep selected. (Compaction shares
# run_summarization_call and is unaffected: it chunks to its own, smaller size.)
DREAM_INPUT_BUDGET_CHARS = 6000
DREAM_WINDOW_MESSAGES = 40

DREAM_PROMPT = (
    "Summarize this conversation from the USER's perspective — what they said, "
    "asked for, decided, or worked on. Concrete facts, decisions, discoveries, "
    "outcomes only.\n\n"
    "The assistant's replies may contain personality, banter, and scene-setting "
    "flourishes — ignore those. Only include something from the assistant's side "
    "if it states a concrete fact, decision, or outcome that isn't restated "
    "anywhere in the user's own messages.\n\n"
    "No commentary, no restating questions, no narrative framing. Bullet form. "
    "This is memory synthesis, not a transcript."
)

COMPACTION_PROMPT = (
    "Extract only concrete facts, decisions, and outcomes from this exchange. "
    "No commentary, no restating questions, no narrative framing. Bullet form. "
    "This is memory compression, not a transcript."
)

PROFILE_CURATION_PROMPT = (
    "You maintain a running profile of {user} based on conversation, separate "
    "from their own self-written bio.\n\n"
    "AUTHORITATIVE BIO (never contradict, do not repeat verbatim):\n{bio}\n\n"
    "YOUR EXISTING NOTES (your own prior observations -- refine and update "
    "these, don't just append; preserve anything that looks like a deliberate "
    "correction):\n{existing}\n\n"
    "RECENT CONVERSATION:\n{raw_text}\n\n"
    "Write updated notes: concrete facts, ongoing projects, preferences, or "
    "situational details not already covered by the bio. Bullet form. No "
    "commentary, no restating the bio."
)

def curate_human_profile(raw_text: str, bio: str, existing_profile: str) -> str | None:
    """Resynthesizes the Lumina-authored 'curated profile' layer of My
    Human, from real conversation. Bio is passed in as authoritative
    context, never overwritten by this."""
    try:
        backend = get_llm_backend()
        prompt = PROFILE_CURATION_PROMPT.format(
            user=config.USER_NAME, bio=bio or "(none written yet)",
            existing=existing_profile or "(none yet)", raw_text=raw_text[:DREAM_INPUT_BUDGET_CHARS]
        )
        return backend.complete_utility(
            prompt=prompt, prefill="NOTES:", max_tokens=400, temperature=0.3,
        )
    except Exception as e:
        print(f"[DREAMING] profile curation call failed: {e}", flush=True)
        return None

# DREAM-SWEEP-WATERMARK-01: how Dreaming remembers what it has already swept.
#
# chat_id -> the highest persisted chat_messages.id that a sweep which durably
# wrote its nightstand summary had in its load snapshot. Every later sweep of
# that chat considers only rows with a larger id.
#
#   * It is a message identity, not a clock reading. Row ids are AUTOINCREMENT
#     (monotonic, never reused), so a row saved while a sweep was in flight, a
#     row sharing another row's timestamp, and a row saved after the local clock
#     moved backwards all keep an id above the boundary and stay eligible. The
#     boundary comes from the load snapshot taken at the START of the sweep, never
#     from "now" at the end, so nothing that arrived during the summarizer or
#     profile-curation calls can fall behind it.
#   * It advances only after palace_store() has durably succeeded. A failed,
#     ineligible or emergency-cancelled sweep leaves it where it was, so the same
#     rows are offered again. It only ever moves forward, even if two sweeps of
#     one chat overlap (the larger boundary wins).
#   * It lives in process memory only (as the timestamp watermark always did).
#     After an application restart the first sweep of a chat has no boundary and
#     re-reads that chat's newest window of messages, so material swept before the
#     restart can be summarized once more; progress is then normal again. Making
#     the boundary survive a restart would need durable storage and is
#     deliberately not done here.
#   * One sweep summarizes the NEWEST eligible rows that fit: at most
#     DREAM_WINDOW_MESSAGES rows and DREAM_INPUT_BUDGET_CHARS characters, whichever
#     binds first. Rows are chosen newest-first, sent whole and in order, so the
#     provider-side character cut can never drop a row the sweep selected. In a
#     long conversation that can be only the last few replies. If even the newest
#     row alone exceeds the budget its start is kept and the cut is marked in the
#     text and counted. Every eligible row that did not reach the prompt (outside the
#     window, or over the budget) is counted in one log line, and is not summarized
#     later: the boundary moves past it with the rest.
_last_dream_sweep: dict[int, int] = {}
_boundary_lock = threading.Lock()


def _message_id(message: dict):
    """A row's persisted id, or None when it carries no usable identity."""
    value = message.get("id")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _cut_row(line: str, limit: int) -> str:
    """One over-long row, cut to ``limit`` characters with its start kept and the
    cut said out loud (never a silent slice)."""
    note = f" …[row truncated from {len(line)} characters]"
    return (line[:max(0, limit - len(note))] + note)[:limit]


def _fit_newest_first(rows: list, budget: int):
    """Choose the newest of ``rows`` (oldest first) whose text fits ``budget``.

    Returns ``(text, included, truncated)``: the chosen rows' ``role: content``
    lines joined oldest-first, how many rows that is, and 1 if the single newest row
    alone exceeded the budget and was cut (else 0). Selection is contiguous from the
    newest row backwards and stops at the first row that does not fit, so the prompt
    never has a gap in the middle of it; only rows with content take part."""
    lines = [f"{m['role']}: {m['content']}" for m in rows if m.get("content")]
    chosen, used, truncated = [], 0, 0
    for line in reversed(lines):
        need = len(line) + (1 if chosen else 0)
        if used + need <= budget:
            chosen.append(line)
            used += need
        elif not chosen:
            chosen.append(_cut_row(line, budget))
            truncated = 1
            break
        else:
            break
    return "\n".join(reversed(chosen)), len(chosen), truncated


def run_summarization_call(raw_text: str, prompt: str = DREAM_PROMPT, max_tokens: int = 500) -> str | None:
    """
    S41 / F-62 real fix: this used to be a bespoke requests.post() straight
    to config.LLM_BACKEND_URL with its own hand-rolled model resolution and
    a hardcoded timeout=30 — completely bypassing the backend abstraction
    every real chat turn goes through. That's what caused the dream-sweep
    timeout bug (30s tied to nothing, vs config.TOOL_CALL_TIMEOUT everywhere
    else) and meant this only ever worked against a local OpenAI-compatible
    server — pointing LLM_BACKEND at a cloud provider would have silently
    broken dreaming entirely. get_llm_backend() returns whichever backend is
    actually active right now, so this correctly follows backend switches,
    real auth headers, and the real timeout config, same as every other
    call in the app.

    MB-11 (S57 correction 2): prompt/max_tokens are now keyword-parameterized
    rather than duplicating this whole function for compaction's own prompt —
    defaults match the original dream-sweep behavior exactly, so existing
    callers (on_session_idle) are unaffected. Compaction calls this with
    prompt=COMPACTION_PROMPT, max_tokens=300.
    """
    try:
        backend = get_llm_backend()
        return backend.complete_utility(
            prompt=f"{prompt}\n\n{raw_text[:DREAM_INPUT_BUDGET_CHARS]}",
            prefill="SUMMARY:",
            max_tokens=max_tokens,
            temperature=0.3,
        )
    except Exception as e:
        print(f"[DREAMING] summarization call failed: {e}", flush=True)
        return None

def on_session_idle(chat_id: int, expected_epoch: int = None) -> str:
    """Called when a desktop chat session goes idle. Sweeps new messages
    since the last sweep, writes an L2 nightstand entry if worth it.

    DREAM-LIFECYCLE-01: returns a structured lifecycle outcome
    (DREAM_COMPLETED / DREAM_INELIGIBLE / DREAM_FAILED / DREAM_CANCELLED)
    so the caller can distinguish "this idle window was validly consumed
    by a completed sweep" from "this probe was ineligible, failed, or
    cancelled" — the latter must stay admit-able on a later tick.

    expected_epoch (3A.2 Part H): the emergency-stop epoch the caller
    captured BEFORE spawning this onto its own background thread (see
    ui/main_window.py's _check_dream_idle). None (default) preserves
    existing behavior exactly for any caller that doesn't track epochs —
    runs with no emergency execution lease at all, same as every pre-3A.2
    call site. Passing a real epoch wraps the actual sweep in an
    execution_scope() pinned to it, so a stale/latched epoch admits no
    work at all, and a latch landing mid-sweep (while the blocking
    summarizer/profile-curation calls are in flight) discards their
    output before either persistent write rather than trusting it."""
    if not getattr(config, "DREAM_SWEEP_ENABLED", False) or not chat_id:
        return DREAM_INELIGIBLE

    if expected_epoch is None:
        return _run_session_idle_sweep(chat_id, expected_epoch=None)

    from core import emergency_stop
    try:
        with emergency_stop.execution_scope(
            kind="dream_sweep", label=str(chat_id), expected_epoch=expected_epoch,
        ):
            return _run_session_idle_sweep(chat_id, expected_epoch=expected_epoch)
    except emergency_stop.EmergencyStopError:
        # stale/latched before admission -- no summarizer call, no writes
        return DREAM_CANCELLED


def _run_session_idle_sweep(chat_id: int, expected_epoch: int = None) -> str:
    msgs = load_chat_messages(chat_id)
    boundary = _last_dream_sweep.get(chat_id)
    if boundary is not None:
        # A row with no persisted id can never be proven already swept, so it
        # stays eligible: the failure mode is re-reading, never silently skipping.
        msgs = [m for m in msgs
                if _message_id(m) is None or _message_id(m) > boundary]
    if not msgs:
        return DREAM_INELIGIBLE

    # The boundary this sweep may record once its summary is durable: the
    # highest id in THIS load snapshot. Rows persisted while the summarizer or
    # curation calls are in flight have larger ids and stay eligible.
    snapshot_ids = [i for i in map(_message_id, msgs) if i is not None]
    high_water = max(snapshot_ids) if snapshot_ids else None
    # Persistence order, not created_at order: after a clock correction a newer
    # row can carry an older timestamp and would otherwise fall out of the
    # window below. (A stable sort: rows with no id keep their loaded order.)
    msgs = sorted(msgs, key=lambda m: (_message_id(m) is None, _message_id(m) or 0))

    recent = msgs[-DREAM_WINDOW_MESSAGES:]
    outside_window = sum(1 for m in msgs[:-DREAM_WINDOW_MESSAGES] if m.get("content"))
    raw_text, included, truncated = _fit_newest_first(recent, DREAM_INPUT_BUDGET_CHARS)
    over_budget = sum(1 for m in recent if m.get("content")) - included
    # Eligibility asks "is there enough NEW conversation?", so it measures the whole
    # window, as it always has. It must not measure raw_text: that is the text fitted
    # for the model, which is deliberately smaller than the window and, in a long
    # conversation, can be a single long reply that falls under the gate by itself.
    window_text = "\n".join(f"{m['role']}: {m['content']}" for m in recent if m.get("content"))
    if estimate_tokens(window_text) < getattr(config, "DREAM_MIN_TOKENS", 800):
        return DREAM_INELIGIBLE

    summary = run_summarization_call(raw_text)
    if not summary:
        return DREAM_FAILED

    if expected_epoch is not None:
        from core import emergency_stop
        if not emergency_stop.execution_permitted(expected_epoch):
            # Latched/stale while the summarizer call was blocked -- allowed
            # to return, but its output is discarded here, before the
            # Palace write, and the boundary is never advanced.
            return DREAM_CANCELLED

    try:
        palace_store(
            content=summary,
            wing="nightstand",
            room=str(chat_id),
            layer=2,
            tags=["dream-sweep", f"session:{chat_id}"],
            # PALACE-GUARD-01B-2: trusted synthesis stamp (what makes this
            # drawer undoable); no model tool can set it.
            origin="dream_sweep",
            # REDDIT-INGRESS-AUTHORITY-01: this is Lumina/model-authored
            # synthesis, never the owner's own direct words.  Its immediate
            # 40-row input window may contain only a paraphrase of an older
            # external claim, so attempting to infer authority from the
            # currently-visible rows permits second-order provenance
            # laundering.  Useful information still persists and re-enters;
            # it simply cannot render as unqualified owner authority.
            untrusted=True,
        )
    except Exception as e:
        # DREAM-LIFECYCLE-01: a failed persistence attempt is a FAILED
        # outcome, not a crash — the boundary below is never advanced and
        # the window stays admit-able for a later retry.
        print(f"[DREAMING] palace write failed: {e}", flush=True)
        return DREAM_FAILED

    # The nightstand summary for these rows is now durable, so they count as
    # swept from here on, whatever happens to the best-effort My Human step
    # below. Advancing only now means a failed, ineligible or cancelled sweep
    # never moves the boundary; advancing before curation means a latch or an
    # exception during curation can never cause the same summary to be stored
    # a second time. It only moves forward: this snapshot holds no row at or below
    # the boundary it started from, and max() keeps that true if another sweep of
    # this chat finished first.
    if high_water is not None:
        with _boundary_lock:
            _last_dream_sweep[chat_id] = max(_last_dream_sweep.get(chat_id, 0), high_water)
    if outside_window or over_budget:
        print(
            f"[DREAMING] session {chat_id}: {outside_window + over_budget} eligible "
            f"message(s) were not summarized ({outside_window} outside the "
            f"{DREAM_WINDOW_MESSAGES}-message sweep window, {over_budget} over the "
            f"{DREAM_INPUT_BUDGET_CHARS}-character input budget)",
            flush=True,
        )
    if truncated:
        print(
            f"[DREAMING] session {chat_id}: {truncated} message(s) cut to fit the "
            f"{DREAM_INPUT_BUDGET_CHARS}-character input budget",
            flush=True,
        )

    if getattr(config, "HUMAN_PROFILE_CURATION_ENABLED", False):
        from core.persistence import load as load_prefs, save as save_prefs
        prefs = load_prefs()
        bio = prefs.get("human_bio", "")
        existing = prefs.get("human_profile_curated", "")
        # REDDIT-INGRESS-AUTHORITY-01: My Human is rendered as explicitly
        # authoritative (core/context.py), so its evidence domain is narrower
        # than Dream memory.  Only direct owner USER rows may enter it.
        # Excluding an EXTERNAL_CHANNEL_INBOUND row while retaining the
        # assistant's paraphrase of that row is a provenance reset; likewise,
        # parts_v1 rows contain dropped-file material alongside owner text and
        # cannot truthfully be treated as owner-only by this coarse schema.
        # Legacy user rows with no source metadata predate explicit stamping
        # and retain the established OWNER_DIRECT fallback.
        owner_only = [
            m for m in recent
            if m.get("role") == "user"
            and (m.get("metadata") or {}).get("source")
                in (None, "", "OWNER_DIRECT")
            and (m.get("metadata") or {}).get("content_format") != "parts_v1"
        ]
        # The same newest-first budget as the summary: curate_human_profile() cuts
        # its text at the same size, which used to keep the OLDEST owner rows and
        # drop the newest ones silently.
        owner_only_text, owner_included, _ = _fit_newest_first(
            owner_only, DREAM_INPUT_BUDGET_CHARS)
        owner_left_out = sum(1 for m in owner_only if m.get("content")) - owner_included
        if owner_left_out:
            print(
                f"[DREAMING] session {chat_id}: {owner_left_out} owner message(s) did not "
                f"fit the {DREAM_INPUT_BUDGET_CHARS}-character budget for My Human curation",
                flush=True,
            )
        updated = curate_human_profile(owner_only_text, bio, existing)
        if updated:
            if expected_epoch is not None:
                from core import emergency_stop
                if not emergency_stop.execution_permitted(expected_epoch):
                    # Discard stale/latched curation output before saving. The
                    # nightstand write above already happened and stays; this
                    # is a structured outcome (never a bare None) so the caller
                    # does not mistake it for a consumed idle window.
                    print(
                        f"[DREAMING] session {chat_id}: emergency stop during My Human "
                        f"curation; curation output discarded",
                        flush=True,
                    )
                    return DREAM_CANCELLED
            # WIRE-AUTONOMY-01: write only this key, fresh-loaded (PREFS-STALE-
            # WRITE-01 shape). The snapshot loaded above predates a long LLM
            # call and must never be republished: it could silently put an
            # owner toggle (e.g. Wire conversations) or the spend ledger back.
            from core.persistence import update as update_prefs
            update_prefs({"human_profile_curated": updated.strip()})
            print(f"[DREAMING] human profile curated", flush=True)

    print(f"[DREAMING] session {chat_id} swept into nightstand", flush=True)
    return DREAM_COMPLETED
