"""OPERATOR-INGRESS-PROVENANCE-01 -- where a piece of owner-facing text came from.

Operator commands (/status, /btw, /compact, /stop, /stop all, /context ...)
are desktop authority. Whether text may run one is decided by a
runtime-minted ingress envelope created at the point the text entered
Lumina -- never by the text itself, a `source` string, an event-id prefix,
a model-supplied flag, or ambient UI state.

  LOCAL_TEXT_SUBMISSION      the owner typed it into the desktop chat input
                             (ui/main_window.py's message_submitted slot);
                             the only kind that may dispatch a command.
  TELEGRAM_RELAYED_TEXT      authenticated owner Telegram text relayed into
                             the desktop (origin routing). An ordinary owner
                             turn, never a command, whatever its leading
                             characters.
  LOCAL_RUNTIME_ACTION       text Lumina's own UI code synthesizes for a
                             local action (the image-approval button).
  LOCAL_SUSPENSION_CONTROL   an owner action on the desktop's runaway-
                             suspension controls (initialize, resume,
                             recover; AGENT-RUNAWAY-SUSPEND-01). Never a
                             command, and never minted for relayed text.
                             With the action "wire_seat_release" it is also
                             the only authority that may release the Wire
                             seat to a restored copy (W-B2); with
                             "recover_from_archive" or "owner_pin_setup",
                             the only authority for C1-S2's restore-specific
                             Recover and owner PIN enrollment.

Before this module, Telegram's `filters.TEXT & ~filters.COMMAND` was the
only barrier: it keys on a bot_command entity at offset 0, so a
whitespace-prefixed or entity-less " /btw test" passed it, was relayed, and
the desktop parser (which strips whitespace) dispatched it.

Envelopes can only be built by the factories below (a module-private mint
token), are frozen, and are checked by exact type, so neither a forged
look-alike object nor a subclass counts as local authority. Pure module: no
Qt, no Telegram imports.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Optional

from core.operator_commands import parse_operator_command


class IngressKind(Enum):
    LOCAL_TEXT_SUBMISSION = "local_text_submission"
    TELEGRAM_RELAYED_TEXT = "telegram_relayed_text"
    LOCAL_RUNTIME_ACTION = "local_runtime_action"
    LOCAL_SUSPENSION_CONTROL = "local_suspension_control"


_MINT = object()

# Fixed machine text for owner text, arriving over Telegram, that the desktop
# parser would read as an operator command. Echoes nothing back.
RELAYED_COMMAND_REFUSAL = (
    "[Lumina: operator commands only run when typed into the desktop chat. "
    "That message looked like one, so it was not run and was not sent to the model.]"
)


@dataclass(frozen=True)
class OperatorIngress:
    kind: IngressKind
    event_id: Optional[str]
    _mint: object

    def __post_init__(self):
        if self._mint is not _MINT:
            raise TypeError("OperatorIngress is created only by core.operator_ingress factories")


def local_text_submission() -> OperatorIngress:
    """The owner submitted text from the desktop chat input."""
    return OperatorIngress(IngressKind.LOCAL_TEXT_SUBMISSION, None, _MINT)


def telegram_relayed_text(event_id: Optional[str]) -> OperatorIngress:
    """Authenticated owner Telegram text relayed into the desktop."""
    return OperatorIngress(IngressKind.TELEGRAM_RELAYED_TEXT, event_id, _MINT)


def local_runtime_action(name: str) -> OperatorIngress:
    """Text synthesized by Lumina's own UI code for a local action."""
    return OperatorIngress(IngressKind.LOCAL_RUNTIME_ACTION, name, _MINT)


def local_suspension_control(action: str) -> OperatorIngress:
    """The owner acted on the desktop's runaway-suspension controls."""
    return OperatorIngress(IngressKind.LOCAL_SUSPENSION_CONTROL, action, _MINT)


def may_dispatch_operator_command(ingress) -> bool:
    """True only for a genuine local text-submission envelope."""
    return (type(ingress) is OperatorIngress
            and ingress._mint is _MINT
            and ingress.kind is IngressKind.LOCAL_TEXT_SUBMISSION)


def may_control_suspension(ingress) -> bool:
    """True only for a genuine local desktop envelope that may initialize,
    resume or recover the runaway-suspension store: the suspension controls
    themselves, or text the owner typed into the desktop chat. Relayed
    Telegram text and other runtime actions (the image-approval button)
    never qualify."""
    return (type(ingress) is OperatorIngress
            and ingress._mint is _MINT
            and ingress.kind in (IngressKind.LOCAL_SUSPENSION_CONTROL,
                                 IngressKind.LOCAL_TEXT_SUBMISSION))


def may_control_pulse(ingress) -> bool:
    """PULSE-TRANSPORT-COST-GUARD-01 -- the one narrow exception to "operator
    commands are desktop-only": the owner's /pulse administration (breaker
    reset, mission renew, unknown-outcome resolution, restore disposition)
    is accepted from a genuine minted envelope of the desktop chat input OR
    of authenticated owner Telegram text (which exists only for the owner
    chat while Telegram remote access is on). It is routed only for a text
    that parses as /pulse; every other relayed command-shaped text is still
    refused, and this never reaches the general operator-command dispatch."""
    return (type(ingress) is OperatorIngress
            and ingress._mint is _MINT
            and ingress.kind in (IngressKind.LOCAL_TEXT_SUBMISSION,
                                 IngressKind.TELEGRAM_RELAYED_TEXT))


def may_set_pulse_policy(ingress) -> bool:
    """PULSE-REFORGE-01 -- choosing a cumulative token ceiling (a number,
    "unlimited" or the shipped default) changes how much a paid provider may
    be asked for, so it is narrower than may_control_pulse: only a genuine
    minted envelope for text the owner typed into the DESKTOP chat input.
    Authenticated owner Telegram text may run the other /pulse actions but
    never this one. No tool, model, child, peer message, retrieved content or
    relayed channel can mint such an envelope."""
    return (type(ingress) is OperatorIngress
            and ingress._mint is _MINT
            and ingress.kind is IngressKind.LOCAL_TEXT_SUBMISSION)


#: The one action name that may release the Wire seat to a restored copy.
WIRE_SEAT_RELEASE_ACTION = "wire_seat_release"


def may_release_wire_seat(ingress) -> bool:
    """W-B2: True only for a genuine suspension-controls envelope minted for
    exactly the Wire seat release (the Safety controls button). Typed chat,
    relayed Telegram text, runtime actions and every other suspension
    action never qualify; may_control_suspension is deliberately not reused."""
    return (type(ingress) is OperatorIngress
            and ingress._mint is _MINT
            and ingress.kind is IngressKind.LOCAL_SUSPENSION_CONTROL
            and ingress.event_id == WIRE_SEAT_RELEASE_ACTION)


#: SLICE B1: the one action name a desktop-local button or runtime action must
#: carry to activate scheduled-execution authority on this machine.
SCHEDULE_ACTIVATION_ACTION = "schedule_registry_activate"


def may_activate_schedule_authority(ingress) -> bool:
    """SLICE B1: True only for a genuine minted LOCAL envelope that may lift a
    schedule registry's restore, ownership-mismatch or unidentified pause.
    Activation restores UNATTENDED execution authority, so it is desktop-local
    by construction: typed desktop chat, or a local runtime action / Suspension
    controls envelope minted for exactly this action. Relayed Telegram text
    never qualifies (unlike `may_control_pulse`), nor does any other local
    action name; may_control_suspension is deliberately not reused."""
    if type(ingress) is not OperatorIngress or ingress._mint is not _MINT:
        return False
    if ingress.kind is IngressKind.LOCAL_TEXT_SUBMISSION:
        return True
    return (ingress.kind in (IngressKind.LOCAL_RUNTIME_ACTION, IngressKind.LOCAL_SUSPENSION_CONTROL)
            and ingress.event_id == SCHEDULE_ACTIVATION_ACTION)


#: C1-S2: the one action name that may run "Recover from this restore"
#: (core.suspension.recover_from_archive), minted only by its Suspension
#: controls button. Typed chat never qualifies (TC2-05).
RECOVER_FROM_ARCHIVE_ACTION = "recover_from_archive"

#: C1-S2 (PS-2): the one action name that may enroll the owner PIN on a
#: restored copy awaiting recovery, minted only by its Suspension controls
#: button.
OWNER_PIN_SETUP_ACTION = "owner_pin_setup"


def _suspension_button(ingress, action: str) -> bool:
    return (type(ingress) is OperatorIngress
            and ingress._mint is _MINT
            and ingress.kind is IngressKind.LOCAL_SUSPENSION_CONTROL
            and ingress.event_id == action)


def may_recover_from_archive(ingress) -> bool:
    """C1-S2: True only for the Suspension controls envelope minted for
    exactly "Recover from this restore". may_control_suspension is
    deliberately not reused: it also admits typed desktop chat."""
    return _suspension_button(ingress, RECOVER_FROM_ARCHIVE_ACTION)


def may_set_owner_pin(ingress) -> bool:
    """C1-S2 (PS-2): True only for the Suspension controls envelope minted
    for exactly the owner PIN setup button."""
    return _suspension_button(ingress, OWNER_PIN_SETUP_ACTION)


def looks_like_operator_command(text) -> bool:
    """Exactly the desktop parser's own test, so the Telegram refusal and the
    desktop dispatcher can never disagree about what counts as a command."""
    return isinstance(text, str) and parse_operator_command(text) is not None
