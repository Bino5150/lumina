"""core/suspension_runtime.py -- this process's participation in runaway
suspension (AGENT-RUNAWAY-SUSPEND-01, Gatling Slice C1b).

core/suspension.py is the durable store and its laws. This module is the
one place a running Lumina process holds that store open: which data root
it is bound to, its registered runtime id and heartbeat, and the admission
helpers the agent, the tool registry and every handoff point call.

Participation is FAIL-CLOSED. A process that never called start(), or
whose store is missing, uninitialized or faulted, admits nothing: no new
turn, no tool dispatch, no provider request. Only the desktop may
initialize or recover a store (an explicit owner choice -- see
ui/suspension_dialog.py); the standalone Telegram and Discord bridges, the
eval harness and every other participant only open an existing one.

Independent of the Emergency Interlock (core/emergency_stop.py) and the
Telegram remote-access switch: callers check those gates too, and nothing
here reads or clears either of them.

Refusal text names an incident by time and trigger only. The resume
selector never leaves the desktop operator display.
"""
from __future__ import annotations

import contextlib
import errno
import os
import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Optional

from core import operator_ingress, wire_seat_gate as G
from core import suspension as S


HEARTBEAT_INTERVAL_S = 30.0

# What a public (non-owner) channel sees when admission is refused: nothing
# about incident times, triggers or store state.
PUBLIC_REFUSAL = "[Lumina is paused right now and can't take requests here. Please try again later.]"

ROLES = ("desktop", "cli", "telegram_bridge", "discord_bridge", "eval", "driver", "test")

_TRIGGER_LABELS = {
    S.Trigger.BREAKER_TRIPPED.value: "the no-progress breaker tripped",
    S.Trigger.SECOND_BATCH_REFUSED.value: "a second oversized tool batch was refused",
    S.RECOVERY_TRIGGER: "store recovery could not confirm this scope was clear",
}


class State(Enum):
    NOT_STARTED = "not_started"
    ACTIVE = "active"
    UNINITIALIZED = "uninitialized"
    FAULT = "fault"


@dataclass(frozen=True)
class RuntimeStatus:
    state: State
    role: Optional[str]
    data_dir: Optional[str]
    probe_status: Optional[S.StoreStatus]
    fault: Optional[S.Fault]
    traces: tuple
    local_stops: tuple
    active_incidents: int


class SuspensionRefused(Exception):
    """Admission refused. `text` is fixed machine text safe for any channel
    (time and trigger only, never a selector)."""

    def __init__(self, refusal: str, text: str, *, cause: Optional[Exception] = None):
        super().__init__(text)
        self.refusal = refusal
        self.text = text
        self.cause = cause


_lock = threading.RLock()
_state = State.NOT_STARTED
_role: Optional[str] = None
_data_dir: Optional[str] = None
_store: Optional[S.SuspensionStore] = None
_runtime_id: Optional[str] = None
_probe: Optional[S.StoreProbe] = None
_heartbeat_stop: Optional[threading.Event] = None
_heartbeat_thread: Optional[threading.Thread] = None
_heartbeat_enabled = False
_listeners: list = []


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------

def start(data_dir, *, role: str, heartbeat: bool = True) -> RuntimeStatus:
    """Bind this process to `data_dir`'s suspension store. Never creates or
    repairs one: an absent or faulted store leaves the process refusing
    all admission until the desktop owner resolves it."""
    if role not in ROLES:
        raise ValueError(f"unknown suspension runtime role {role!r}")
    with _lock:
        _close_locked()
        global _role, _data_dir, _heartbeat_enabled
        _role, _data_dir, _heartbeat_enabled = role, str(data_dir), bool(heartbeat)
        _open_locked(heartbeat=heartbeat)
    status_now = status()
    _notify("state", status_now)
    return status_now


def stop() -> None:
    with _lock:
        _close_locked()
        global _state, _role, _data_dir, _probe
        _state, _role, _data_dir, _probe = State.NOT_STARTED, None, None, None


def _close_locked() -> None:
    global _store, _runtime_id, _heartbeat_stop, _heartbeat_thread
    if _heartbeat_stop is not None:
        _heartbeat_stop.set()
    _heartbeat_stop, _heartbeat_thread = None, None
    if _store is not None:
        with contextlib.suppress(Exception):
            _store.close()
    _store, _runtime_id = None, None


def _open_locked(*, heartbeat: bool) -> None:
    global _state, _store, _runtime_id, _probe, _heartbeat_stop, _heartbeat_thread
    _probe = S.probe(_data_dir)
    if _probe.status is S.StoreStatus.HEALTHY:
        try:
            store = S.open_store(_data_dir)
            runtime_id = store.register_runtime()
        except (S.StoreFault, S.StoreUnavailable) as exc:
            fault = exc.fault if isinstance(exc, S.StoreFault) else None
            _probe = S.StoreProbe(S.StoreStatus.FAULT, fault, _probe.traces)
            _state = State.FAULT
            return
        _store, _runtime_id, _state = store, runtime_id, State.ACTIVE
        if heartbeat:
            _heartbeat_stop = threading.Event()
            _heartbeat_thread = threading.Thread(target=_heartbeat_loop,
                                                 args=(store, runtime_id, _heartbeat_stop),
                                                 name="suspension-heartbeat", daemon=True)
            _heartbeat_thread.start()
    elif _probe.status is S.StoreStatus.FAULT:
        _state = State.FAULT
    else:
        _state = State.UNINITIALIZED


def _heartbeat_loop(store, runtime_id, stop_event) -> None:
    while not stop_event.wait(HEARTBEAT_INTERVAL_S):
        try:
            store.heartbeat(runtime_id)
        except Exception:
            # A heartbeat failure is a store problem: the next admission on
            # this handle sees the same fault and refuses. Nothing to do here.
            pass


def _reopen_after_owner_action() -> RuntimeStatus:
    with _lock:
        _close_locked()
        _open_locked(heartbeat=_heartbeat_enabled)
    status_now = status()
    _notify("state", status_now)
    return status_now


def _status_locked() -> RuntimeStatus:
    """Module state only. Store I/O never runs under _lock (a slow or stuck
    store must not block every admission check in the process)."""
    store = _store
    fault = store.fault if store is not None else (_probe.fault if _probe is not None else None)
    state = _state
    if state is State.ACTIVE and store is not None and store.fault is not None:
        state = State.FAULT
    return RuntimeStatus(state, _role, _data_dir,
                         _probe.status if _probe is not None else None,
                         fault if state is not State.ACTIVE else None,
                         _probe.traces if _probe is not None else (),
                         (), 0)


def status() -> RuntimeStatus:
    with _lock:
        snapshot = _status_locked()
        store = _store
    if store is None:
        return snapshot
    local_stops = store.local_stops()
    active = 0
    if snapshot.state is State.ACTIVE:
        with contextlib.suppress(Exception):
            active = len(store.operator_view())
    return RuntimeStatus(snapshot.state, snapshot.role, snapshot.data_dir, snapshot.probe_status,
                         snapshot.fault, snapshot.traces, local_stops, active)


def runtime_id() -> Optional[str]:
    with _lock:
        return _runtime_id


def soul_id(data_dir=None) -> Optional[str]:
    """The AUTHENTICATED soul id of this process's open suspension store, or
    None (SUBAGENT-AND-SCHEDULED-EXECUTION-RESTORATION-01, Slice B1).

    This is the one narrow, read-only accessor other subsystems use to learn
    which soul a data root belongs to, so none of them re-reads the pin file
    itself. The id is the open store's own `soul_id`, which `open_store`
    already authenticated against the pin and the store's meta row; it is
    returned ONLY while this runtime is ACTIVE with a fault-free store.
    Not started, uninitialized, faulted or awaiting recovery all give None
    (fail closed: a caller that cannot learn the soul must not guess one).

    With `data_dir`, the id is returned only if this runtime is bound to that
    same data root (compared by real path), so a registry under one root can
    never be bound to another root's soul. Never raises, never does I/O."""
    with _lock:
        store, state, bound = _store, _state, _data_dir
    if state is not State.ACTIVE or store is None or store.fault is not None:
        return None
    if data_dir is not None:
        try:
            if bound is None or os.path.realpath(os.fspath(data_dir)) != os.path.realpath(bound):
                return None
        except (OSError, TypeError, ValueError):
            return None
    value = getattr(store, "soul_id", None)
    return value if isinstance(value, str) and value else None


# ---------------------------------------------------------------------------
# Listeners (the desktop marshals these onto its own thread)
# ---------------------------------------------------------------------------

def add_listener(callback: Callable[[str, object], None]) -> None:
    with _lock:
        if callback not in _listeners:
            _listeners.append(callback)


def remove_listener(callback) -> None:
    with _lock:
        if callback in _listeners:
            _listeners.remove(callback)


def _notify(kind: str, payload) -> None:
    with _lock:
        listeners = list(_listeners)
    for callback in listeners:
        try:
            callback(kind, payload)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Refusal text (fixed, machine-authored, selector-free)
# ---------------------------------------------------------------------------

def _incident_phrase(scope: str) -> str:
    try:
        views = [v for v in _store.operator_view() if v.scope == scope]
    except Exception:
        views = []
    if not views:
        return ""
    view = views[0]
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(view.created_at))
    trigger = _TRIGGER_LABELS.get(view.trigger, "a runaway trigger fired")
    return f" since {when} ({trigger})"


def _refusal_for(exc: Exception, scope: Optional[str]) -> SuspensionRefused:
    if isinstance(exc, S.AdmissionRefused):
        refusal = exc.refusal
        if refusal is S.Refusal.SUSPENDED or refusal is S.Refusal.STALE_TOKEN:
            phrase = _incident_phrase(scope) if scope else ""
            if refusal is S.Refusal.SUSPENDED:
                text = (f"[Lumina: runaway suspension is active{phrase}. Nothing was run. "
                        "The owner can review and resume it from the desktop "
                        "(Suspension controls).]")
            else:
                text = ("[Lumina: this work began before a runaway suspension and can no longer "
                        "run. Nothing further was done.]")
            return SuspensionRefused(refusal.value, text, cause=exc)
        if refusal is S.Refusal.LOCAL_STOP:
            return SuspensionRefused(refusal.value, (
                "[Lumina: a runaway suspension could not be recorded, so this scope is stopped "
                "in this process (global suspension unconfirmed). Nothing was run.]"), cause=exc)
        if refusal is S.Refusal.MISSING_TOKEN:
            return SuspensionRefused(refusal.value, (
                "[Lumina: this work has no suspension lineage, so it was not run.]"), cause=exc)
        if refusal in (S.Refusal.STORE_FAULT, S.Refusal.STORE_BUSY):
            return SuspensionRefused(refusal.value, (
                "[Lumina: the runaway-suspension store is unavailable or failed its identity "
                "checks, so nothing was run. The owner can repair or recover it from the "
                "desktop (Suspension controls).]"), cause=exc)
        return SuspensionRefused(refusal.value, (
            f"[Lumina: suspension admission refused ({refusal.value}). Nothing was run.]"), cause=exc)
    return _not_ready_refusal()


def _not_ready_refusal() -> SuspensionRefused:
    with _lock:
        state = _status_locked().state
    if state is State.UNINITIALIZED:
        return SuspensionRefused("uninitialized", (
            "[Lumina: runaway suspension is not set up for this data folder yet, so nothing was "
            "run. The owner initializes or recovers it from the desktop (Suspension controls).]"))
    if state is State.FAULT:
        return SuspensionRefused("store_fault", (
            "[Lumina: the runaway-suspension store failed its identity checks, so nothing was "
            "run. The owner can repair or recover it from the desktop (Suspension controls).]"))
    return SuspensionRefused("not_started", (
        "[Lumina: this process is not participating in runaway suspension, so nothing was run.]"))


def _active_store() -> S.SuspensionStore:
    with _lock:
        if _state is State.ACTIVE and _store is not None:
            return _store
    raise _not_ready_refusal()


# ---------------------------------------------------------------------------
# Capture, inheritance, admission
# ---------------------------------------------------------------------------

def capture(scope: str) -> S.ExecutionToken:
    """Mint the token for NEW root work in `scope`. Call it where the work
    is created, before any asynchronous handoff, and carry the result."""
    from core import wire_assignment_runtime as wire
    parent = inherited()
    # Internal captures are descendants, not a way to refresh a queued
    # Wire assignment's suspension epoch or shed its custody checks.
    if parent is not None and (getattr(parent, 'scope', None) == wire.SCOPE
                               or wire.binding_for(parent) is not None):
        verify(parent)
        if scope != parent.scope:
            raise SuspensionRefused('wire:scope', 'A Wire assignment cannot change execution scope.')
        return parent
    store = _active_store()
    try:
        return store.capture(scope)
    except S.AdmissionRefused as exc:
        raise _refusal_for(exc, scope) from None


def inherited() -> Optional[S.ExecutionToken]:
    """The token bound on this call stack, or None (never current state)."""
    try:
        return S.inherited_token()
    except S.AdmissionRefused:
        return None


def missing_lineage_refusal() -> SuspensionRefused:
    """The refusal for work that arrived without the token it must carry
    (e.g. a relayed turn with no intake token). Never consults this call
    stack -- whatever happens to be bound here is not that work's lineage."""
    return _refusal_for(S.AdmissionRefused(S.Refusal.MISSING_TOKEN), None)


def resolve(explicit: Optional[S.ExecutionToken] = None) -> S.ExecutionToken:
    """explicit > inherited. Missing lineage is refused, never defaulted."""
    if explicit is not None:
        if type(explicit) is not S.ExecutionToken:
            raise _refusal_for(S.AdmissionRefused(S.Refusal.MISSING_TOKEN), None)
        return explicit
    token = inherited()
    if token is None:
        raise _refusal_for(S.AdmissionRefused(S.Refusal.MISSING_TOKEN), None)
    return token


carrying = S.carrying


def carry_into(fn):
    """Wrap a thread target so it runs under the token bound on THIS call
    stack -- an explicit carry for a thread that continues the current
    work (it never mints or refreshes a token). With no lineage here, the
    wrapped call is refused like any other work without lineage."""
    token = inherited()

    def run(*args, **kwargs):
        if token is None:
            raise _refusal_for(S.AdmissionRefused(S.Refusal.MISSING_TOKEN), None)
        with carrying(token):
            return fn(*args, **kwargs)

    return run


def verify(token: S.ExecutionToken) -> None:
    store = _active_store()
    try:
        store.verify(token)
    except S.AdmissionRefused as exc:
        raise _refusal_for(exc, getattr(token, "scope", None)) from None
    _verify_wire(token, 'lineage', 'verify')


def _verify_wire(token, kind, name):
    from core import wire_assignment_runtime as wire
    try:
        wire.verify(token, kind, name)
    except wire.AssignmentRefused as exc:
        raise SuspensionRefused('wire:' + exc.code, exc.text, cause=exc) from None


class Lease:
    """One admitted dispatch. release() is idempotent and MUST be called when
    the work is over; there is deliberately no finalizer, so a forgotten
    release leaves the lease in flight (which blocks a resume) rather than
    depending on garbage collection."""

    def __init__(self, store, lease_id: str, runtime_id: str):
        self.lease_id = lease_id
        self._store, self._runtime_id, self._released = store, runtime_id, False

    def release(self) -> None:
        if not self._released:
            self._released = True
            self._store.finish(self.lease_id, self._runtime_id)


def admit(kind: S.LeaseKind, name: str, token: Optional[S.ExecutionToken] = None) -> Lease:
    """Admit and lease one dispatch / provider request / consequential write
    in the store's own transaction. Raises SuspensionRefused if refused."""
    token = resolve(token)
    _verify_wire(token, kind.value, name)
    store = _active_store()
    with _lock:
        rid = _runtime_id
    try:
        lease_id = store.admit(token, kind=kind, name=name, runtime_id=rid)
    except S.AdmissionRefused as exc:
        raise _refusal_for(exc, token.scope) from None
    return Lease(store, lease_id, rid)


@contextlib.contextmanager
def admitted(kind: S.LeaseKind, name: str, token: Optional[S.ExecutionToken] = None):
    """admit() for the duration of a block."""
    lease = admit(kind, name, token)
    try:
        yield lease.lease_id
    finally:
        lease.release()


def trip(trigger: S.Trigger, evidence: dict = None,
         token: Optional[S.ExecutionToken] = None) -> Optional[S.TripOutcome]:
    """Latch the token's scope (compare-and-swap). Returns None if this
    process has no usable store or the work has no lineage -- in which
    case nothing could be admitted for it anyway."""
    try:
        token = resolve(token)
    except SuspensionRefused:
        return None
    with _lock:
        store = _store
    if store is None:
        return None
    outcome = store.trip(token, trigger=trigger, evidence=evidence)
    _notify("trip", outcome)
    return outcome


# ---------------------------------------------------------------------------
# Applying staged items (C1 stopgap -- C2 replaces it)
# ---------------------------------------------------------------------------

def staging_scope() -> Optional[str]:
    """The scope of the work on this call stack, for an item it stages, or
    None when there is no lineage here."""
    token = inherited()
    return token.scope if token is not None else None


_SUSPENDED_REFUSALS = frozenset({"staged_application_suspended", S.Refusal.SUSPENDED.value,
                                 S.Refusal.STALE_TOKEN.value, S.Refusal.LOCAL_STOP.value})


def _application_refusal() -> SuspensionRefused:
    return SuspensionRefused("staged_application_suspended", (
        "[Lumina: a runaway suspension is active, so staged items can't be applied right now. "
        "Nothing was changed and the item is still pending. Review and resume the suspension "
        "from the desktop (Suspension controls) first.]"))


def _any_scope_suspended(store) -> bool:
    try:
        return (bool(store.local_stops()) or bool(store.operator_view())
                or store.unknown_scopes_presumed_suspended())
    except Exception as exc:
        raise _refusal_for(S.AdmissionRefused(S.Refusal.STORE_FAULT, str(exc)), None) from None


@contextlib.contextmanager
def owner_application(name: str, *, scope: Optional[str] = None):
    """Wrap the statement that applies a staged item on the owner's say-so
    (a Settings pending action or Palace promotion, an image-draft
    approval): raises SuspensionRefused before it runs if the affected
    scope is suspended or can't be verified. Owner ruling Q3, 2026-10-20.

    `scope` is the scope that staged the item, when the runtime itself
    recorded it. With no trustworthy record (the pending-actions queue is a
    plain JSON file any write_file call can forge) the affected scope is
    unknown, so every scope counts: refused while any incident is active,
    while unknown scopes are presumed suspended after a lossy recovery, or
    while this process holds a local stop. Either way a fresh root token is
    captured and a WRITE lease is held across the block, so a trip
    committed first refuses it and a resume can't complete while it runs.

    This is C1's stopgap, not C2's deferred-authority enforcement: it does
    not cancel approvals recorded before a trip or re-validate them after a
    resume. The local suspension controls never pass through here."""
    try:
        store = _active_store()
        if scope is None and _any_scope_suspended(store):
            raise _application_refusal()
        token = capture(S.OWNER_SCOPE if scope is None else scope)
        lease = admit(S.LeaseKind.WRITE, name, token)
    except SuspensionRefused as refused:
        if refused.refusal in _SUSPENDED_REFUSALS:
            raise _application_refusal() from None
        raise SuspensionRefused(refused.refusal, refused.text[:-1] + " The staged item is still pending.]",
                                cause=refused.cause) from None
    try:
        # A trip in another scope that committed between the check and the
        # lease would otherwise slip through.
        if scope is None and _any_scope_suspended(store):
            raise _application_refusal()
        yield
    finally:
        lease.release()


def admit_provider(name: str) -> Lease:
    """admit() a provider request (spend) against this call stack's token."""
    return admit(S.LeaseKind.PROVIDER, name)


# ---------------------------------------------------------------------------
# Owner-local controls (desktop only; each needs a local envelope)
# ---------------------------------------------------------------------------

def _require_desktop() -> None:
    with _lock:
        role = _role
    if role not in ("desktop", "test"):
        raise S.NotAuthorized("suspension controls are desktop-only")


def initialize(*, ingress) -> RuntimeStatus:
    _require_desktop()
    S.initialize(_data_dir, ingress=ingress).close()
    return _reopen_after_owner_action()


def repair_identity(*, ingress) -> RuntimeStatus:
    _require_desktop()
    S.repair_identity(_data_dir, ingress=ingress).close()
    return _reopen_after_owner_action()


def repair_folder_permissions(preview, *, ingress) -> RuntimeStatus:
    """Desktop-confirmed filesystem repair, followed only by a fresh probe."""
    import os
    from core import suspension_permissions
    _require_desktop()
    if preview.path != os.path.join(os.path.abspath(_data_dir), S.MEMORY_DIRNAME):
        raise suspension_permissions.PermissionRepairRefused("The selected data folder changed. Close and review safety controls again.")
    suspension_permissions.repair(preview, ingress=ingress)
    return _reopen_after_owner_action()


def recover(*, ingress, acknowledged_runtimes=frozenset(), acknowledge_unreadable_runtimes=False,
            acknowledge_unknown_scopes=False, acknowledge_unknown_prior_state=False) -> S.RecoveryOutcome:
    _require_desktop()
    with _lock:
        _close_locked()
    outcome = S.recover_destructively(
        _data_dir, ingress=ingress, acknowledged_runtimes=acknowledged_runtimes,
        acknowledge_unreadable_runtimes=acknowledge_unreadable_runtimes,
        acknowledge_unknown_scopes=acknowledge_unknown_scopes,
        acknowledge_unknown_prior_state=acknowledge_unknown_prior_state)
    _reopen_after_owner_action()
    return outcome


def operator_view() -> tuple:
    """Desktop operator display only (carries selectors)."""
    _require_desktop()
    return _active_store().operator_view()


def lease_report(scope: str) -> S.LeaseReport:
    return _active_store().lease_report(scope)


def resume(view: S.IncidentView, *, ingress, ack_unknown: bool = False) -> S.ResumeOutcome:
    """Resume exactly the incident on screen: one freshly minted, bound
    desktop event, consumed in one transaction."""
    _require_desktop()
    expectation = view.expectation()
    event = S.desktop_recovery_event(ingress, expectation, ack_unknown=ack_unknown)
    outcome = _active_store().resume(event, expectation)
    _notify("resume", outcome)
    return outcome


def acknowledge_unknown_scopes(*, ingress) -> None:
    _require_desktop()
    _active_store().acknowledge_unknown_scopes(ingress=ingress)
    _notify("state", status())


# ---------------------------------------------------------------------------
# W-B2: owner-local Wire seat release for a restored copy
# ---------------------------------------------------------------------------
#
# A restored data root is Wire-locked by core/wire_seat_gate.py until a valid
# release record matches its restore trace. This is the only writer of such a
# record. It runs only on the Safety controls button's own envelope, after
# the owner ticked the uncertainty acknowledgement, and only once the C1
# store is healthy AND carries the restore lineage that C1-S2's
# recover_from_archive writes. It starts nothing, connects to nothing,
# reads no Wire token and changes no preference: the owner turns Wire
# features on separately in Settings.

#: C1-S2 (C1-SNAP-CONTRACT R-2, Tech ID-03): the restore-computed lineage
#: that only core.suspension.recover_from_archive writes, inside the new
#: store's creating transaction. recover_destructively is not accepted as a
#: substitute: it records nothing that ties the new store to the restore.
#: The trace hash is recorded at Recover and compared here at release (A2-3).
LINEAGE_RESTORE_ID_KEY = S.LINEAGE_RESTORE_ID_KEY
LINEAGE_ARCHIVE_SHA256_KEY = S.LINEAGE_ARCHIVE_SHA256_KEY
LINEAGE_TRACE_SHA256_KEY = S.LINEAGE_TRACE_SHA256_KEY

WIRE_PREFS_THAT_MUST_BE_OFF = ("wire_wake_listener", "wire_autonomy")

#: os.link errors that mean "this filesystem can't hard-link here". Any other
#: OSError (no space, quota, permission) is an ordinary write failure.
_LINK_UNSUPPORTED_ERRNOS = frozenset(
    e for e in (getattr(errno, n, None) for n in ("EPERM", "ENOTSUP", "EOPNOTSUPP", "EXDEV",
                                                  "EMLINK", "ENOSYS")) if e is not None)

_RELEASE_TEXT = {
    "not_authorized": "Only the button in Suspension controls on this computer can allow this copy.",
    "not_acknowledged": "Tick the acknowledgement first. Nothing was changed.",
    "c1_not_ready": "Finish safe recovery first. Nothing was changed.",
    "root_mismatch": ("Lumina couldn't confirm which data folder it is using. Restart Lumina with "
                      "its normal launcher. Nothing was changed."),
    "not_locked": "This copy's Wire seat is not waiting for your decision. Nothing was changed.",
    "changed": "The restore records changed while you were reviewing them. Review them again.",
    "multiple_restores": ("This data folder holds more than one restore record. This needs "
                          "manual review. Nothing was changed."),
    "c1_recovery_interrupted": (
        "Recovery was interrupted. Try Repair identity in Suspension controls first. If it says "
        "the store is damaged, use Recover; this copy will then not be able to use the Wire seat, "
        "and you would restore the backup again into a new folder if you need that."),
    "c1_recovery_unavailable": (
        "This copy has no confirmed link to its restore, so it can't use the Wire seat. Restore "
        "the backup again into a new folder if that matters: nothing from the backup is lost; "
        "changes made in this copy are not carried over."),
    "c1_trace_changed": (
        "The restore record changed after this copy was recovered, so the Wire stays locked. "
        "Restore the backup again into a new folder if you need the Wire: nothing from the "
        "backup is lost; changes made in this copy are not carried over."),
    "wire_prefs_on": ("Turn off Wire listener and Wire conversations in Settings first. "
                      "Nothing was changed."),
    "write_failed": "Lumina couldn't write the release record. The Wire stays locked.",
    "link_unsupported": ("This data folder's filesystem can't publish the release safely; "
                         "Wire stays locked."),
    "not_visible": ("The release record was written but Lumina can't see it as valid. The "
                    "Wire stays locked."),
}


class WireReleaseRefused(Exception):
    """The Wire seat was not released. `code` is stable; `text` is plain,
    owner-facing and safe to show."""

    def __init__(self, code: str):
        self.code = code
        self.text = _RELEASE_TEXT[code]
        super().__init__(self.text)


@dataclass(frozen=True)
class WireReleaseOutcome:
    record: str                 # data-root-relative path of the new release record
    restore_id: str
    restore_trace_sha256: str
    store_incarnation: str


@dataclass(frozen=True)
class _ReleasePlan:
    data_dir: str
    root: str
    restore_id: str
    trace_sha256: str
    store_incarnation: str


def _release_plan(expected=None) -> _ReleasePlan:
    """Every release precondition except the envelope and acknowledgement.
    Read-only. Raises WireReleaseRefused with the first unmet condition."""
    with _lock:
        snapshot = _status_locked()
        data_dir, store = _data_dir, _store
    if snapshot.state is not State.ACTIVE or store is None or data_dir is None:
        if snapshot.state is State.FAULT and snapshot.fault in (S.Fault.IDENTITY_MISSING,
                                                                S.Fault.IDENTITY_INVALID):
            raise WireReleaseRefused("c1_recovery_interrupted")  # TA2-01: Repair first
        raise WireReleaseRefused("c1_not_ready")
    try:
        if S.probe(data_dir).status is not S.StoreStatus.HEALTHY:
            raise WireReleaseRefused("c1_not_ready")
    except (S.SuspensionError, OSError, ValueError, RuntimeError):
        raise WireReleaseRefused("c1_not_ready") from None
    root, reason = G.process_data_root()
    if reason is not None or root != os.path.realpath(data_dir):
        raise WireReleaseRefused("root_mismatch")
    verdict = G.seat_verdict(root)
    if verdict.reason != G.RECOVERED_UNRELEASED:
        raise WireReleaseRefused("not_locked")
    pairs = tuple((rid, sha) for rid, sha, _at in verdict.unreleased)
    if expected is not None and (type(expected) is not tuple or expected != pairs):
        raise WireReleaseRefused("changed")
    if len(pairs) != 1 or len(verdict.unreleased_lineage) != 1:
        raise WireReleaseRefused("multiple_restores")
    restore_id, trace_sha256, archive_sha256 = verdict.unreleased_lineage[0]
    try:
        with store._txn(write=False) as conn:
            meta = S._meta(conn)
    except S.SuspensionError:
        raise WireReleaseRefused("c1_not_ready") from None
    # store.incarnation is the value _txn just verified against this meta.
    if (meta.get(LINEAGE_RESTORE_ID_KEY) != restore_id
            or meta.get(LINEAGE_ARCHIVE_SHA256_KEY) != archive_sha256):
        raise WireReleaseRefused("c1_recovery_unavailable")
    # A2-3: the trace hash recorded at Recover must still be this trace's.
    # After the compare above, so a missing lineage keeps its own refusal.
    if meta.get(LINEAGE_TRACE_SHA256_KEY) != trace_sha256:
        raise WireReleaseRefused("c1_trace_changed")
    from core import persistence  # lazy: keeps this module's import graph unchanged
    prefs = persistence.load()
    if any(prefs.get(key) for key in WIRE_PREFS_THAT_MUST_BE_OFF):
        raise WireReleaseRefused("wire_prefs_on")
    return _ReleasePlan(data_dir, root, restore_id, trace_sha256, store.incarnation)


def wire_release_blocker(expected=None) -> Optional[WireReleaseRefused]:
    """For the dialog: why a release would be refused right now, or None.
    Read-only; never raises."""
    try:
        _release_plan(expected)
    except WireReleaseRefused as exc:
        return exc
    except Exception:
        return WireReleaseRefused("c1_not_ready")
    return None


def _discard_attempt(target, tmp) -> None:
    """After a refused attempt (a crash never gets here): remove only this
    call's own temp file and, if it is then empty, this call's own new
    directory. If that fails, the residue is ignored by the gate."""
    if tmp is not None:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
    if target is not None:
        with contextlib.suppress(OSError):
            os.rmdir(target)  # refused, harmlessly, unless empty


def _link_applied(tmp: str, final: str) -> bool:
    """True only when `final` is the very file this call wrote at `tmp`
    (same device and inode): a link that reported an error but took
    effect. Any doubt answers False, which keeps the refusal."""
    try:
        return os.path.samestat(os.lstat(tmp), os.lstat(final))
    except OSError:
        return False


def _publish_wire_release(data_dir: str, record: bytes) -> str:
    """Atomic, append-only publication (A1-1): a fresh evidence directory,
    a private O_EXCL temp file written in full and fsynced, then a no-clobber
    hard link to the final name. The final name only ever points at complete
    bytes. Nothing existing is renamed, rewritten or deleted; only this call's
    own temp file (and, after a refused attempt, its own empty directory) is
    removed. Returns the data-root-relative record path."""
    paths = S._paths(data_dir)
    target = own_tmp = None
    try:
        S._memory_dir_identity(paths)
        target = S._new_evidence_dir(paths, time.time())
        tmp = os.path.join(target, f"{G.RELEASE_NAME}.{os.urandom(6).hex()}.tmp")
        fd = os.open(tmp, S._CREATE_FLAGS, 0o600)
        own_tmp = tmp  # only a file this call created is ever removed
        try:
            view = memoryview(record)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("short write")
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
    except (OSError, S.SuspensionError):
        _discard_attempt(target, own_tmp)
        raise WireReleaseRefused("write_failed") from None
    final = os.path.join(target, G.RELEASE_NAME)
    try:
        os.link(tmp, final, follow_symlinks=False)
    except OSError as exc:
        if not _link_applied(tmp, final):
            _discard_attempt(target, own_tmp)
            raise WireReleaseRefused("link_unsupported" if exc.errno in _LINK_UNSUPPORTED_ERRNOS
                                     else "write_failed") from None
        # TW2-02: the link took effect although it reported an error (e.g. a
        # lost reply on a network filesystem). The final name holds this
        # call's complete record, so carry on exactly as after a clean link;
        # the caller re-verifies. The owner is never told "locked" while
        # the record is in place.
    with contextlib.suppress(OSError):
        os.unlink(tmp)  # if this fails the record has two links and is ignored (not_visible)
    S._fsync_dir(target)
    S._fsync_dir(paths.evidence)
    S._fsync_dir(paths.memory_dir)
    return os.path.relpath(final, paths.data_dir).replace(os.sep, "/")


def release_wire_seat(*, ingress, expected, acknowledged_source_unverified,
                      acknowledgement_sha256) -> WireReleaseOutcome:
    """Allow this restored copy to use the Wire seat (W-B2, owner-local).

    `expected` is the ((restore_id, trace_sha256),) the owner was shown;
    a fresh scan must equal it. `acknowledged_source_unverified` must be the
    literal True and `acknowledgement_sha256` the hash of the exact texts
    the owner saw. The record says the original installation's status is
    unverified; nothing here can say otherwise."""
    try:
        _require_desktop()
    except S.NotAuthorized:
        raise WireReleaseRefused("not_authorized") from None
    if not operator_ingress.may_release_wire_seat(ingress):
        raise WireReleaseRefused("not_authorized")
    if type(expected) is not tuple:
        raise WireReleaseRefused("changed")  # it must name what the owner was shown
    if (acknowledged_source_unverified is not True
            or type(acknowledgement_sha256) is not str
            or acknowledgement_sha256 != G.release_acknowledgement_sha256()):
        raise WireReleaseRefused("not_acknowledged")
    plan = _release_plan(expected)
    try:
        record = G.release_record_bytes(
            at=time.time(), restore_id=plan.restore_id, restore_trace_sha256=plan.trace_sha256,
            acknowledgement_sha256=acknowledgement_sha256, store_incarnation=plan.store_incarnation)
    except ValueError:
        raise WireReleaseRefused("write_failed") from None
    path = _publish_wire_release(plan.data_dir, record)
    after = G.seat_verdict(plan.root)
    if not after.allowed or after.reason != G.RELEASED:
        raise WireReleaseRefused("not_visible")
    _notify("wire_seat", after)
    return WireReleaseOutcome(path, plan.restore_id, plan.trace_sha256, plan.store_incarnation)


# ---------------------------------------------------------------------------
# C1-S2: Recover from this restore, and owner PIN enrollment (desktop only)
# ---------------------------------------------------------------------------

#: The pin_gate channel used only for Recover from this restore. Unique, so
#: no submit_pin bucket can ever pre-verify it (TC2-05).
RECOVER_PIN_CHANNEL = "suspension_recover_from_archive"

_RECOVER_TEXT = {
    "not_authorized": ("Only the Recover from this restore button in Suspension controls can do "
                       "this. Nothing was changed."),
    "pin_not_set": "Set up your owner PIN first. Nothing was changed.",
    "pin_unreadable": ("This copy's settings file can't be read, so the PIN can't be checked. "
                       "Your backup is unaffected: restore it again into a new folder."),
    "pin_wrong": "That PIN is not correct. Nothing was changed.",
    "pin_locked": "Too many wrong PINs. Try again in about 15 minutes. Nothing was changed.",
}


class RecoverFromArchiveRefused(Exception):
    """Recover from this restore did not start. `code` is stable; `text` is
    plain and safe to show. It never contains the PIN."""

    def __init__(self, code: str):
        self.code = code
        self.text = _RECOVER_TEXT[code]
        super().__init__(self.text)


def awaiting_archive_recovery() -> bool:
    """D1-2: a recognized restored copy awaiting recovery. Its C1 store is
    absent with a trace, and the Wire gate finds exactly one valid,
    unreleased restore trace. Read-only; never raises."""
    with _lock:
        data_dir = _data_dir
    if data_dir is None:
        return False
    try:
        if S.probe(data_dir).status is not S.StoreStatus.ABSENT_WITH_TRACE:
            return False
    except Exception:
        return False
    return G.single_trace(data_dir) is not None


def recover_from_archive(*, ingress, pin, inputs, acknowledge_unreadable_runtimes=False,
                         acknowledge_prior_state_since_archive=False,
                         acknowledge_no_lineage=False) -> S.ArchiveRecoveryOutcome:
    """Recover from this restore (C1-S2). The owner PIN is verified HERE, in
    the same call that acts, and the verification is reset on every outcome
    (TA2-03): no verified flag outlives this function."""
    try:
        _require_desktop()
    except S.NotAuthorized:
        raise RecoverFromArchiveRefused("not_authorized") from None
    if not operator_ingress.may_recover_from_archive(ingress):
        raise RecoverFromArchiveRefused("not_authorized")
    from core import pin_gate   # lazy: keeps this module's import graph unchanged
    try:
        state = pin_gate.owner_pin_state()
        if state == "unset":
            raise RecoverFromArchiveRefused("pin_not_set")
        if state != "set":
            raise RecoverFromArchiveRefused("pin_unreadable")
        if pin_gate.is_locked_out(RECOVER_PIN_CHANNEL)[0]:
            raise RecoverFromArchiveRefused("pin_locked")
        try:
            (pin if type(pin) is str else "").encode("utf-8")
        except UnicodeEncodeError:            # SC2-03: never a raw error
            raise RecoverFromArchiveRefused("pin_wrong") from None
        ok, _message = pin_gate.verify_pin(pin if type(pin) is str else "",
                                           channel_id=RECOVER_PIN_CHANNEL)
        if not ok:
            state = pin_gate.owner_pin_state()    # TR1-01: changed since the check above
            if state != "set":
                raise RecoverFromArchiveRefused("pin_not_set" if state == "unset" else "pin_unreadable")
            raise RecoverFromArchiveRefused(
                "pin_locked" if pin_gate.is_locked_out(RECOVER_PIN_CHANNEL)[0] else "pin_wrong")
        with _lock:
            _close_locked()
        try:
            return S.recover_from_archive(
                _data_dir, ingress=ingress, inputs=inputs,
                acknowledge_unreadable_runtimes=acknowledge_unreadable_runtimes,
                acknowledge_prior_state_since_archive=acknowledge_prior_state_since_archive,
                acknowledge_no_lineage=acknowledge_no_lineage)
        finally:
            _reopen_after_owner_action()
    finally:
        pin_gate.reset_verification(RECOVER_PIN_CHANNEL)


_PIN_SETUP_TEXT = {
    "not_authorized": ("Only the Set owner PIN button in Suspension controls can set the PIN. "
                       "Nothing was changed."),
    "not_awaiting_recovery": ("PIN setup is offered only on a restored copy waiting for recovery. "
                              "Nothing was changed."),
    "invalid": "Enter the PIN in both boxes. Nothing was changed.",
    "mismatch": "The two entries don't match. Nothing was changed.",
    "too_short": "Use at least 6 characters; a 6-digit number is fine. Nothing was changed.",
    "too_long": "Use at most 128 characters. Nothing was changed.",
    "whitespace": "Remove spaces at the start or end. Nothing was changed.",
    "already_set": ("An owner PIN is already set for this copy, and it can't be changed in this "
                    "version. Nothing was changed."),
    "unreadable": ("This copy's settings file can't be read, so a PIN can't be set safely. Your "
                   "backup is unaffected: restore it again into a new folder."),
    "write_failed": "Lumina couldn't save the PIN. Nothing was changed.",
}


class OwnerPinRefused(Exception):
    """Owner PIN setup did not happen. `code` is stable; `text` is plain and
    safe to show. It never contains the PIN."""

    def __init__(self, code: str):
        self.code = code
        self.text = _PIN_SETUP_TEXT[code]
        super().__init__(self.text)


def set_owner_pin(*, ingress, pin, confirm) -> None:
    """Enroll the owner PIN once, on a restored copy awaiting recovery only
    (A2-1, A2-R1, TA2-05). The function checks the envelope and the state
    itself, not only the widget. It never marks any channel verified."""
    try:
        _require_desktop()
    except S.NotAuthorized:
        raise OwnerPinRefused("not_authorized") from None
    if not operator_ingress.may_set_owner_pin(ingress):
        raise OwnerPinRefused("not_authorized")
    if not awaiting_archive_recovery():
        raise OwnerPinRefused("not_awaiting_recovery")
    from core import pin_gate
    problem = pin_gate.pin_input_problem(pin, confirm)
    if problem:
        raise OwnerPinRefused(problem)
    state = pin_gate.owner_pin_state()
    if state == "set":
        raise OwnerPinRefused("already_set")
    if state != "unset":
        raise OwnerPinRefused("unreadable")
    result = pin_gate.set_initial_owner_pin(pin)
    if result != "set":
        raise OwnerPinRefused(result if result in _PIN_SETUP_TEXT else "write_failed")
