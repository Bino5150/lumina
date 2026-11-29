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

None of these erases history, turns an unknown outcome into zero (only an
explicit "uncharged" resolution of that one receipt does), bypasses a
limit, or replays a request. Token exposure only -- not a dollar ceiling.
"""
from __future__ import annotations

from core import dispatch_ledger as dl
from core.operator_commands import format_tokens

USAGE = ("Usage: /pulse · /pulse status · /pulse reset <lane> · /pulse renew · "
         "/pulse resolve <receipt> charged|uncharged · /pulse restore acknowledge · "
         "/pulse restore reconcile <ledger path>")


def _pair(pair) -> str:
    u, t = pair
    return f"U {format_tokens(u)} · T {format_tokens(t)}"


def _limit(value) -> str:
    return "unlimited" if value is None else format_tokens(value)


def run(argument: str, *, ingress_kind: str, ingress_event_id=None, mission_key=None) -> str:
    """Execute one /pulse command and return the owner-facing reply."""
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
        if verb == "reset" and len(parts) == 2:
            if ledger.owner_reset_breaker(parts[1], provenance):
                return (f"/pulse: breaker for lane '{parts[1]}' reset. Unknown outcomes and their "
                        "reservations are unchanged; nothing was resent.")
            return f"/pulse: lane '{parts[1]}' has no open breaker."
        if verb == "renew" and len(parts) == 1:
            if mission_key is None:
                return "/pulse renew: no conversation is open to renew."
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


def _status(ledger, mission_key) -> str:
    status = ledger.status(mission_key=mission_key)
    try:
        limits = dl.limits_from_config()
        lim = (f"limits: conversation U {_limit(limits.mission_u)} / T {_limit(limits.mission_t)} "
               f"per allotment; provider U {_limit(limits.lane_u)} / T {_limit(limits.lane_t)} "
               f"per 24h; breaker after {limits.breaker_threshold} transport failures")
    except dl.LedgerError:
        lim = "limits: INVALID in settings (paid requests refused)"
    lines = ["Pulse cost guard (token exposure, not a dollar ceiling)", lim]
    if "mission" in status:
        lines.append(f"this conversation: {_pair(status['mission'])} "
                     f"({status['mission_allotments']} allotment(s))")
    for lane, pair in sorted(status["lanes"].items()):
        lines.append(f"provider {lane}, last 24h: {_pair(pair)}")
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
    return "\n".join(lines)
