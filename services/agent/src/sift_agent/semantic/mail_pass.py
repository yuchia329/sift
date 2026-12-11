"""The sync job's embedding pass for email: new and changed emails get vectors, deleted ones
lose them. Personal email first, newest first; promotions last. A large backlog is spread
over several runs (the pass stops at its deadline and continues next time).

What is embedded: the subject, the sender's name and the start of the body (already
sanitized by the index: links reduced to domains, codes masked), in at most two parts of
about 400 tokens. Promotions get one part. Keyword search still covers the whole body.
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from ..logs import log_fields
from .store import VectorWriter

if TYPE_CHECKING:
    import numpy as np

    from ..mail.index import MailIndex

logger = logging.getLogger(__name__)

SOURCE = "mail"
PART_TOKENS = 400  # of the model's 512: room for the subject and sender
MAX_PARTS = 2
BATCH_TEXTS = 16


class Embeds(Protocol):
    def embed(self, texts: list[str], kind: str = "document") -> np.ndarray: ...


@dataclass(slots=True)
class PassReport:
    embedded: int = 0
    unchanged: int = 0
    removed: int = 0
    pending: int = 0
    total: int = 0
    error: str | None = None


def mail_parts(subject: str, sender: str, body: str, *, promotion: bool) -> list[str]:
    head = "\n".join(p for p in (subject.strip(), sender.strip()) if p)
    body = " ".join(body.split())
    parts: list[str] = []
    rest = body
    for _ in range(1 if promotion else MAX_PARTS):
        piece, rest = _take_tokens(rest, PART_TOKENS)
        if piece or not parts:
            parts.append(f"{head}\n{piece}".strip())
        if not rest:
            break
    return parts


def _take_tokens(text: str, budget: int) -> tuple[str, str]:
    """Cut `text` after about `budget` model tokens: a Chinese or Japanese character is
    about one token, other text about four characters per token."""
    used = 0.0
    for i, char in enumerate(text):
        used += 1.0 if _wide(char) else 0.25
        if used >= budget:
            cut = text.rfind(" ", max(0, i - 40), i + 1)
            cut = i + 1 if cut <= 0 else cut
            return text[:cut].strip(), text[cut:].strip()
    return text, ""


def _wide(char: str) -> bool:
    code = ord(char)
    return (
        0x3040 <= code <= 0x30FF  # kana
        or 0x3400 <= code <= 0x9FFF  # CJK ideographs
        or 0xAC00 <= code <= 0xD7AF  # Hangul
        or 0xF900 <= code <= 0xFAFF
    )


def digest(parts: list[str]) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:32]


def embed_mail(
    index: MailIndex,
    store: VectorWriter,
    embedder: Embeds,
    *,
    deadline: float,
    clock: Callable[[], float] = time.monotonic,
) -> PassReport:
    report = PassReport()
    stamps = index.embedding_stamps()
    report.total = len(stamps)
    known = store.known(SOURCE)
    current = {mail_id for mail_id, *_ in stamps}
    report.removed = store.remove(SOURCE, [i for i in known if i not in current])
    todo = [s for s in stamps if known.get(s[0], (None,))[0] != s[1]]
    # Personal and other non-promotion email first, newest first.
    todo.sort(key=lambda s: (s[2], -s[3]))
    started = clock()
    position = 0
    try:
        while position < len(todo) and clock() < deadline:
            batch = todo[position : position + BATCH_TEXTS // MAX_PARTS]
            position += len(batch)
            texts: list[str] = []
            owners: list[int] = []
            rows = index.embedding_texts([mail_id for mail_id, *_ in batch])
            entries: list[tuple[int, int, str, list[str]]] = []
            restamp: dict[int, int] = {}
            for mail_id, stamp, _, _ in batch:
                if mail_id not in rows:
                    continue  # deleted meanwhile
                subject, sender, body, promotion = rows[mail_id]
                parts = mail_parts(subject, sender, body, promotion=promotion)
                text_digest = digest(parts)
                if known.get(mail_id, (None, None))[1] == text_digest:
                    restamp[mail_id] = stamp  # re-indexed, same text: no new vectors
                    continue
                entries.append((mail_id, stamp, text_digest, parts))
            store.restamp(SOURCE, restamp)
            report.unchanged += len(restamp)
            for entry in entries:
                texts.extend(entry[3])
                owners.append(len(entry[3]))
            if not texts:
                continue
            vectors = embedder.embed(texts, "document")
            puts, offset = [], 0
            for (mail_id, stamp, text_digest, _), n in zip(entries, owners, strict=True):
                puts.append((mail_id, stamp, text_digest, vectors[offset : offset + n]))
                offset += n
            report.embedded += store.put(SOURCE, puts)
    except Exception as exc:  # the service is down or busy: the next run continues
        report.error = type(exc).__name__
    report.pending = max(0, len(todo) - report.embedded - report.unchanged)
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
