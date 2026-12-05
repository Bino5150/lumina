"""PULSE-TRANSPORT-COST-GUARD-01 -- the owner's /pulse administration.

Qt-free interpreter for the /pulse operator command. The caller (ui/
main_window.py) has already established owner authority with
core.operator_ingress.may_control_pulse(); this module only records the
envelope's kind and event id with each action.

    /pulse [status]                          exposure, open breakers, unknowns
    /pulse reset <lane>                      close one lane's breaker
    /pulse renew                             one more allotment for this chat
    /pulse resolve <receipt> charged|uncharged
    /pulse restore acknowledge               owner states no newer ledger exists
    /pulse restore reconcile <ledger path>   merge another ledger file
    /pulse limits                            the four cumulative limits, where each came from
    /pulse limit <conversation|lane> <uncached|total> <number|unlimited|default>
                                             choose one limit live (desktop chat only)

None of these erases history, turns an unknown outcome into zero (only an
explicit "uncharged" resolution of that one receipt does), bypasses a
limit, or replays a request. ``limit`` is the owner's own choice of a
limit (PULSE-REFORGE-01, core/pulse_policy.py): "unlimited" removes that
one cumulative limit and nothing else; accounting continues. Token
exposure only -- not a dollar ceiling.
"""
from __future__ import annotations

import time

from core import dispatch_ledger as dl
from core import pulse_policy
from core.operator_commands import format_tokens

USAGE = ("Usage: /pulse · /pulse status · /pulse limits · "
         "/pulse limit <conversation|lane> <uncached|total> <number|unlimited|default> · "
         "/pulse reset <lane> · /pulse renew · "
         "/pulse resolve <receipt> charged|uncharged · /pulse restore acknowledge · "
         "/pulse restore reconcile <ledger path>")

POLICY_DESKTOP_ONLY = ("/pulse limit: choosing a limit works only from the desktop chat, not from "
                       "Telegram. Nothing was changed.")


def _pair(pair) -> str:
    u, t = pair
    return f"U {format_tokens(u)} · T {format_tokens(t)}"


def run(argument: str, *, ingress_kind: str, ingress_event_id=None, mission_key=None,
        may_set_policy: bool = False) -> str:
    """Execute one /pulse command and return the owner-facing reply.
    may_set_policy is decided by the caller from the minted ingress
    (core.operator_ingress.may_set_pulse_policy): it is False unless the text
    was typed into the desktop chat."""
    provenance = dl.Provenance(ingress_kind, ingress_event_id)
    parts = (argument or "").split()
    verb = parts[0].lower() if parts else "status"
    try:
        ledger = dl.get_ledger()
    except Exception as exc:
        return (f"/pulse: the dispatch ledger is unavailable ({type(exc).__name__}); "
                "paid requests are refused until it opens.")
    try:
        if verb == "status" and len(parts) <= 1:
            return _status(ledger, mission_key)
        if verb == "limits" and len(parts) == 1:
            return _limits_view(ledger, mission_key)
        if verb == "limit":
            return _limit_command(parts, provenance, may_set_policy)
        if verb == "reset" and len(parts) == 2:
            if ledger.owner_reset_breaker(parts[1], provenance):
                return (f"/pulse: breaker for lane '{parts[1]}' reset. Unknown outcomes and their "
                        "reservations are unchanged; nothing was resent.")
            return f"/pulse: lane '{parts[1]}' has no open breaker."
        if verb == "renew" and len(parts) == 1:
            if mission_key is None:
                return "/pulse renew: no conversation is open to renew."
            if _no_conversation_ceiling():
                return ("/pulse renew: no conversation limit is selected, so there is nothing to "
                        "renew. Usage is still recorded. (/pulse limits shows the limits.)")
            n = ledger.owner_renew_mission(mission_key, provenance)
            return (f"/pulse: this conversation now has {n} allotments. Earlier usage, unknown "
                    "outcomes and the 24-hour provider allowance are unchanged.")
        if verb == "resolve" and len(parts) == 3 and parts[2].lower() in ("charged", "uncharged"):
            charged = parts[2].lower() == "charged"
            if ledger.owner_resolve_unknown(parts[1], charged, provenance):
                return f"/pulse: receipt {parts[1]} recorded as {parts[2].lower()} (your statement)."
            return f"/pulse: receipt {parts[1]} is not an unresolved unknown outcome."
        if verb == "restore" and len(parts) == 2 and parts[1].lower() == "acknowledge":
            done = ledger.owner_acknowledge_restore(provenance)
            if not done:
                return "/pulse: there is no restore waiting for a disposition."
            return (f"/pulse: recorded your statement that no newer ledger exists for {len(done)} "
                    "restore(s). It is not proof; restored unknown outcomes stay unknown. Paid "
                    "requests are admitted again.")
        if verb == "restore" and len(parts) >= 3 and parts[1].lower() == "reconcile":
            path = " ".join(parts[2:])
            result = ledger.owner_reconcile_restore(path, provenance)
            return (f"/pulse: merged {result['rows_added']} new and {result['rows_upgraded']} updated "
                    f"receipts; {len(result['restores'])} restore(s) reconciled. Nothing was discarded.")
    except dl.LedgerError as exc:
        return f"/pulse: refused ({exc}). Nothing was changed."
    except Exception as exc:
        return f"/pulse: failed ({type(exc).__name__}). Nothing was changed."
    return USAGE


def _no_conversation_ceiling() -> bool:
    try:
        limits = dl.limits_from_config()
    except dl.LedgerError:
        return False
    return limits.mission_u is None and limits.mission_t is None


def _ceiling_text(c) -> str:
    if c.invalid:
        return "INVALID (paid requests are refused until you set it)"
    value = "no limit (unlimited)" if c.effective == dl.UNLIMITED else format_tokens(c.effective)
    text = f"{value} [{c.source}]"
    if c.pending_restart:
        stored = ("no limit (unlimited)" if c.stored == dl.UNLIMITED
                  else "invalid" if c.stored == "invalid" else format_tokens(c.stored))
        text += f" (prefs.json holds {stored}; that applies after a restart)"
    return text


def _share(used: int, ceiling) -> str:
    if not ceiling:
        return ""
    return f" ({100 * used / ceiling:.0f}% of its limit, {format_tokens(max(0, ceiling - used))} headroom)"


def _ceilings(ceilings) -> dict:
    return {(c.scope, c.kind): c for c in ceilings}


def _ceiling_lines() -> list:
    by = _ceilings(pulse_policy.describe())
    return [
        "conversation limits (cumulative, per allotment): "
        f"U {_ceiling_text(by[('conversation', 'uncached')])} · "
        f"T {_ceiling_text(by[('conversation', 'total')])}",
        "provider limits (rolling 24h): "
        f"U {_ceiling_text(by[('lane', 'uncached')])} · T {_ceiling_text(by[('lane', 'total')])}",
    ]


def _last_change(ledger) -> list:
    try:
        rows = ledger.policy_history(1)
    except Exception:
        return []
    if not rows:
        return []
    row = rows[0]
    detail = row["detail"] if isinstance(row["detail"], dict) else {}
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(row["at"]))
    return [f"last limit change: {detail.get('key', '?')} {detail.get('from', '?')} -> "
            f"{detail.get('to', '?')} ({row['ingress_kind']}, {stamp})"]


def _limit_command(parts, provenance, may_set_policy: bool) -> str:
    if len(parts) != 4:
        return ("Usage: /pulse limit <conversation|lane> <uncached|total> <number|unlimited|default>"
                " (a number may end in k, m or b, e.g. 60m)")
    if not may_set_policy:
        return POLICY_DESKTOP_ONLY
    try:
        result = pulse_policy.apply_change(parts[1], parts[2], parts[3], provenance=provenance)
    except pulse_policy.PolicyError as exc:
        return f"/pulse limit: {exc}. Nothing was changed."
    label = f"{result['scope']} {result['kind']}"
    if not result["changed"]:
        return f"/pulse limit: the {label} limit is already {_setting_text(result['to'])}. Nothing was changed."
    reply = [f"/pulse limit: the {label} limit is now {_setting_text(result['to'])} "
             f"(was {_setting_text(result['from'])}). It applies to the next request; a request "
             "already sent settles as it was admitted."]
    if result["to"] == dl.UNLIMITED:
        reply.append("No cumulative limit is selected for it. Every request is still recorded "
                     "before it is sent and counted in /pulse status; the breaker, unknown outcomes, "
                     "per-turn limits and the Emergency Stop are unchanged. "
                     f"/pulse limit {result['scope']} {result['kind']} default restores the shipped default.")
    if not result["audit_complete"]:
        reply.append("The change took effect, but its closing audit record could not be written; "
                     "its intent record exists.")
    return " ".join(reply)


def _setting_text(value) -> str:
    if value == dl.UNLIMITED:
        return "no limit (unlimited)"
    if value == pulse_policy.DEFAULT_WORD:
        return "the shipped default"
    if isinstance(value, int) and not isinstance(value, bool):
        return format_tokens(value)
    return "invalid"


def _usage_lines(status) -> list:
    """Per-scope usage with its ceiling (when one is selected) and headroom."""
    try:
        limits = dl.limits_from_config()
    except dl.LedgerError:
        limits = None
    lines = []
    # R1 (Lumina review): when a limit in settings is invalid no ceiling can be
    # evaluated and paid requests are refused; say so on every usage line rather
    # than leaving them silent next to the INVALID limit lines.
    invalid_note = "" if limits is not None else " (limits invalid, paid requests refused)"
    if "mission" in status:
        u, t = status["mission"]
        n = status["mission_allotments"]
        text = f"this conversation: {_pair(status['mission'])} ({n} allotment(s)){invalid_note}"
        if limits is not None:
            u_c = limits.mission_u * n if limits.mission_u is not None else None
            t_c = limits.mission_t * n if limits.mission_t is not None else None
            text += (f"; U{_share(u, u_c) or ' (no limit selected, still counted)'}"
                     f"; T{_share(t, t_c) or ' (no limit selected, still counted)'}")
        lines.append(text)
    for lane, pair in sorted(status["lanes"].items()):
        text = f"provider {lane}, last 24h: {_pair(pair)}{invalid_note}"
        if limits is not None:
            text += (f"; U{_share(pair[0], limits.lane_u) or ' (no limit selected, still counted)'}"
                     f"; T{_share(pair[1], limits.lane_t) or ' (no limit selected, still counted)'}")
        lines.append(text)
    return lines


def _limits_view(ledger, mission_key) -> str:
    status = ledger.status(mission_key=mission_key)
    lines = ["Pulse limits (token exposure, not a dollar ceiling)"]
    lines += _ceiling_lines()
    lines += _usage_lines(status)
    lines += _last_change(ledger)
    lines.append("Choose one from the desktop chat: /pulse limit <conversation|lane> "
                 "<uncached|total> <number|unlimited|default>. \"unlimited\" removes that one "
                 "cumulative limit only; accounting, the breaker and the Emergency Stop remain.")
    return "\n".join(lines)


def _status(ledger, mission_key) -> str:
    status = ledger.status(mission_key=mission_key)
    try:
        limits = dl.limits_from_config()
        breaker = f"breaker after {limits.breaker_threshold} transport failures"
    except dl.LedgerError:
        breaker = "limits: INVALID in settings (paid requests refused)"
    lines = ["Pulse cost guard (token exposure, not a dollar ceiling)"]
    lines += _ceiling_lines()
    lines.append(breaker)
    lines += _usage_lines(status)
    if status["breakers_open"]:
        lines.append("breaker OPEN: " + ", ".join(status["breakers_open"]))
    if status["restore_pending"]:
        lines.append("restored data folder not yet reconciled: paid requests refused")
    unknown = status["unknown"]
    if unknown:
        lines.append(f"{len(unknown)} unknown outcome(s) kept at full reservation:")
        for row in unknown[-5:]:
            lines.append(f"  {row['receipt_id']} {row['state']} {row['lane']} "
                         f"U {format_tokens(row['expo_u'])}")
    lines += _last_change(ledger)
    return "\n".join(lines)
