"""Which-chat evals: does list_chats's about rank the right chat first? No LLM.

    uv run python scripts/eval_chats.py --model-dir DIR [--fail-under 0.9]

Loads the fictional topic chats (sift_agent/chats/topic_demo.py) twice, with and without
the owner's notes, embeds them in-process with the local model, and ranks each case's topic
(evals/chats/cases.meaning.jsonl). Reports hit@1, hit@3 and the expected chat's rank.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

from sift_agent.chats.index import ChatIndex
from sift_agent.chats.topic_demo import load_topic_demo
from sift_agent.chats.topics import rank_chats
from sift_agent.semantic.chat_pass import embed_chats
from sift_agent.semantic.model import OnnxEmbedder
from sift_agent.semantic.search import MeaningSearch
from sift_agent.semantic.store import VectorWriter

CASES = Path(__file__).resolve().parents[3] / "evals" / "chats" / "cases.meaning.jsonl"


def load_cases(path: Path) -> list[dict[str, str]]:
    cases = []
    for line in path.read_text().splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            case = json.loads(line)
            if not {"id", "about", "expect"} <= case.keys():
                raise ValueError(f"case needs id, about and expect: {line[:80]}")
            cases.append(case)
    return cases


def run(
    embedder: OnnxEmbedder, cases: list[dict[str, str]], scratch: Path, *, notes: bool
) -> list[int | None]:
    """The expected chat's rank (1 = first) for each case; None when not ranked at all."""
    label = "notes" if notes else "plain"
    load_topic_demo(scratch / f"{label}.db", notes=notes)
    index = ChatIndex.open(scratch / f"{label}.db")
    store = VectorWriter.open(scratch / f"{label}-vectors.db", embedder.model_id)
    report = embed_chats(index, store, embedder, deadline=time.monotonic() + 600)
    store.close()
    if report.pending or report.error:
        raise SystemExit(f"eval: embedding stopped ({report.error or 'out of time'})")
    meaning = MeaningSearch(scratch / f"{label}-vectors.db", embedder)
    ranks: list[int | None] = []
    try:
        for case in cases:
            ranking = rank_chats(index, meaning, case["about"], limit=20)
            order = [m.chat_id for m in ranking.matches] if ranking else []
            ranks.append(order.index(case["expect"]) + 1 if case["expect"] in order else None)
    finally:
        meaning.close()
        index.close()
    return ranks


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--cases", type=Path, default=CASES)
    parser.add_argument("--fail-under", type=float, help="exit 1 if hit@1 with notes is lower")
    args = parser.parse_args()
    cases = load_cases(args.cases)
    embedder = OnnxEmbedder(args.model_dir, threads=os.cpu_count() or 2)
    with tempfile.TemporaryDirectory(prefix="sift-eval-chats-") as scratch:
        with_notes = run(embedder, cases, Path(scratch), notes=True)
        plain = run(embedder, cases, Path(scratch), notes=False)

    def hit(ranks: list[int | None], k: int) -> float:
        return sum(1 for r in ranks if r is not None and r <= k) / len(ranks)

    print(f"{'case':<16} {'expect':<22} {'notes':>6} {'plain':>6}")
    for case, a, b in zip(cases, with_notes, plain, strict=True):
        print(f"{case['id']:<16} {case['expect']:<22} {a or '-':>6} {b or '-':>6}")
    print(
        f"hit@1: {hit(with_notes, 1):.2f} with notes, {hit(plain, 1):.2f} without;"
        f" hit@3: {hit(with_notes, 3):.2f} with notes, {hit(plain, 3):.2f} without"
        f" ({len(cases)} cases)"
    )
    if args.fail_under is not None and hit(with_notes, 1) < args.fail_under:
        print(f"eval: hit@1 {hit(with_notes, 1):.2f} is below {args.fail_under}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
