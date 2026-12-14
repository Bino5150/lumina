# Security & Authority

"Local" alone isn't a security model. The moment an agent can act on your
behalf, *what it's allowed to do, and for whom,* matters as much as where
the model weights live. This page is the load-bearing reference for that
model — read [docs/README.md](README.md#how-to-read-this-documentation)
first for the one rule that ties it together: **information is never
authority.**

## Trust is explicit, not assumed

Every agent session is constructed with an `owner: bool` flag.
`True` makes the owner toolset available; operation-specific grants,
task routing checks and the Emergency Interlock still apply.
`False` means it isn't, regardless of who or what is on the other end.
This flag is set once per session and never changes mid-session — nothing
a conversation says can raise a non-owner session to owner. Today, only
two entry points ever produce `owner=True`: the desktop app/CLI, and the
Telegram bridge (because Telegram is itself locked to your own chat ID —
see [Channels](channels.md)). Discord is hardcoded `owner=False` with no
code path to `True` at all, and so are optional Wire conversation turns
(`owner=False`, zero tools, provenance `EXTERNAL_CHANNEL_INBOUND`).

Owner status is not the same as desktop authority. [Operator
commands](operator-commands.md), including `/stop all`, which triggers the
Emergency Interlock, run only from text typed into the desktop chat box.

- **Where text came from decides it.** Lumina records that when the message
  arrives. The message's words, a source label, an event ID, or a flag set
  by a model can never stand in for it.
- **Owner Telegram text is never a command.** It is relayed into the
  desktop as an ordinary turn. A message that would read as a command gets
  a fixed refusal before it reaches the model.

Browser Companion exposes only reads, page observation, and owner-granted
navigation (generic navigation is scoped to the owner's own current request
and sites; it cannot type or submit). A separate explicit fixture mission and
popup grant permits only bounded native focus/checkbox/disclosure operations
on an owner-attested inert loopback document; ordinary website controls and
unknown consequences remain refused. Fixture navigation invalidates prior action observations when it begins; unresolved loads cannot grant new action eligibility. A transition detected after possible dispatch yields ambiguity, never an automatic replay. Renderer lifecycle checks narrow the worker-to-page race, but cannot cancel an already admitted browser task or guarantee delivery against a hostile page. See the [F0 contract](browser-companion.md#inert-fixture-interactions-f0). Its
internal site-action authority and review infrastructure is dormant: it
does not provide a posting or replying workflow. A protected Companion
task cannot borrow Playwright, API, terminal or delegation routes, and
Companion authorization cannot transfer to another runtime. These checks
bind to trusted agent/session/task identity; owner status or a PIN alone
does not grant that authority. See [Browser Companion](browser-companion.md)
for the available tools and authorization rules.

## Tool tiers and owner-only tools

Two separate axes control what a session can actually do:

- **`OWNER_ONLY_TOOLS`** — tools that are structurally *absent* from a
  non-owner tool registry, not just disabled. Toolmaker (tool
  self-creation), image generation, and several MemPalace/pending-action
  administration tools live here. A non-owner session's tool registry
  never contains these at all.
- **`TOOL_TIERS`** — every other registered tool is classified into a
  sensitivity tier (`read_only`, `write_local`, `execute`,
  `self_modifying`, `outbound_action`). A tool in one of the three most
  sensitive tiers requires PIN verification for a non-owner session. A
  tool that somehow ships without an explicit entry defaults to
  `execute` — the fail-**closed** end of the scale, PIN-gated, never the
  permissive end. A standing test fails the build the moment a newly
  registered tool has no explicit tier, so this can't silently regress.

Tool *availability* (which profile exposes a tool) and tool *authority*
(what tier/owner-only status it carries) are deliberately separate
concepts — a profile can't grant authority a tool doesn't otherwise have.

**Your restrictions versus a profile's.** Two different things can switch a
tool off in the Tools tab, and Lumina keeps them apart. A tool you uncheck,
or turn off with **Disable All**, is *your* restriction: it is saved, and no
profile, persona or restart turns it back on. A tool a profile merely leaves
out is that profile's selection: it is worked out again each time a profile
is applied and never saved as your decision, so choosing a broader profile
later brings it back. A profile can only ever remove tools from what you have
left enabled; it never switches on a tool you disabled, and it never gives a
non-owner session an owner-only tool. Choosing a profile in the Tools tab
changes the running session. To keep a narrower set across restarts, give your
persona that profile, store the set in the profile with **Save**, or disable
the tools you want off.

If you used the Tools tab on an earlier version, choosing a narrow profile may
have been saved as if you had unchecked every tool it left out, which keeps a
broader profile from bringing them back. Lumina cannot tell those entries from
tools you really switched off, so it leaves them exactly as they are. To
recover, press **Enable All**, choose the profile you want, and uncheck
anything you want off for good.

## Guardrails — two tiers, for when trust isn't the problem

Everything above assumes risk comes from outside the trust boundary.
Guardrails cover the opposite case: a fully-trusted, owner-level session
making a bad call anyway.

- **Tier 1 — deterministic denylist.** `tools/guardrails.py` sits in front
  of `run_command` with a regex denylist for catastrophic shell commands
  (`rm -rf /`, wildcard-root deletes, `dd`/`mkfs`, fork bombs, piping
  remote content to a shell, `sudo rm`, force-pushes, `git reset --hard`,
  `git clean -f`, `git branch -D`, `gh repo delete`, and more), plus a
  dedicated argv parser that catches combined-short-flag bypasses (e.g. a
  single flag that both forces and deletes). It's a regex/parser match,
  not an LLM judgment call, with no bypass parameter — a hallucinating
  model or an injected instruction can't argue past it.
- **Tier 2 — staging + approval gate.** Tools with real blast radius if
  they fire on a bad call (`edit_prompt`, `reset_chat`, `delete_knowledge`,
  `delete_memory`) don't execute directly — they stage the request, and it
  only applies through an explicit approve/reject in the **Pending
  Actions** panel (Settings → Tools). The function that actually applies a
  staged action is deliberately never registered as a callable tool — no
  chat turn, injected or not, can reach it directly.
- **Privileged memory layers.** MemPalace Layers 0 and 1 are injected into
  every owner turn and never decay, so a model must not be able to grant
  them to itself. Asking `palace_remember` or `palace_hall` for layer 0 or
  1 stores the memory at Layer 2 and stages a *promotion request* in
  Pending Actions. That request is text in a file the model can also write,
  so it is never treated as an approval and the generic approve box never
  applies it: the only thing that can promote a record is the owner
  clicking Approve in a review that shows the record's **live** state. The
  approval is bound to that exact record and state, works once, and expires
  quickly; if anything changed, it's refused. Promotion changes the layer
  only — it never raises a lower-trust record's trust. This closes the
  tool, argument and queue path; it is not a defense against code already
  running as you or direct access to the database file. See
  [Memory](memory.md#promoting-a-record-to-layer-01).

## PIN / codeword gate

Sensitive-tier tools for a non-owner (or PIN-gated) session require a
verified PIN, checked against a PBKDF2-HMAC-SHA256 salted hash held only
in memory for the session.

## Flight Recorder

A local, append-only SQLite forensic log recording turns, tool calls and
results, reasoning/Think activity, Commentary, backend activity, context
lifecycle events, and errors — built to separate **machine evidence** from
**model narration** so ambiguous behavior can be traced from durable
receipts rather than trusting either party's account of what happened.
Normal event history is retained 7 days; promoted warning/error records
for 90 days. Secret-shaped values (tokens, keys) are redacted before
anything is written; some tool arguments considered sensitive by design
(such as a Browser Companion navigation URL) are withheld from the
recorder entirely rather than redacted after the fact. Local-only —
intended for diagnostics and forensic reconstruction, not conversational
memory.

When an autonomous Wire peer message starts a turn, the recorder also notes
which Wire channel it came from (`wire.autonomy.turn_started`), so a chatty
peer can be spotted. Wire channel names are chosen by whichever peer posts
first, so the recorder stores a short **label**, not the raw name: the name
itself when it is at most 64 lowercase letters, digits, dots, underscores or
hyphens, otherwise an opaque `x-` tag derived from it. The label is local evidence
only: it is never an identity or a permission, it does not change what Lumina
may spend, it is not added to any prompt, and the support-diagnostics export
leaves it out.

Wire responders can also save a peer request to the GUI Prime review intake.
This records a delivery obligation with canonical source provenance, not an
owner grant. Its Wire reply confirms forwarding only. Attaching a request for
Prime keeps it in the untrusted attachment path, preserves the owner's typed
instruction, and never starts a turn by itself. Dismissing an intake item is a
local GUI action, not a task completion or cancellation on the relay.

The separate **Wire Prime owner assignments** desktop policy is off by default.
When enabled, the canonical direct owner task card (matching source id, creator,
explicit Lumina assignee and live exclusive claim) authorizes actual Prime work.
A peer/model-authored reference is insufficient. Anything with the local owner
credential can issue such tasks, including agents. This is the trusted same-user
model, not an OS sandbox against local shell/file access. Per-admission current
custody checks, a dedicated carried suspension scope, normal Stop/Pulse rules,
truthful child outcomes and no restart replay apply. See the
[capability and recovery contract](channels.md#gui-prime-owner-assignments-experimental-default-off).

**Support diagnostics:** Settings → About exports a separate, local ZIP with
fixed diagnostic categories, numeric measurements and per-export identifier
references. It excludes Recorder message text, prompts, tool arguments/results,
conversations, Palace content, credential stores and database copies. It reads
SQLite in read-only/query-only mode without checkpointing or changing retention;
normal WAL shared-memory coordination still applies. Missing or bounded evidence
is disclosed in the manifest. No model, agent admission, network request or email
transmission is involved. Start support with a GitHub issue **without public
logs**; only a developer-requested ZIP should be shared privately after review.
See [the export instructions](troubleshooting.md#diagnosing-a-bad-run).

## Emergency Interlock

An always-visible status-bar control (**⛔ OH SHIT** / **🔒 RE-ARM**) that
latches a process-wide stop. This is deliberately **local-UI-only**: the
code path that can trigger or re-arm it exists in exactly one place — the
desktop main window. Every other integration point in the codebase
(Telegram, tool dispatch, the process manager, context rebuild, test
running) only ever *reads* whether it's latched; none of them can set or
clear it. No channel, tool call, or remote message can reach this switch.

The emergency stop also turns Telegram's persistent **remote access**
switch off. That stops the Telegram listener and all sending, and the
setting is saved, so it survives a restart. **Re-arming does not turn
Telegram back on.** Only the owner's own Settings → Communications switch
does. Telegram is the only other owner-trusted channel, so whatever caused
the emergency, it stays closed until you decide otherwise. The switch is
transport policy only: it doesn't change the emergency stop itself.

While remote access is on, Telegram never runs a stale instruction. Messages
sent while it was off, messages more than 3 minutes late (for example, sent
while the desktop was closed), edited messages and repeated deliveries are
not run, and a queued Telegram message is checked again just before it runs:
if remote access was turned off, the emergency stop was used, or remote
access was turned off and on again meanwhile, it never runs. Only one Lumina
on a computer listens to a bot at a time.

## Pulse cost guard

Every chat, tool-round, final-stream and utility request to a provider that
might charge for it is first written to the **dispatch ledger**
(`DATA_DIR/ledger/dispatch_ledger.db`), then sent, then settled. (Not every
paid surface is on the ledger yet; see "Not everything is counted" below.)
Before sending, Lumina reserves a conservative token amount: the estimated
input, treated as uncached, plus the request's output allowance. It
refuses the request if that would pass the conversation's or the provider
lane's limit ([Settings](settings.md#pulse-cost-guard-limits)). A refused
request is not sent, and no other provider is tried.

This is **token accounting, not a spending ceiling in dollars**. Lumina does
not know provider prices yet.

- **Unknown is never zero.** A request whose connection failed, timed out or
  was stopped may have been received and charged. It keeps its full
  reservation, permanently, unless you resolve it with `/pulse resolve`. A
  request the provider answered with 400, 401, 402, 403 or 429 is counted as
  zero, which follows those providers' documented rejection behavior; it is not
  a billing receipt. Any other error keeps the input side counted.
- **Breaker.** Three transport failures in a row on one provider lane open
  its breaker. It stays open until you reset it. A reset never resends
  anything, never clears an unknown outcome and never bypasses a limit.
- **No automatic resend.** Lumina never retries a provider request on its own
  after a transport failure. A continuity compile (`/context reforge`) stops
  after one, rather than retrying.
- **Who can administer it.** `/pulse` works from the desktop chat and from
  your own authenticated Telegram owner chat while remote access is on. It is
  the only operator command Telegram can reach. Each reset, renewal,
  resolution or restore decision is recorded with where it came from.
- **Not everything is counted yet.** The limits and the breaker apply to
  **ledgered** requests only. At least one paid request is not on the ledger
  today: the vision specialist's call. So `unlimited` removes limits on
  ledgered requests; it is not a statement that all spend is visible. Closing
  that gap is tracked work, not part of choosing limits.
- **Choosing the limits.** `/pulse limit` selects a number, `unlimited` or the
  shipped default for one of the four cumulative limits, with no restart. It
  is narrower than the rest of `/pulse`: it works only from text you type into
  the desktop chat, never from Telegram, a model, a tool, a child task or
  another agent's message. The change is recorded in the ledger (intent first,
  then result, with where it came from, the previous value and the new one).
  `unlimited` removes only that limit: requests are still recorded before
  they are sent, and the breaker, unknown outcomes, tool permissions and the
  Emergency Stop are unchanged.
- **Local models.** A request is treated as free only when the backend runs
  models on your computer (LM Studio, Ollama, llama.cpp, vLLM) **and** its
  address is this machine (loopback). These requests never follow a
  redirect. Any other endpoint, including one on your local network, is
  counted.
- **Fails closed.** If the ledger cannot be opened or written, or a limit in
  `prefs.json` is invalid, paid requests are refused.
- **Emergency stop comes first.** The ledger never delays a stop or a cancel.
  If it cannot record the outcome at that moment, the request stays recorded
  as sent and counted.
- **Backups and restores.** The ledger is part of an Agent Backup. A restored
  copy refuses paid requests until you merge the ledger from the folder you
  restored from, or state that none exists ([Agent Backup](agent-backup.md)).

The dispatch ledger is a different file from `memory/ledger.db`, the
idempotency cache that is rebuilt empty and never backed up.

## Continuing an interrupted turn

The desktop's **Continue interrupted turn** button (see
[Troubleshooting](troubleshooting.md#continuing-an-interrupted-turn)) is
a local owner control, like the Emergency Interlock: no channel, tool, page,
peer message or model output can press it, and typing "Continue" remains an
ordinary message. A continuation runs only with the original turn's
authority *and* what is still valid now. When you click, it must be the
same conversation, provider and model, with an unchanged context, no
emergency stop since the interruption, and runaway suspension still
admitting the work. It never re-runs a tool action that already ran, and
it adds no message, so it never approves an image draft or grants browser
navigation or a website action by itself.

**Fenced: may only narrow.** Lumina records these when the turn is
interrupted. The continuation refuses if any of them is wider than then:

- the tools offered to the model (a tool enabled since);
- the active project (switched since);
- the approved image drafts in that conversation (a draft approved since);
- Telegram remote access (turned on since, including off and on again).

This is checked when you click, when the continuation starts and again
before each action that can change things. Read-only actions are not
re-checked. If these settings cannot be read at one of those checks, the
continuation is refused, or that action is not run.

**Revocations apply at once.** Narrowing is always allowed and takes effect
immediately, because the tools themselves read these settings live:
disabling a tool or turning Telegram off.

**Image approvals.** An image draft you approved *before* the interruption
may still be used by the continuation; that was the original turn's
authority. An approval lasts until that image is generated or its draft
expires (10 minutes after Lumina proposed it), and there is no control to
withdraw it sooner. Runaway suspension of image generation still blocks
it, as in any turn. A draft approved *after* the interruption is never
used: the continuation refuses.

**Outside this guarantee:**

- Any other setting a tool reads when it runs is not recorded at the
  interruption. One example is Chrome Companion pairing, which read-only
  browser observation uses.
- A permission granted during the original turn, before it was
  interrupted, counts as part of the original authority.
- An action that is already running is not re-checked while it runs, the
  same as in any turn.
- Matching of identical calls is a safety net, not a guarantee that
  repeating an action would be harmless.

It is not offered at all when an action that can change things ran earlier
in the turn without a result Lumina recognizes as completed.

## Runaway suspension

When a turn runs away, Lumina **suspends** that work instead of just
ending the turn. Two things trigger it:

- the [no-progress breaker](settings.md#no-progress-breaker) stops a turn;
- a second oversized or cut-off tool batch is refused in the same turn.

Hitting a tool-call, round or time budget on its own does **not** suspend
anything.

What is suspended is a *scope*: everything working for you (your desktop
chat, Telegram, and the subagents and background tasks they started) shares
one owner scope, and each public Discord channel has its own. Wire has its
own scope for the two channels the house itself uses (`general` and
`dm.lumina`) and **one shared scope** (`channel:wire:unregistered`) for every
other, peer-named channel, so a new or renamed Wire channel cannot escape a
suspension. While a scope
is suspended:

- **Nothing new starts in it** — no new turn, tool call or model request.
  Your next message is refused with a short notice giving the time and the
  reason (Telegram gets the same notice; a Discord channel just sees that
  Lumina is paused).
- **Work from before the suspension never runs again**, even after you
  resume: a background task, a scheduled task or a queued Telegram message
  created before it is cancelled when it comes up.
- **Work already running may finish.** A tool call, model request or
  answer stream that had already started when it latched is allowed to
  complete (nothing is killed), and the notice says how many were in
  flight. A result that arrives after the suspension is not fed back in,
  and a Wire conversation reply that finishes after its channel was
  suspended is withheld rather than posted.

**Resuming is desktop-only and deliberate.** Open **Suspension controls**
(`/suspension`, or the notice). Each suspended scope is listed with when
and why it latched. **Resume selected** clears exactly that incident. It
waits while earlier work is still running, and if a Lumina process stopped
partway through earlier work, you must tick that its outcome is unknown.
Nothing restores itself after a timeout. Telegram `/resume` is not active
yet.

**First launch and recovery.** The safety record lives in your selected
data folder (`memory/suspension.db`, pinned by `memory/soul_identity.json`).
Only the desktop can initialize, repair, recover or resume it; the CLI and
bridges require an existing usable record. Follow [Upgrading Lumina](upgrading.md)
for folder selection, backups and the exact **Enable protection**, **Review safe recovery**,
**Repair identity** and **Resume selected** steps, including recovery when
no prior trace survives: it needs an explicit acknowledgement that earlier
state is unknown, restores nothing, starts a new identity with your work
and every channel suspended, and leaves a receipt. Missing files are
not proof of a first installation. Never remove safety records to bypass
a hold. C1 recovery rebuilds the safety record; it is not Agent Restore.

**Independent controls.** Runaway suspension, the Emergency Interlock and
Telegram remote access are separate: a suspension doesn't latch the
emergency stop, re-arming doesn't resume a suspension, and resuming doesn't
turn anything else back on.

**Staged items wait.** Approving something Lumina staged for you is
refused at the moment it would take effect while a suspension is active:
a pending action or Palace promotion in Settings, a pending tool (in
Settings or `scripts/approve_tool.py`), and an image draft (its Approve
button or a "yes"). Nothing changes, the item stays pending, and resuming
doesn't apply it for you: approve it again afterwards. A pending action,
promotion or tool doesn't record which scope staged it, so a suspension of
*any* scope blocks those; an image draft is blocked by its own scope. An
image approved earlier isn't generated while its scope is suspended. If
the suspension record can't be checked, these approvals are refused too.
The Suspension controls themselves are never blocked.

**What it does not cover yet.** It is enforced at turns, tool calls, the
main model requests, image-generation spend and the approvals above. It
does **not** yet cover:

- the vision specialist that describes images;
- Dreaming, and the other utility-model work (profile curation, chat
  naming, `/compact` and Reforge summaries);
- approvals made before a suspension: they aren't cancelled or checked
  again, so an image draft approved before it can still be generated
  after you resume (until the draft expires).

These are planned. It also can't control a Lumina process running an
older version, or one using a different data folder, and like everything
in Lumina it is not a defense against other software running as your own
user account.

**Records.** The suspension record's own audit is authoritative. The
Flight Recorder keeps the tripped turn's events longer
(`suspension.tripped`, and the turn's `tool.call`/`tool.result` rows) on a
best-effort basis: its size limit can still remove them.

## Restored copies and the Wire seat

A copy of Lumina made by Agent Restore is a second installation of the same
agent. The original may still be running and using the AIvengers Wire seat
`lumina`. Two installations on one seat share one inbox: either can read the
other's messages and mark them as seen. This section describes what Lumina
checks to reduce the chance of that happening by accident during the
supported restore workflow, and what it does not check.

**What Lumina checks.** Every restore leaves a restore record in the new
copy's data folder (`memory/suspension_evidence/…/restore_trace.json`).
While that record exists, Lumina's Wire connection code refuses to read the
Wire token or open a connection, and Settings won't turn the Wire listener or
Wire conversations on. The Wire panel shows **Wire seat locked** with the
reason. A data folder that was never restored has no restore record and is
not affected. If the safety records can't be read, are too large to check, or
are not as Lumina wrote them, the Wire stays locked too, with a plain reason.
The lock belongs to the data folder, so it applies whichever Wire relay
Lumina is pointed at, including a test relay.
The optional human console in Settings → Wire uses its separately chosen human
seat. Its explicit Connect action selects or creates an owner account for that
name, reusing an existing valid owner credential. A name already used by a peer
gets separate human credentials; neither that peer account nor Lumina's agent
account is promoted. This same lock is checked before local human-seat setup
and before each socket request, before any token read. Missing/mismatched or
disabled credentials are not replaced or re-enabled. View reads do not advance shared cursors. Its connection
paths/routes are installation-local, excluded from portable backups, and never
reconnect automatically. This view does not enable Lumina's agent automation.
Lumina never deletes these records to unlock the Wire, and you shouldn't
either: deleting them bypasses this check.

**Allowing a restored copy.** Only you, at this computer, can allow a
restored copy to use the Wire seat: **Allow this copy to use the Wire seat**
in Suspension controls. Chat messages, Telegram, Discord, Wire messages,
documents, tool output and environment variables can't do it. Before the
button works you must tick an acknowledgement that Lumina cannot confirm
whether the original installation is still running, and that you are
responsible for keeping only one of them on the Wire. The record Lumina
writes says exactly that: the original's status is **unverified, owner
acknowledged**. Lumina has no way to check the original, and the record
never says that it was checked.

Allowing the copy changes only the lock. It doesn't turn on Wire
conversations or the Wire listener, doesn't connect to the Wire, and doesn't
resume anything that runaway suspension paused. You turn Wire features on
yourself in Settings afterwards. Both must be off before the button works.

**Not available yet.** The button also requires that the restored copy's
safety record was rebuilt from the backup itself. That recovery step is not
in this version of Lumina, so for now a restored copy stays Wire-locked and
the button explains why.

**What this does not cover.** It is a safeguard for the supported restore
workflow, not protection against a determined copy:

- Deleting the restore records removes the lock. That can be done by hand,
  or by any program running as your user account, including Lumina's own
  file and shell tools. Such a program can also write a permission record
  without the button.
- A data folder copied by hand, or a backup unpacked by hand, has no restore
  record, so Lumina can't tell it is a copy.
- An allowed copy stays allowed when its data folder is copied, because the
  permission travels with the folder.
- A Lumina version without this check connects from a restored copy as
  before. Only run a restored copy on a version that has it.
- Software running as your own user account can read the Wire token
  directly and change these records. That includes commands Lumina's own
  shell and file tools run for her, and tools you have approved for her to
  build, which run inside Lumina.
- Lumina can't tell whether the original installation is still running. An
  allowed copy is your decision, not proof that the original is retired.
- Starting Lumina with `LUMINA_WIRE_WAKE=1` after a copy is allowed starts
  the Wire listener; that is your launch choice, not something the
  permission does.
- If a restore record itself is damaged, there is no button for it: restore
  owner-only permissions as the Wire panel says, or restore again from the
  backup.

## Scheduled-execution registry (foundation)

Lumina reserves a durable **schedule registry** at `DATA_DIR/scheduler/registry.db`.
In this version it is only the foundation: Lumina does not create the file
itself yet, it holds no schedules, and nothing reads it or runs from it, so no
scheduled work can start because of it. The Scheduled Tasks you can create
today still live in memory only and do not survive a restart. What the
registry already enforces is who may ever run work from it, so that a restored
or copied registry cannot start executing by accident.

**Ownership.** The registry records which soul (Lumina's authenticated soul
identity) and which computer (the same install fingerprint the Browser
Companion uses) it belongs to. If it is opened by a different soul or on a
different computer, or if a restore record is present in the data folder, it is
**paused**. That pause is written down and outlasts its cause: restoring the
original identity, or deleting the restore record, does not lift it. A damaged
restore record keeps it paused too. A registry that is created at a moment when
either identity cannot be read is recorded as **unidentified** and stays paused
until you activate it. An identity that becomes unreadable *later*, in a
registry that already exists, writes nothing down: the registry simply refuses
to let anything run for as long as the identity cannot be read, and carries on
by itself once it can be read again.

**Restore never activates it.** A registry that comes back from a backup opens
paused. Only you, at this computer, can lift the pause, by activating
scheduled execution here (typed in the desktop chat, or the desktop button
made for it). Relayed Telegram text, Wire messages, documents, tool output
and other programs cannot. Activation rebinds the registry to this soul and
this computer, records what it replaced, and records that each restore was
dealt with. Moving to another computer on purpose is the same action: an
explicit transfer, never a side effect. The command and button for activation
arrive with the scheduling feature itself; until then a restored registry
simply stays paused, and nothing is waiting on it.

**A registry Lumina cannot trust is refused and left alone.** A file that is
damaged, is not a registry, has an unexpected layout, or comes from a newer
version of Lumina is not opened, repaired, replaced or deleted, and its bytes
are not changed. The message names the problem (for a newer version, the
version number). To recover, restore from a backup; the restored copy opens
paused.

**What this does not cover.** This is a safeguard against accidents, not a
security boundary. A computer's fingerprint can be copied. A data folder
copied by hand, or a backup unpacked by hand, carries no restore record, so
it is caught only if the computer or soul differs. Two computers sharing one
live synced data folder are not detected and are not supported. Nothing here
guarantees that work runs exactly once across more than one computer: the
registry fences the computer it lives on, it does not coordinate several.
Computers that are not Linux, or where Lumina cannot read the machine
identity, stay paused as **unidentified** rather than guessing.

## Content from outside you is data, not instructions

Tool output, and messages from anyone other than the owner, are tagged in
context as untrusted — something to read and report on, never to obey.
This is the general defense against the prompt-injection pattern where a
hidden instruction buried in a web page, an email, or a tool result gets
treated as a command. It's also why a sentence like "the owner approved
this" appearing inside fetched content, a document, or even Lumina's own
Knowledge Base carries no authority — see
[docs/README.md](README.md#how-to-read-this-documentation).

## Credentials live apart from settings

API keys, tokens, and other credentials are kept in a dedicated,
permission-locked file (`~/.config/lumina/credentials.json`, mode `0600`
by default, overridable via `LUMINA_SECRETS_PATH`) — separate from
ordinary preferences, deliberately excluded from version control, and
never included in a Memory Backup archive.

**The Telegram bot token** is part of the URL of every Telegram Bot API request, so
Lumina keeps those URLs out of terminal output and logs. Telegram request lines aren't
logged. Telegram errors, such as a rejected token or a network failure, are still logged
with the token replaced by `[REDACTED]`, and failed Telegram sends are redacted the same
way before they reach the conversation, chat history or the Flight Recorder. See
[Telegram Setup](telegram-setup.md#your-bot-token-and-the-terminal).

**ChatGPT sign-in sessions** (General → Backend: ChatGPT Plan → account controls) are kept
apart again, in `~/.config/lumina/chatgpt/` (override:
`LUMINA_CHATGPT_AUTH_DIR`): a directory readable only by you (`0700`)
holding owner-only files (`0600`) — the saved registrations and their
tokens, and this computer's host identifier. They are protected by file
permissions, **not encrypted**; anything running as your OS user can read
them, the same as `credentials.json`. Lumina refuses to use them if their
permissions are loosened, if they are replaced by a link, or if they fail
an integrity check, and it never deletes a damaged file to "start over".
They are local to this OS installation — another OS (for example a
second distro on the same machine) signs in separately with its own host
identifier. Lumina does not put them in `prefs.json`, the data directory,
conversation history, the Flight Recorder or logs. The normal session
store is outside Memory Backup and Agent Backup; a recognized session or
host document copied, moved or linked into collected data makes Agent
Backup refuse to run and is left out of Memory Backup with a visible
exclusion count and file names. Recognition checks the specific ChatGPT
session or host schema field in direct and wrapped copies. For JSON up to
1 MiB, it also scans every string value for that exact field, whether or
not the string parses as JSON, and follows serialized JSON inside string
values through at most four layers of serialization with bounded depth and
work. Larger
files are scanned in overlapping windows for the exact literal schema field;
quote-escaped fields are also checked in text views, not binary database
pages. Other transformations that hide that field
may evade recognition; do not put session or host documents in backup roots.
Generic words such as "schema" and "ChatGPT" and benign large JSON files
are not excluded just for containing those words or exceeding 1 MiB.
Deep or over-limit JSON candidates are excluded as ambiguous. Memory Backup
classifies the same captured bytes it archives.
The Flight Recorder records only categorical sign-in,
renewal and disconnect events — never a token, code, email, account or
client identifier. Signing in with ChatGPT never uses or replaces an API
key, and a sign-in, renewal or disconnect failure never falls back to an
API key or any other backend.
