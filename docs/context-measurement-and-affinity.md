# Context measurements and OpenRouter session affinity

Lumina records numeric context measurements in the local Flight Recorder.
`context.request` distinguishes the normalized backend call from the final
OpenAI-compatible transport payload. It reports component sizes, message and
schema counts, phase, and keyed revision fingerprints. It never saves the
prompt, Palace text, profile values or tool arguments in these events.

Measurements use separate units: component characters/UTF-8 bytes and a
chars/4 estimate, canonical JSON bytes, transmitted JSON-body size, Pulse's
conservative reservation basis, and provider-reported usage. JSON-body size
excludes HTTP headers and does not establish the provider's token count or
chat-template prefix. A render fingerprint establishes byte equality inside
one process namespace; it does not establish source freshness, authorization
or provider cache reuse. When a Palace producer report is linked to the exact
observed system render, `context.request` includes its projection state and
a process-keyed generation fingerprint. The fingerprint joins the producer's
publication observation; it grants no permission or cache-reuse eligibility.
An unmatched or incomplete producer link is `unavailable`. Legacy rendering is
`legacy_no_manifest`; paths without a producer report retain the earlier C0
absence behavior. Native usage and reservation accounting are unchanged.

The local Recorder also observes three bounded Palace events:

- `palace.render`: selected legacy/derived mode, fixed fallback reason, the
  final Palace block's `chars4` estimate (Unicode character count divided by
  four, including its readback hint), the configured cap and capped-closet
  count. Capped counts are unavailable on the legacy path.
- `palace.publication`: the producer's publication or deferral reason,
  immediate flag and available generation fingerprints. A changed-prefix
  proxy carries UTF-8 byte offsets and affected byte counts; its token estimate
  uses `utf8_bytes4`, not provider tokens. Missing measurements are unavailable,
  never measured zeros. Unchanged views do not invent invalidation events.
- `palace.readback`: a fixed resolution outcome and target-kind category.
  References, record identities, recalled passages and exception messages are
  excluded.

Optional original/derived comparisons cover **capped closet payloads only**:
each count is the sum of that set's source or rendered payload characters,
divided by four. They exclude whole-block headers, separators and hints.
They must not be subtracted from the whole-block resident estimate as alleged
savings. The producer uses already available text; telemetry never rebuilds
legacy memory or reads the database for a comparison. Estimates do not establish
provider cache behavior, billed tokens or memory quality.

Observers require existing execution attribution and never create it. They do
not open the Recorder for an unattributed GUI meter/standalone inspection. All
hooks are nonthrowing and feed only observations, never prompts, authorization,
rendering decisions, admission or completion. Detailed Palace event payloads
and the additive `palace_*` request fields are local-only. Support exports
classify the event names but omit every new Palace event payload, including
fields whose names overlap older generic fields; existing export allowlists
remain unchanged. Projection availability labels added for local C0 joins are
classified separately and do not become authorized support-export values.

`context.usage` joins the existing dispatch receipt and records adapter-normalized
input, cache reads/writes, output and the reasoning subset before Pulse parses
usage for settlement. Each count distinguishes reported, missing and invalid.
For OpenRouter and the Chat Completions passthrough, a reported zero cache read
stays zero and an absent read stays missing. The existing OpenAI Responses and
ChatGPT Plan normalizer zero-fills omissions: these events carry
`native_usage_basis=responses_zero_filled`, and normalized zeros have
`presence_unknown` with no measured count. Positive counts remain observable.
This labels a pre-existing normalization limitation; it does not repair how
those adapters currently feed settlement. Derived uncached input is unavailable
unless input and cache reads are both known.
Pulse retains its existing conservative missing-read assumption, clamp and
settlement arithmetic. Cache writes and reasoning are not added to output twice.
Unknown/cancelled outcomes remain linked to their existing receipts. The event's
`dispatch_outcome` is the caller's classification; the ledger owns final settlement.

Reforge's `pre_estimated_tokens`, `post_estimated_tokens`, `old_estimated_tokens`
and `new_estimated_tokens` retain nonnegative integer sizes. Strings, booleans,
containers and credential fields remain subject to redaction. Support ZIPs
include selected numeric/categorical context measurements; private identifiers,
component structures and request fingerprints are omitted. See
[Support diagnostics](troubleshooting.md#diagnosing-a-bad-run).

## Tool-result presentation counts

Local `tool.result` events add original_chars, delivered_chars, delivery and
source from the runtime's measured projection before sanitization. Counts use
Python characters of the string reaching the context-append boundary, exclude
wrapper/envelope characters, and include Chrome results without their content.
Delivery is complete or partial; source stays unknown because a string result
cannot attest that the producer returned its whole source. A complete storage
receipt, a complete delivered string and a successful action are separate facts.

The four validated fields survive an oversized-event fallback; absent or invalid
measurements remain unavailable. Existing Chrome content exclusions and other
result-summary/redaction policies remain in place. These additions create no raw
result archive or evidence reference, and do not expand support-export allowlists.
Later trimming, checkpoint packing, image stripping and provider conversions are
separate stages: these counts are not provider-received bytes or tokens. The
context estimate includes the actual rendered wrapper and envelope; native usage
continues to use its own units and availability rules.

## OpenRouter routing hints

Session affinity is **OFF by default**, independently of Palace rendering and
context measurements. In **Settings → General**, the owner can select
**Enable OpenRouter session affinity**, then **Save All Settings**. A successful
save applies to subsequent requests on existing backends; no restart is needed.
Already dispatched requests are unaffected. A failed preferences save leaves
the previous affinity setting active. Backend-apply failure after a successful
save does not undo the saved affinity choice.

The preference is `openrouter_session_affinity_enabled` in `prefs.json`.
Only the JSON boolean `true` enables hints. Missing preferences, including on
fresh installs and upgrades, default to OFF; invalid values are OFF and produce
a fixed diagnostic without printing the value. Restart preserves an explicitly
saved choice; selecting a backend, model or tool profile does not enable it.
With the preference OFF, neither streaming nor non-streaming requests send a
C1 `session_id`, including utility and independent execution.

Verified Agent Backup and restore classify this preference as owner activation
state and omit it through the existing reviewed-key filter. A restored installation starts OFF and needs
its own explicit owner selection. They never archive the in-memory hint map.
Provider-retention verification and separately authorized controlled measurement
remain prerequisites for production activation; landing this switch does not
activate affinity.

When explicitly enabled, the existing behavior is retained:

For compatible authenticated owner conversations, Lumina sends OpenRouter an
opaque `session_id` shared across WORK, completion gates, final streaming and
native same-turn recovery. It contains no names, local identifiers, credentials
or prompt content. Identity scope includes the soul/runtime, conversation,
channel/source, current authority/tool/project scope, provider account, model
and configured route. Scope changes produce a different hint. Utilities,
children, scheduled/peer execution and uncertain identity use fresh per-request
hints instead of inheriting a foreground hint. Other or unknown endpoints do
not receive this field through this capability.

The namespace is held in memory and rotates on restart, clone into another
process, fork, or explicit lifecycle rotation. Rebinding the soul/runtime also
changes it. No affinity mapping is stored in a backup or memory database.
This is a routing hint, with no change to provider restrictions, fallbacks,
message roles, executable tools, completion gates or accepted-candidate checks.
It adds no inference or cache-warming request.

OpenRouter documents session routing and a 60-minute idle expiry for sticky
routing metadata; explicit provider ordering takes precedence. These statements
do not establish an upstream provider's KV retention, isolation or deletion
behavior. Local rotation is not remote deletion. Providers still receive the
ordinary request content, and an opaque hint does not conceal that content.
Actual cache benefit and upstream retention must be verified for the selected
route before production affinity activation. See
[OpenRouter's session and cache documentation](https://openrouter.ai/docs/guides/best-practices/prompt-caching).
