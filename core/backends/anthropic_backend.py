"""
core/backends/anthropic_backend.py

Native Anthropic (Claude) backend for Lumina.

Unlike openrouter.py / deepseek.py / groq.py / openai_backend.py, this does NOT
subclass LMStudioBackend. The wire format is fundamentally different:

  - Auth header is `x-api-key` + `anthropic-version`, not `Authorization: Bearer`
  - Endpoint is `/v1/messages`, not `/v1/chat/completions`
  - `system` is a top-level request field, not a message with role="system"
  - Tool schemas use `input_schema`, not `parameters`
  - Tool calls arrive as `tool_use` content blocks, not a `tool_calls` array
  - Tool results go back as `tool_result` content blocks inside a user message,
    not a message with role="tool" (matches context.py's add_tool_result() shape:
    {"role": "tool", "tool_call_id", "name", "content"})
  - Streaming is typed SSE events (message_start/content_block_start/
    content_block_delta/content_block_stop/message_delta/message_stop),
    not flat OpenAI-style delta chunks
  - Extended thinking arrives as a `thinking` content block with incremental
    `thinking_delta` events — maps naturally to the __THINK_START__/__THINK_END__
    sentinel convention lmstudio.py already uses for reasoning_content/<think> tags.

Confirmed against the real base.py: chat_stream() takes no `tools` param — only
chat() (non-streaming) ever carries tools, so chat_stream() never needs to handle
tool_use content blocks at all. This eliminated an earlier draft's invented
tool-call sentinel mechanism for streaming, which was solving a problem that
doesn't exist in this codebase's actual contract.

Inherits BaseLLMBackend directly and implements the contract natively.
"""

import json
import re
import requests
from enum import Enum
from typing import Optional

import config
from core.backends.base import (
    BaseLLMBackend,
    ModelDiscoveryOutcome,
    ModelDiscoveryResult,
    TerminationStatus,
    ToolChoiceMode,
)
from core.backends.reasoning import ReasoningCapabilities, NO_REASONING_CONTROL

ANTHROPIC_VERSION = "2023-06-01"  # required header, independent of model version
API_ROOT = "https://api.anthropic.com/v1"
API_BASE = f"{API_ROOT}/messages"

# Offline suggestions only; never evidence of a successful refresh.
KNOWN_MODELS = (
    "claude-opus-4-7",
    "claude-sonnet-4-6",
    "claude-haiku-4-5-20251001",
)

# Patch 3A.4 Part 2A -- per-model reasoning-effort capability data.
#
# Part 2A's task spec named the required model "Claude Sonnet 5" and
# suggested (but did not confirm) a "claude-sonnet-5" id. At the time, a
# repo-wide grep (config.py, config.example.py, anthropic_backend.py's own
# default/list_models(), every test file) for "claude-sonnet-5" /
# "sonnet 5" / "sonnet5" / "SONNET_5" found ZERO matches, so the
# capability matrix was keyed only to "claude-sonnet-4-6" -- the one
# ANTHROPIC_DEFAULT_MODEL actually resolved to at the time.
#
# CORRECTED (Part 2A correction pass): "claude-sonnet-5" is now confirmed
# to exist, and per Anthropic's own documentation it does NOT share an
# effort matrix with "claude-sonnet-4-6" -- claude-sonnet-4-6 does not
# support "xhigh". The two ids are therefore mapped as separate, distinct
# entries below, each with its own capability constant; do not collapse
# them back into one shared object even though both currently use
# default_effort="high", since their `efforts` tuples differ.
# ANTHROPIC_DEFAULT_MODEL in config.py is unaffected by this correction
# and still resolves to "claude-sonnet-4-6" -- this map is capability
# data only, not a change of Lumina's default model.
_SONNET_5_CAPS = ReasoningCapabilities(
    efforts=("low", "medium", "high", "xhigh", "max"),
    default_effort="high",
)

_SONNET_4_6_CAPS = ReasoningCapabilities(
    efforts=("low", "medium", "high", "max"),
    default_effort="high",
)

# ANTHROPIC-MODEL-CAPABILITY-REFRESH-01 -- Claude Haiku 5.5, per Anthropic's
# Haiku 5.5 migration guide: adaptive thinking only (on by default), effort
# low..max with a provider default of "medium" (not "high"). Offline,
# documented truth; a successful Models API discovery outranks it (see
# _parse_effort_capabilities()).
_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")

_HAIKU_5_5_CAPS = ReasoningCapabilities(
    efforts=_EFFORT_LEVELS,
    default_effort="medium",
)

_REASONING_MODELS = {
    "claude-sonnet-5": _SONNET_5_CAPS,
    "claude-sonnet-4-6": _SONNET_4_6_CAPS,
    "claude-haiku-5-5": _HAIKU_5_5_CAPS,
}


# ANTHROPIC-MODEL-CAPABILITY-REFRESH-01 -- sampling policy.
#
# Sampling support is independent of reasoning, vision, tools, and model
# discovery. The Models API capability tree reports thinking, effort, vision
# and similar features but nothing about sampling parameters, so this policy
# can only come from Anthropic's per-model documentation -- it is never
# inferred from a catalog listing.
#
# Behavior is driven by the closed, historically fixed set of families
# documented to ACCEPT `temperature`. Every other model -- documented as
# rejecting it, or simply unknown to this build -- gets no sampling
# parameter at all and runs at the provider's own default. Since Opus 4.7,
# every new Claude family has rejected non-default sampling, so "unknown"
# almost always means "newer", and sending the field would fail the whole
# request. Lumina has no owner-facing temperature setting (callers pass fixed
# 0.7/0.3 defaults), so omission discards no owner choice. top_p/top_k are
# never sent by this backend on any path.
class SamplingSupport(str, Enum):
    DOCUMENTED_ACCEPTS = "documented_accepts"
    DOCUMENTED_REJECTS = "documented_rejects"
    UNKNOWN = "unknown"


# Matched against the model id with any trailing -YYYYMMDD snapshot date
# removed, either exactly or as a prefix followed by "-".
_SAMPLING_ACCEPTED_FAMILIES = (
    "claude-3",            # every Claude 3 / 3.5 / 3.7 variant
    "claude-opus-4-0", "claude-sonnet-4-0",
    "claude-opus-4-1",
    "claude-opus-4-5", "claude-sonnet-4-5", "claude-haiku-4-5",
    "claude-opus-4-6", "claude-sonnet-4-6",
)
# The Claude 4.0 snapshots are named without a minor version
# (claude-opus-4-20250514), so their families only match exactly --
# "claude-opus-4" as a prefix would also swallow claude-opus-4-7.
_SAMPLING_ACCEPTED_EXACT = ("claude-opus-4", "claude-sonnet-4")
# Documented as removing sampling or rejecting non-default values. Not needed
# for the decision (unknown is treated the same way); kept so the policy can
# say which models it positively knows about.
_SAMPLING_REJECTED_FAMILIES = (
    "claude-opus-4-7", "claude-opus-4-8", "claude-opus-5",
    "claude-sonnet-5", "claude-fable-5", "claude-mythos-5",
    "claude-haiku-5-5",
)
_SNAPSHOT_DATE = re.compile(r"-\d{8}$")


def _model_family(model) -> Optional[str]:
    if not isinstance(model, str) or not model.strip():
        return None
    return _SNAPSHOT_DATE.sub("", model.strip().lower())


def _in_families(family: str, families) -> bool:
    return any(family == f or family.startswith(f + "-") for f in families)


def sampling_support(model) -> SamplingSupport:
    """Documented sampling support for ``model``. Pure; never does I/O."""
    family = _model_family(model)
    if family is None:
        return SamplingSupport.UNKNOWN
    if _in_families(family, _SAMPLING_REJECTED_FAMILIES):
        return SamplingSupport.DOCUMENTED_REJECTS
    if family in _SAMPLING_ACCEPTED_EXACT or _in_families(family, _SAMPLING_ACCEPTED_FAMILIES):
        return SamplingSupport.DOCUMENTED_ACCEPTS
    return SamplingSupport.UNKNOWN


# The provider quotes field names in its messages (observed live on Claude
# Haiku 5.5: "`temperature` is deprecated for this model."), so the field
# name may be wrapped in a backtick or straight quote.
_TEMPERATURE_FIELD = r"[`'\"]?\btemperature\b[`'\"]?"


def _is_temperature_rejection(resp) -> bool:
    """Recognize only a field-level Anthropic rejection, never a bad value/type.

    Anthropic's 400 envelope has no reliable ``param`` member. Require its
    invalid_request_error type and explicit deprecation, unsupported-field,
    or default-only wording about temperature instead of matching any 400
    that happens to mention the word.
    """
    if getattr(resp, "status_code", None) != 400:
        return False
    try:
        error = resp.json().get("error")
    except Exception:
        return False
    if not isinstance(error, dict) or error.get("type") != "invalid_request_error":
        return False
    message = error.get("message")
    if not isinstance(message, str):
        return False
    return any(re.search(pattern, message, re.IGNORECASE) for pattern in (
        _TEMPERATURE_FIELD + r"\s+(?:is|has been)\s+deprecated\b",
        _TEMPERATURE_FIELD + r"\s+(?:is|was)\s+(?:not supported|unsupported)\b",
        r"\bsetting\s+" + _TEMPERATURE_FIELD + r"\s+to\s+a\s+non[- ]default\s+value\s+"
        r"(?:is|was)\s+(?:not supported|unsupported)\b",
        _TEMPERATURE_FIELD + r".{0,100}\bonly\s+(?:the\s+)?default"
        r"(?:\s+\([^)]*\))?\s+value\s+is\s+supported\b",
    ))


def _parse_effort_capabilities(entry, documented: Optional[ReasoningCapabilities]):
    """Read one Models API entry's ``capabilities.effort`` tree.

    Returns None when the provider said nothing usable (missing or malformed
    metadata -- the caller falls back to documented data), NO_REASONING_CONTROL
    when the provider positively reports effort as unsupported, or the
    advertised levels in canonical order. Only literal ``True`` flags count,
    and labels outside _EFFORT_LEVELS are ignored rather than surfaced. The
    Models API reports no default level, so ``default_effort`` comes only from
    documentation for the same model id, and only when the provider still
    advertises that level.
    """
    caps = entry.get("capabilities")
    if not isinstance(caps, dict):
        return None
    effort = caps.get("effort")
    if not isinstance(effort, dict):
        return None
    if effort.get("supported") is False:
        return NO_REASONING_CONTROL
    if effort.get("supported") is not True:
        return None
    levels = tuple(
        level for level in _EFFORT_LEVELS
        if isinstance(effort.get(level), dict) and effort[level].get("supported") is True
    )
    if not levels:
        return None
    default = documented.default_effort if documented is not None else None
    return ReasoningCapabilities(
        efforts=levels,
        default_effort=default if default in levels else None,
    )


def _record_temperature_mismatch(model) -> None:
    """Report stale capability metadata without affecting the request."""
    print(
        f"[Anthropic CAPABILITY MISMATCH] model={model!r} rejected optional "
        "'temperature'; retried once without it -- capability metadata is stale.",
        flush=True,
    )
    try:
        from core.flight_recorder import record_machine_event
        record_machine_event(
            "backend.capability_mismatch",
            severity="warning",
            backend="anthropic",
            model=model if isinstance(model, str) else None,
            fields={
                "parameter": "temperature",
                "action": "retried_once_without_parameter",
                "capability_metadata": "stale",
            },
        )
    except Exception:
        pass


def classify_anthropic_error(status_code, raw_body: str) -> dict:
    """
    Best-effort classification of an Anthropic API error response into the
    same normalized "kind" vocabulary core/backends/lmstudio.py's
    classify_provider_error() already uses for the OpenAI-compatible backend
    family (generic/billing_required/insufficient_quota/authentication/
    rate_limited). Never raises.

    Anthropic's error body is a documented, stable envelope:
        {"type": "error", "error": {"type": <error_type>, "message": <str>},
         "request_id": <str>}
    with a fixed, published set of error.type values, each already pinned to
    one HTTP status (per docs.claude.com/en/api/errors): invalid_request_error
    (400), authentication_error (401), billing_error (402), permission_error
    (403), not_found_error (404), rate_limit_error (429), api_error (500),
    overloaded_error (529). Unlike Gemini/OpenAI-compatible providers, there's
    no ambiguity to resolve via message text here -- error.type alone is
    authoritative, so this is a direct lookup rather than a haystack scan.
    billing_error and permission_error are kept distinct in Anthropic's own
    vocabulary (billing = payment/plan problem, permission = this key can't
    use this resource) but map to different normalized kinds here since
    they're actionable differently: billing_error -> billing_required,
    permission_error -> authentication (same bucket as an invalid key --
    both mean "this credential can't do this," just for different reasons).
    """
    kind = "generic"
    message = ""
    try:
        body = json.loads(raw_body) if raw_body else {}
        err = body.get("error", body) if isinstance(body, dict) else {}
        err_type = str(err.get("type") or "")
        message = str(err.get("message") or "")
        if err_type == "rate_limit_error" or status_code == 429:
            kind = "rate_limited"
        elif err_type == "billing_error" or status_code == 402:
            kind = "billing_required"
        elif err_type in ("authentication_error", "permission_error") or status_code in (401, 403):
            kind = "authentication"
    except Exception:
        pass
    return {"kind": kind, "message": message}


def format_anthropic_error(status_code, raw_body: str, fallback: str) -> str:
    """Build the single error string chat()/chat_stream() raise on an HTTP
    error -- same output shape as lmstudio.py's format_provider_error() /
    gemini_backend.py's format_gemini_error(), so a caller doesn't need to
    special-case which backend produced it: "Anthropic error (<kind>, HTTP
    <status>): <detail>"."""
    info = classify_anthropic_error(status_code, raw_body)
    detail = info["message"] or (raw_body[:500] if raw_body else fallback)
    return f"Anthropic error ({info['kind']}, HTTP {status_code}): {detail}"


class AnthropicBackend(BaseLLMBackend):
    """Native Claude backend — x-api-key auth, /v1/messages endpoint."""

    # PULSE-TRANSPORT-COST-GUARD-01 -- one chat() may re-POST once after an exact
    # temperature rejection; the dispatch ledger reserves for that extra request.
    MAX_INTERNAL_EXTRA_DISPATCHES = 1
    name = "anthropic"
    display_name = "Anthropic (Claude)"
    default_url = API_BASE  # not user-editable; kept for UI consistency with other backends

    def _accepts_temperature(self, model: Optional[str]) -> bool:
        """The one sampling decision both request builders consult: send
        `temperature` only to families documented to accept it (see
        sampling_support()). Documented-rejecting and unknown models run at
        the provider's own default."""
        return sampling_support(model) is SamplingSupport.DOCUMENTED_ACCEPTS

    def _post_messages(self, payload: dict, *, stream: bool = False):
        """Retry once only when Anthropic rejects this optional field."""
        extra = {"stream": True} if stream else {}
        resp = requests.post(API_BASE, headers=self.headers, json=payload,
                             timeout=self.timeout, **extra)
        if "temperature" not in payload or not _is_temperature_rejection(resp):
            return resp
        resp.close()
        _record_temperature_mismatch(payload.get("model"))
        retry_payload = {k: v for k, v in payload.items() if k != "temperature"}
        return requests.post(API_BASE, headers=self.headers, json=retry_payload,
                             timeout=self.timeout, **extra)

    def __init__(self, base_url: str = None, api_key: Optional[str] = None):
        # GH-ISSUE-03-REPAIR-01: routed through the inherited fixed-provider
        # setter (BaseLLMBackend.base_url) solely so an attempted override
        # surfaces the same UserWarning every other fixed backend emits.
        # Every real request below still targets the hardcoded API_BASE
        # constant directly, never self.base_url/self._base_url -- this
        # assignment has no effect on request construction, auth, or any
        # other Anthropic-specific behavior.
        self.base_url = base_url
        configured_key = getattr(config, "ANTHROPIC_API_KEY", "") if api_key is None else api_key
        self.api_key = configured_key.strip()
        self.default_model = getattr(config, "ANTHROPIC_DEFAULT_MODEL", "claude-sonnet-4-6")
        self.headers = {
            "Content-Type": "application/json",
            "x-api-key": self.api_key,
            "anthropic-version": ANTHROPIC_VERSION,
        }
        self.timeout = getattr(config, "TOOL_CALL_TIMEOUT", 600)

    # ------------------------------------------------------------------
    # Health / model listing
    # ------------------------------------------------------------------

    def health_check(self):
        # Matches groq.py / openrouter.py convention exactly: cloud backends report
        # "Configured" on key presence rather than burning a live API call just to
        # populate a settings-panel status line.
        if not self.api_key:
            return False, "ANTHROPIC_API_KEY not set in config.py"
        return True, f"Configured — {self.default_model}"

    def get_model(self):
        return self.default_model

    def list_models(self):
        """Compatibility output: live IDs, else explicit offline suggestions."""
        result = self.discover_models()
        if result.outcome is ModelDiscoveryOutcome.SUCCESS:
            return list(result.models)
        return list(result.offline_suggestions)

    def discover_models(self) -> ModelDiscoveryResult:
        try:
            resp = requests.get(f"{API_ROOT}/models", headers=self.headers, timeout=10)
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
                raise ValueError("invalid model-list response structure")
            models = tuple(
                entry["id"]
                for entry in payload["data"]
                if isinstance(entry, dict)
                and isinstance(entry.get("id"), str)
                and entry["id"].strip()
            )
        except Exception as exc:
            self._last_discovery_succeeded = False
            status = getattr(locals().get("resp"), "status_code", None)
            suffix = f" (HTTP {status})" if isinstance(status, int) else ""
            return ModelDiscoveryResult(
                ModelDiscoveryOutcome.FAILED,
                offline_suggestions=KNOWN_MODELS,
                diagnostic=(
                    f"Anthropic model discovery failed{suffix} "
                    f"({type(exc).__name__})."
                ),
            )
        # ANTHROPIC-MODEL-CAPABILITY-REFRESH-01 -- same response, no second
        # fetch. Built in a local and swapped in whole (a full replace, never
        # a merge), each entry isolated so one malformed capability tree
        # can't spoil its siblings -- the OpenRouter discovery cache's rules.
        discovered = {}
        for entry in payload["data"]:
            try:
                model_id = entry.get("id") if isinstance(entry, dict) else None
                if not isinstance(model_id, str) or not model_id.strip():
                    continue
                caps = _parse_effort_capabilities(entry, _REASONING_MODELS.get(model_id))
                if caps is not None:
                    discovered[model_id] = caps
            except Exception:
                continue
        self._discovered_reasoning = discovered
        self._reasoning_discovery_succeeded = True
        self._last_discovery_succeeded = True
        if not models:
            return ModelDiscoveryResult(
                ModelDiscoveryOutcome.EMPTY,
                offline_suggestions=KNOWN_MODELS,
                diagnostic="Anthropic returned no usable models.",
            )
        return ModelDiscoveryResult(
            ModelDiscoveryOutcome.SUCCESS,
            models=models,
            offline_suggestions=KNOWN_MODELS,
            diagnostic=f"Anthropic returned {len(models)} model(s).",
        )

    def configured_model(self) -> Optional[str]:
        """
        Patch 3A.4 Part 4 override -- AnthropicBackend has NO self._model
        attribute at all (it uses self.default_model exclusively, unlike
        every LMStudioBackend-derived backend). The BaseLLMBackend default
        implementation reads self._model, which would silently return None
        here even though a real configured model exists -- that would
        silently break reasoning-preference restoration for Anthropic
        specifically. `or None` keeps the same falsy-safe contract as the
        base implementation even though default_model is never actually
        falsy in practice (always defaulted via getattr in __init__).
        """
        return self.default_model or None

    # ------------------------------------------------------------------
    # Patch 3A.4 Part 2A -- reasoning-effort capability + wire translation
    # ------------------------------------------------------------------

    def reasoning_capabilities(self, model=None) -> ReasoningCapabilities:
        """
        Pure cache read, zero I/O. Provider-reported effort from this
        instance's last successful Models API discovery outranks the
        documented _REASONING_MODELS table (see the module-level comments
        above); a model the provider reported nothing usable for falls back
        to that table, and anything else to NO_REASONING_CONTROL -- no
        capability is ever inferred from a model name. `model=None` always
        falls through to NO_REASONING_CONTROL, matching the base class's
        documented contract (get_model() is not consulted here even though it
        would be side-effect-free for this backend, to keep the contract
        uniform across backends where it isn't).
        """
        if model is None:
            return NO_REASONING_CONTROL
        discovered = getattr(self, "_discovered_reasoning", {}).get(model)
        if discovered is not None:
            return discovered
        return _REASONING_MODELS.get(model, NO_REASONING_CONTROL)

    def reasoning_capabilities_ready(self, model=None) -> bool:
        """Documented models are ready offline; any other model waits for one
        successful discovery, so Settings/preference restoration perform one
        bounded refresh through the existing seams instead of every turn."""
        if model is None or model in _REASONING_MODELS:
            return True
        return bool(getattr(self, "_reasoning_discovery_succeeded", False))

    def refresh_reasoning_capabilities(self) -> bool:
        """Explicit, opt-in discovery; reports whether THIS attempt succeeded."""
        self.discover_models()
        return bool(getattr(self, "_last_discovery_succeeded", False))

    def _apply_reasoning_override(self, payload: dict, effort: str, model=None) -> None:
        """
        payload["output_config"]["effort"] = effort -- merged defensively:
        if `payload` already has an "output_config" dict (current
        _build_payload() never puts one there, but this must not assume
        that holds forever), any existing keys in it are preserved
        alongside the new "effort" key via setdefault() + in-place mutation
        rather than overwriting the whole object.

        Deliberately does NOT touch the separate Anthropic `thinking` field
        (extended thinking) -- effort is independent of that per the Part
        2A spec, and this backend doesn't enable extended thinking by
        default today anyway (see chat()'s disable_thinking comment).
        "adaptive" is never a member of any capability's efforts (documented
        or discovered -- both only ever hold _EFFORT_LEVELS labels), so it can
        never reach here via the validated `effort` param.
        """
        output_config = payload.setdefault("output_config", {})
        output_config["effort"] = effort

    # ------------------------------------------------------------------
    # ANTHROPIC-VISION-CAPABILITY-01 -- vision capability + image translation
    # ------------------------------------------------------------------

    # Anthropic shipped vision with the Claude 3 family (2024-03); every
    # model released since -- 3, 3.5, 3.7, 4, 4.x, and this codebase's
    # actual configured/known roster (claude-opus-4-7, claude-sonnet-4-6,
    # claude-sonnet-5, claude-haiku-4-5-20251001; see KNOWN_MODELS /
    # _REASONING_MODELS above) -- supports it. Only the pre-Claude-3
    # legacy family (claude-1, claude-2, claude-2.1, claude-instant-1,
    # claude-instant-1.2) predates vision entirely -- a small, closed,
    # historically fixed set. Denylisted here rather than allowlisted so
    # a brand-new Claude model this codebase has never seen defaults to
    # the historically accurate answer (vision supported) instead of
    # being incorrectly rejected on day one merely for being
    # unrecognized -- the opposite failure mode from silently assuming
    # support for something genuinely too old to have it.
    _NON_VISION_MODEL_PREFIXES = (
        "claude-instant-1",
        "claude-2",
        "claude-1",
    )

    def supports_vision(self, model: Optional[str] = None) -> bool:
        """See BaseLLMBackend.supports_vision()'s docstring for the
        general contract. `model=None` returns False (no HTTP, no
        get_model()/default_model fallback -- same posture as every
        other capability method in this file)."""
        if not model:
            return False
        return not any(model.startswith(p) for p in self._NON_VISION_MODEL_PREFIXES)

    def _reject_if_vision_unsupported(self, messages) -> None:
        """Fail closed BEFORE any network dispatch or message translation
        if `messages` (already system-split, non-"system" turns) carries
        real multipart content but the configured model doesn't support
        vision at all. Called by both chat() (via _build_payload()) and
        chat_stream() -- the two independent payload-construction paths
        that each eventually call _translate_messages() with the same
        shape of `messages` -- so the logic lives in exactly one place
        even though there are two call sites.

        Raises ValueError with a specific, user-facing capability
        explanation. core/agent.py's _provider_chat_or_error() already
        surfaces any exception chat()/chat_stream() raises as
        "[Lumina error: <message>]" without further wrapping, so this
        text alone reaches the user unmangled -- no separate UI plumbing
        needed. The original conversation/attachment data is untouched
        either way: ContextManager.add_user() already committed it to
        ctx.history before this backend was ever called (see core/
        agent.py's chat() prologue), and this method never mutates
        `messages` -- it only inspects and raises."""
        has_vision = any(isinstance(m.get("content"), list) for m in messages)
        if has_vision and not self.supports_vision(self.default_model):
            raise ValueError(
                f"{self.display_name} model '{self.default_model}' does not "
                "support image input. Switch to a vision-capable Claude "
                "model (Claude 3 or later) to send images, or remove the "
                "attached image(s) from this message."
            )

    # Anthropic's own documented format allowlist (JPEG/PNG/GIF/WebP) --
    # https://platform.claude.com/docs/en/build-with-claude/vision,
    # "Supported formats" -- verified against current provider
    # documentation for this ticket, not assumed from memory. Animations
    # are unsupported there too (only the first frame is used), but that
    # is a provider-side behavior, not something to validate here.
    _SUPPORTED_IMAGE_MEDIA_TYPES = ("image/jpeg", "image/png", "image/gif", "image/webp")

    @classmethod
    def _translate_content_blocks(cls, content):
        """Convert OpenAI-shaped content (as ContextManager/the UI build
        it -- a plain string, or a list of {"type": "text"|"image_url"}
        blocks) into Anthropic Messages API content: a plain string
        passes through completely unchanged (same object, not even
        copied -- matches _translate_messages()'s existing plain-text
        behavior exactly), a list becomes a NEW list of NEW block dicts,
        never mutating `content` or any block inside it (same non-
        mutation contract AGENT-GLM-COMPLETION-GATE-01's
        _sanitize_messages_for_gate() established for the completion
        gate -- ContextManager.build_messages() hands back the SAME
        objects that live in ctx.history for every non-"tool" role).

        Text blocks translate 1:1 ({"type": "text", "text": ...} is
        already Anthropic's own shape). image_url blocks translate to
        Anthropic's {"type": "image", "source": {"type": "base64",
        "media_type", "data"}} -- preserving order exactly as given
        (Anthropic works best with images before text, per its own
        docs, but does not require it; this function is not the layer
        responsible for reordering caller-supplied content, only for
        translating each block's shape faithfully in place).

        Deliberately validates and RAISES ValueError on a malformed data
        URL, an unsupported/unparseable media type, or an empty payload
        -- unlike GeminiBackend._parts_from_content()'s established
        silent-skip precedent for the same shape. That precedent is
        right for Gemini (a best-effort translator with no documented
        hard format contract enforced here); Shot 3 explicitly requires
        catching a malformed or unsupported image BEFORE network
        dispatch for Anthropic, with a specific, honest error, rather
        than either silently dropping the attachment or letting
        Anthropic's own API reject it deep in provider processing. An
        unrecognized non-text/non-image block type (e.g. audio) is still
        silently skipped -- Anthropic's Messages API has no audio-input
        content block today, so there is nothing to validate a rejection
        message against; this is unchanged from before this fix (a
        multipart audio block was never handled here either way)."""
        if not isinstance(content, list):
            return content
        blocks = []
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                text = block.get("text", "")
                if text:
                    blocks.append({"type": "text", "text": text})
            elif btype == "image_url":
                image_url = block.get("image_url")
                url = image_url.get("url", "") if isinstance(image_url, dict) else ""
                if not url.startswith("data:") or "," not in url:
                    raise ValueError(
                        "Anthropic: an attached image is not a valid data URL "
                        "(expected \"data:<media-type>;base64,<data>\")."
                    )
                meta, _, data = url.partition(",")
                media_type = meta[len("data:"):].split(";")[0]
                if media_type not in cls._SUPPORTED_IMAGE_MEDIA_TYPES:
                    raise ValueError(
                        f"Anthropic does not support the image type "
                        f"'{media_type or '(missing)'}' -- supported types are "
                        f"{', '.join(cls._SUPPORTED_IMAGE_MEDIA_TYPES)}."
                    )
                if not data:
                    raise ValueError(
                        "Anthropic: an attached image's data URL has no "
                        "base64 payload."
                    )
                blocks.append({
                    "type": "image",
                    "source": {"type": "base64", "media_type": media_type, "data": data},
                })
        return blocks

    # ------------------------------------------------------------------
    # Request translation: OpenAI-shaped tool registry -> Anthropic shape
    # ------------------------------------------------------------------

    @staticmethod
    def _translate_tools(openai_tools):
        """
        ToolRegistry.get_schemas() hands every backend OpenAI-style tool defs:
            {"type": "function", "function": {"name", "description", "parameters"}}
        Anthropic wants:
            {"name", "description", "input_schema"}
        """
        if not openai_tools:
            return None
        translated = []
        for t in openai_tools:
            fn = t.get("function", t)  # tolerate already-flat input defensively
            translated.append({
                "name": fn["name"],
                "description": fn.get("description", ""),
                "input_schema": fn.get("parameters", {"type": "object", "properties": {}}),
            })
        return translated

    @staticmethod
    def _split_system(messages):
        """
        Anthropic takes `system` as a top-level string. Pull any role="system"
        messages out of the list and concatenate them (there's normally exactly one,
        but ctx.build_messages() / ephemeral injection could in theory produce more).
        Returns (system_str_or_None, remaining_messages).
        """
        system_parts = []
        remaining = []
        for m in messages:
            if m.get("role") == "system":
                content = m.get("content", "")
                if isinstance(content, list):
                    # defensive: in case content is already block-structured
                    content = "\n".join(b.get("text", "") for b in content if isinstance(b, dict))
                system_parts.append(content)
            else:
                remaining.append(m)
        system_str = "\n\n".join(p for p in system_parts if p) or None
        return system_str, remaining

    @classmethod
    def _translate_messages(cls, messages):
        """
        Convert OpenAI-shaped conversation history (as built by context.py) into
        Anthropic's message format:

          - role="tool" messages -> role="user" message containing a tool_result block
          - assistant messages with tool_calls -> assistant message with tool_use blocks
          - plain text messages -> pass through with content as a string (Anthropic
            accepts both string and block-array content; string is fine for plain turns)
          - plain multipart (vision) messages -> _translate_content_blocks() above,
            same OpenAI-shaped image_url -> Anthropic image/source translation
            every other block-array content list on this class goes through

        Confirmed against context.py's add_tool_result(): tool messages are shaped
        {"role": "tool", "tool_call_id", "name", "content"}, and assistant tool_calls
        follow the OpenAI {"id", "type": "function", "function": {"name", "arguments"}}
        shape (same as what extract_message() below produces) — so the lookups here
        match the actual contract, not a guess.

        ANTHROPIC-VISION-CAPABILITY-01: does NOT itself gate on model
        vision capability -- that fail-closed check runs earlier, in
        _reject_if_vision_unsupported(), before this method is ever
        reached (see both call sites in _build_payload()/chat_stream()).
        By the time this method runs, either the model is confirmed
        vision-capable or `messages` genuinely carries no multipart
        content at all.
        """
        out = []
        for m in messages:
            role = m.get("role")

            if role == "tool":
                out.append({
                    "role": "user",
                    "content": [{
                        "type": "tool_result",
                        "tool_use_id": m.get("tool_call_id"),
                        "content": str(m.get("content", "")),
                    }],
                })
                continue

            if role == "assistant" and m.get("tool_calls"):
                blocks = []
                text = m.get("content")
                if text:
                    blocks.append({"type": "text", "text": text})
                for tc in m["tool_calls"]:
                    fn = tc.get("function", tc)
                    try:
                        tool_input = json.loads(fn.get("arguments", "{}"))
                    except (json.JSONDecodeError, TypeError):
                        tool_input = {}
                    blocks.append({
                        "type": "tool_use",
                        "id": tc.get("id"),
                        "name": fn.get("name"),
                        "input": tool_input,
                    })
                out.append({"role": "assistant", "content": blocks})
                continue

            # plain user/assistant text turn (string) or vision turn
            # (multipart list) -- _translate_content_blocks() is a no-op
            # pass-through for the plain-string case, same object as
            # before this fix.
            out.append({"role": role, "content": cls._translate_content_blocks(m.get("content", ""))})

        return out

    def _build_payload(self, messages, tools=None, max_tokens=4096, temperature=0.7, stream=False):
        system_str, convo = self._split_system(messages)
        self._reject_if_vision_unsupported(convo)
        payload = {
            "model": self.default_model,
            "max_tokens": max_tokens,
            "messages": self._translate_messages(convo),
            "stream": stream,
        }
        if self._accepts_temperature(self.default_model):
            payload["temperature"] = temperature
        if system_str:
            payload["system"] = system_str
        translated_tools = self._translate_tools(tools)
        if translated_tools:
            payload["tools"] = translated_tools
        return payload

    # ------------------------------------------------------------------
    # Non-streaming chat
    # ------------------------------------------------------------------

    def chat(self, messages, tools=None, temperature=0.7, max_tokens=1024,
             disable_thinking: bool = False,
             reasoning_effort: Optional[str] = None,
             tool_choice_mode: Optional[ToolChoiceMode] = None):
        # disable_thinking accepted for interface consistency with
        # complete_utility() but not acted on here for THINKING itself —
        # this backend doesn't enable Anthropic's extended-thinking mode by
        # default (see _build_payload), so the prefill-vs-thinking conflict
        # this param exists for doesn't apply. Worth a real look if
        # extended thinking ever gets wired in here — Anthropic's API has a
        # similar constraint around prefill and extended thinking. Still
        # routed through _effective_reasoning_effort() below so the
        # disable_thinking-wins precedence contract holds regardless.
        #
        # tool_choice_mode (AGENT-CONTINUATION-01B) accepted for interface
        # consistency but INERT here, same convention as disable_thinking
        # above -- supports_required_tool_choice is not overridden on this
        # class (stays the BaseLLMBackend False default), because Anthropic's
        # real tool_choice contract (documented as {"type": "any"}) has not
        # been live-verified against a real Anthropic API key in this
        # environment. Left unimplemented rather than guessed -- see
        # AGENT-CONTINUATION-01B's provider support matrix.
        payload = self._build_payload(messages, tools, max_tokens, temperature, stream=False)
        # Patch 3A.4 Part 3 -- apply the already-verified native translation
        # (Part 2A's output_config.effort) after the payload is fully built,
        # before the HTTP call. self.default_model is a stable instance
        # attribute (not a method call) already reused consistently here.
        effective_effort = self._effective_reasoning_effort(reasoning_effort, disable_thinking, model=self.default_model)
        self.apply_reasoning(payload, effective_effort, model=self.default_model)
        resp = None  # BACKEND-ERROR-01: bound-checkable for the HTTPError handler
        try:
            resp = self._post_messages(payload)
            resp.raise_for_status()
            return resp.json()
        except requests.exceptions.ConnectionError:
            raise ConnectionError("Anthropic API not reachable.")
        except requests.exceptions.Timeout:
            raise TimeoutError("Anthropic API request timed out.")
        except requests.exceptions.HTTPError as e:
            # Was an unbounded, unredacted print of the raw body -- same
            # hygiene gap gemini_backend.py's equivalent print already
            # avoided (bounded to 500 chars there). Anthropic's error body
            # carries no thoughtSignature-class secret to redact, but an
            # arbitrarily large body still shouldn't dump in full.
            if resp is None:
                # HTTPError escaped the transport call itself (custom adapter,
                # session hook, or strict-provider test double) — never
                # dereference an unbound response; diagnose from the
                # exception, which stays preserved as __context__.
                raise RuntimeError(format_anthropic_error(None, "", str(e)))
            print(f"[HTTP ERROR BODY] {resp.text[:500]}", flush=True)
            raise RuntimeError(format_anthropic_error(resp.status_code, resp.text, str(e)))

    def extract_message(self, response):
        """
        Normalize an Anthropic /v1/messages response back into the OpenAI-shaped
        dict the rest of agent.py expects (mirrors what LMStudioBackend.extract_message
        hands back): {"role", "content", "tool_calls": [...] or omitted}.
        """
        content_blocks = response.get("content", [])
        text_parts = []
        tool_calls = []

        for block in content_blocks:
            btype = block.get("type")
            if btype == "text":
                text_parts.append(block.get("text", ""))
            elif btype == "tool_use":
                tool_calls.append({
                    "id": block.get("id"),
                    "type": "function",
                    "function": {
                        "name": block.get("name"),
                        "arguments": json.dumps(block.get("input", {})),
                    },
                })
            # "thinking" blocks deliberately excluded from extract_message's content —
            # they're surfaced via chat_stream's think sentinels instead, not here.

        message = {"role": "assistant", "content": "".join(text_parts)}
        if tool_calls:
            message["tool_calls"] = tool_calls
        return message

    # AGENT-CONTINUATION-01A -- repo-local precedent check found zero prior
    # references to Anthropic's stop_reason anywhere in this codebase (no
    # fixture, no test, no comment), so this mapping is sourced from
    # Anthropic's own stable public Messages API contract rather than any
    # local prior art. Deliberately narrow to the two values load-bearing
    # for this contract (a clean stop, and truncation) -- stop_sequence,
    # pause_turn, refusal, and anything unrecognized fall through to
    # UNKNOWN rather than a guessed classification.
    # ANTHROPIC-MODEL-CAPABILITY-REFRESH-01: model_context_window_exceeded is
    # Anthropic's documented truncation at the context window -- the same
    # "cut off before the model chose to stop" meaning as max_tokens.
    _COMPLETE_STOP_REASONS = frozenset({"end_turn", "tool_use"})
    _INCOMPLETE_STOP_REASONS = frozenset({"max_tokens", "model_context_window_exceeded"})

    # A stream ending on one of these is not a Final answer, whatever text
    # arrived before it. Raised as RuntimeError so core/agent.py's
    # _stream_final() renders its "[Stream error: ...]" error response
    # (ERROR_RESPONSE_PREFIXES) instead of persisting a clean Final.
    _STREAM_FAILED_STOP_REASONS = {
        "refusal": "the provider declined to complete this response",
        "max_tokens": "the response was cut off at the output token limit",
        "model_context_window_exceeded": "the response was cut off at the model's context window",
    }

    def extract_termination(self, response) -> TerminationStatus:
        stop_reason = response.get("stop_reason") if isinstance(response, dict) else None
        if stop_reason in self._COMPLETE_STOP_REASONS:
            return TerminationStatus.COMPLETE
        if stop_reason in self._INCOMPLETE_STOP_REASONS:
            return TerminationStatus.INCOMPLETE
        return TerminationStatus.UNKNOWN

    # ------------------------------------------------------------------
    # Streaming chat
    # ------------------------------------------------------------------

    def chat_stream(self, messages, max_tokens=1024, temperature=0.7,
                     reasoning_effort: Optional[str] = None):
        """
        Yields plain text chunks, wrapping extended-thinking content in
        __THINK_START__ / __THINK_END__ sentinels — same convention lmstudio.py
        uses for reasoning_content/<think> tags.

        NOTE: base.py's chat_stream signature carries no `tools` param — confirmed
        against the live abstract method. Tool-calling only ever happens through
        the non-streaming chat() path; agent.py's tool loop presumably calls chat()
        when tools are in play and only reaches for chat_stream() on the final,
        tool-free turn. That matches how OpenAI-shaped streaming works too (tool
        call deltas exist in principle, but this codebase's contract doesn't route
        through chat_stream for them), so there is no tool_use handling needed
        here at all — content_block_start/delta/stop for tool_use blocks simply
        won't occur on a request built without `tools` in the payload.
        """
        payload = {
            "model": self.default_model,
            "max_tokens": max_tokens,
            "stream": True,
        }
        if self._accepts_temperature(self.default_model):
            payload["temperature"] = temperature
        system_str, convo = self._split_system(messages)
        self._reject_if_vision_unsupported(convo)
        payload["messages"] = self._translate_messages(convo)
        if system_str:
            payload["system"] = system_str

        # Patch 3A.4 Part 3 -- same native translation as chat() above, no
        # disable_thinking on this signature so no precedence guard needed.
        self.apply_reasoning(payload, reasoning_effort, model=self.default_model)

        resp = None  # BACKEND-ERROR-01: bound-checkable for the HTTPError handler
        try:
            resp = self._post_messages(payload, stream=True)
            resp.raise_for_status()
        except requests.exceptions.ConnectionError:
            raise ConnectionError("Anthropic API not reachable.")
        except requests.exceptions.Timeout:
            raise TimeoutError("Anthropic API request timed out.")
        except requests.exceptions.HTTPError as e:
            # This branch didn't exist before -- an HTTP error on the
            # streaming path (rate limited, overloaded, billing/permission
            # failure -- the exact class of failure chat()'s non-streaming
            # path already handles above) used to leak as a raw requests.
            # exceptions.HTTPError instead of the RuntimeError chat() raises.
            # core/agent.py's _stream_final() only catches (ConnectionError,
            # TimeoutError, RuntimeError, ValueError) for its graceful
            # "[Stream error: ...]" handling -- an uncaught HTTPError skipped
            # that path entirely and fell through to a cruder top-level
            # handler instead. Same shape as chat()'s handling, just also
            # applied here.
            if resp is None:
                # See chat(): HTTPError from the transport call itself must
                # never dereference an unbound response.
                raise RuntimeError(format_anthropic_error(None, "", str(e)))
            print(f"[HTTP ERROR BODY] {resp.text[:500]}", flush=True)
            raise RuntimeError(format_anthropic_error(resp.status_code, resp.text, str(e)))

        thinking_open = False
        stop_reason = None
        stop_details = None
        stream_failure = None

        for raw_line in resp.iter_lines():
            if not raw_line:
                continue
            # Same fix as gemini_backend.py's chat_stream(): Anthropic's SSE
            # stream also has no charset param on its Content-Type
            # (text/event-stream), so requests.Response.encoding defaults to
            # ISO-8859-1 and decode_unicode=True would mangle multi-byte
            # UTF-8 text. Decode explicitly instead.
            raw_line = raw_line.decode("utf-8")
            if not raw_line.startswith("data:"):
                continue
            data_str = raw_line[len("data:"):].strip()
            if data_str == "[DONE]":
                break
            try:
                event = json.loads(data_str)
            except json.JSONDecodeError:
                continue

            etype = event.get("type")

            if etype == "content_block_delta":
                delta = event["delta"]
                dtype = delta.get("type")

                if dtype == "text_delta":
                    yield delta.get("text", "")

                elif dtype == "thinking_delta":
                    if not thinking_open:
                        yield "__THINK_START__"
                        thinking_open = True
                    yield delta.get("thinking", "")

            elif etype == "content_block_stop":
                if thinking_open:
                    yield "__THINK_END__"
                    thinking_open = False

            elif etype == "message_delta":
                delta = event.get("delta")
                if isinstance(delta, dict):
                    stop_reason = delta.get("stop_reason") or stop_reason
                    stop_details = delta.get("stop_details") or stop_details

            elif etype == "error":
                # A mid-stream provider error (e.g. overloaded_error) arrives
                # as an SSE event on an HTTP 200 response.
                info = classify_anthropic_error(None, json.dumps(event))
                stream_failure = (f"Anthropic error ({info['kind']}, mid-stream): "
                                  f"{info['message'] or 'unspecified stream error'}")
                break

            elif etype == "message_stop":
                break

        # safety net: close an unterminated thinking block if the stream ended mid-block
        if thinking_open:
            yield "__THINK_END__"

        if stream_failure is None and stop_reason in self._STREAM_FAILED_STOP_REASONS:
            category = stop_details.get("category") if isinstance(stop_details, dict) else None
            suffix = f", category={category}" if isinstance(category, str) and category else ""
            stream_failure = (f"Anthropic stream ended without a complete answer "
                              f"(stop_reason={stop_reason}{suffix}): "
                              f"{self._STREAM_FAILED_STOP_REASONS[stop_reason]}.")
        if stream_failure is not None:
            close = getattr(resp, "close", None)
            if callable(close):
                close()
            raise RuntimeError(stream_failure)
