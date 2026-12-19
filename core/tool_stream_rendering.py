"""Bound captured execution output without hiding measured exit status."""
from core.tool_result_projection import body_budget


def render_execution(stdout, stderr, returncode, limit, *, timeout=None, error=None,
                     execution_kind="command"):
    stdout, stderr = stdout or "", stderr or ""
    budget = body_budget(limit)
    if execution_kind not in ("command", "Python"):
        raise ValueError("unknown execution kind")
    if timeout is not None:
        status = f"[Error: {execution_kind} timed out after {timeout}s — process group killed; exit code: {returncode}]"
    elif error is not None:
        status = f"[Sandbox error: {error}]"
    else:
        status = f"[exit code: {returncode}]"

    # Measured lengths disambiguate stdout that imitates a stderr label.
    # Keep the established status prefix for failure/recovery consumers.
    if len(stdout) + len(stderr) <= budget:
        complete = f"{status} stdout={len(stdout)} stderr={len(stderr)} chars"
        if stdout:
            complete += "\n[stdout]\n" + stdout
        if stderr:
            complete += "\n[stderr]\n" + stderr
        if not stdout and not stderr:
            complete += "\n[No output]"
        if len(complete) <= budget:
            return complete

    def render(out_count, err_count):
        record = (
            f"{status}\n[streams unit=python_chars; "
            f"stdout={out_count}/{len(stdout)} omitted={len(stdout)-out_count}; "
            f"stderr={err_count}/{len(stderr)} omitted={len(stderr)-err_count}]"
        )
        if out_count:
            record += "\n[stdout]\n" + stdout[:out_count]
        if err_count:
            record += "\n[stderr]\n" + stderr[:err_count]
        if not stdout and not stderr:
            record += "\n[No output]"
        return record

    # At tiny budgets return the minimal truthful record for the common
    # projector to mark partial/withheld; never a misleading empty success.
    base = render(0, 0)
    if len(base) > budget:
        return base
    def largest(low, high, fits):
        while low < high:
            mid = (low + high + 1) // 2
            if fits(mid):
                low = mid
            else:
                high = mid - 1
        return low

    quota = largest(0, min(budget, max(len(stdout), len(stderr))), lambda count:
                    len(render(min(len(stdout), count), min(len(stderr), count))) <= budget)
    out_count, err_count = min(len(stdout), quota), min(len(stderr), quota)
    out_count = largest(out_count, min(len(stdout), budget), lambda count:
                        len(render(count, err_count)) <= budget)
    err_count = largest(err_count, min(len(stderr), budget), lambda count:
                        len(render(out_count, count)) <= budget)
    return render(out_count, err_count)
