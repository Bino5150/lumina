"""Qt-free Knowledge UI chunking and save-receipt checks.

Each chunk is a separate transaction. Stop at the first refused/unconfirmed
save, retain earlier confirmed IDs, and never retry or skip text silently.
"""
from dataclasses import dataclass
import re
from typing import Callable


_SAVE_RECEIPT = re.compile(
    r"Knowledge saved to 'Knowledge Base': id=([0-9]+); saved_chars=([0-9]+); "
    r"saved_utf8_bytes=([0-9]+); complete=true\. "
    r"Read with read_knowledge\(entry_id=([0-9]+)\)\."
)


def _confirmed_id(receipt, content: str) -> int | None:
    if not isinstance(receipt, str):
        return None
    match = _SAVE_RECEIPT.fullmatch(receipt)
    if match is None:
        return None
    try:
        entry_id, chars, byte_count, read_id = map(int, match.groups())
        if (0 < entry_id < 2**63 and entry_id == read_id
                and chars == len(content) and byte_count == len(content.encode("utf-8"))):
            return entry_id
    except (ValueError, UnicodeError):
        pass
    return None


@dataclass(frozen=True)
class KnowledgeBatchResult:
    saved_ids: tuple[int, ...]
    total_chunks: int
    failed_chunk: int | None = None
    failure: str | None = None

    @property
    def complete(self) -> bool:
        return self.failed_chunk is None

    @property
    def failed_chunks(self) -> int:
        return int(self.failed_chunk is not None)

    @property
    def unattempted_chunks(self) -> int:
        return self.total_chunks - len(self.saved_ids) - self.failed_chunks

    @property
    def summary(self) -> str:
        ids = ", ".join(map(str, self.saved_ids)) or "none confirmed"
        text = (f"Confirmed saved {len(self.saved_ids)} of {self.total_chunks} chunks; "
                f"failed/unconfirmed: {self.failed_chunks}; unattempted: {self.unattempted_chunks}. "
                f"Saved entry IDs: {ids}.")
        if not self.complete:
            text += (f"\nChunk {self.failed_chunk}: {self.failure}\n"
                     "An unconfirmed chunk may already exist. Earlier confirmed entries remain; "
                     "inspect the saved IDs before retrying to avoid duplicates. No automatic retry.")
        return text


def save_knowledge_batch(category: str, content: str, title: str | None, *,
                         save: Callable[[str, str, str | None], str]) -> KnowledgeBatchResult:
    """Keep existing UI split sizes; confirm every receipt, stop on failure."""
    chunks = [content[i:i+1800] for i in range(0, len(content), 1800)] if len(content) > 2000 else [content]
    saved_ids = []
    for index, chunk in enumerate(chunks, 1):
        part_title = (f"{title} (part {index})" if title else f"chunk {index}") if len(chunks) > 1 else title
        try:
            receipt = save(category, chunk, part_title)
        except Exception as exc:
            # A transport/DB exception does not prove the chunk was not saved.
            failure = f"Save unconfirmed ({type(exc).__name__})."
        else:
            entry_id = _confirmed_id(receipt, chunk)
            if entry_id is not None:
                saved_ids.append(entry_id)
                continue
            failure = (receipt if isinstance(receipt, str) and receipt.startswith("[Tool error:")
                       else "Save returned no verified complete receipt; outcome unconfirmed.")
        return KnowledgeBatchResult(tuple(saved_ids), len(chunks), index, failure)
    return KnowledgeBatchResult(tuple(saved_ids), len(chunks))
