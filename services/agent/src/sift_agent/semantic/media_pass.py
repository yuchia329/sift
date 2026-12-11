"""The sync job's embedding pass for files (media.db): every appearance of a file (a photo
from the library, an email attachment, a file sent in a chat) gets vectors, newest first.

What is embedded: the title (for a photo, "Photos · its albums"), the file's name, who sent
it or who is in it, its caption, and the body: what Photos knows (place, what it shows, the
kind) and the text read in the file (OCR, a PDF's text, a video's speech), in at most three
parts of about 400 tokens. Text is sanitized when stored: links reduced to domains, and
codes masked except in photos (the owner wants their documents findable). Keyword search
still covers all of it.

A changed appearance (new people named in a photo, an edited photo, a chat imported again)
is written as a new row with a new id, so the pass matches new rows to vanished ones by the
hash of their text first: an unchanged one keeps its vectors (moved to the new id).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from ..logs import log_fields
from .mail_pass import PART_TOKENS, Embeds, PassReport, _take_tokens, digest
from .store import VectorWriter

if TYPE_CHECKING:
    from ..media.index import MediaIndex

logger = logging.getLogger(__name__)

SOURCE = "media"
MAX_PARTS = 3
BATCH_ITEMS = 8  # mostly one part each (a photo with little text)
_READ_AT_ONCE = 500


def media_parts(title: str, line: str, body: str) -> list[str]:
    head = "\n".join(" ".join(p.split()) for p in (title, line) if p.strip())
    lines = [" ".join(row.split()) for row in body.splitlines()]
    rest = "\n".join(row for row in lines if row)
    parts: list[str] = []
    for _ in range(MAX_PARTS):
        piece, rest = _take_tokens(rest, PART_TOKENS)
        if piece or not parts:
            parts.append(f"{head}\n{piece}".strip())
        if not rest:
            break
    return parts


def embed_media(
    index: MediaIndex,
    store: VectorWriter,
    embedder: Embeds,
    *,
    deadline: float,
    clock: Callable[[], float] = time.monotonic,
) -> PassReport:
    report = PassReport()
    started = clock()
    todo: list[tuple[int, int]] = []
    try:
        rows = index.embedding_ids()
        report.total = len(rows)
        known = store.known(SOURCE)
        current = {media_id for media_id, _ in rows}
        gone = {item: entry[1] for item, entry in known.items() if item not in current}
        todo = sorted((r for r in rows if r[0] not in known), key=lambda r: -r[1])

        # Rewritten rows: the same text under a new id keeps its vectors.
        by_digest: dict[str, int] = {}
        for item, item_digest in gone.items():
            by_digest.setdefault(item_digest, item)
        moves: dict[int, int] = {}
        if by_digest:
            for start in range(0, len(todo), _READ_AT_ONCE):
                ids = [media_id for media_id, _ in todo[start : start + _READ_AT_ONCE]]
                for media_id, texts in index.embedding_texts(ids).items():
                    old = by_digest.pop(digest(media_parts(*texts)), None)
                    if old is not None:
                        moves[old] = media_id
        report.unchanged = store.move(SOURCE, moves)
        report.removed = store.remove(SOURCE, [item for item in gone if item not in moves])
        moved = set(moves.values())
        todo = [r for r in todo if r[0] not in moved]

        position = 0
        while position < len(todo) and clock() < deadline:
            batch = todo[position : position + BATCH_ITEMS]
            position += len(batch)
            texts_by_id = index.embedding_texts([media_id for media_id, _ in batch])
            entries: list[tuple[int, int, str, list[str]]] = []
            for media_id, date_ms in batch:
                if media_id not in texts_by_id:
                    continue  # removed meanwhile
                parts = media_parts(*texts_by_id[media_id])
                entries.append((media_id, date_ms, digest(parts), parts))
            if not entries:
                continue
            texts = [text for entry in entries for text in entry[3]]
            vectors = embedder.embed(texts, "document")
            puts, offset = [], 0
            for media_id, date_ms, text_digest, parts in entries:
                puts.append((media_id, date_ms, text_digest, vectors[offset : offset + len(parts)]))
                offset += len(parts)
            report.embedded += store.put(SOURCE, puts)
    except Exception as exc:  # the service is down or busy: the next run continues
        report.error = type(exc).__name__
    report.pending = max(0, len(todo) - report.embedded)
    logger.info(
        "embedding pass",
        extra=log_fields(
            source=SOURCE,
            embedded=report.embedded,
            unchanged=report.unchanged,
            removed=report.removed,
            pending=report.pending,
            total=report.total,
            seconds=round(clock() - started, 1),
            error=report.error,
        ),
    )
    return report
