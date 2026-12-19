# Memory

Lumina's memory is several related subsystems that work together, not one
database. This page covers each one and what it actually guarantees.

## Basic Agent Memory

A flat, weighted "let me jot this down" memory (`tools/memory.py`):
`save_memory`, `search_memory`, `get_recent_memories`, `delete_memory`.
Simple, direct, no layering. `search_memory` searches only this flat store;
a miss does not implicitly search the Palace. Call `palace_recall` explicitly
when that separately enabled corpus is needed. Label narrowing is preserved.

Each saved memory is also written into the MemPalace (below), and the two
are written together or not at all. Deleting a memory — from Settings →
Memory, or by approving a staged `delete_memory` — removes the Palace
copies saved with it in the same step: its drawer, its segment of the
shared closet, and any Hall entry. What deletion does and doesn't cover:

- If the shared closet can be rebuilt exactly from the memories that
  remain, it is. If it can't (its stored text has drifted from what its
  memories would render today), it isn't rewritten; it's **withheld** —
  kept out of Lumina's injected memory and out of Palace search — until
  it's reviewed or its last memory is deleted.
- Memories saved before this linkage existed are deleted from the flat
  list only. Their Palace copy, if any, isn't guessed at or removed, and
  the delete result says so.
- A Palace copy you've promoted to Layer 0/1 (below) is removed with its
  memory like any other linked copy.
- It's exact for the Palace copies linked to that memory. The same text
  can still exist in chat history, dream summaries, backups, or telemetry.

## The MemPalace

A three-layer hierarchy, deliberately more structured than "embed
everything, retrieve top-K":

- **Wings → Rooms → Closets → Drawers** — a hierarchical container
  structure Lumina organizes memories into.
- **Layer 0 & 1 — Permanent knowledge.** Core identity facts and
  structural reality that never expires. These layers are *privileged*:
  they're injected into every turn and exempt from decay, so Lumina can't
  place anything there herself — see [Promoting a record to Layer
  0/1](#promoting-a-record-to-layer-01) below.
- **Layer 2 — Decaying episodic memory.** Recent, session-based
  knowledge, weighted by a temporal decay function (default λ=0.0083 —
  roughly 78% retention after 30 days, 61% after 60, 47% after 90). Old
  entries fade gracefully rather than dropping off a cliff. The decay
  constant is tunable.
- **Layer 3 — Unlimited, verbatim, on-demand.** Not part of the automatic
  context injection; retrieved only when explicitly recalled.

Content is compressed (AAAK compression) to fit more into fewer tokens,
while exact names, emails, URLs, hashes, and other opaque identifiers are
protected from lossy abbreviation.

**What Lumina sees each turn.** For the owner, the system prompt carries a
Memory Palace block: Layers 0 and 1, the newest Hall entries, the current
session's pinned closet, and Layer 2 closets in decay order up to the
backend's memory inject limit, as far as the token budget allows. A Layer 2
closet whose stored text runs past about 6,000 characters is shortened: its
newest entries appear in full, the next older ones as index lines (the whole
entry, a sentence-complete lead, or only a reference with a few exact key
terms), and the oldest as one range reference. Everything shown is stored text,
in order; a lead is left out when the hidden rest of an entry, or a newer
hidden entry, carries negation, correction or uncertainty wording. The
references (`palace:drawer/<id>`, `palace:closet/<id>#<i>~<digest>`) read
back exactly with `palace_recall` (below). The shortened block is used only
while `palace_recall` is available to Lumina in that session: if a tool
profile or the tool toggle turns it off, the block is the earlier full-text
one with no references, and the shortened block comes back at the next
system-prompt build after the tool is on again. Nothing here turns a tool on.
A Layer 2 memory saved during a turn is stored and searchable at once and
can join this block by the next turn you start (an automatic recovery
continuation of the same turn does not count), as the budget allows. The save
receipt states this for the layer actually written: Layer 3 never joins the
block, and Hall entries are not covered by `palace_recall` search.
Withholding, edits, promotions and any other change take effect before the
next model call. Other sessions (guests, external channels) get
no Palace block. `PALACE_RESIDENT_VIEW = False` in `config.py` restores the
earlier full-text block.

**Search is keyword-based, not full-text-indexed.** `palace_recall` uses a
literal SQL substring match (percent, underscore and backslash match themselves) — there is no FTS5 table backing the
MemPalace. (FTS5 genuinely does back two *other* subsystems — see [Chat
History Search](#chat-history-search) and [Skills](personas-and-skills.md#skills)
below — but not this one.)

**Reading one record exactly.** A search returns bounded excerpts (the first
300 characters of each Drawer). To read a whole record, call `palace_recall`
with `ref` instead of `query`: `ref="drawer:<id>"` (as a search prints it) or
`palace:drawer/<id>`. Long records come back in pages; the result says which
`offset` continues it. Closet references (`palace:closet/<id>#<i>~<digest>`)
read one segment of a closet's stored text; the digest lets the read refuse a
segment that has changed since the reference was made. A read never reaches
more than a search can: withheld records, Drawers whose closet is missing,
and closet references into Layer 3 return no content and say why, and a
missing or changed record is reported as missing or stale, never guessed. The
result is a historical record with its recorded provenance, never a statement
of current fact. It lists the later entries in the same closet, flags those
with correction wording that mention the same terms, and lists other Drawers
saved from the same memory. The Palace has no correction record yet, so
correction wording is text, not authority, and nothing supersedes a record; a
lower-trust entry's correction of another is reported as a conflicting claim. `wing` and `limit` apply only to searches and `offset`
only to references; give `query` or `ref`, not both.

**Halls** are a separate, cross-cutting stream from the Wings hierarchy:
short factual entries tagged as `facts`, `events`, `preferences`,
`advice`, or `discoveries`, retrieved via the `palace_hall` tool. Think of
Wings/Rooms/Closets/Drawers as *where* something lives and Halls as a
running index of a few specific kinds of fact regardless of where they
live.

**Write invariant.** Nothing Lumina writes on her own reaches Layer 0/1.
Both autonomous writers (Dreaming's idle-sweep, and manual `/compact`)
write to Layer 2, and so does everything `save_memory` mirrors into the
Palace. If Lumina asks `palace_remember` or `palace_hall` for layer 0 or
1, the memory is stored at Layer 2, the tool result says so, and the
request is staged for you (below); only an exact integer 0 or 1 counts as
such a request — `true`, `1.0` and `"1"` don't. This is enforced by the
storage layer itself, not by each caller behaving: the Palace's generic
write path refuses any layer below 2 (and any layer that isn't a real
integer), and the only writers that can occupy Layer 0/1 are the one-time
startup identity seed and an owner-approved promotion. Layer 0/1 records
from older versions stay exactly where they are — they aren't demoted,
re-stamped, or guessed at.

### Promoting a record to Layer 0/1

Asking for a privileged layer isn't the same as being granted one. When
Lumina asks for layer 0 or 1, the memory lands at Layer 2 and a
**promotion request** appears in Settings → Tools → **Pending Actions**.
The request is only a pointer to one drawer or one Hall entry. It is never
an approval, and nothing in it — its fields, a "confirmed" flag, or the
audit log beside it — is trusted, because those are ordinary files Lumina
can write to.

Selecting the request shows the record's **live** state, read from the
Palace at that moment rather than taken from the request: where it lives,
its current layer, whether it's lower-trust, what will happen to the closet
it sits in, and its exact text. **Approve** opens a review of that state,
and your click on the dialog's Approve button is the only thing that can
promote the record. Pressing Enter or closing the dialog does nothing.

- **One record, exactly what you saw.** The approval is bound to that one
  drawer or Hall entry — its content, layer, trust and provenance, its
  location, and the layer you're approving. If anything changed after you
  opened the review (even its trust, or a neighbouring drawer in the same
  closet), the promotion is refused and nothing is written. An approval
  works once and expires after two minutes.
- **Layer only.** Promotion moves the record and changes nothing else. A
  lower-trust record that becomes Layer 1 is still lower-trust and is still
  shown to Lumina framed as data, not as your own words.
- **Closets.** A promoted drawer gets its own closet at the new layer. If
  it shared a Layer 2 closet, the drawers left behind are rebuilt byte for
  byte when that closet matches its drawers; if it has drifted, it's left
  untouched and **withheld** from Lumina's memory until reviewed — the same
  rule deletion uses. A record in an already-withheld closet can't be
  promoted.
- **Receipt.** Every promotion writes a receipt (what was promoted, the
  layers, the state you approved) and marks the new record as an owner
  promotion. The startup identity seed carries its own mark; records from
  older versions carry neither, and none is inferred for them.

Six tools cover the MemPalace: `palace_remember`, `palace_hall`,
`palace_recall`, `palace_status`, `palace_review_writes`,
`palace_undo_write`.

## Context Compaction

Every context window has a ceiling. Most agents handle it by dropping the
oldest turns and losing them. Lumina's raw messages are already persisted
and full-text searchable (see Chat History below), so nothing that rolls
off is gone forever — but she won't think to search for something she
doesn't know happened. Context Compaction closes that gap: as the trim
loop drops messages to stay under budget, the outgoing batch is
summarized in the background and written into MemPalace Layer 2, tagged
and pinned to the session it came from. Off by default
(`CONTEXT_COMPACTION_ENABLED` in Settings → General) until you turn it on.
The full, uncompressed chat history is never deleted by this — compaction
only affects what's actively injected into context.

**Manual `/compact`** is the on-demand version, for a chat that has grown
long. It works whether or not that setting is on (it's owner-only and
idle-only). It summarizes everything except your newest two turns into a
Layer 2 nightstand summary and marks a checkpoint, so when you reopen that
chat (or restart Lumina) only the summary plus the messages after the
checkpoint go back into context. The whole transcript is still shown on
screen and is never rewritten or deleted. Only a checkpoint written by
`/compact` itself, which carries an internal provenance stamp, can shorten
what gets reloaded: a memory Lumina saves herself that merely looks like a
checkpoint has no such power, and a checkpoint that has been undone or
quarantined stops having it. Checkpoints written by versions before that
stamp existed can't be verified, so they're ignored: reopening such a chat
reloads its fuller history into context, nothing is lost, and running
`/compact` again writes a fresh, trusted checkpoint.

<a id="context-rebuild"></a>

## `/context reforge`

`/context reforge` is the canonical command. `/context rebuild` remains a
backward-compatible alias: both invoke the same reconstruction coordinator,
share the same single-flight guard, and can be cancelled with `/stop`.

A separate, owner-facing operator command (see [Operator
Commands](operator-commands.md)) that does something more deliberate than
passive compaction: an LLM-compiled "continuity checkpoint" reconstruction
of live context from the durable transcript plus machine-recorded facts,
with staleness and emergency-stop guards and a before/after receipt
grounded in what actually happened rather than model narration. Backed by
`core/context_rebuild.py`, `core/continuity_compiler.py`,
`core/context_transaction.py`, and `core/context_checkpoints.py`. This
command family is desktop-only by design — it isn't reachable from
Telegram, Discord, or any tool-call path.

This mechanism has a name — **Reforge** — and a full technical and
empirical reference of its own, including live-tested context-reduction
results and an honestly-reported known limitation: see
[Reforge](reforge.md).

## Dreaming

When a session goes idle, Lumina reviews what was actually said and
worked on, distills it into a summary, and writes it to a dedicated
"nightstand" space — deliberately separate from her curated MemPalace
wings, and always at Layer 2 (see the write invariant above). Dreaming is
**on by default** (`DREAM_SWEEP_ENABLED`). A dream is a first draft, not a
fact: reviewable (`palace_review_writes`) and never silently promoted to
something she "just knows." Dreams and compaction summaries written by this
version carry a provenance stamp and can be undone with
`palace_undo_write`; older ones predate that stamp, so undo refuses them
rather than guess (and, for a `/compact` checkpoint, it's the same stamp
that lets it shorten a reloaded chat — see Context Compaction above).

Each sweep covers what is new in that chat since its last completed sweep.
Lumina keeps, per chat, the newest saved message the last completed sweep had
already seen, and compares saved-message identity rather than clock times, so a
message that arrives while a sweep is running, shares a timestamp with an older
one, or was saved after the computer's clock was set back is picked up by the
next sweep. A sweep that fails, finds too little to summarize, or is stopped by
an emergency stop before its summary is saved leaves its messages waiting for
the next one. Two limits are worth knowing. One sweep summarizes the newest new
messages that fit: at most 40 messages and about 6,000 characters, whichever
comes first. In a long conversation, where replies run to hundreds of
characters each, that can be only the last few messages. The newest are always
the ones kept, whole and in order; a single message longer than the limit is cut
short and the cut is marked. Older new messages that did not fit are not
summarized later, and the log says how many were left out. And this memory of
progress lives in the running app, not on disk: after you restart Lumina, a
chat's first sweep reads its most recent messages again, so the nightstand can
hold a second summary of material that was already swept before the restart.
The My Human notes are refreshed from the same newest messages of yours, under
the same limit.

## My Human

Three fields, not two, feed Lumina's picture of who you are:

1. **Your own bio** (`human_bio`) — what you write about yourself in
   Settings → User Profile. Authoritative; Lumina never contradicts it.
2. **Curated notes** (`human_profile_curated`) — also edited in Settings →
   User Profile, but populated by Lumina herself. Riding the same
   idle-sweep mechanism as Dreaming, she periodically resynthesizes an
   evolving picture of what you're working on from conversations, without
   you filling out a form. Reconciliation with your own bio happens once,
   at curation time — your stated bio always wins, never overridden
   mid-conversation.
3. **Public bio** (`human_bio_public`) — set separately in Settings →
   Communications, not User Profile. This is what a non-owner/external
   channel (Telegram messages *to* others, Discord) sees in place of the
   two private fields above. It exists specifically so a stranger-facing
   channel doesn't get your private bio or Lumina's private notes about
   you by default.

## Chat History Search

On-demand search over the authoritative raw message log
(`search_chat_history`, plus `get_chat_session`/`list_recent_chats`).
Keyword terms are OR-matched; paired double quotes request a phrase. Results
remain newest first. Queries normalize to NFC; original source text does not.
The existing FTS5 index is checked against authoritative message content at
startup. A known-shaped incomplete index is rebuilt atomically within the
maintenance budget; original messages are never rewritten. Indexed reads
require a successful startup proof bound to the current database file, exact
sync definitions and read-only source/posting membership checks. The supported
writers append/delete immutable messages in the same transaction as their index
updates. These lightweight checks are not a full content proof on each query:
direct SQL UPDATE or index manipulation can evade them until maintenance/restart.
Switching database roots or replacing the file invalidates runtime readiness.
If FTS is unready, returns nothing or fails, a bounded, explicitly **degraded**
literal term/phrase substring search reads the source. It approximates FTS matching;
an empty degraded result is not proof that evidence does not exist.
Queries containing literal percent, underscore or backslash use the source
fallback so FTS punctuation rules cannot discard those literal characters.
Nothing is automatically injected.

Startup maintenance is bounded at 50,000 messages, 32 MiB of indexed role/content
text and two seconds, with conservative disk reserve. An over-budget or
unverifiable index stays unavailable for indexed retrieval; bounded source
fallback remains available. No model read rebuilds the index or takes the writer
lock for a full parity diagnostic. The disk reserve is checked **before** parity,
even when verification would be a no-op; low free space can therefore keep search
degraded until space is available. Optimizing that order is deferred.

For validated disaster recovery, **Restore succeeds; Search degrades** when only
an index size, space or time gate is exceeded. Unfinished derived work is rolled
back; the staged copy defers only the known chat sync pair so ordinary source
append/delete remains usable. Source rows and existing derived table contents
are preserved, the receipt says maintenance pending, and no index-ready proof
is installed. A later eligible startup recreates the same sync pair and proves
or rebuilds parity. Archive validation, authoritative database integrity and
unknown-schema/genuine-corruption refusals remain enforced. The source schema
and existing INSERT/DELETE trigger allowlist remain unchanged.

Each result carries `chat_row:<chat_id>:<message_id>`, original role/time where
available, and an exact source excerpt with explicit truncation. A user role
alone does not establish owner authorship. Read the cited source using
`get_chat_session(chat_id=C, message_id=M)`. Long messages return at most 600
characters per chunk; use the footer's `content_offset` to read the next chunk.
For whole-chat browsing, pages contain at most 50 messages in chronological
`(created_at,id)` order. Continue with the footer's `after_message_id` from
the last message actually returned. An ambiguous partial name asks for one
chat ID, and an anchor from another chat is rejected. Concurrent deletion can
invalidate an anchor; pages do not pin a snapshot across separate calls.

### Retrieval limits and status

The four searches accept at most 256 query characters, 1,024 UTF-8 bytes and
32 terms. Empty queries, malformed quotes and control/format characters are
rejected before reading the database. Supplied empty narrowing filters are
errors; labels/categories/wings narrow retrieval and do not create access
permissions. Existing tool profiles still govern exposure.

Runtime integer limits clamp to 1..20 for chat search (default 8) and Palace
recall (default 5), and 1..50 for recent memories (default 5), recent chats
(default 20) and session pages (default 50). Bool and other noninteger limits
are rejected. Flat/Knowledge search remains capped at ten hits. Search,
recent-list and session-page responses are capped at 8,192 UTF-8 bytes,
including metadata and continuation/status notices; the byte budget can
return fewer rows than the requested count. Excerpts/metadata can be
truncated explicitly. Palace uses source Drawer IDs and recorded provenance,
never arbitrary tags as evidence of owner authority; withheld/dangling-parent
Drawers are excluded.

A completed bounded query is not exhaustive evidence. Degraded, incomplete
(deadline or contention), unavailable, invalid and ambiguous responses are
explicit. A failed/timed-out read is never reported as a clean no-match.
Reads use local cooperative SQL/operation budgets (250 ms and six seconds,
including connection acquisition), rather than an unlimited fallback.
Python list consumers receive a list subclass with `status`, `detail`,
`more`, continuation attributes and `rendered`; no error/sentinel row is
inserted. Preserve that object to inspect empty-result status. Registry
formatters show the status and continuation text automatically.

## Knowledge Base

For explicit reference material rather than conversational memory — both
you and Lumina can save documents, notes, and datasets here
(`save_knowledge`, `list_knowledge`, `read_knowledge`, `search_knowledge`,
`delete_knowledge`, plus a small people-directory: `save_person`,
`search_people`). Like the MemPalace, search here is `LIKE`-based, not
FTS5. Permanently stored — unlike "chat with your document" in the chat
window itself, it's there when you come back to it later.

`save_knowledge` saves the supplied text in full or refuses it before writing.
Each call accepts non-whitespace content up to 4,000 Python Unicode characters
(code points, not bytes or tokens). Success reports the stable entry ID, exact
saved character and UTF-8 byte counts, and `complete=true` for storage. Use
`read_knowledge(entry_id)` for readback. Empty, invalid or oversized text produces
an explicit tool error; no partial entry is inserted. Split longer references
into separate entries, or use the Knowledge Base UI, which splits text over
2,000 characters into 1,800-character records. Readback presentation remains
subject to the session's tool-output limit.

Each UI chunk is a separate save. The UI stops at the first refused or
unconfirmed chunk, reports confirmed saved IDs and failed/unattempted counts,
and never retries automatically. Earlier confirmed entries remain saved;
an unconfirmed chunk may already exist. On an incomplete editor save, your
text stays in the editor. Uploads display success only after every chunk is
confirmed; an empty or whitespace-only chunk is reported as a failure rather
than silently skipped. Check the reported IDs before retrying to avoid duplicates.

Saves are insert-only: repeating a successful call creates another entry, and
there is no exactly-once retry guarantee. If a database error leaves a save
unconfirmed, inspect the existing entries before retrying. Existing rows,
including larger imported entries, remain readable; this change neither repairs
nor infers historical truncation and does not rewrite stored material.

A small set of entries under the reserved category `lumina-self-knowledge`
ships with the app and seeds itself into a fresh install automatically —
concise, factual notes about Lumina's own architecture (MemPalace, Halls,
Browser Companion, Reforge, and more), retrievable through the exact same
`list_knowledge`/`search_knowledge`/`read_knowledge` tools as anything
else stored here. There's nothing special about it structurally: it's
ordinary information, tagged with the same tool-output provenance as any
other tool result, never elevated to owner authority just because it
shipped with the app. Deleting an entry — one of them, or all of
them — is respected permanently; it won't be silently reinstalled on a
later launch. Installation is tracked by a separate marker file, not by
whether the rows still exist, specifically so deleting everything can
never look like "never installed" and trigger a silent reseed.

## Backup

**Backup Memory (Legacy)** in Settings is a one-click button
(`core/memory_backup.py`) that checkpoints the database
(`PRAGMA wal_checkpoint(TRUNCATE)`) and zips the entire data directory —
chat history, MemPalace, flat memories, Knowledge Base, the pending-action
audit log, custom tools, projects, and preferences. The normal
`credentials.json` and ChatGPT sign-in stores live outside the data
directory by design. Symbolic links inside the data directory are
not followed, and a ChatGPT session file copied or moved into the data
directory is left out of the archive when its specific session or host schema
field is recognized, including wrapped and escaped copies. Memory Backup
reports the count and names of possible session or ambiguous files it excluded. It does
not exclude ordinary JSONL audit logs or benign large JSON merely because
they mention ChatGPT, schema, Unicode escapes or exceed 1 MiB. Deep JSON that
cannot be parsed safely is excluded as ambiguous. The bytes checked are the bytes archived; a
source-path replacement during backup cannot substitute later bytes.
Keep other copies of credentials out of the data directory.

Settings also provides a separate **Verified Agent Backup** entry, which currently
refuses complete-backup claims until C1 safety coverage is available, and an
explicitly acknowledged **Incomplete State Export**. The latter validates archive
integrity and recoverable content, requires a new destination, and reports missing
C1 coverage and unproven recovery acceptance. It cannot be used as a complete
Restore input. See [Agent Backup](agent-backup.md) for coverage, prefs security,
format compatibility and publication limits.

Settings also offers **Recover Archive (Isolated)**. You inspect an archive
read-only, preview the exact changes, approve that exact plan, and it is
recovered into a **new, empty, non-production** folder, which is then re-verified
against its receipt. It never changes the running Lumina, cannot write into a
live or production folder, and is not production disaster recovery. Restore into
your current data folder and activation of a recovered folder do not exist yet.
See [Agent Backup](agent-backup.md).
