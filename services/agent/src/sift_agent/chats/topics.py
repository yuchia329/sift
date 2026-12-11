"""Which chats are about a topic: list_chats's `about` (search by meaning, no LLM).

Search by meaning scores the stretches of conversation (each embedded with its chat's name
and the owner's note). A chat scores as the mean of its best TOP_STRETCHES stretches (or all
of them, for a chat with fewer), taken from the POOL best overall; one that is not among
those counts at the pool's lowest score. So a chat that keeps coming back to the topic
ranks above a big chat that mentions it once, and a small chat is not held back by its size.

The ranking is a hint for where to look first, never a filter: the agent still searches
every chat when the first ones have nothing.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..semantic.search import MeaningSearch
    from .index import ChatIndex

POOL = 2_000
TOP_STRETCHES = 5


@dataclass(frozen=True, slots=True)
class ChatMatch:
    chat_id: str
    score: float
    best: int  # its closest stretch of conversation


@dataclass(frozen=True, slots=True)
class ChatRanking:
    matches: list[ChatMatch]  # best first
    covered: int  # stretches with vectors
    total: int  # stretches in the index
    complete: bool


def rank_chats(
    index: ChatIndex,
    meaning: MeaningSearch,
    about: str,
    *,
    limit: int = 10,
    only: Collection[str] | None = None,
) -> ChatRanking | None:
    """The chats closest to `about`, best first (with `only`, among those chat ids); None
    when search by meaning cannot answer (no service, no vectors, vectors of another
    model)."""
    total = index.chunk_count()
    result = meaning.rank("chat", about, None, limit=POOL, total=total)
    if result is None or not result.ids or len(result.scores) != len(result.ids):
        return None
    chat_of = index.chats_of(result.ids)
    sizes = index.chunk_counts()
    floor = result.scores[-1]
    found: dict[str, list[tuple[float, int]]] = {}
    for chunk_id, score in zip(result.ids, result.scores, strict=True):
        chat = chat_of.get(chunk_id)
        if chat is not None and (only is None or chat in only):
            found.setdefault(chat, []).append((score, chunk_id))  # best first, as ranked
    matches: list[ChatMatch] = []
    for chat, stretches in found.items():
        k = max(1, min(TOP_STRETCHES, sizes.get(chat, 1)))
        top = [score for score, _ in stretches[:k]]
        top += [floor] * (k - len(top))
        matches.append(ChatMatch(chat, sum(top) / k, stretches[0][1]))
    matches.sort(key=lambda m: -m.score)
    return ChatRanking(
        matches=matches[: max(1, limit)],
        covered=result.covered,
        total=result.total,
        complete=result.complete,
    )
