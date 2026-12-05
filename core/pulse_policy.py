"""PULSE-REFORGE-01 (first U3/U4 slice) -- owner-selected cumulative ceilings, live.

The dispatch ledger (core/dispatch_ledger.py) is still the one accounting
ledger and the one admission authority. This module only lets the OWNER choose
the four cumulative token ceilings it already honours, validated and without a
restart:

    conversation  uncached  pulse_mission_uncached_tokens       (cumulative, per allotment)
    conversation  total     pulse_mission_total_input_tokens    (cumulative, per allotment)
    provider lane uncached  pulse_lane_uncached_tokens_24h      (rolling 24 hours)
    provider lane total     pulse_lane_total_input_tokens_24h   (rolling 24 hours)

A ceiling is a finite number, the exact word ``unlimited`` ("no cumulative
ceiling selected"), or ``default`` (the shipped default). ``unlimited`` removes
that ONE ceiling and nothing else: every request is still written to the ledger
before it is sent and settled after, status keeps counting, and the breaker,
unknown-outcome custody, restore reconciliation, tool permissions, the per-turn
and per-request limits and the Emergency Stop are untouched. The breaker
threshold is not a ceiling and is not settable here.

Storage is the same five prefs.json keys the ledger already reads (no schema
change, no new key, no change to Agent Backup's classification of them), so an
existing installation keeps exactly its effective limits until the owner acts.
A change is:

  1. validated (a missing or malformed value is never turned into unlimited);
  2. recorded as a ``policy_change_intent`` ledger event (provenance attached)
     BEFORE anything else -- if the ledger cannot record it, nothing changes;
  3. written to prefs.json from a STRICT read (an unreadable prefs.json is
     never overwritten with defaults) as one atomic replace;
  4. made live by assigning the running config value, which the ledger reads at
     every admission -- one attribute, so a request sees the old or the new
     ceiling, never a mixture;
  5. closed with a ``policy_change_applied`` (or ``policy_change_aborted``)
     event.

A request already sent finishes and settles under its own receipt; the new
ceiling is checked at the next admission. Only the desktop owner chat may call
apply_change (core.operator_ingress.may_set_pulse_policy decides, in the
caller): no model, tool, child, peer message or relayed channel reaches it.
"""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Optional

import config
from core import dispatch_ledger as dl
from core import persistence

#: (scope, kind) -> the prefs.json key the ledger reads.
CEILINGS = {
    ("conversation", "uncached"): "pulse_mission_uncached_tokens",
    ("conversation", "total"): "pulse_mission_total_input_tokens",
    ("lane", "uncached"): "pulse_lane_uncached_tokens_24h",
    ("lane", "total"): "pulse_lane_total_input_tokens_24h",
}
SCOPE_ALIASES = {"conversation": "conversation", "chat": "conversation", "mission": "conversation",
                 "lane": "lane", "provider": "lane"}
KIND_ALIASES = {"uncached": "uncached", "u": "uncached", "total": "total", "t": "total",
                "total-input": "total", "input": "total"}

DEFAULT_WORD = "default"
MIN_CEILING = 1
#: A finite ceiling above this is almost certainly "no ceiling" typed as a number.
#: Say so instead of silently accepting a pseudo-unlimited value.
MAX_CEILING = 10 ** 15

_SUFFIX = {"": 1, "k": 1_000, "m": 1_000_000, "b": 1_000_000_000}
_NUMBER = re.compile(r"^(\d+(?:\.\d+)?)([kmb]?)$")

_APPLY_LOCK = threading.Lock()


class PolicyError(Exception):
    """The owner-facing reason a change was refused. Nothing was changed."""


@dataclass(frozen=True)
class Ceiling:
    scope: str
    kind: str
    key: str
    effective: object          # int, dl.UNLIMITED, or None when the running value is invalid
    source: str                # "shipped default" | "owner setting" | "invalid" | "unknown"
    invalid: bool = False
    pending_restart: bool = False   # prefs.json holds a different value than the running one
    stored: object = None           # what prefs.json holds (normalized), when readable


def key_for(scope_word: str, kind_word: str) -> tuple:
    scope = SCOPE_ALIASES.get((scope_word or "").lower())
    kind = KIND_ALIASES.get((kind_word or "").lower())
    if scope is None or kind is None:
        raise PolicyError("choose a scope (conversation or lane) and a kind (uncached or total)")
    return scope, kind, CEILINGS[(scope, kind)]


def parse_value(text: str):
    """int >= 1, dl.UNLIMITED, or None (= the shipped default). PolicyError else."""
    word = (text or "").strip().lower()
    if word == dl.UNLIMITED:
        return dl.UNLIMITED
    if word == DEFAULT_WORD:
        return None
    match = _NUMBER.match(word)
    if match is None:
        raise PolicyError("give a whole number (60000000 or 60m), the word unlimited, or the word default")
    digits, suffix = match.groups()
    if "." in digits and not suffix:
        raise PolicyError("a decimal needs a k, m or b suffix (1.5m); otherwise give a whole number")
    try:
        value = Decimal(digits) * _SUFFIX[suffix]
    except InvalidOperation:
        raise PolicyError("that number could not be read") from None
    if value != value.to_integral_value():
        raise PolicyError("that number is not a whole number of tokens")
    number = int(value)
    if number < MIN_CEILING:
        raise PolicyError("a ceiling of 0 would refuse every paid request in that scope; give a "
                          "positive number, or use the Emergency Stop to halt work")
    if number > MAX_CEILING:
        raise PolicyError("that number is larger than any real allowance; if you mean no ceiling, "
                          "use the word unlimited")
    return number


def _normalize(raw, key: str):
    """The ledger's own reading of a stored/running value: int, dl.UNLIMITED,
    dl.DEFAULT-as-int for None, or the string "invalid"."""
    if raw is None:
        return dl.DEFAULTS[key]
    if raw == dl.UNLIMITED:
        return dl.UNLIMITED
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return "invalid"
    return raw


def _running_raw(key: str):
    return getattr(config, key.upper(), dl.DEFAULTS[key])


def describe() -> tuple:
    """The four ceilings as the ledger is enforcing them right now, with where
    each came from and whether prefs.json disagrees with the running value
    (a hand edit that applies at the next restart)."""
    status, prefs = persistence.read_strict()
    out = []
    for (scope, kind), key in CEILINGS.items():
        running = _normalize(_running_raw(key), key)
        invalid = running == "invalid"
        if status == "unreadable":
            source, stored, pending = "unknown", None, False
        else:
            present = key in prefs and prefs[key] is not None
            source = "invalid" if invalid else ("owner setting" if present else "shipped default")
            stored = _normalize(prefs.get(key), key)
            pending = stored != running
        out.append(Ceiling(scope, kind, key, None if invalid else running, source, invalid,
                           pending, stored))
    return tuple(out)


def _detail_value(raw):
    if raw is None:
        return DEFAULT_WORD
    return raw if raw == dl.UNLIMITED or (isinstance(raw, int) and not isinstance(raw, bool)) else "invalid"


def apply_change(scope_word: str, kind_word: str, value_text: str, *,
                 provenance: dl.Provenance) -> dict:
    """Validate, audit, persist and make live ONE ceiling. Returns
    {"key","scope","kind","from","to","changed","audit_complete"}; raises
    PolicyError (nothing changed) otherwise."""
    scope, kind, key = key_for(scope_word, kind_word)
    new_raw = parse_value(value_text)
    new_norm = _normalize(new_raw, key)
    with _APPLY_LOCK:
        running_raw = _running_raw(key)
        running_norm = _normalize(running_raw, key)
        status, prefs = persistence.read_strict()
        if status == "unreadable":
            raise PolicyError("prefs.json could not be read, so nothing was changed "
                              "(it was left exactly as it is)")
        stored_present = key in prefs and prefs[key] is not None
        already = (running_norm == new_norm and prefs.get(key) == new_raw
                   and (stored_present or new_raw is None))
        if already:
            return {"key": key, "scope": scope, "kind": kind, "from": _detail_value(running_raw),
                    "to": _detail_value(new_raw), "changed": False, "audit_complete": True}
        try:
            ledger = dl.get_ledger()
            intent = ledger.record_policy_event(
                dl.POLICY_INTENT, provenance,
                {"key": key, "from": _detail_value(running_raw), "to": _detail_value(new_raw)})
        except Exception:
            raise PolicyError("the dispatch ledger could not record the change, so nothing was "
                              "changed") from None
        written = persistence.update_strict({key: new_raw})
        if written != "set":
            _best_effort(ledger, dl.POLICY_ABORTED, provenance,
                         {"intent": intent, "key": key, "reason": written})
            raise PolicyError("prefs.json could not be " + (
                "read" if written == "unreadable" else "written") + ", so nothing was changed")
        setattr(config, key.upper(), new_raw)
        audit_complete = _best_effort(
            ledger, dl.POLICY_APPLIED, provenance,
            {"intent": intent, "key": key, "from": _detail_value(running_raw),
             "to": _detail_value(new_raw)})
    return {"key": key, "scope": scope, "kind": kind, "from": _detail_value(running_raw),
            "to": _detail_value(new_raw), "changed": True, "audit_complete": audit_complete}


def _best_effort(ledger, kind, provenance, detail) -> bool:
    try:
        ledger.record_policy_event(kind, provenance, detail)
        return True
    except Exception:
        return False
