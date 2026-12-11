"""Search by meaning for the agent's tools (the web service's side).

The query is embedded by the embedding service; the vectors are read from vectors.db.
Filters (dates, sender, mailbox, chat...) and keywords are applied in SQL first, so the
meaning ranking only orders the emails or stretches of chat the filters allow. One instance
serves the mail and chat tools (sources "mail" and "chat").
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from ..logs import log_fields
from .store import VectorReader

logger = logging.getLogger(__name__)

# Below this share of items with vectors, results say the index is still being built.
COMPLETE_SHARE = 0.98


@dataclass(frozen=True, slots=True)
class MeaningResult:
    ids: list[int]  # best first
    covered: int  # items (emails, stretches of chat) with vectors
    total: int  # items in the index
    keywords_ignored: bool = False  # no email had the keywords: ranked among all instead
    scores: tuple[float, ...] = ()  # cosine similarity of each id, same order

    @property
    def complete(self) -> bool:
        return self.total == 0 or self.covered >= self.total * COMPLETE_SHARE


class QueryEmbedder(Protocol):
    """EmbedClient (the service, in the web service) or OnnxEmbedder (in-process, evals)."""

    model_id: str | None

    def embed(self, texts: list[str], kind: Any = "document") -> Any: ...


class MeaningSearch:
    def __init__(self, vectors_path: Path, embedder: QueryEmbedder) -> None:
        self.reader = VectorReader(vectors_path)
        self.client = embedder

    def available(self, source: str = "mail") -> bool:
        """Cheap: does the source have vectors at all? (The service starts on demand.)"""
        try:
            return self.reader.count(source) > 0
        except Exception:
            logger.warning("vector store unreadable", exc_info=True)
            return False

    def rank(
        self, source: str, about: str, among: list[int] | None, *, limit: int, total: int
    ) -> MeaningResult | None:
        """None when meaning search cannot answer (no service, no vectors, another model)."""
        try:
            vector = self.client.embed([about], "query")[0]
        except Exception as exc:  # the service is down, starting or overloaded
            logger.warning("meaning search unavailable", extra=log_fields(error=type(exc).__name__))
            return None
        if (
            self.reader.model_id
            and self.client.model_id
            and self.reader.model_id != self.client.model_id
        ):
            logger.warning("meaning search: the vectors are from another model")
            return None
        ranked = self.reader.search(source, vector, among=among, limit=limit)
        return MeaningResult(
            ids=[item for item, _ in ranked],
            covered=self.reader.count(source),
            total=total,
            scores=tuple(score for _, score in ranked),
        )

    def close(self) -> None:
        self.reader.close()
