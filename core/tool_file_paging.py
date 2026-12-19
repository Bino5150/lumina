"""Fit file display pages with byte offsets measured after final fitting."""
import codecs

from core.tool_result_projection import body_budget


UNAVAILABLE_PAGE = (
    "[Error: file page unavailable at this body budget; "
    "delivered_bytes=0; no progress.]"
)


def fit_file_page(path, size, start, chunk, limit, *, requested_end=False):
    budget = body_budget(limit)
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    pieces = []
    boundaries = [(0, 0)]
    chars = 0
    for index, byte in enumerate(chunk, 1):
        emitted = decoder.decode(bytes((byte,)), final=False)
        pieces.append(emitted)
        chars += len(emitted)
        if not decoder.getstate()[0]:
            boundaries.append((index, chars))
    # Explicit byte-request ends retain replacement-decoding semantics;
    # internally selected budget cuts only use complete decoder boundaries.
    if start + len(chunk) >= size or requested_end:
        emitted = decoder.decode(b"", final=True)
        pieces.append(emitted)
        chars += len(emitted)
        boundaries.append((len(chunk), chars))
    text = "".join(pieces)

    def render(index):
        count, char_count = boundaries[index]
        next_byte = start + count
        end = "end of file" if next_byte >= size else "more remaining"
        header = (
            f"[file: {path} | {size} bytes total | reading from byte {start}"
            f" | delivered_bytes={count} | next_byte={next_byte} | {end}"
            " | decoding=utf-8,errors=replace]\n"
        )
        return header + text[:char_count]

    if not chunk and start < size:
        return UNAVAILABLE_PAGE
    last = len(boundaries) - 1
    if len(render(last)) <= budget:
        chosen = last
    else:
        # EOF can shorten the last header: it was checked explicitly above.
        low, high = 0, max(0, last - 1)
        while low < high:
            mid = (low + high + 1) // 2
            if len(render(mid)) <= budget:
                low = mid
            else:
                high = mid - 1
        chosen = low
    if len(render(chosen)) > budget or (boundaries[chosen][0] == 0 and start < size):
        return UNAVAILABLE_PAGE
    return render(chosen)
