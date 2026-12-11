"""Optional Wire assignment binding for existing execution-token lineage.

This module does not create grants, mint tokens, poll Wire or start work.
Trusted GUI admission supplies the live-assignment check and receipt observer.
Ordinary owner tokens have no binding. Token equality is deliberately NOT
used: distinct owner turns can have equal suspension-token field values.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import threading
from typing import Callable
import weakref

from core import suspension as S


class AssignmentRefused(Exception):
    def __init__(self, code: str, text: str):
        super().__init__(text)
        self.code, self.text = code, text


TERMINAL_WORK = frozenset({'success', 'error', 'cancelled', 'unknown'})
SCOPE = 'channel:wireprime:exec'
SOURCE = 'WIRE_OWNER_ASSIGNMENT'


@dataclass(eq=False)
class Binding:
    check: Callable[[str, str], None]
    observe: Callable[[str, str, str, object], None]
    _lock: object = field(default_factory=threading.RLock, repr=False)
    _work: dict = field(default_factory=dict, repr=False)
    _tracking_fault: bool = False
    _closed: bool = False

    def verify(self, kind: str, name: str) -> None:
        with self._lock:
            if self._closed:
                raise AssignmentRefused('closed', 'This Wire assignment execution has ended.')
            if self._tracking_fault:
                raise AssignmentRefused('receipt_unavailable', 'Wire execution receipts could not be saved.')
        self.check(kind, name)

    def record_work(self, kind: str, work_id: str, state: str, receipt=None) -> bool:
        key = (kind, work_id)
        with self._lock:
            old = self._work.get(key)
            if state not in TERMINAL_WORK and (self._closed or old in TERMINAL_WORK):
                return False
            # Reserve creation before persistence; keep a terminal update
            # pending until its actual receipt has been saved.
            if old is None:
                self._work[key] = 'registering'
            faulted = self._tracking_fault
        if faulted:
            with self._lock:
                self._work[key] = state
            return False
        # No callback under the binding lock: the observer can persist data
        # or notify Qt without lock inversion against the existing queues.
        try:
            self.observe(kind, work_id, state, receipt)
        except Exception:
            with self._lock:
                self._tracking_fault = True
                self._work[key] = state
            return False
        with self._lock:
            self._work[key] = state
        return True

    def work_snapshot(self) -> dict:
        with self._lock:
            return dict(self._work)

    @property
    def tracking_fault(self) -> bool:
        with self._lock:
            return self._tracking_fault

    def close(self) -> None:
        with self._lock:
            self._closed = True

    def seal_if_settled(self) -> bool:
        """Close atomically with the last descendant check, before reporting."""
        with self._lock:
            if self._tracking_fault or any(state not in TERMINAL_WORK for state in self._work.values()):
                return False
            self._closed = True
            return True


_lock = threading.RLock()
_tokens: dict[int, tuple[weakref.ref, Binding]] = {}
_work_bindings: dict[tuple[str, str], Binding] = {}


def attach(token: S.ExecutionToken, binding: Binding) -> None:
    if type(token) is not S.ExecutionToken or not isinstance(binding, Binding):
        raise TypeError('Wire assignment binding requires a genuine execution token')
    identity = id(token)

    def retire(reference):
        with _lock:
            old = _tokens.get(identity)
            if old is not None and old[0] is reference:
                _tokens.pop(identity, None)

    with _lock:
        old = _tokens.get(identity)
        if old is not None and old[0]() is token and old[1] is not binding:
            raise ValueError('an execution token is already bound to another assignment')
        _tokens[identity] = (weakref.ref(token, retire), binding)


def binding_for(token) -> Binding | None:
    with _lock:
        entry = _tokens.get(id(token))
        return entry[1] if entry is not None and entry[0]() is token else None


def inherit(parent, child) -> None:
    binding = binding_for(parent)
    if binding is not None:
        attach(child, binding)


def retire(binding: Binding) -> None:
    """Drop terminal authority references; supervisors retain only live work.

    The real check callback refers to its execution, which owns its token.
    Weak keys alone cannot collect that value-to-token reference cycle.
    Retired tokens keep their dedicated scope and remain refused.
    """
    binding.close()
    with _lock:
        for identity, entry in list(_tokens.items()):
            if entry[1] is binding:
                _tokens.pop(identity, None)


def publish_unregistered_refusal(kind: str, work_id: str, publish: Callable[[], None]) -> None:
    """An intake refusal is not the terminal receipt of an existing job.

    Serialize the absence check with actual work registration. `publish`
    only writes the local queue dictionary; it must not call observers,
    perform I/O, or dispatch anything while this registry lock is held.
    """
    with _lock:
        if (kind, work_id) in _work_bindings:
            raise AssignmentRefused('work_identity_in_use',
                                    'This work id already belongs to a live Wire descendant; use a new id.')
        publish()


def verify(token, kind: str, name: str) -> None:
    binding = binding_for(token)
    if getattr(token, 'scope', None) == SCOPE and binding is None:
        raise AssignmentRefused('missing_lineage', 'Wire assignment lineage is missing; it cannot be refreshed or copied into owner authority.')
    if binding is not None:
        binding.verify(kind, name)


def observe_work(kind: str, work_id: str, state: str, receipt=None, *, token=None) -> bool:
    """Project existing queue/process work; never invent a work item.

    Only the creation edge supplies a token. Later supervisory threads use
    the registered work identity, never whatever unrelated turn is bound on
    their stack. False at creation means the caller must not dispatch it.
    """
    key = (kind, work_id)
    with _lock:
        binding = _work_bindings.get(key)
        incoming = binding_for(token) if token is not None else None
        if binding is not None and token is not None:
            raise AssignmentRefused('work_identity_in_use',
                                    'This work id already belongs to a live Wire descendant; use a new id.')
        if binding is None and token is not None:
            binding = incoming
            if binding is not None:
                _work_bindings[key] = binding
    if binding is None:
        return True
    recorded = binding.record_work(kind, work_id, state, receipt)
    if state in TERMINAL_WORK:
        with _lock:
            if _work_bindings.get(key) is binding:
                _work_bindings.pop(key, None)
    return recorded
