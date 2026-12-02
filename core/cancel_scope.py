"""core/cancel_scope.py -- cooperative cancellation for a delegated execution tree
(SUBAGENT-AND-SCHEDULED-EXECUTION-RESTORATION-01, Slice A).

A foreground /stop sets the turn's cancel Event (ui/main_window.py's ChatWorker).
Every existing safe boundary in core/agent.py already asks
``_cancel_requested(cancel_event)``, which only needs ``.is_set()``. A child the
turn delegated to (a synchronous subagent, or a background task dispatched
during that turn) must observe the same stop, without that stop becoming
a global one:

  * a child's scope is a NODE that reports set when it, or any ancestor, is set;
  * setting a child never sets its parent (a child can be cancelled on its own);
  * work that is NOT descended from the stopped turn -- an earlier turn's
    background task, a scheduled task, a /btw sidequest -- is linked to nothing,
    so a foreground stop never reaches it.

The global emergency stop is a different mechanism and is untouched: it is
folded into ``_cancel_requested`` through the emergency epoch, not through this
module, and it still stops everything.
"""
from __future__ import annotations

import threading


class ChildCancel:
    """Cancel signal for one node of a delegated execution tree. Duck-types the
    ``threading.Event`` surface the agent loop reads (``is_set``) and the one
    its owner writes (``set``)."""

    __slots__ = ("_event", "_parent")

    def __init__(self, parent=None):
        # parent: a threading.Event, another ChildCancel, or any object with
        # is_set(); None makes this a root.
        self._event = threading.Event()
        self._parent = parent

    def set(self) -> None:
        self._event.set()

    def is_set(self) -> bool:
        if self._event.is_set():
            return True
        parent = self._parent
        return bool(parent is not None and parent.is_set())

    @property
    def parent(self):
        return self._parent


def child_of(parent):
    """A new node under ``parent``, or None when there is no cancellable parent
    to inherit from (headless work with no foreground turn has nothing to link)."""
    return ChildCancel(parent) if parent is not None else None
