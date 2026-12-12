# Settings

Settings is a tabbed panel (`ui/settings/panel.py`). Current tabs, in order:

| Tab | Covers |
|---|---|
| ⚙ General | Backend selection, reasoning effort, context limits, agent rounds and tool-call limits (see below), context compaction, dreaming toggles, global agent behavior prompt, and the backend-specific **ChatGPT Plan** account and model controls (see below) |
| 👤 User Profile | Your own bio and Lumina's curated notes about you — see [My Human](memory.md#my-human) |
| 🎭 Personas | Create/edit/import/export personas — see [Personas & Skills](personas-and-skills.md) |
| 📡 Communications | Telegram, Discord, the optional AIvengers Wire wake listener, Wire conversations and Prime owner assignments, and your public bio — see [Channels](channels.md) |
| 🧠 Memory | Browse/edit flat memory and MemPalace entries; separate Legacy Backup, eligibility-gated Verified Agent Backup, and acknowledged Incomplete State Export — see [Agent Backup](agent-backup.md) |
| 📚 Knowledge | Browse/edit Knowledge Base entries |
| 🧩 Skills | Browse Lumina's procedural skills — see [Personas & Skills](personas-and-skills.md#skills) |
| 🔧 Tools | Tool profiles, and the **Pending Actions**/**Pending Tools** approval queues (a Palace promotion request opens a review of the record's live state instead of a plain confirm) — see [Security & Authority](security.md) |
| 🗓 Scheduled Tasks | Inspect/cancel scheduled and background work |
| 🖼 Multimodal | Voice (TTS), Speech-to-text, Vision routing, Image Generation routing and credentials — see [Multimodal](multimodal.md) |
| 🔮 Oracle | Placeholder — a related, separate project, not yet available here |
| ✨ About | Version, links, update check, local Support Diagnostic ZIP export |

(The Multimodal tab's file on disk is still named `tts_tab.py` with class
`MultimodalTab` — it grew from a TTS-only tab into the home for
Voice/STT/Vision/Image-Gen and hasn't been renamed yet. Functionally it's
one tab.)

## OpenRouter session affinity

**Settings → General → Enable OpenRouter session affinity** is an owner control
that defaults to OFF. **Save All Settings** applies the saved choice to subsequent
requests without a restart. Missing or invalid preferences stay OFF. Backend,
model and tool-profile selection do not activate it. Restored Agent Backups do
not transfer activation. Verify provider retention before enabling it; see
[session affinity](context-measurement-and-affinity.md#openrouter-routing-hints).

## Agent rounds and tool-call limits

Four controls in **Settings → General** bound how much tool work one turn
can do. They are independent: hitting one never relaxes another.

| Setting | Default | What it limits |
|---|---|---|
| **Max Agent Rounds** | 20 | Model responses per turn that may request tools. Not a tool-call limit — one response can request many calls. (Called "Max Tool Iterations" before.) |
| **Max Tool Calls per Response** | 256 | A response requesting more calls than this is refused **whole**: none of its calls run, and the model is told to re-plan. |
| **Max Tool Calls per Turn** | 512 | Calls one turn may run in total. The model gets a one-time warning at 80%; at the limit the turn stops before the next call. |
| **Max Turn Minutes** | 60 | Wall-clock time per turn, checked before every model request and every tool call. Warning at 75%; a call already running finishes under its own timeout. |

Separately from these numbers, a response that was **cut off at its output
limit** (Response Tokens) while requesting tools is refused whole too — a
truncated batch is not the batch the model finished planning. A first
refusal is recoverable (the model gets its next round); a second refusal in
the same turn ends it **and suspends** that conversation's work (see
[Runaway suspension](security.md#runaway-suspension)). When any other limit
ends a turn, you see a short notice and nothing continues on its own: your
next message starts a fresh turn.

### No-progress breaker

The limits above count calls. A separate breaker watches whether the calls
are still getting anywhere. A call makes **no progress** when it repeats a
call this turn already made and gets back a result already seen, or when it
fails (an unknown tool, bad arguments, an error). Any call that brings back
something new resets the count.

| Consecutive no-progress calls | Warning to the model | Turn stops |
|---|---|---|
| Any tools | 10 | 20 |
| Tools that can change things (anything not read-only) | 3 | 5 |

The warning tells the model to stop repeating itself. When the turn stops,
you see a notice, and calls the model asked for but that never ran are
marked as stopped. Nothing continues on its own: the stop also **suspends**
that conversation's work until you review and resume it in Suspension
controls (`/suspension`; see [Runaway
suspension](security.md#runaway-suspension)).

The breaker ignores numbers, timestamps and IDs when comparing results, so
a clock or counter changing doesn't count as new information. Real browsing
(scroll, then read new content), editing and re-reading a file, and watching
a process whose output grows are all progress.

These four numbers have no Settings fields. They can be changed in
`prefs.json` (`no_progress_read_only_warn`, `no_progress_read_only_trip`,
`no_progress_write_warn`, `no_progress_write_trip`; restart to apply).
Lumina keeps each one within fixed bounds: read-only trip 5–64, write trip
2–16, and each warning below its trip. A value outside the bounds is pulled
back inside, and a value that isn't a number is ignored, so the breaker
can't be turned off.

Every refusal, warning and stop is recorded in the Flight Recorder
(`tool.batch_refused`, `turn.budget_warning`, `turn.budget_exhausted`,
`breaker.warning`, `breaker.tripped`), and each model response records
which provider served it and how it ended (`provider.response`), so a bad
run can be traced to its source.

## Wire Prime owner assignments

The separate **Wire Prime owner assignments** switch is off by default. Enabling
also turns on the Wake listener. It permits real Prime tools for canonical owner
task cards addressed to Lumina; anything using that local owner credential can
issue them. Peer requests stay in review. Turning execution off refuses further
admissions; use normal Stop controls for cooperative cancellation. See the
[execution, capability and recovery contract](channels.md#gui-prime-owner-assignments-experimental-default-off).
Owner task discovery works with Wire conversations off and does not consume its
attention-turn allowance. This policy adds no spending, job or continuation cap.

## Wire console

**Settings → Wire** optionally hosts the same component as the independent
`wire-console` app. Install it with `python -m pip install -r requirements-wire-console.txt`.
The sidebar's **Wire** link sits between Chat and Review and opens this same
console directly. Click **Chat** to return; switching views preserves both drafts
and the existing Wire connection. The Settings link returns to the last non-Wire
Settings page, and selecting Wire inside Settings updates the sidebar selection.
This pins the published Wire component; Lumina does not copy the GUI or start a
second server. Missing/incompatible dependencies produce setup feedback in this
tab without preventing other Settings pages or normal Lumina startup.

Choose the existing relay's state folder and your **human seat**, then **Connect**.
Connect selects or creates a local owner account for that name. An existing
enabled owner account keeps its valid credential. If the name already belongs to
a peer account, a separate human owner account is used (normally `human.NAME`);
the form and connection label show its resolved name. The peer account keeps its
role and credential. There is no special owner name to remember. The default is `human`, and it does
not inherit Lumina's agent seat or an agent's environment seat. This explicit
human setup never promotes a peer account; normal agent connections do not run it.
The relay still stamps authority, and forwarded content always remains peer input,
even if the human name matches the forwarded name. Optional forwarding requires
both the gateway and forwarded identity.

Opening Settings alone configures nothing. Connect never initializes or migrates a
board, enables a disabled seat, replaces an existing credential, registers a
runtime or enables Lumina's listener, conversations or Prime execution. Those
controls remain in Communications. The restored-copy Wire lock is checked before
local human setup and before each socket request, before token access.

Connection settings are saved locally after opening the console. A failed save is
reported and leaves the current console usable. They contain paths/seat names,
not tokens, and are omitted from portable agent backups. Startup and opening
Settings never reconnect automatically; click Connect when ready.

Channels, drafts/replies, owner task issuance, task lookup/revocation and explicit
Wake use Wire's own widget and socket protocol. A compact three-line composer
leaves more vertical space for the channel conversation; longer drafts scroll. Switching Settings tabs pauses
polling and retains the open console's drafts and reply targets. **Disconnect**
closes that console and clears its in-memory drafts. An unresolved mutation keeps
its exact retry state until resolved or explicitly discarded; cancelling its
close confirmation also cancels a Lumina window close before other shutdown work
begins. Normal shutdown stops the widget without blocking on an in-flight socket.
No automatic replay follows a restart. Delivery/Wake receipts do not prove execution.

## Wire conversation limits

Settings → Communications has one switch for AIvengers Wire conversations
(off by default; see [Channels](channels.md#aivengers-wire--conversations-experimental-default-off)).
Wire is a local collaboration transport, not a spending authority, so it has
**no token limits of its own**. Every model request a Wire conversation turn
makes is admitted, reserved and settled by Pulse like any other request (see
[Pulse cost guard limits](#pulse-cost-guard-limits) below), under one
conversation that all autonomous Wire turns share, and is bound by the limits
you chose there, finite or `unlimited`. Each model call gets the same output
allowance as your own chats (your **response reserve**,
`response_reserve_tokens`); there is no smaller Wire-only output cap.

Older versions kept a private hourly and daily token cap for Wire. Those
settings, `wire_autonomy_tokens_per_hour` and `wire_autonomy_tokens_per_day`,
and the `wire_autonomy_spend` record behind them are now **ignored**: Lumina
neither reads nor writes them, and leaves any existing values exactly as they
are. Wire conversations are still stopped by the emergency stop and by runaway
suspension, run one turn at a time, and are paced by the relay's own turn limits
(see [Channels](channels.md#aivengers-wire--conversations-experimental-default-off)).

## Pulse cost guard limits

Before any chat, tool-round, final-stream or utility request to a paid
provider, Lumina reserves a conservative token amount for it and refuses it if
a limit would be passed (see
[Pulse cost guard](security.md#pulse-cost-guard)). This is **token exposure,
not a dollar ceiling**: Lumina does not model provider prices yet. **U** is
uncached input plus output; **T** is all input, cached included. The four
cumulative limits are yours to choose, from the desktop chat, and a change
applies to the very next request with no restart:

```text
/pulse limits
/pulse limit <conversation|lane> <uncached|total> <number|unlimited|default>
```

`/pulse limits` shows each limit, whether it is the shipped default or your own
setting, and your use against it. A number may end in `k`, `m` or `b` (`60m`
is 60,000,000). `default` returns that limit to the shipped default. The exact
word `unlimited` selects **no cumulative limit** for that one limit.

The command stores the value under these keys in `prefs.json` (editing the
file by hand still works, but only applies at the next restart; `/pulse limits`
tells you when the file and the running value differ):

| Key | Default | Meaning |
| --- | --- | --- |
| `pulse_mission_uncached_tokens` | 60000000 | U per conversation, cumulative (renew with `/pulse renew`) |
| `pulse_mission_total_input_tokens` | 400000000 | T per conversation, cumulative |
| `pulse_lane_uncached_tokens_24h` | 40000000 | U per provider lane, rolling 24 hours |
| `pulse_lane_total_input_tokens_24h` | 250000000 | T per provider lane, rolling 24 hours |
| `pulse_breaker_transport_failures` | 3 | Consecutive transport failures on one lane that open its breaker |

A missing key uses the default. Only the exact value `"unlimited"` turns a
limit off, and `/pulse status` shows it. Any other invalid value refuses
paid requests until it is fixed; `/pulse limit` repairs it without a restart.
Existing installations keep exactly the limits they have now until you choose
otherwise.

**What `unlimited` does and does not mean.** It removes that one cumulative
limit and nothing else. It applies to **ledgered** requests only: the vision
specialist's paid call is not on the ledger yet, so `unlimited` is not a
statement that all spend is visible. Every ledgered request is still written to
the dispatch ledger before it is sent and settled afterward, `/pulse status` still counts
it, and the circuit breaker, unknown-outcome accounting, restore reconciliation,
tool permissions, the per-turn and per-request limits and the Emergency Stop are
unchanged. The breaker threshold is not a limit and is not changed by this
command. A limit in force in your provider account is outside Lumina's control.

These are **spending limits**. They are a different axis from the context
and memory-injection limits in [Backend Abstraction](#backend-abstraction)
and the [agent rounds and tool-call limits](#agent-rounds-and-tool-call-limits):
choosing `unlimited` here never makes a request carry more context, and a
smaller memory or context limit never changes what Pulse counts.

`/pulse limit` works only from the desktop chat, never from Telegram, a
model, a tool or a background task. Each change is recorded in the dispatch
ledger with where it came from, the previous value and the new one.
`/pulse renew` only has an effect while a conversation limit is selected.
Your existing per-request context and response limits are unchanged.

## Backend Abstraction

Lumina's LLM layer is fully abstracted behind one shared interface —
switching backends is a dropdown in General, not a code change. Fifteen
ship out of the box:

**Local**
- llama.cpp (primary, recommended)
- LM Studio
- Ollama
- vLLM

**Self-hosted gateway**
- OmniRoute — routes through a local endpoint you run yourself to 200+ upstream providers, many free

**Cloud, native**
- Anthropic (Claude), Google (Gemini), OpenAI, Moonshot (Kimi), Alibaba (Qwen/DashScope)
- ChatGPT Plan — foreground text chat and enabled local tools using a connected ChatGPT account, separate from the OpenAI API-key backend

**Cloud, OpenAI-compatible**
- OpenRouter, DeepSeek, Groq, and any other OpenAI-compatible endpoint via the generic Custom slot

Each backend remembers its own context window and memory-injection limits
independently, and a backend change takes effect immediately — no
restart. Endpoints are provider-owned for every backend except llama.cpp,
LM Studio, Ollama, vLLM, OmniRoute, and Custom — those six are the
intended route for a gateway or a corporate proxy; pointing a fixed cloud
provider at a different URL is refused rather than honored.

### OpenRouter provider routing

OpenRouter serves most models through several upstream providers. By
default it picks one for you, and the same model can behave differently
from one provider to the next. To choose the provider yourself, add a
`backend_provider_routing` entry to `prefs.json` (there's no Settings field
for it). Quit Lumina before you edit, then restart. For example, to use only
Crusoe's endpoint, with no fallback to any other provider and a price cap:

```json
"backend_provider_routing": {
  "openrouter": {
    "only": ["crusoe/fp4"],
    "allow_fallbacks": false,
    "require_parameters": true,
    "max_price": {"prompt": 0.15, "completion": 0.5}
  }
}
```

The object is sent unchanged as OpenRouter's
[`provider` routing field](https://openrouter.ai/docs/guides/routing/provider-selection)
on every OpenRouter request: chat, tool work, the final reply, and
background jobs such as chat naming and dream summaries. Lumina accepts
`order`, `only`, `ignore`, `quantizations`, `allow_fallbacks`,
`require_parameters`, `sort` (`price`, `throughput` or `latency`),
`data_collection` (`allow` or `deny`) and `max_price` (`prompt`,
`completion`, `request`, `image`, in dollars per million tokens). Provider
names are OpenRouter's slugs, as shown on the model's page; a slug with a
suffix such as `crusoe/fp4` selects one endpoint of that provider.

With `allow_fallbacks` set to `false`, a request the chosen provider can't
serve fails with an error instead of going somewhere else. That includes a
provider that's down, rate-limited, or priced above `max_price`. A value
Lumina doesn't recognize stops the request before it's sent, with an error
naming the problem, rather than being ignored. Removing the entry (or
setting it to `{}`) goes back to OpenRouter's own choice. Other backends
ignore this setting.

Each request's routing is recorded with its `provider.dispatch` event in the
Flight Recorder. `provider.response` names the provider that actually
answered. If a pinned request is ever answered by a provider outside the pin,
Lumina records a `provider.pin_mismatch` warning.

## Reasoning Control

Every backend that supports it gets a per-backend, per-model **Reasoning
Effort** control in General. The underlying contract
(`core/backends/reasoning.py`'s `ReasoningCapabilities`) describes, per
model: which effort levels exist, whether reasoning is mandatory, and
whether a token budget is supported instead of a named level. The combo
box in Settings has to handle six distinct states depending on what's
currently known about the selected model — a static list of efforts, a
model with no reasoning control at all, a model where reasoning is
mandatory, or an OpenRouter or Anthropic model whose capabilities haven't
been discovered yet. For Anthropic, efforts the provider's model list
reports outrank Lumina's built-in table; models in that table work offline,
and any other Claude model shows its efforts after one successful
discovery.

If a backend doesn't declare any reasoning capability, the default is
**no override at all** — Lumina simply doesn't send a reasoning parameter,
rather than guessing. Your choice is saved per backend *and* per model, so
switching models on the same backend doesn't carry over a setting that
doesn't apply.

## ChatGPT Plan

Select **ChatGPT Plan** in General's Backend dropdown to show its account
controls and account-specific Model picker near the top of the page. The
model picker shows names supplied by the connected account's catalog and
saves the selected model slug. If that model is no longer listed, select
another one; Lumina does not substitute a model. **Reasoning Effort** stays
at **Provider Default**. The API Key, Server URL, custom model and Response
Tokens controls are hidden for this backend. The other local context
controls remain available.

**Continue with ChatGPT** opens your system browser. For a first
registration, **Add another account**, or registration again after an invalid
client, enter the one-time code shown in Lumina into the local browser page;
the adjacent **Copy** button copies that code only when you click it.
The browser then opens OpenAI's sign-in page. You sign
in and approve there, and Lumina never sees
your OpenAI password, browser cookies or another app's tokens. When you
return, check the verified **Account to confirm** shown in Lumina and choose
**Confirm this account** before the new authorization is saved. A previously
connected account is shown separately while a new authorization waits. If the account is unexpected,
cancel and start a fresh sign-in. The section then shows whether **plan
permission** was granted (signing in and granting plan use are separate
OpenAI permissions), and the session state, with **Reconnect**,
**Enable plan permission**, **Add another account** and **Unlink Account**
as they apply.
An identity sign-in without offline access or plan permission is shown as
connected without plan permission; it cannot renew a session or use a model.
If a refresh may have rotated but Lumina lost the response, the session
requires a fresh authorization rather than retrying the old refresh token.
Discovery, DNS, connection refusal and connect-timeout failures that prove the
refresh request was never sent leave the saved token retryable. After a request
may have been sent, Lumina conservatively requires reauthorization if the
outcome is unknown, including a post-send 5xx or lost response. This is the
current no-resend policy pending a clear vendor answer on rotating-token
retries after an ambiguous delivery.

The ChatGPT Plan backend offers enabled local tools during foreground text chat
through the native-tool WORK path and Responses function calls. This path is
enabled by default, including for ordinary text messages, and may use
additional provider rounds before completion. The full WORK-loop answer may
arrive after the work and completion gate finish instead of streaming to the
screen immediately. You can choose a smaller tool profile when it suits the
task. The effects of profile size and WORK rounds on latency and allowance
use have not yet been measured quantitatively. Tool profiles, PIN checks, owner-only tools,
Browser Companion grants, cancellation and emergency stop still apply. The
selected model and account must accept the function-tool request; a refused or
incomplete response does not run a tool. Vision, utilities, Reforge, subagents
and scheduled work remain unavailable on this lane.
After a ChatGPT Plan chat starts, it stays bound to that verified account,
backend and model. Start a new chat to use another account, backend or model;
an older chat with unbound history also needs a fresh chat for this path.
Requests use the connected account's OAuth session, never an OpenAI API key,
and do not automatically fall back to another backend. Plan or enabled
ChatGPT credits may be consumed from the account's applicable shared usage
allowances; this integration does not inherit separate accounting for ordinary
ChatGPT conversations. Check ChatGPT Settings → Usage for the account's
allowance. **Save All Settings** saves backend and model choices
but never starts, renews or ends a ChatGPT sign-in.

**Unlink Account** stops use, asks OpenAI to end the renewable session, and
removes the saved tokens. If OpenAI can't be reached to confirm, the
tokens are still removed locally and the section says remote disconnect
was not confirmed — you can also disconnect Lumina in ChatGPT Settings.
Where the session is stored and how it is protected:
[Security & Authority](security.md#credentials-live-apart-from-settings).

## Vision & Image Generation routing

The Multimodal tab's Vision and Image-Generation sections let you pin a
specific model to that capability instead of using the current backend's
default — see [Multimodal](multimodal.md) for what each route actually
does and the safety gates around image generation specifically.
