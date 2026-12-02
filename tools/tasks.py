"""
tools/tasks.py -- tool interface over core/task_queue.py. run_background_subagent
is the /btw pattern: dispatch a task to run in the background, return
immediately with a task_id, let the caller check on it later (or get
surfaced an ephemeral notice next turn -- see agent.py wiring in Part F).
"""
from typing import Callable, Optional

import config
import core.coding_checkpoint as checkpoint_store
from core.cancel_scope import child_of
from core.project_context import ProjectContext
from core.task_queue import submit_task, schedule_task, get_task_result
from tools.subagent import spawn_subagent, resolve_dispatch_project_context


def _depth_refusal(parent_depth: int) -> Optional[str]:
    """Slice A: the subagent depth limit is monotonic across EVERY dispatch
    path. Background and scheduled dispatch used to call spawn_subagent()
    without the dispatcher's depth, so a child of a depth-N agent was built at
    depth 1 -- the limit silently reset. Refused here, before anything is
    enqueued, with the same text spawn_subagent()'s own backstop uses."""
    if parent_depth >= config.MAX_SUBAGENT_DEPTH:
        return f"Max subagent depth ({config.MAX_SUBAGENT_DEPTH}) reached."
    return None


def run_background_subagent(task: str, persona: str = None,
                             backend: str = None, tools_enabled: list = None,
                             project: str = None,
                             worktree_id: str = None,
                             _project_context: Optional[ProjectContext] = None,
                             _worktree_resolver: Optional[
                                 Callable[[str], ProjectContext]
                             ] = None,
                             _parent_depth: int = 0,
                             _cancel_event=None) -> dict:
    """Dispatches a subagent to run in the background. Returns
    {"task_id": str} immediately -- does not block. Same owner=False,
    explicit-tools-only contract as spawn_subagent(), inherited for free
    since this calls it directly rather than building a parallel path.

    project / _project_context (CODING-02B-B): resolved to an immutable
    ProjectContext HERE, synchronously, before submit_task() is ever called
    -- this function's own call is the true dispatch instant for a
    background task, well before the executor actually invokes
    spawn_subagent(). The queued job therefore only ever carries an
    already-resolved ProjectContext (or None), never a name to re-look-up
    later. project omitted (both default None) preserves exactly today's
    no-context behavior for every existing direct caller.

    On an invalid/unknown/unbound project override, fails closed BEFORE any
    task is enqueued: returns {"task_id": None, "error": "<reason>"}, the
    same shape a caller checks either way -- no task_id key ever silently
    means "it dispatched, check back later" when it didn't.

    CODING-07A4 worktree_id follows the same pre-queue rule, but resolves only
    through the caller-bound current-session resolver. The queued call carries
    the resulting immutable synthetic context, never the ID or resolver.

    CODING-08A3: the child's review-target grant is resolved HERE too, at the
    same true pre-queue dispatch instant as resolved_context above, from that
    exact same freshly-verified worktree root -- never re-derived when the
    queued job actually executes (worktree_id/_worktree_resolver are
    deliberately not threaded into the queued spawn_subagent() call below, so
    there is nothing left to re-resolve against by then). See
    tools/subagent.py's spawn_subagent() docstring for why re-deriving from an
    already-verified root is safe.

    Slice A: _parent_depth is the DISPATCHING agent's own subagent depth
    (internal; never in the tool schema). The child is built at depth
    _parent_depth + 1 exactly as on the synchronous path, and a dispatcher
    already at the limit is refused before anything is queued.

    _cancel_event is the cancel signal of the foreground turn that is
    dispatching this task (internal). The task gets its own node under it
    (core.cancel_scope.child_of): a /stop of THAT turn, while this task is
    still running, reaches it. A task dispatched in an earlier, finished turn,
    or with no turn at all (/btw, headless), is linked to nothing and is not
    touched by a later foreground stop. None -> no link."""
    refusal = _depth_refusal(_parent_depth)
    if refusal is not None:
        return {"task_id": None, "error": refusal}
    try:
        resolved_context = resolve_dispatch_project_context(
            project, _project_context, worktree_id, _worktree_resolver,
        )
    except Exception as e:
        return {"task_id": None, "error": str(e)}

    review_target_grant = None
    if worktree_id is not None and resolved_context is not None:
        review_target_grant = checkpoint_store.resolve_target_identity(
            resolved_context.root
        )

    task_id = submit_task(spawn_subagent, task, persona=persona,
                           backend=backend, tools_enabled=tools_enabled,
                           _parent_depth=_parent_depth,
                           _project_context=resolved_context,
                           _review_target_grant=review_target_grant,
                           _cancel_event=child_of(_cancel_event))
    return {"task_id": task_id}


def check_background_task(task_id: str) -> dict:
    """Poll a background or scheduled task's status. Returns
    {"status", "result", "completed_at"} or {"status": "not_found"}."""
    result = get_task_result(task_id)
    if result is None:
        return {"status": "not_found"}
    return result


def schedule_background_subagent(task: str, run_at: float, persona: str = None,
                                  backend: str = None, tools_enabled: list = None,
                                  project: str = None,
                                  worktree_id: str = None,
                                  _project_context: Optional[ProjectContext] = None,
                                  _parent_depth: int = 0) -> dict:
    """Same as run_background_subagent but fires at run_at (unix timestamp)
    instead of immediately -- the scheduled/cron half of the same
    abstraction.

    Slice A: _parent_depth is the SCHEDULING agent's depth, carried exactly as
    in run_background_subagent (the child fires at _parent_depth + 1; a
    scheduler already at the limit is refused up front). A scheduled task takes
    NO cancel link: it is independent of the turn that created it, so a
    foreground /stop never cancels it -- an unfired one is cancelled with
    cancel_task() / the Scheduled Tasks tab, a global stop still drains it. A
    run_at that is not a finite number is refused with a structured error
    instead of being pushed onto the shared heap.

    project / _project_context resolved to an immutable ProjectContext HERE,
    at schedule time, exactly like run_background_subagent() above -- NOT
    re-resolved when run_at arrives. The scheduled heap entry
    (core/task_queue.py) stores this already-resolved value verbatim; the
    scheduler loop never re-derives it, no matter what the parent's active
    Project or binding.json looks like by the time the job actually fires.

    CODING-07A4 deliberately rejects worktree_id before schedule_task(). A
    transient current-session handle cannot safely authorize whatever occupies
    a path after an arbitrary delay, and A4 adds no persistence/adoption."""
    if worktree_id is not None:
        return {
            "task_id": None,
            "error": "scheduled worktree dispatch is unsupported",
        }
    refusal = _depth_refusal(_parent_depth)
    if refusal is not None:
        return {"task_id": None, "error": refusal}
    try:
        resolved_context = resolve_dispatch_project_context(project, _project_context)
    except Exception as e:
        return {"task_id": None, "error": str(e)}

    try:
        task_id = schedule_task(run_at, spawn_subagent, task, persona=persona,
                                 backend=backend, tools_enabled=tools_enabled,
                                 _parent_depth=_parent_depth,
                                 _project_context=resolved_context)
    except ValueError as e:
        return {"task_id": None, "error": str(e)}
    return {"task_id": task_id}


def register_task_tools(registry, agent, worktree_resolver=None):
    """Gated at the call site on config.BACKGROUND_TASKS_ENABLED, not here --
    mirrors every other conditional registration.

    agent: the owning LuminaAgent instance. Needed (not just registry) so the
    run_background_subagent/schedule_background_subagent tool wrappers below
    can record each dispatched task_id onto agent._background_task_ids -- the
    set LuminaAgent.chat() checks at the top of every turn to surface
    completed results as a one-turn ephemeral system-prompt injection (see
    agent.py's chat()). The module-level run_background_subagent/
    schedule_background_subagent functions above stay agent-agnostic (and
    directly unit-testable, see tests/test_tasks.py); only the registered
    tool wrappers here know about the owning agent.

    Slice A: the wrappers read the owning agent's subagent depth and its
    per-turn cancel signal at CALL time. An agent already at
    MAX_SUBAGENT_DEPTH is never given the two dispatch tools (same rule as
    spawn_subagent); check_background_task stays available.
    """
    _dispatch_tools = ("run_background_subagent", "schedule_background_subagent")
    _dispatch_allowed = getattr(agent, "_subagent_depth", 0) < config.MAX_SUBAGENT_DEPTH
    _registry_register = registry.register

    def _register(**kwargs):
        if not _dispatch_allowed and kwargs.get("name") in _dispatch_tools:
            return
        _registry_register(**kwargs)

    def _dispatcher_depth() -> int:
        return getattr(agent, "_subagent_depth", 0)

    def _dispatching_turn_cancel():
        holder = getattr(agent, "turn_cancellation", None)
        return holder.get() if holder is not None else None

    def _tool_run_background_subagent(task, persona=None, backend=None,
                                      tools_enabled=None, project=None,
                                      worktree_id=None):
        snapshot = agent.project_context.snapshot()
        result = run_background_subagent(task, persona=persona, backend=backend,
                                          tools_enabled=tools_enabled, project=project,
                                          worktree_id=worktree_id,
                                          _project_context=snapshot,
                                          _worktree_resolver=worktree_resolver,
                                          _parent_depth=_dispatcher_depth(),
                                          _cancel_event=_dispatching_turn_cancel())
        if result.get("task_id"):
            agent._background_task_ids.add(result["task_id"])
        return result

    def _tool_schedule_background_subagent(task, run_at, persona=None, backend=None,
                                           tools_enabled=None, project=None,
                                           worktree_id=None):
        snapshot = agent.project_context.snapshot()
        result = schedule_background_subagent(task, run_at, persona=persona, backend=backend,
                                               tools_enabled=tools_enabled, project=project,
                                               worktree_id=worktree_id,
                                               _project_context=snapshot,
                                               _parent_depth=_dispatcher_depth())
        if result.get("task_id"):
            agent._background_task_ids.add(result["task_id"])
        return result

    _register(
        name="run_background_subagent",
        fn=_tool_run_background_subagent,
        description="Dispatch a subagent task to run in the background and return immediately "
                     "with a task_id, instead of blocking. Use for tasks you don't need the "
                     "result of right away -- check on it later with check_background_task.",
        parameters={
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "The self-contained task/instruction for the background subagent to carry out."},
                "persona": {"type": "string", "description": "Optional persona name to apply to the subagent."},
                "backend": {"type": "string", "description": "Optional LLM backend name override for the subagent."},
                "tools_enabled": {"type": "array", "items": {"type": "string"},
                                   "description": "Optional explicit list of tool names to grant the subagent. Defaults to none."},
                "project": {"type": "string",
                            "description": "Optional tracked Project name for the child. If omitted, inherits the "
                                            "parent's active Project at dispatch time. Granting a Project does not "
                                            "grant any tool capability by itself."},
                "worktree_id": {"type": "string", "pattern": r"^wt-[0-9a-f]{24}$",
                                "description": "Optional current-session managed worktree ID. "
                                               "Verified before the background task is queued; "
                                               "mutually exclusive with project."},
            },
            "required": ["task"],
        },
    )

    registry.register(
        name="check_background_task",
        fn=check_background_task,
        description="Poll the status of a background or scheduled subagent task by its task_id.",
        parameters={
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "The task_id returned by run_background_subagent or schedule_background_subagent."},
            },
            "required": ["task_id"],
        },
    )

    _register(
        name="schedule_background_subagent",
        fn=_tool_schedule_background_subagent,
        description="Schedule a subagent task to run at a future unix timestamp instead of "
                     "immediately. Returns a task_id right away; the task fires later on its own. "
                     "Managed-worktree dispatch is unsupported for scheduled tasks in v1.",
        parameters={
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "The self-contained task/instruction for the subagent to carry out when it fires."},
                "run_at": {"type": "number", "description": "Unix timestamp (seconds) at which to run the task."},
                "persona": {"type": "string", "description": "Optional persona name to apply to the subagent."},
                "backend": {"type": "string", "description": "Optional LLM backend name override for the subagent."},
                "tools_enabled": {"type": "array", "items": {"type": "string"},
                                   "description": "Optional explicit list of tool names to grant the subagent. Defaults to none."},
                "project": {"type": "string",
                            "description": "Optional tracked Project name for the child. Resolved at schedule time, "
                                            "not when the task fires. If omitted, inherits the parent's active "
                                            "Project as of schedule time. Granting a Project does not grant any "
                                            "tool capability by itself."},
            },
            "required": ["task", "run_at"],
        },
    )
