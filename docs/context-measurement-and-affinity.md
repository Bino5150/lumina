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
or provider cache reuse. The Palace component is labeled `legacy_no_manifest`:
the resident view's projection fields are not linked into these measurements.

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

## OpenRouter routing hints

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
