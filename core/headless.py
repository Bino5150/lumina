"""
Headless turn primitive — instantiate an Agent with no UI, no TTS, no Qt
signals, run one turn, return a structured result. Every comms transport
and subagents build on this.

owner/channel_id have NO safe default — every call site decides them
explicitly. See LUMINA_SECURITY_HARDENING_BLUEPRINT.md Part 3.
"""
import re
import threading
import time
from core.agent import LuminaAgent
from core import suspension, suspension_runtime
from core.reasoning_preferences import resolve_reasoning_effort
from tools.chrome_companion import (
    CHROME_ACTION_TOOL_NAMES as CHROME_COMPANION_ACTION_TOOL_NAMES,
    CHROME_TOOL_NAMES as CHROME_COMPANION_TOOL_NAMES,
    telemetry_result_summary as chrome_companion_telemetry_summary,
)

# Process-lifetime cache, keyed by channel_id, so a channel can hold an
# actual conversation across messages.
_agents: dict = {}
_last_used: dict = {}   # channel_id -> unix timestamp of last access
_is_owner: dict = {}    # channel_id -> owner bool, tracked for the reaper below
_turn_locks: dict = {}  # channel_id -> Lock serializing one cached agent's turns
_on_idle_callback = None  # set via set_idle_callback(), fired before a channel is reaped


# Guards the three dicts above. Became necessary once comms/discord_bridge.py
# started running run_headless_turn() via asyncio.to_thread() (S36b — fixing
# a separate bug where a direct blocking call froze the event loop and
# starved Discord's heartbeat). Multiple Discord messages arriving close
# together can now genuinely hit this cache from different threads at once.
# RLock, not Lock — get_headless_agent() calls _reap_idle() internally and
# both need the lock, so it has to be safe to re-acquire from the same
# thread. Deliberately does NOT wrap agent.chat() itself (see
# run_headless_turn below) — only the cache bookkeeping is serialized, not
# the actual LLM call, so this doesn't force channels to queue behind each
# other for inference.
_lock = threading.RLock()

# Idle reaping only targets owner=False agents. Telegram is the one
# owner=True channel today, single instance, low cardinality — no reason
# to make it forget context on a timer. Discord is the actual resource
# risk: every public channel that gets used spins up its own
# ContextManager competing for the same 4GB card as the desktop session.
# An idle one sitting around after everyone's left is pure waste.
IDLE_TIMEOUT_SECONDS = 30 * 60  # 30 min

# Found live (S36, Discord test): a small local model can hallucinate
# tool-call syntax as plain text for a function it was never given (e.g.
# search_memory, which isn't in Discord-Safe). When that happens,
# is_tool_call() never fires — the backend only recognizes a real
# structured tool_calls field, not text that merely resembles one — so
# nothing gets dispatched and registry.call() is never reached. Verified
# directly: calling registry.call("search_memory", ...) on the same
# session returns "[Tool 'search_memory' is currently disabled.]" — a
# second, independent gate that would have caught it even if the first
# one hadn't. So nothing is ever actually exposed by this. But it looks
# broken and vaguely alarming to a real user, and it's a sign the model
# tried to reach past its sandbox — worth stripping before a non-owner
# ever sees it, regardless of how harmless it turned out to be.
_FAKE_TOOL_CALL_RE = re.compile(r"<tool_call>.*?</tool_call>", re.DOTALL | re.IGNORECASE)


def _sanitize_response(text: str, owner: bool) -> str:
    if owner or not text:
        return text
    if _FAKE_TOOL_CALL_RE.search(text):
        print("[HEADLESS] Stripped hallucinated tool-call syntax from a "
              "non-owner response — nothing was dispatched, see headless.py "
              "comment for why this is safe but still gets scrubbed.", flush=True)
        cleaned = _FAKE_TOOL_CALL_RE.sub("", text).strip()
        return cleaned or "I don't have access to that here — happy to help with something else!"
    return text


def set_idle_callback(fn):
    """Register a callback fired as (channel_id) right before an idle owner=False
    channel is torn down. Dreaming's Discord-Lite hook attaches here."""
    global _on_idle_callback
    _on_idle_callback = fn
    
def _log_tool_call(channel_id):
        def _fn(name, args):
            shown = "[arguments withheld]" if name in CHROME_COMPANION_ACTION_TOOL_NAMES else args
            print(f"[HEADLESS:{channel_id}] TOOL CALL → {name}({shown})", flush=True)
        return _fn


def _log_tool_result(channel_id):
        def _fn(name, result):
            if name in CHROME_COMPANION_TOOL_NAMES:
                # BROWSER-COMPANION-01A: never echo Lumina's page content to the console.
                preview = chrome_companion_telemetry_summary(result)
            else:
                preview = str(result)[:150].replace('\n', ' ')
            print(f"[HEADLESS:{channel_id}] TOOL RESULT ← {name}: {preview}", flush=True)
        return _fn

def _reap_idle():
    with _lock:
        now = time.time()
        stale = [
            cid for cid, ts in _last_used.items()
            if not _is_owner.get(cid, True) and now - ts > IDLE_TIMEOUT_SECONDS
        ]
        for cid in stale:
            _agents.pop(cid, None)
            _last_used.pop(cid, None)
            _is_owner.pop(cid, None)
            _turn_locks.pop(cid, None)

    # FE-18: callback invocation moved OUTSIDE the lock. _on_idle_callback is
    # designed to do real work (Discord-Lite's planned summarization LLM
    # call) -- firing it per-cid while holding _lock (the original
    # behavior) would freeze every channel's cache access for the full
    # duration of that work, since get_headless_agent() takes this same
    # lock on every single inbound message. Stale-detection and cache
    # cleanup above stay atomic under the lock; only the (currently inert)
    # callback call itself happens after release.
    if _on_idle_callback:
        for cid in stale:
            _on_idle_callback(cid)


# AGENT-RUNAWAY-SUSPEND-01 -- structured stop outcomes. A wrapper reports
# these as success=False so a caller (a parent model, a bridge) can never read
# a stop as a completed result; the fixed machine text rides in "response".
STOP_OUTCOMES = ("suspended", "breaker_tripped", "batch_refused")


def suspension_scope_for(channel_id: str, owner: bool):
    """The suspension scope a headless channel agent opens root turns in.
    An owner channel (Telegram) is the owner's own lineage; a public channel
    ("discord-<id>") is isolated in its own canonical channel scope. Anything
    else has none, and must be handed a token or inherit one."""
    if owner:
        return suspension.OWNER_SCOPE
    transport, sep, ident = str(channel_id).partition("-")
    # WIRE-AUTONOMY-01: an autonomous Wire conversation is isolated in its own
    # per-channel scope exactly like a public Discord channel.
    if sep and transport in ("discord", "wire") and ident:
        try:
            if transport == "wire":
                # F-3b: peer-named channels share one boundary scope.
                return suspension.wire_channel_scope(ident)
            return suspension.channel_scope(transport, ident)
        except ValueError:
            return None
    return None


def headless_reply_text(result: dict) -> str:
    """What a bridge relays for a run_headless_turn() result: the response
    for a completed turn or a structured stop (fixed machine text), and an
    error line otherwise."""
    if result.get("success") or result.get("outcome") in STOP_OUTCOMES:
        return result.get("response", "")
    return f"[Lumina error: {result.get('error')}]"


def get_headless_agent(channel_id: str, owner: bool,
                        persona: dict = None,
                        tools_profile: str = None,
                        tools_enabled: list = None,
                        force_tools_profile: str = None) -> LuminaAgent:
    """
    force_tools_profile: applied AFTER persona/tools_profile/tools_enabled,
    on every call - cached agent or freshly constructed, doesn't matter.
    This exists for transports (Discord) where the persona file's identity
    fields (name/avatar/system_prompt) are meant to be user-editable but
    tool access must never come from that same editable file. If a persona
    dict is also passed, its own "tools_profile"/"tools_enabled" keys are
    NOT trusted for tool gating when force_tools_profile is set — only its
    identity fields get applied. See comms/discord_bridge.py.

    owner authority: a cached agent's own agent.owner (fixed at
    construction) is what gates its tools, always — a later call's own
    `owner` argument is used only to construct a brand-new agent on a
    cache miss and is otherwise ignored for tool-profile application on a
    cache hit. Mirrors core/agent.py's apply_persona(), which already
    gates its own tool-profile application on self.owner rather than any
    external argument. Without this, a call-time owner=True for an
    existing owner=False channel could re-enable owner-only tools
    (run_tests, save_coding_checkpoint, ...) on that channel's cached
    registry even though the agent's actual authority never changed —
    CODING-06R's confirmed cache-hit privilege-elevation finding.
    """
    with _lock:
        _reap_idle()

        if channel_id not in _agents:
            # SKILLS-IMPORT-EXPORT-PORTABILITY-01: deterministic OFFICIAL
            # skill availability before this brand-new agent's tool registry
            # (which searches/recalls skills) starts serving turns. Only on
            # a genuine cache miss, not every inbound message -- this lock is
            # taken per message (see _reap_idle()'s own comment above).
            import config
            from core.skill_transport import ensure_official_skills_bootstrapped
            ensure_official_skills_bootstrapped(
                data_dir=config.DATA_DIR, db_path=config.DB_PATH
            )

            # DOCS-01B: same explicit-call-site, cache-miss-only discipline
            # as the skill bootstrap just above -- deterministic official
            # self-knowledge availability before this brand-new agent's tool
            # registry starts serving turns.
            from core.knowledge_bootstrap import ensure_official_knowledge_bootstrapped
            ensure_official_knowledge_bootstrapped(
                data_dir=config.DATA_DIR, db_path=config.DB_PATH
            )

            agent = LuminaAgent(owner=owner, channel_id=channel_id,
                                on_tool_call=_log_tool_call(channel_id),
                                on_tool_result=_log_tool_result(channel_id))
            agent.suspension_scope = suspension_scope_for(channel_id, owner)
            if persona:
                agent.apply_persona(persona)
            elif tools_profile or tools_enabled:
                from core.tool_profiles import apply_tool_profile
                apply_tool_profile(agent.registry, profile_name=tools_profile,
                                    tools_enabled=tools_enabled, owner=owner)
            _agents[channel_id] = agent
            _is_owner[channel_id] = owner
            _turn_locks[channel_id] = threading.Lock()

        _last_used[channel_id] = time.time()
        agent = _agents[channel_id]
        if force_tools_profile:
            from core.tool_profiles import apply_tool_profile
            if owner != agent.owner:
                print(f"[HEADLESS] get_headless_agent(channel_id={channel_id!r}) called "
                      f"with owner={owner} but the cached agent's authoritative owner is "
                      f"{agent.owner} — using the cached agent's own owner for tool-profile "
                      f"gating; the mismatched call-time argument is ignored.", flush=True)
            apply_tool_profile(agent.registry, profile_name=force_tools_profile,
                                tools_enabled=None, owner=agent.owner)
        return agent


def _headless_turn_lock(channel_id: str):
    """Return the stable per-channel execution lock.

    Cache bookkeeping stays guarded by ``_lock``; slow inference uses this
    narrower lock so different channels remain concurrent while two inbound
    messages for the same cached agent can never mutate one ContextManager,
    backend, or authorization state at once.
    """
    with _lock:
        return _turn_locks.setdefault(channel_id, threading.Lock())


def _agent_accepts_reasoning_effort(agent) -> bool:
    """
    Patch 3A.4 Part 4 -- mirrors ui/main_window.py's AgentWorker.
    _agent_accepts_cancel_event() compatibility check exactly, adapted for
    this module's plain-function (non-class) call site. Protects
    tests/test_headless.py's SimpleNamespace fake agents (predating this
    patch), whose chat(task, source=...) has no reasoning_effort param and
    no **kwargs -- calling them with an unexpected keyword would raise
    TypeError.
    """
    import inspect
    try:
        params = inspect.signature(agent.chat).parameters.values()
    except (TypeError, ValueError):
        return True
    return any(p.name == "reasoning_effort" or p.kind == inspect.Parameter.VAR_KEYWORD
               for p in params)


def _agent_accepts_approval_event_id(agent) -> bool:
    """CASTLE-WALLS-REPAIR-04 -- same compatibility shape as
    _agent_accepts_reasoning_effort() above, for the same reason: fake
    agents in tests predating this parameter define chat() with neither an
    approval_event_id param nor **kwargs."""
    import inspect
    try:
        params = inspect.signature(agent.chat).parameters.values()
    except (TypeError, ValueError):
        return True
    return any(p.name == "approval_event_id" or p.kind == inspect.Parameter.VAR_KEYWORD
               for p in params)


def run_headless_turn(task: str, channel_id: str, owner: bool,
                       persona: dict = None, tools_profile: str = None,
                       tools_enabled: list = None,
                       force_tools_profile: str = None,
                       trace: bool = False,
                       approval_event_id: str = None,
                       suspension_token=None,
                       require_zero_tools: bool = False,
                       token_budget=None) -> dict:
    """Never raises — a bot listener should always get something to relay
    back, even on failure.

    require_zero_tools (WIRE-AUTONOMY-01): enforced IN CODE, after the tool
    profile has been applied and inside the channel's turn lock, immediately
    before the model is called: every registered tool is disabled and the turn
    is refused if any still is enabled. A tool profile is an owner-editable
    file (the Tools tab can save over it, or shadow it with a same-named
    profile), so for peer-driven turns "zero tools" must not depend on it.

    token_budget (WIRE-AUTONOMY-01): a core.agent.TurnTokenBudget attached, inside
    the channel's turn lock, to the very agent that runs this turn (not to a
    separately fetched object) and removed again afterwards. Every provider call
    of the turn is then capped and refused against it. None (every other caller)
    leaves the agent exactly as before.

    suspension_token (AGENT-RUNAWAY-SUSPEND-01): the token the caller
    captured where the work was created, before its asynchronous handoff
    (Telegram intake, the Discord handler). Checked again after this
    channel's turn lock is acquired -- work that waited behind another turn
    while its scope was suspended never starts -- then handed to chat()
    unchanged. A stop is reported as success=False with "outcome" set to
    one of STOP_OUTCOMES and the fixed text in "response".

    trace: MB-06 addition. When True, captures structured tool-call data
    (name, args, result) instead of only console-logging it, and includes
    it in the return dict under "tool_calls". Also includes "available_tools"
    -- the full registered tool universe for this agent at call time -- so a
    scorer can distinguish a hallucinated tool name (not in this list) from
    one that's merely disabled for this profile. Every existing caller that
    doesn't pass trace=True gets byte-identical behavior to before this change.
    """
    try:
        agent = get_headless_agent(channel_id, owner, persona=persona,
                                    tools_profile=tools_profile,
                                    tools_enabled=tools_enabled,
                                    force_tools_profile=force_tools_profile)

        tool_trace = []
        presentable_drafts = []
        turn_lock = _headless_turn_lock(channel_id)

        # CASTLE-WALLS-REPAIR-02 / CANNON-10: serialize only this cached
        # agent/channel. Different channels still infer concurrently. The
        # transport delivery itself remains outside this lock; a separate
        # presented-state gate below binds approval to successful delivery.
        with turn_lock:
            if suspension_token is not None:
                try:
                    suspension_runtime.verify(suspension_token)
                except suspension_runtime.SuspensionRefused as refused:
                    return {"success": False, "outcome": "suspended", "response": refused.text}
            if require_zero_tools:
                agent.registry.set_disabled(list(agent.registry.all_tool_names()))
                if agent.registry.list_enabled():
                    return {"success": False, "error": "zero-tool turn refused: tools remain enabled"}
            previous_on_tool_call = agent.on_tool_call
            previous_on_tool_result = agent.on_tool_result

            def _capture_call(name, args):
                if trace:
                    tool_trace.append({"name": name, "args": args})
                    _log_tool_call(channel_id)(name, args)
                else:
                    previous_on_tool_call(name, args)

            def _capture_result(name, result):
                if trace:
                    if (tool_trace and tool_trace[-1]["name"] == name
                            and "result" not in tool_trace[-1]):
                        tool_trace[-1]["result"] = result
                    _log_tool_result(channel_id)(name, result)
                else:
                    previous_on_tool_result(name, result)
                if name == "estimate_image_generation" and "outcome: estimate_ready" in str(result):
                    match = re.search(r"draft_id:\s*([0-9a-f]+)", str(result))
                    if match:
                        presentable_drafts.append({
                            "draft_id": match.group(1),
                            "text": str(result),
                        })

            agent.on_tool_call = _capture_call
            agent.on_tool_result = _capture_result
            if token_budget is not None:
                agent.token_budget = token_budget
            try:
                # REDDIT-INGRESS-AUTHORITY-01: the cached agent's immutable
                # authority owns provenance, not this call's requested owner
                # value.  A cache hit with a mismatched owner=True argument
                # was already prevented from restoring owner-only tools in
                # get_headless_agent(), but could still stamp the inbound turn
                # OWNER_DIRECT here.  Keep both axes bound to the same source
                # of truth so identity/familiarity/caller error cannot promote
                # an established non-owner channel.
                authoritative_owner = getattr(agent, "owner", owner)
                source = (
                    "OWNER_DIRECT" if authoritative_owner
                    else "EXTERNAL_CHANNEL_INBOUND"
                )
                # Patch 3A.4 Part 4 -- resolved fresh every turn against the actual
                # live backend in use (agent.llm), never cached/memoized. Guarded
                # by _agent_accepts_reasoning_effort() (see above) for compatibility
                # with pre-3A.4 fake agents used in tests/test_headless.py, which
                # lack both a reasoning_effort chat() param and a .llm attribute.
                chat_kwargs = {"source": source}
                if _agent_accepts_reasoning_effort(agent):
                    llm = getattr(agent, "llm", None)
                    if llm is not None:
                        chat_kwargs["reasoning_effort"] = resolve_reasoning_effort(llm)
                # CASTLE-WALLS-REPAIR-04 / CANNON-11 -- threads a caller-
                # supplied real ingress identity (comms/telegram_bridge.py's
                # Telegram-derived one) down to core.agent's approval word-
                # match hook. None (default, every pre-existing caller)
                # leaves this out of chat_kwargs entirely, so chat() mints
                # its own fresh one exactly as it does for any other caller
                # with no external event to preserve.
                if approval_event_id is not None and _agent_accepts_approval_event_id(agent):
                    chat_kwargs["approval_event_id"] = approval_event_id
                if suspension_token is not None:
                    chat_kwargs["suspension_token"] = suspension_token
                response = agent.chat(task, **chat_kwargs)
                response = _sanitize_response(response, authoritative_owner)
            finally:
                agent.on_tool_call = previous_on_tool_call
                agent.on_tool_result = previous_on_tool_result
                if token_budget is not None:
                    agent.token_budget = None

        outcome = getattr(agent, "_turn_outcome", None)
        if outcome in STOP_OUTCOMES:
            result = {"success": False, "outcome": outcome, "response": response}
        else:
            result = {"success": True, "response": response}
        if presentable_drafts:
            # Internal transport metadata, never interpolated into model/user
            # text by the model. The bridge explicitly includes this exact
            # estimate in its owner-facing payload, then marks it only after
            # that outbound send succeeds.
            result["_presentable_image_drafts"] = presentable_drafts
        if trace:
            result["tool_calls"] = tool_trace
            result["available_tools"] = agent.registry.all_tool_names()
        return result
    except Exception as e:
        return {"success": False, "error": str(e)}


def headless_result_delivery_text(result: dict, response: str) -> str:
    """Compose the exact trusted-runtime payload for a headless transport.

    Estimate tool results are owner-visible authorization context, not hidden
    trace data. Include each exact result before the model's final prose, while
    avoiding a duplicate if the final already reproduced it byte-for-byte.
    """
    parts = []
    for item in result.get("_presentable_image_drafts", ()):
        estimate = item.get("text", "")
        if estimate and estimate not in response:
            parts.append(estimate)
    parts.append(response)
    return "\n\n".join(part for part in parts if part)


def mark_headless_result_presented(result: dict, *, channel_id: str) -> int:
    """Mark captured estimate drafts only after a headless send succeeds.

    Returns the number marked. This runtime helper is intentionally separate
    from ``run_headless_turn`` because that function ends before Telegram or
    another transport has crossed its real owner-facing delivery boundary.
    """
    from core.image_generation_draft import mark_draft_presented

    marked = 0
    for item in result.get("_presentable_image_drafts", ()):
        draft_id = item.get("draft_id")
        if mark_draft_presented(draft_id, channel_id=channel_id, chat_id=None):
            marked += 1
    return marked


def reset_headless_agent(channel_id: str):
    with _lock:
        _agents.pop(channel_id, None)
        _last_used.pop(channel_id, None)
        _is_owner.pop(channel_id, None)
        _turn_locks.pop(channel_id, None)
