"""PULSE-REFORGE-01 / R-F3-1 -- a bounded label for an untrusted, peer-chosen name.

A Wire channel name is chosen by whichever peer posts first. The owner wants to
see WHICH channel a chatty peer is using, so the name is recorded as local
forensic evidence -- but never as the raw peer text, and never as anything a
decision reads.

``bounded_label(name)`` returns:

* the ORIGINAL ``name``, unchanged, only when it is an exact ``str`` that fully
  matches ``[a-z0-9._-]{1,64}`` (ASCII; the character classes are explicit, so no
  Unicode digit or letter can pass);
* otherwise ``"x-"`` plus the first 12 lowercase hex digits of the SHA-256 of the
  original name's UTF-8 bytes (lone surrogates are encoded with ``surrogatepass``,
  so every ``str`` has a deterministic digest and two different names are never
  made equal by replacement characters);
* for a missing (``None``) or non-``str`` input, ``"x-"`` plus the digest of a fixed
  sentinel that is NOT valid UTF-8, so it can never equal the digest of any ``str``.

The original name is never stripped, lowercased, truncated or stringified: any of
those could make two different names share one label. The function never calls a
method on its argument (a hostile object cannot make it raise), keeps no state and
reads no configuration.

What the label is NOT. It is untrusted evidence: not an identity, not an authority
input, and not an anonymity guarantee (a short hash of a guessable name can be
guessed). A peer can also choose a channel literally named like a fallback tag, so
two different channels CAN share one label in that narrow case; nothing here may
ever be used to decide admission, mission, suspension or expenditure.

This module imports only the standard library, so ``core`` code and ``comms`` code
can both use it without either importing the other.
"""
from __future__ import annotations

import hashlib
import re

MAX_LABEL_CHARS = 64
FALLBACK_PREFIX = "x-"
FALLBACK_HEX_CHARS = 12

_PASS_THROUGH = re.compile(r"[a-z0-9._-]{1,%d}" % MAX_LABEL_CHARS)

# Sentinels are invalid UTF-8 (0xFF never occurs in UTF-8, nor in surrogatepass
# output), so no ``str`` can ever hash to the same bytes.
_MISSING = b"\xff\xfemissing"
_NOT_A_STRING = b"\xff\xfenot-a-string"


def _fallback(raw: bytes) -> str:
    return FALLBACK_PREFIX + hashlib.sha256(raw).hexdigest()[:FALLBACK_HEX_CHARS]


def bounded_label(name) -> str:
    """The bounded, collision-careful label for an untrusted name. Never raises."""
    if name is None:
        return _fallback(_MISSING)
    if type(name) is not str:  # exact type: a str subclass can override its methods
        return _fallback(_NOT_A_STRING)
    if _PASS_THROUGH.fullmatch(name) is not None:
        return name
    return _fallback(name.encode("utf-8", "surrogatepass"))
