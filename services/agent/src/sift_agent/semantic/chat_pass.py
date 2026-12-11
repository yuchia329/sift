"""The sync job's embedding pass for imported chats (WhatsApp, LINE): each stretch of
conversation (a chat_chunks row) gets vectors, newest first.

An import replaces the whole chat and gives every stretch a new id, so the pass matches new
stretches to old ones by the hash of their text first: an unchanged stretch keeps its
vectors (moved to the new id) and only new or changed ones are embedded. Stretches that no
longer exist lose their vectors.

What is embedded: the chat's name with the owner's note on it, if any, and the "Name: text"
lines (sanitized at import: links reduced to domains, codes masked), in at most three parts
of about 400 tokens. Keyword search still covers the whole stretch.

A note added or changed later changes the text of every stretch of that chat, under the same
ids: the pass remembers each chat's head (name and note) in vectors.db, and when it differs
embeds that chat's stretches again, after new stretches. Their old vectors serve until then.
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
    from ..chats.index import ChatIndex

logger = logging.getLogger(__name__)

SOURCE = "chat"
HEAD_MARK = "chat-head:"  # vectors.db meta: the head each chat's vectors were made with
MAX_PARTS = 3  # a stretch holds up to 2,500 characters: about 2,500 tokens of Chinese
BATCH_ITEMS = 5  # up to 15 texts per request
_READ_AT_ONCE = 500


def chat_parts(title: str, senders: str, body: str) -> list[str]:
    del senders  # the lines already start with the sender's name
    head = " ".join(title.split())
    lines = [" ".join(line.split()) for line in body.splitlines()]
    rest = "\n".join(line for line in lines if line)
    parts: list[str] = []
    for _ in range(MAX_PARTS):
        piece, rest = _take_tokens(rest, PART_TOKENS)
        if piece or not parts:
            parts.append(f"{head}\n{piece}".strip())
        if not rest:
            break
    return parts


def embed_chats(
    index: ChatIndex,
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
        current = {chunk_id for chunk_id, _ in rows}
        gone = {item: entry[1] for item, entry in known.items() if item not in current}
        todo = sorted((r for r in rows if r[0] not in known), key=lambda r: -r[1])

        # Re-imported stretches: same text under a new id keeps its vectors.
        digests: dict[int, str] = {}
        for start in range(0, len(todo), _READ_AT_ONCE):
            ids = [chunk_id for chunk_id, _ in todo[start : start + _READ_AT_ONCE]]
            for chunk_id, texts in index.embedding_texts(ids).items():
                digests[chunk_id] = digest(chat_parts(*texts))
        by_digest: dict[str, int] = {}
        for item, item_digest in gone.items():
            by_digest.setdefault(item_digest, item)
        moves: dict[int, int] = {}
        for chunk_id, _ in todo:
            old = by_digest.pop(digests.get(chunk_id, ""), None)
            if old is not None:
                moves[old] = chunk_id
        report.unchanged = store.move(SOURCE, moves)
        report.removed = store.remove(SOURCE, [item for item in gone if item not in moves])
        moved = set(moves.values())
        todo = [r for r in todo if r[0] in digests and r[0] not in moved]

        refresh, waiting = _changed_heads(index, store, known, dict(rows))
        todo += refresh

        position = 0
        while position < len(todo) and clock() < deadline:
            batch = todo[position : position + BATCH_ITEMS]
            position += len(batch)
            rows_text = index.embedding_texts([chunk_id for chunk_id, _ in batch])
            entries: list[tuple[int, int, str, list[str]]] = []
            for chunk_id, start_ms in batch:
                if chunk_id not in rows_text:
                    continue  # removed meanwhile
                parts = chat_parts(*rows_text[chunk_id])
                entries.append((chunk_id, start_ms, digest(parts), parts))
            if not entries:
                continue
            texts = [text for entry in entries for text in entry[3]]
            vectors = embedder.embed(texts, "document")
            puts, offset = [], 0
            for chunk_id, start_ms, text_digest, parts in entries:
                puts.append(
                    (chunk_id, start_ms, text_digest, vectors[offset : offset + len(parts)])
                )
                offset += len(parts)
            report.embedded += store.put(SOURCE, puts)
        done = {chunk_id for chunk_id, _ in todo[:position]}
        store.set_marks(
            HEAD_MARK,
            {chat: mark for chat, (mark, ids) in waiting.items() if ids <= done},
        )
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


def _changed_heads(
    index: ChatIndex,
    store: VectorWriter,
    known: dict[int, tuple[int, str]],
    starts: dict[int, int],
) -> tuple[list[tuple[int, int]], dict[str, tuple[str, set[int]]]]:
    """Stretches to embed again because their chat's head (name and note) changed, newest
    first, and {chat: (its new head mark, the stretches it waits for)}. Chats whose stretches
    turn out unchanged get their mark at once; marks of chats that are gone are dropped."""
    heads = {chat: digest([head]) for chat, head in index.chat_heads().items()}
    marks = store.marks(HEAD_MARK)
    settled: dict[str, str | None] = {chat: None for chat in marks if chat not in heads}
    changed = [chat for chat, mark in heads.items() if marks.get(chat) != mark]
    refresh: list[tuple[int, int]] = []
    waiting: dict[str, tuple[str, set[int]]] = {}
    for chat in changed:
        ids = [chunk_id for chunk_id in index.chunks_of([chat]) if chunk_id in known]
        stale: set[int] = set()
        for start in range(0, len(ids), _READ_AT_ONCE):
            texts = index.embedding_texts(ids[start : start + _READ_AT_ONCE])
            stale |= {
                chunk_id
                for chunk_id, parts in texts.items()
                if digest(chat_parts(*parts)) != known[chunk_id][1]
            }
        if stale:
            waiting[chat] = (heads[chat], stale)
            refresh += [(chunk_id, starts.get(chunk_id, 0)) for chunk_id in stale]
        else:
            settled[chat] = heads[chat]
    store.set_marks(HEAD_MARK, settled)
    refresh.sort(key=lambda r: -r[1])
    return refresh, waiting
