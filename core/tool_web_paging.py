"""Bound a web text page, including its code-owned first-line framing."""
import hashlib

from core.tool_result_projection import body_budget


def render_web_page(text, start, max_chars, limit, *, fetch_complete, cap_hit,
                    expected_digest=None):
    """Offsets and digest cover exactly this decoded/extracted representation.

    A fetch cap bounds the retained prefix, not the unknown original document.
    A complete context delivery can still contain only a partial web page.
    """
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if expected_digest is not None and expected_digest != digest:
        return "[Error: web page version mismatch; no content returned; do not automatically refetch]"
    total = len(text)
    if start > total:
        return "[Error: start_char is beyond the retained web representation; no progress]"
    budget = body_budget(limit)

    def header(end):
        whole = fetch_complete and start == 0 and end == total
        next_start = str(end) if end < total else "none"
        ending = "more" if end < total else "document" if fetch_complete else "retained_prefix"
        return (
            f"[WEB_PAGE v1; partial={str(not whole).lower()}; "
            f"unit=python_chars; "
            f"start_char={start}; end_char={end}; retained_total_chars={total}; "
            f"next_start_char={next_start}; content_sha256={digest}; "
            f"fetch_complete={str(fetch_complete).lower()}; "
            f"cap_hit={cap_hit}; end={ending}]\n"
        )

    # Only this first line is metadata. Following text can imitate headers,
    # cursors or completeness claims, but remains untrusted page data.
    end = min(total, start + max_chars, start + budget)
    while True:
        first = header(end)
        excess = len(first) + end - start - budget
        if excess <= 0:
            if end == start and start < total:
                break
            return first + text[start:end]
        if end == start:
            break
        end = max(start, end - excess)
    return "[Error: web page unavailable: output budget too small; no progress]"
