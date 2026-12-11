"""
core/task_queue.py — background job queue. Two trigger modes on one job
abstraction: immediate dispatch (background tasks -- user present, agent
doesn't want to block) and scheduled dispatch (run_at timestamp, fires with
nobody watching). Pure infra, no Lumina-specific logic -- tools/tasks.py is
the Lumina-facing layer on top of this.

Module-level state + module-level functions, same pattern as core/headless.py,
not a class-based singleton -- keeps this trivially monkeypatchable in tests
and matches the one-shared-resource philosophy already established there.
"""
import heapq
import math
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from core import dispatch_ledger
from core import emergency_stop
from core import suspension_runtime
from core import wire_assignment_runtime as wire_assignment

MAX_CONCURRENT_TASKS = 2
RESULT_TTL_SECONDS = 30 * 60       # matches core/headless.py's IDLE_TIMEOUT_SECONDS convention
SCHEDULER_POLL_SECONDS = 5
_FAULT_TEXT_LIMIT = 500            # bound on a wrapper-fault description kept in a result

_executor = ThreadPoolExecutor(max_workers=MAX_CONCURRENT_TASKS)
_results: dict = {}                # task_id -> {"status", "result", "completed_at"[, "reason"]}
_results_lock = threading.Lock()
# heap of (run_at, task_id, task_epoch, token, fn, args, kwargs, attribution).
# Indexes 0-6 are load-bearing for existing callers; the Pulse attribution
# captured at schedule time rides at the END so they never shift.
_scheduled: list = []
_scheduled_lock = threading.Lock()
_scheduler_thread = None
_scheduler_thread_lock = threading.Lock()  # guards _scheduler_thread creation only
_scheduler_wake = threading.Event()        # lets schedule_task() interrupt a long idle sleep


def _notify(task_id, entry, *, token=None):
    return wire_assignment.observe_work('task', task_id, entry['status'], entry, token=token)


def _publish(task_id, entry, *, token=None):
    # Creation must reserve its Wire identity before replacing a global
    # queue result. A duplicate id cannot overwrite/cancel another live job.
    if token is not None:
        if not _notify(task_id, entry, token=token):
            return False
    with _results_lock:
        _results[task_id] = entry
    return True if token is not None else _notify(task_id, entry)


def _cancelled(task_id: str, reason: str = None) -> None:
    entry = {"status": "cancelled", "result": None, "completed_at": time.time()}
    if reason:
        entry["reason"] = reason
    _publish(task_id, entry)


def _cancelled_submission(task_id: str, reason: str = None) -> None:
    """Record refused NEW work without changing an existing child's result."""
    entry = {'status': 'cancelled', 'result': None, 'completed_at': time.time()}
    if reason:
        entry['reason'] = reason
    def publish():
        with _results_lock:
            _results[task_id] = entry
    wire_assignment.publish_unregistered_refusal('task', task_id, publish)


def _capture_lineage(task_id: str):
    """AGENT-RUNAWAY-SUSPEND-01 -- background and scheduled work carries the
    execution token of the turn that created it, captured HERE (beside the
    E-stop epoch), never re-minted at fire time. Work created with no
    lineage, or in a suspended/stale scope, never runs. Returns the token,
    or None after recording the task as cancelled."""
    token = suspension_runtime.inherited()
    try:
        suspension_runtime.verify(suspension_runtime.resolve(token))
    except suspension_runtime.SuspensionRefused as refused:
        _cancelled_submission(task_id, f"suspension:{refused.refusal}")
        return None
    return token


def _classify_outcome(result):
    """Map what fn() RETURNED onto (status, result, reason).

    fn() returning is not the same as fn() succeeding: spawn_subagent() never
    raises -- it returns {"success": False, ...} for a failed or stopped child.
    Recording that as "success" is how a failed child became "completed work".
    A dict that says success is False is therefore "error", or "cancelled" when
    the child reports it was stopped (outcome == "cancelled"; its partial
    result is deliberately not kept, same as every other cancelled entry). Any
    other return value is a success exactly as before."""
    if isinstance(result, dict) and result.get("success") is False:
        if result.get("outcome") == "cancelled":
            return "cancelled", None, "stopped"
        return "error", result, None
    return "success", result, None


def _settle_fault(task_id: str, exc: BaseException) -> None:
    """A fault in the dispatch WRAPPER (anything raised outside fn()'s own
    try/except) must still end in a terminal, truthful entry. Left alone the
    worker dies silently -- nothing reads the Future -- and the task sits at
    "running" forever: counted as active, never reaped (no completed_at), shown
    as running in the status bar. Only a task still "running" (or missing) is
    touched; a terminal entry already written is never overwritten."""
    text = f"{type(exc).__name__}: {exc}"[:_FAULT_TEXT_LIMIT]
    entry = {
        "status": "error",
        "result": {"error": f"task execution failed: {text}"},
        "completed_at": time.time(),
        "reason": "wrapper_fault",
    }
    with _results_lock:
        current = _results.get(task_id)
        if current is not None and current.get("status") != "running":
            return
        _results[task_id] = entry
    _notify(task_id, entry)
    print(f"[TASK-QUEUE] task {task_id[:8]} wrapper fault: {type(exc).__name__}", flush=True)


def _dispatch_with_epoch(task_id: str, task_epoch: int, fn, args, kwargs, token=None,
                         attribution=None):
    """Shared executor-dispatch core for submit_task() (epoch captured
    fresh at call time) and the scheduler (epoch captured back at
    schedule_task() time, retained verbatim even across a later E-stop +
    local re-arm -- see core/emergency_stop.py's execution_scope()).

    Runs fn() inside an emergency execution_scope pinned to task_epoch:
      - if task_epoch is already stale/latched when this actually reaches
        the executor, execution_scope() rejects immediately and fn() is
        never called -- result recorded as "cancelled";
      - if a latch happens WHILE fn() is running, execution_scope()'s lease
        keeps re-arm blocked for the duration, but doesn't interrupt fn();
        once fn() returns, if the process epoch has since moved on from
        task_epoch, the real result is discarded and the task is still
        recorded as "cancelled" rather than "success"/"error" -- a
        pre-stop background result must never be reinjected as if it
        completed cleanly after re-arm.

    ``attribution`` is the Pulse mission attribution captured where the work was
    created (SUBAGENT-AND-SCHEDULED-EXECUTION-RESTORATION-01 Slice A). It is
    re-entered around fn() so a child turn on this worker thread inherits its
    parent's mission rather than receiving a private budget.

    Whatever happens, the task ends in a terminal entry: see _settle_fault().
    """
    def _body():
        # AGENT-RUNAWAY-SUSPEND-01 -- re-admitted with the token captured at
        # submit/schedule time: a scope suspended (or a token made stale)
        # since then means fn() never runs.
        try:
            suspension_runtime.verify(suspension_runtime.resolve(token))
        except suspension_runtime.SuspensionRefused as refused:
            _cancelled(task_id, f"suspension:{refused.refusal}")
            return
        reason = None
        try:
            with emergency_stop.execution_scope(
                kind="background_task", label=task_id, expected_epoch=task_epoch,
            ), suspension_runtime.carrying(token), \
                    dispatch_ledger.carrying_attribution(attribution):
                try:
                    status, result, reason = _classify_outcome(fn(*args, **kwargs))
                except Exception as e:
                    result = {"error": str(e)}
                    status = "error"
        except emergency_stop.EmergencyStopError:
            _cancelled(task_id)
            return

        if emergency_stop.current_epoch() != task_epoch:
            status, result, reason = "cancelled", None, None
        else:
            # A result that finished after its scope was suspended is never
            # reinjected as if it completed cleanly (R2 D11).
            try:
                suspension_runtime.verify(token)
            except suspension_runtime.SuspensionRefused as refused:
                status, result, reason = "cancelled", None, f"suspension:{refused.refusal}"

        entry = {"status": status, "result": result, "completed_at": time.time()}
        if reason:
            entry["reason"] = reason
        _publish(task_id, entry)

    def _run():
        try:
            _body()
        except BaseException as exc:      # noqa: BLE001 -- settle first, then let it propagate
            _settle_fault(task_id, exc)
            if not isinstance(exc, Exception):
                raise

    try:
        _executor.submit(_run)
    except Exception as exc:              # e.g. executor already shut down at interpreter exit
        _settle_fault(task_id, exc)


def submit_task(fn, *args, task_id: str = None, **kwargs) -> str:
    """Immediate dispatch -- the background-task pattern. Returns task_id
    right away; fn runs on the shared executor. A duplicate live Wire work
    identity is refused before replacing any existing result or dispatch."""
    task_id = task_id or str(uuid.uuid4())
    try:
        task_epoch = emergency_stop.capture_epoch_for_new_work()
    except emergency_stop.EmergencyStopError:
        # Latched, or this call itself came from an already-stale execution
        # -- never run fn(), but still hand back a real task_id so callers
        # don't need a separate "was it even accepted" code path.
        _cancelled_submission(task_id)
        return task_id
    token = _capture_lineage(task_id)
    if token is None:
        return task_id
    # Pulse mission of the work that is creating this one, captured on the
    # CALLER's thread: the executor worker does not inherit it.
    attribution = dispatch_ledger.current_attribution()

    if not _publish(task_id, {"status": "running", "result": None, "completed_at": None}, token=token):
        _cancelled(task_id, 'wire:receipt_unavailable')
        return task_id
    _dispatch_with_epoch(task_id, task_epoch, fn, args, kwargs, token, attribution)
    return task_id


def _validated_run_at(run_at) -> float:
    """run_at is model-supplied. A string, None or NaN would be pushed onto the
    heap and then fail comparison against every later entry, breaking the heap
    invariant and killing the scheduler thread for ALL scheduled work. Refuse
    it here, before any state is touched. (A time in the past is valid: it
    fires immediately.)"""
    if isinstance(run_at, bool) or not isinstance(run_at, (int, float)) or not math.isfinite(run_at):
        raise ValueError("run_at must be a finite unix timestamp in seconds")
    return float(run_at)


def schedule_task(run_at: float, fn, *args, task_id: str = None, **kwargs) -> str:
    """Scheduled dispatch -- fires at run_at (unix timestamp) with nobody
    watching. Returns task_id immediately; actual dispatch happens later via
    the scheduler loop, which retains the epoch captured here rather than
    ever recapturing a fresh one at fire time. Raises ValueError, touching
    nothing, if run_at is not a finite number."""
    run_at = _validated_run_at(run_at)
    task_id = task_id or str(uuid.uuid4())
    try:
        task_epoch = emergency_stop.capture_epoch_for_new_work()
    except emergency_stop.EmergencyStopError:
        _cancelled_submission(task_id)
        return task_id
    token = _capture_lineage(task_id)
    if token is None:
        return task_id
    attribution = dispatch_ledger.current_attribution()

    # Save assignment custody before making an immediately-due job runnable.
    if not _publish(task_id, {"status": "scheduled", "result": None, "completed_at": None}, token=token):
        _cancelled(task_id, 'wire:receipt_unavailable')
        return task_id
    with _scheduled_lock:
        heapq.heappush(_scheduled, (run_at, task_id, task_epoch, token, fn, args, kwargs, attribution))
    _ensure_scheduler_running()
    # The scheduler is a persistent, module-level singleton thread (same
    # pattern as core/headless.py) -- it can already be mid-sleep, computed
    # from a heap state that didn't include this item, when this call lands.
    # Without waking it explicitly, a task scheduled well before the current
    # sleep's deadline wouldn't be noticed until that sleep expires.
    _scheduler_wake.set()
    return task_id


def get_task_result(task_id: str):
    """Returns {"status", "result", "completed_at"} or None if unknown/expired.
    status is one of: "scheduled", "running", "success", "error", "cancelled"."""
    with _results_lock:
        entry = _results.get(task_id)
        if entry is None:
            return None
        if entry["completed_at"] and time.time() - entry["completed_at"] > RESULT_TTL_SECONDS:
            del _results[task_id]
            return None
        return dict(entry)


def list_active_tasks() -> list:
    """task_ids currently running or scheduled (not yet fired)."""
    with _results_lock:
        return [tid for tid, e in _results.items() if e["status"] in ("running", "scheduled")]


def list_all_tasks() -> list:
    """task_ids in any status still tracked -- scheduled, running, or a
    completed success/error result not yet past RESULT_TTL_SECONDS. Used
    by the Scheduled Tasks UI tab (S51 Part C) to show a full recent-tasks
    view, not just what's still active like list_active_tasks() above."""
    with _results_lock:
        return list(_results.keys())


def cancel_task(task_id: str) -> bool:
    """Cancel a task that hasn't started running yet -- i.e. still sitting
    in the scheduled heap, never dispatched to the executor. Returns True if
    cancelled, False if task_id isn't in the scheduled heap (already
    running, already completed, or never existed). Once dispatched to
    ThreadPoolExecutor there's no way to interrupt a thread already
    executing arbitrary work -- deliberately no "cancel a running task"
    path, only "not yet started" as scoped."""
    with _scheduled_lock:
        for i, item in enumerate(_scheduled):
            if item[1] == task_id:
                del _scheduled[i]
                heapq.heapify(_scheduled)
                break
        else:
            return False
    _cancelled(task_id)
    return True


def cancel_all_scheduled() -> list[str]:
    """Eagerly cancel every still-heap-resident scheduled job -- the OH SHIT
    path's operator-visible cleanup (3A.2 Part B). Atomically drains the
    whole heap under _scheduled_lock, then marks each drained id
    "cancelled" under _results_lock -- same lock-then-release ordering
    schedule_task()/cancel_task() already use, never the reverse and never
    nested. A job the scheduler already popped before this call landed
    (mid-dispatch race) simply isn't in the heap anymore by the time this
    reads it, so it's silently NOT touched here -- Patch 3A.1's epoch
    enforcement (via _dispatch_with_epoch()) remains the real backstop for
    that race, not this function. Running executor jobs are untouched;
    this only clears what's still waiting in the schedule."""
    with _scheduled_lock:
        drained = list(_scheduled)
        _scheduled.clear()

    cancelled_ids = [item[1] for item in drained]
    now = time.time()
    with _results_lock:
        for task_id in cancelled_ids:
            _results[task_id] = {"status": "cancelled", "result": None, "completed_at": now}

    for task_id in cancelled_ids:
        _notify(task_id, {"status": "cancelled", "result": None, "completed_at": now})
    _scheduler_wake.set()
    return cancelled_ids


def _ensure_scheduler_running():
    global _scheduler_thread
    with _scheduler_thread_lock:
        if _scheduler_thread is None or not _scheduler_thread.is_alive():
            _scheduler_thread = threading.Thread(target=_scheduler_loop, daemon=True)
            _scheduler_thread.start()


def _scheduler_loop():
    """Polls the scheduled-task heap, dispatching anything due via
    submit_task(). Waits until the next scheduled item's run_at or
    SCHEDULER_POLL_SECONDS, whichever is sooner -- a fixed sleep(POLL) every
    iteration would mean a task scheduled 1 second out could wait up to a
    full poll interval to actually fire, regardless of how soon it's due.

    Waits on _scheduler_wake rather than time.sleep() so schedule_task() can
    interrupt an in-progress wait. This is a persistent, module-level
    singleton thread (same pattern as core/headless.py) -- once it's asleep,
    computed from whatever the heap looked like at that moment, a plain
    sleep() would have no way to notice a newly scheduled near-term item
    until that sleep's fixed duration ran out regardless of how soon the new
    item is actually due.

    Daemon thread -- dies with the process, no explicit shutdown path needed.

    One bad entry must not stop the scheduler for every other task: each due
    item is dispatched under its own guard (a failure settles THAT task as an
    error), and an unexpected fault in a whole pass is logged and retried on
    the next poll rather than ending the thread."""
    while True:
        try:
            wait_for = _scheduler_pass()
        except Exception as exc:
            print(f"[TASK-QUEUE] scheduler pass failed: {type(exc).__name__}", flush=True)
            wait_for = SCHEDULER_POLL_SECONDS
        _scheduler_wake.wait(timeout=wait_for)
        _scheduler_wake.clear()


def _scheduler_pass() -> float:
    """One scheduler iteration: dispatch whatever is due, return how long to wait."""
    now = time.time()
    due = []
    with _scheduled_lock:
        while _scheduled and _scheduled[0][0] <= now:
            due.append(heapq.heappop(_scheduled))
        next_run_at = _scheduled[0][0] if _scheduled else None
    for item in due:
        # Everything about one entry -- including unpacking it -- is inside ITS
        # guard: an entry popped off the heap is never left unsettled, and one
        # malformed entry can never cost the entries popped after it their turn.
        # (Only schedule_task() pushes today, so a malformed one is latent; this
        # makes "no popped task is stranded" unconditional rather than incidental.)
        task_id = item[1] if isinstance(item, (tuple, list)) and len(item) > 1 else None
        try:
            run_at, task_id, task_epoch, token, fn, args, kwargs, attribution = item
            # Deliberately NOT submit_task() -- that would call
            # capture_epoch_for_new_work() again and stamp the job with
            # whatever epoch is current *now*, defeating the whole point of
            # a scheduled job becoming permanently non-executable once its
            # original epoch goes stale. Retain the epoch captured back at
            # schedule_task() time instead.
            if not _publish(task_id, {"status": "running", "result": None, "completed_at": None}):
                _cancelled(task_id, 'wire:receipt_unavailable')
                continue
            _dispatch_with_epoch(task_id, task_epoch, fn, args, kwargs, token, attribution)
        except Exception as exc:
            if isinstance(task_id, str):
                _settle_fault(task_id, exc)
            else:
                print(f"[TASK-QUEUE] dropped an unreadable scheduled entry: {type(exc).__name__}", flush=True)
    if next_run_at is not None:
        return max(0.05, min(SCHEDULER_POLL_SECONDS, next_run_at - time.time()))
    return SCHEDULER_POLL_SECONDS
