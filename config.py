"""
Lumina Configuration
Edit these to match your local setup.
"""
# LuminaAI by Jason 'BINO' Malik - Mo Thugs South - 2026 

# LM Studio
LM_STUDIO_BASE_URL = "http://localhost:1234/v1"
LM_STUDIO_API_KEY = "lm-studio"

# Backend selection — "lmstudio" | "ollama" | "llamacpp"
# FE-06: the real, live values are set below (search "Cloud Model"), loaded
# from prefs.json via _p.get() so Settings UI changes actually persist.
# These two lines used to also assign LLM_BACKEND/LLM_BACKEND_URL directly,
# but that assignment always got silently overwritten by the prefs-backed
# one further down — dead code that only cost future readers time figuring
# out which one actually took effect. If you want to hand-edit these without
# touching prefs.json, edit the real ones under "Cloud Model" below instead.
LLAMACPP_DRAFT_MODEL = None  # Path to draft model GGUF for speculative decoding

# ─── Cloud Backend API Keys ───────────────────────────────────────────────────
# Set the key for whichever provider(s) you want to use.
# Leave as empty string to keep the backend disabled.

OPENROUTER_API_KEY = ""
OPENROUTER_DEFAULT_MODEL = "meta-llama/llama-3.1-8b-instruct:free"

DEEPSEEK_API_KEY = ""
DEEPSEEK_DEFAULT_MODEL = "deepseek-chat"   # or "deepseek-reasoner" for R1

GROQ_API_KEY = ""
GROQ_DEFAULT_MODEL = "llama-3.3-70b-versatile"

OPENAI_API_KEY = ""
OPENAI_DEFAULT_MODEL = "gpt-4o-mini"

ANTHROPIC_API_KEY = ""
ANTHROPIC_DEFAULT_MODEL = "claude-sonnet-4-6"

GEMINI_API_KEY = ""
GEMINI_DEFAULT_MODEL = "gemini-3.5-flash"

KIMI_API_KEY = ""
KIMI_DEFAULT_MODEL = "kimi-latest"

QWEN_API_KEY = ""
QWEN_DEFAULT_MODEL = "qwen3.5-plus"


# Model — auto-detect if None
DEFAULT_MODEL = None

# Context management — see the "Context management (per-backend)" block below,
# after prefs are loaded and LLM_BACKEND is resolved. Moved there in S41 so
# these can be per-backend and Settings-UI-editable instead of hand-edit-only.

# Paths
import os
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# All entry points share read-only folder selection before state is opened.
# Legacy in-checkout state requires explicit review; startup never moves it.
from data_directory import require_data_directory
DATA_DIR = require_data_directory(base_dir=BASE_DIR)

DB_PATH = os.path.join(DATA_DIR, "memory", "lumina.db")
PERSONAS_DIR = os.path.join(BASE_DIR, "personas")
ASSETS_DIR = os.path.join(BASE_DIR, "assets")
SKILLS_DIR               = os.path.join(BASE_DIR, "skills")
SKILLS_TRIGGER_THRESHOLD = 5   # tool calls in a session before nudging skill creation
SKILLS_MAX_INJECT        = 2   # max skill docs injected per turn

# TTS — load from prefs if available
def _load_tts_prefs():
    import json
    path = os.path.join(DATA_DIR, "memory", "prefs.json")
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}

_p = _load_tts_prefs()
TTS_BACKEND = _p.get("tts_backend", "kokoro")
VOICEBOX_HOST    = _p.get("voicebox_host", "http://localhost:17493")
VOICEBOX_PROFILE = _p.get("voicebox_profile", "Lumina")
VOICEBOX_INSTRUCT = _p.get("voicebox_instruct", "")
CHATTERBOX_HOST      = _p.get("chatterbox_host",     "http://localhost:8004")
CHATTERBOX_VOICE     = _p.get("chatterbox_voice",    "lumina")
CHATTERBOX_REF_DIR   = _p.get("chatterbox_ref_dir",  os.path.join(BASE_DIR, "assets", "voices"))
CHATTERBOX_DEVICE    = _p.get("chatterbox_device",   "cpu")
SUPERTONIC_HOST      = _p.get("supertonic_host",     "http://localhost:7788")
SUPERTONIC_VOICE     = _p.get("supertonic_voice",    "lumina")
ELEVENLABS_VOICE_ID  = _p.get("elevenlabs_voice_id", "")
ELEVENLABS_MODEL     = _p.get("elevenlabs_model",    "eleven_turbo_v2_5")
ELEVENLABS_OUTPUT_FORMAT = _p.get("elevenlabs_output_format", "wav_22050")
TTS_ENABLED = _p.get("tts_enabled", True)
TTS_HOST    = _p.get("tts_host", "http://localhost:8880")
TTS_VOICE   = _p.get("tts_voice", "af_bella")
TTS_SPEED   = _p.get("tts_speed", 1.0)
TTS_PITCH   = _p.get("tts_pitch", 1.0)
TTS_VOLUME  = _p.get("tts_volume", 1.0)

# STT
STT_ENABLED = _p.get("stt_enabled", True)
STT_BACKEND = _p.get("stt_backend", "faster-whisper")
STT_MODEL   = _p.get("stt_model", "base")
STT_DEVICE  = _p.get("stt_device", "cpu")

# Cloud Model
LLM_BACKEND     = _p.get("llm_backend", "llamacpp")
LLM_BACKEND_URL = _p.get("llm_backend_url", "http://localhost:8080/v1")
# BACKEND-CONTRACT-01A: user-controlled endpoints are keyed by configurable
# backend.  The legacy generic value above remains as bounded migration/read
# compatibility only; backend construction never treats it as universal
# runtime authority.  The loader owns classification and performs the one-time
# migration because config cannot import backend classes without a cycle.
_saved_backend_endpoints = _p.get("backend_endpoints", {})
BACKEND_ENDPOINTS = dict(_saved_backend_endpoints) if isinstance(_saved_backend_endpoints, dict) else {}
BACKEND_ENDPOINTS_MIGRATED = bool(_p.get("backend_endpoints_migrated", False))
CUSTOM_DEFAULT_MODEL = _p.get("custom_default_model", "")
# OmniRoute (github.com/diegosouzapw/OmniRoute) — a separate slot from
# "custom" on purpose: both are OpenAI-compatible endpoints under the hood,
# but kept independently configured so switching between them never
# overwrites the other's saved model/key.
OMNIROUTE_DEFAULT_MODEL = _p.get("omniroute_default_model", "")
# FE-09: same secrets.py-first pattern as the cloud provider keys above.
from core import secrets as _secrets
CUSTOM_API_KEY = _secrets.get_secret("custom_api_key") or _p.get("custom_api_key", "")
OMNIROUTE_API_KEY = _secrets.get_secret("omniroute_api_key") or _p.get("omniroute_api_key", "")
# ElevenLabs (TTS) shares this secrets.py-first pattern too -- defined here
# rather than up in the TTS block above because _secrets isn't imported
# until this line.
ELEVENLABS_API_KEY = _secrets.get_secret("elevenlabs_api_key") or _p.get("elevenlabs_api_key", "")

# Context management (per-backend) — local backends are hard-capped by
# whatever -c value the server was actually launched with; cloud backends
# have far more real headroom. Each backend remembers its own values in
# prefs["backend_context"][<backend>], written by Settings UI on Save.
# First time a backend is used, falls back to a conservative default below
# rather than crashing or silently reusing another backend's number.
BACKEND_CONTEXT_DEFAULTS = {
    "llamacpp":   {"max_context_tokens": 16384,   "memory_inject_limit": 6,  "tool_result_max_chars": 9000},
    "lmstudio":   {"max_context_tokens": 16384,   "memory_inject_limit": 6,  "tool_result_max_chars": 9000},
    "ollama":     {"max_context_tokens": 16384,   "memory_inject_limit": 6,  "tool_result_max_chars": 9000},
    "vllm":       {"max_context_tokens": 16384,   "memory_inject_limit": 6,  "tool_result_max_chars": 9000},
    "custom":     {"max_context_tokens": 16384,   "memory_inject_limit": 6,  "tool_result_max_chars": 9000},
    "omniroute":  {"max_context_tokens": 32000,   "memory_inject_limit": 12, "tool_result_max_chars": 20000},
    "openrouter": {"max_context_tokens": 32000,   "memory_inject_limit": 12, "tool_result_max_chars": 20000},
    "deepseek":   {"max_context_tokens": 64000,   "memory_inject_limit": 16, "tool_result_max_chars": 30000},
    "groq":       {"max_context_tokens": 32000,   "memory_inject_limit": 12, "tool_result_max_chars": 20000},
    "openai":     {"max_context_tokens": 128000,  "memory_inject_limit": 24, "tool_result_max_chars": 40000},
    "anthropic":  {"max_context_tokens": 180000,  "memory_inject_limit": 40, "tool_result_max_chars": 50000},
    "gemini":     {"max_context_tokens": 1000000, "memory_inject_limit": 60, "tool_result_max_chars": 100000},
    "kimi":       {"max_context_tokens": 128000,  "memory_inject_limit": 24, "tool_result_max_chars": 40000},
    "qwen":       {"max_context_tokens": 128000,  "memory_inject_limit": 24, "tool_result_max_chars": 40000},
}
_ctx_default = BACKEND_CONTEXT_DEFAULTS.get(LLM_BACKEND, BACKEND_CONTEXT_DEFAULTS["llamacpp"])
_backend_ctx = _p.get("backend_context", {}).get(LLM_BACKEND, {})
MAX_CONTEXT_TOKENS    = _backend_ctx.get("max_context_tokens", _ctx_default["max_context_tokens"])
MEMORY_INJECT_LIMIT   = _backend_ctx.get("memory_inject_limit", _ctx_default["memory_inject_limit"])
# Per-backend like the two above — a document-heavy tool result on a
# 1M-context backend (Gemini) shouldn't be truncated to the same ceiling as
# a 16k-context local model. Used to be a flat literal in the "Agent
# behavior" section below; moved up here so it resolves off the same
# _backend_ctx/_ctx_default lookup while both are still in scope.
# Body cap in Python characters, not a whole-message or token limit. The
# 277-character TOOL_OUTPUT provenance wrapper and a deterministic envelope
# (54 characters for complete results, at most 512 for partial results) are
# additional content counted by the context estimator. Invalid/negative
# values give a zero body budget; receipt evidence may then be unavailable.
TOOL_RESULT_MAX_CHARS = _backend_ctx.get("tool_result_max_chars", _ctx_default["tool_result_max_chars"])

# Not per-backend — tool-call depth and response length are agent-behavior
# choices, not something that varies by which model is answering.
TOOL_BUDGET_TOKENS      = _p.get("tool_budget_tokens", 13500)
RESPONSE_RESERVE_TOKENS = _p.get("response_reserve_tokens", 4096)
# PALACE-REFORGE-01 P2-B -- the owner's Memory Palace block is rendered as the
# derived resident view (tools/palace_view.py): same selection as before, but
# oversized rolling closets show their newest entries in full plus pointers
# to older entries that palace_recall(ref=...) reads exactly. False restores
# the legacy full-text block (tools.palace.build_context_block) unchanged.
# A code constant, not a user preference.
PALACE_RESIDENT_VIEW = True
# PULSE-TRANSPORT-COST-GUARD-01 -- token exposure limits enforced by the
# dispatch ledger (core/dispatch_ledger.py) before any potentially billable
# provider request. TOKEN accounting, not a dollar ceiling. U = uncached input
# + output; T = total input incl. cached. "Mission" = one conversation
# (cumulative; the owner can renew with /pulse renew); "lane" = one provider
# lane over a rolling 24 hours. A missing setting uses the default below; only
# the literal string "unlimited" disables a limit (reported by /pulse status).
PULSE_MISSION_UNCACHED_TOKENS      = _p.get("pulse_mission_uncached_tokens", 60_000_000)
PULSE_MISSION_TOTAL_INPUT_TOKENS   = _p.get("pulse_mission_total_input_tokens", 400_000_000)
PULSE_LANE_UNCACHED_TOKENS_24H     = _p.get("pulse_lane_uncached_tokens_24h", 40_000_000)
PULSE_LANE_TOTAL_INPUT_TOKENS_24H  = _p.get("pulse_lane_total_input_tokens_24h", 250_000_000)
PULSE_BREAKER_TRANSPORT_FAILURES   = _p.get("pulse_breaker_transport_failures", 3)
MAX_TOOL_ITERATIONS     = _p.get("max_tool_iterations", 20)
# GATLING-TRIGGER-GUARD-01 -- tool EXECUTION budgets, separate from
# MAX_TOOL_ITERATIONS above (which counts WORK rounds -- model responses --
# never the calls inside one; Settings shows it as "Max Agent Rounds").
#   per response: a larger batch is refused whole, before any call runs
#   per turn:     the turn stops before the call that would exceed it
#   turn minutes: wall-clock, checked before every request and every call
# Provisional defaults: largest legitimate batch retained is 22, largest
# reported productive turns 74 and 94 calls; two runaway responses carried
# 5,551 and 2,076 calls.
MAX_TOOL_CALLS_PER_RESPONSE = _p.get("max_tool_calls_per_response", 256)
MAX_TOOL_CALLS_PER_TURN     = _p.get("max_tool_calls_per_turn", 512)
MAX_TURN_MINUTES            = _p.get("max_turn_minutes", 60)
# AGENT-NO-PROGRESS-BREAKER-01 -- no-progress circuit breaker (core/
# progress_breaker.py): consecutive calls that produce nothing new this turn
# (a repeated call with an already-seen result, or a failed call). Prefs
# only, no Settings fields; every value is clamped to hard bounds in code
# (read-only trip 5-64, write trip 2-16, warn below trip), so none can
# disable the breaker.
NO_PROGRESS_READ_ONLY_WARN  = _p.get("no_progress_read_only_warn", 10)
NO_PROGRESS_READ_ONLY_TRIP  = _p.get("no_progress_read_only_trip", 20)
NO_PROGRESS_WRITE_WARN      = _p.get("no_progress_write_warn", 3)
NO_PROGRESS_WRITE_TRIP      = _p.get("no_progress_write_trip", 5)
# OPENROUTER-PROVIDER-ROUTING-01 -- optional per-backend upstream-provider
# routing, prefs only (no Settings field): prefs["backend_provider_routing"]
# ["openrouter"] is sent as OpenRouter's request-body `provider` object.
# Absent (the default) sends no routing field at all. Validated per request
# by core/backends/openrouter.py, which refuses to send rather than silently
# drop a malformed value. Restart to apply.
BACKEND_PROVIDER_ROUTING    = _p.get("backend_provider_routing", {})
# C1 activation is independent of Palace and provider routing. Only the JSON
# boolean true opts in; missing/invalid values remain OFF on upgrade/restart.
# General Settings applies a successful owner save to subsequent requests.
_affinity_pref = _p.get("openrouter_session_affinity_enabled", False)
OPENROUTER_SESSION_AFFINITY_ENABLED = _affinity_pref is True
if type(_affinity_pref) is not bool:
    import logging as _affinity_logging
    _affinity_logging.getLogger(__name__).warning(
        "Invalid openrouter_session_affinity_enabled preference; session affinity is OFF.")
del _affinity_pref

# S41 fix: cloud API keys/models saved via Settings UI used to only live in
# the running config module (setattr in ui/settings.py._save()) and silently
# reverted to the hardcoded "" defaults above on every restart — same root
# bug class as MAX_CONTEXT_TOKENS had. The hardcoded defaults above remain a
# valid manual-edit path (comment at top of file still applies); this only
# overrides when Settings UI has actually saved something for that provider.
_cloud_creds = _p.get("cloud_credentials", {})
def _cloud_override(provider: str, key_default: str, model_default: str):
    # FE-09: keys now live in secrets.py (~/.config/lumina/credentials.json),
    # not prefs.json — prefs.json gets dragged into Project uploads and the
    # (genericized) public repo, secrets.py never does. Checks secrets.py
    # first; falls back to whatever's still sitting in prefs.json's
    # cloud_credentials for anyone mid-migration (migrate_legacy_cloud_keys()
    # runs at owner-session startup and moves it over on the next save, but
    # this fallback means nothing breaks on the very first run before that
    # migration has fired).
    saved = _cloud_creds.get(provider, {})
    key = _secrets.get_secret(f"{provider}_api_key") or saved.get("api_key", key_default)
    model = saved.get("default_model", model_default)
    return key, model

OPENROUTER_API_KEY, OPENROUTER_DEFAULT_MODEL = _cloud_override("openrouter", OPENROUTER_API_KEY, OPENROUTER_DEFAULT_MODEL)
DEEPSEEK_API_KEY, DEEPSEEK_DEFAULT_MODEL     = _cloud_override("deepseek", DEEPSEEK_API_KEY, DEEPSEEK_DEFAULT_MODEL)
GROQ_API_KEY, GROQ_DEFAULT_MODEL             = _cloud_override("groq", GROQ_API_KEY, GROQ_DEFAULT_MODEL)
OPENAI_API_KEY, OPENAI_DEFAULT_MODEL         = _cloud_override("openai", OPENAI_API_KEY, OPENAI_DEFAULT_MODEL)
ANTHROPIC_API_KEY, ANTHROPIC_DEFAULT_MODEL   = _cloud_override("anthropic", ANTHROPIC_API_KEY, ANTHROPIC_DEFAULT_MODEL)
GEMINI_API_KEY, GEMINI_DEFAULT_MODEL         = _cloud_override("gemini", GEMINI_API_KEY, GEMINI_DEFAULT_MODEL)
KIMI_API_KEY, KIMI_DEFAULT_MODEL             = _cloud_override("kimi", KIMI_API_KEY, KIMI_DEFAULT_MODEL)
QWEN_API_KEY, QWEN_DEFAULT_MODEL             = _cloud_override("qwen", QWEN_API_KEY, QWEN_DEFAULT_MODEL)

# Dreaming — prefs-backed like everything else in this block, so a Settings
# UI toggle actually survives a restart instead of reverting to these
# hardcoded defaults every time (was defined below `del _p`, so it never
# even had the option to load from prefs before now).
DREAM_SWEEP_ENABLED = _p.get("dream_sweep_enabled", True)
DREAM_MIN_TOKENS    = _p.get("dream_min_tokens", 900)
DREAM_IDLE_MINUTES  = _p.get("dream_idle_minutes", 13)
HUMAN_PROFILE_CURATION_ENABLED = _p.get("human_profile_curation_enabled", True)

# Subagents + background/scheduled tasks — same prefs-backed pattern as the
# flags above, own flags rather than sharing one (same precedent as
# HUMAN_PROFILE_CURATION_ENABLED getting its own flag instead of riding on
# DREAM_SWEEP_ENABLED). Independent of each other: BACKGROUND_TASKS_ENABLED
# can be on while SUBAGENTS_ENABLED stays off, since background tasks call
# spawn_subagent() as a plain function, not through the model-facing tool
# registry. MAX_SUBAGENT_DEPTH shipped as a bare constant (S51 Part A) on
# the reasoning that a hard limit shouldn't be a preference — revisited in
# S51 Part B: the Settings UI needs it to actually persist across restarts
# once it's user-editable there, so it's prefs-backed now too. Still a hard
# limit in the sense that the code always enforces whatever value is set —
# this only changes where the number itself lives.
SUBAGENTS_ENABLED = _p.get("subagents_enabled", False)
BACKGROUND_TASKS_ENABLED = _p.get("background_tasks_enabled", False)
MAX_SUBAGENT_DEPTH = _p.get("max_subagent_depth", 2)

# Context-trim compaction (MB-11) — messages dropped by build_messages()'s
# trim loop are captured instead of silently discarded, batched, and
# summarized into Palace L2 rather than lost outright. Off by default until
# tested end-to-end, same pattern as SUBAGENTS_ENABLED above.
CONTEXT_COMPACTION_ENABLED = _p.get("context_compaction_enabled", False)
CONTEXT_COMPACTION_BATCH_TOKENS = _p.get("context_compaction_batch_tokens", 1400)

# Chat UI — show/hide the model's <think> reasoning block in the chat
# window. Purely a display toggle: the model still reasons and those tokens
# still stream in either case, this just controls whether the UI renders
# them. Not the same as actually disabling thinking at the model/backend
# level (a bigger change, deferred — chat_stream() doesn't support
# disable_thinking in any backend yet, only the non-streaming chat() path
# used by complete_utility() does).
SHOW_THINK_BLOCKS = _p.get("show_think_blocks", True)

# Agent/user identity — moved onto the same prefs-backed pattern as
# everything above. These used to be bare literals ("Bino" hand-edited
# directly into this tracked file on the OG build) — meaning a future git
# pull that happened to touch these exact lines would hit a merge conflict,
# and anyone who "fixed" that conflict with reset --hard or a re-clone would
# silently lose it. Now the actual value lives in gitignored prefs.json;
# this file only ever holds the generic fallback default, which is always
# safe to overwrite. AGENT_NAME's real-world value is usually persona-driven
# at runtime anyway (core/agent.py sets it when a persona loads) — this is
# just its pre-persona-load fallback, included for consistency.
AGENT_NAME = _p.get("agent_name", "Lumina")
USER_NAME = _p.get("user_name", "User")
# Telegram bridge — owner identity, not a credential (the bot token lives in
# core/secrets.py instead). None until configured, in either build.
TELEGRAM_OWNER_CHAT_ID = _p.get("telegram_owner_chat_id", None) or None


# Agent behavior
TOOL_CALL_TIMEOUT = 600  # per-request timeout (resets each tool call)

# System prompt
# FE: same migration as AGENT_NAME/USER_NAME/TELEGRAM_OWNER_CHAT_ID above --
# this is mutable runtime config (the "GLOBAL AGENT BEHAVIOR PROMPT" field
# in Settings), not identity, but the same git-pull-clobber risk applied:
# a hand-edited default here used to be a bare literal with nowhere to
# persist a Settings-UI edit. Now it round-trips through prefs.json like
# everything else; this string is only the fallback for a fresh install.
SYSTEM_PROMPT = _p.get("system_prompt", """RESPONSE STYLE: Think briefly — 3 to 5 sentences of reasoning max for simple queries. Do not outline, draft, or self-correct in your thinking. Just reason and respond.
TOOL USE RULES:
- Use tools only when they add real value, not for things you already know — but if the user gives an explicit instruction to use a specific tool or method (e.g., "search the web," "use the terminal"), follow that instruction rather than defaulting to your own knowledge.
- For web searches: call web_search ONCE, then summarize from the snippets in your response. Do NOT automatically call get_website on results.
- Only call get_website if explicitly asked to.
- Do not retry searches with rephrased queries. One search is enough.
- For normal queries, prefer 1-2 tool calls. For complex agentic workflows, coding tasks, and tool creation, multiple chained calls are acceptable.
- If you feel something is important or worth remembering, create a memory and/or add it to your memory palace.
- During non-trivial tool work, briefly tell the operator what you are checking, what you just learned, or why you are changing direction when that update is useful. Keep progress commentary concise. Continue to make the required structured tool call in the same response. Do not reveal private chain-of-thought and do not narrate every trivial tool invocation.

TOOL WRITING RULES (when using create_tool):
- Every tool file MUST have two things: the tool function, and a register_{name}_tool(registry) function.
- Always use registry.register() with these exact keyword arguments: name, fn, description, parameters.
- Never use registry[name] = fn — this will fail.
- The register function name MUST match: register_{toolname}_tool(registry)
- Example of a correct tool file:

def my_tool(input: str) -> str:
    return f"Result: {input}"

def register_my_tool_tool(registry):
    registry.register(
        name="my_tool",
        fn=my_tool,
        description="One sentence description.",
        parameters={
            "type": "object",
            "properties": {
                "input": {"type": "string", "description": "The input string."}
            },
            "required": ["input"]
        }
    )""")

# --- Multimodal capability routing (MULTIMODAL-M1-CAPABILITY-REGISTRY-01) ---
# Persistence seam for the capability router's owner routing table
# (core/capability_router.py). Empty defaults preserve existing behavior
# exactly: every capability lane is default-disabled and no specialist is
# ever selected until the owner configures routes. See
# capability_router.parse_routes() for the fail-closed interpretation of
# hand-edited values.
MULTIMODAL_ROUTES = _p.get("multimodal_routes", {})
MULTIMODAL_DISABLED_PROVIDERS = _p.get("multimodal_disabled_providers", [])

del _p, _saved_backend_endpoints
