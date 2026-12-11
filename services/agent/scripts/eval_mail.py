"""Mail search evals: is the right email in the top 5? See evals/mail/README.md.

    uv run python scripts/eval_mail.py                    sample cases, sample mailbox, no LLM
    uv run python scripts/eval_mail.py --index PATH --cases FILE   (FILE may be - for stdin)
    uv run python scripts/eval_mail.py --agent --runner fake       plumbing check, no LLM
    uv run python scripts/eval_mail.py --agent --confirm-quota     real agent turns (quota)
    uv run python scripts/eval_mail.py --meaning --model-dir DIR   search by meaning (local
                                                                   model, no LLM)

Agent mode with the real runner needs CLAUDE_CODE_OAUTH_TOKEN in the environment (the Makefile
reads the dev token from the keychain) and spends one agent turn per case on the subscription.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import tempfile
from pathlib import Path

from sift_agent.mail import evals
from sift_agent.mail.demo import load_demo_mailbox
from sift_agent.mail.index import MailIndex

SAMPLE_CASES = Path(__file__).resolve().parents[3] / "evals" / "mail" / "cases.sample.jsonl"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--cases", default=str(SAMPLE_CASES), help="JSONL file, or - for stdin")
    parser.add_argument("--index", type=Path, help="mail index (default: the sample mailbox)")
    parser.add_argument("--k", type=int, default=evals.DEFAULT_K)
    parser.add_argument("--json", type=Path, help="also write the results here")
    parser.add_argument("--fail-under", type=float, help="exit 1 if hit@k is below this")
    parser.add_argument("--agent", action="store_true", help="run agent turns, not raw search")
    parser.add_argument("--runner", choices=("claude", "fake"), default="claude")
    parser.add_argument("--confirm-quota", action="store_true", help="allow real Claude turns")
    parser.add_argument("--model", default="claude-opus-5-5")
    parser.add_argument("--effort", default="medium")
    parser.add_argument(
        "--meaning", action="store_true", help="search by meaning (about) instead of keywords"
    )
    parser.add_argument(
        "--model-dir", type=Path, help="the embedding model (python -m sift_agent embed-fetch)"
    )
    parser.add_argument(
        "--vectors", type=Path, help="with --meaning: existing vectors (the server's vectors.db)"
    )
    parser.add_argument(
        "--socket", type=Path, help="with --vectors: the embedding service's socket"
    )
    args = parser.parse_args()

    try:
        if args.cases == "-":
            cases = evals.load_cases(sys.stdin)
        else:
            cases = evals.load_cases_file(Path(args.cases))
    except (OSError, ValueError) as exc:
        print(f"eval: cannot read the cases: {exc}", file=sys.stderr)
        return 2
    if not cases:
        print("eval: no cases", file=sys.stderr)
        return 2
    if args.agent and args.runner == "claude" and not args.confirm_quota:
        print(
            f"eval: agent mode runs {len(cases)} real agent turns on your Claude subscription."
            " Add --confirm-quota to go ahead, or use --runner fake.",
            file=sys.stderr,
        )
        return 2

    with tempfile.TemporaryDirectory(prefix="sift-eval-") as scratch:
        if args.index is None:
            index_path = Path(scratch) / "index.db"
            load_demo_mailbox(index_path)
        else:
            index_path = args.index
        index = MailIndex.open_readonly(index_path)
        if index is None:
            print(f"eval: no mail index at {index_path}", file=sys.stderr)
            return 2
        try:
            if args.agent:
                results = asyncio.run(_agent(index, cases, args, Path(scratch)))
            elif args.meaning:
                results = _meaning(index, cases, args, Path(scratch))
            else:
                results = evals.run_search_eval(index, cases, k=args.k)
        finally:
            index.close()

    print(evals.report(results, cases, k=args.k))
    if args.json:
        args.json.write_text(evals.results_json(results, k=args.k))
    hit = evals.summarize(results, k=args.k)[f"hit_at_{args.k}"]
    if args.fail_under is not None and (hit is None or hit < args.fail_under):
        print(f"eval: hit@{args.k} {hit} is below {args.fail_under}", file=sys.stderr)
        return 1
    return 0


def _meaning(
    index: MailIndex, cases: list[evals.EvalCase], args: argparse.Namespace, scratch: Path
) -> list[evals.CaseResult]:
    """Embed the whole index in-process (no service), then rank each question by meaning.
    With --vectors and --socket: the server's own vectors and embedding service."""
    import time

    from sift_agent.semantic.mail_pass import embed_mail
    from sift_agent.semantic.model import OnnxEmbedder
    from sift_agent.semantic.search import MeaningSearch
    from sift_agent.semantic.store import VectorWriter

    if args.vectors is not None:
        from sift_agent.semantic.client import EmbedClient

        if args.socket is None:
            raise SystemExit("eval: --vectors needs --socket")
        existing = MeaningSearch(args.vectors, EmbedClient(args.socket))
        try:
            return evals.run_meaning_eval(index, cases, existing, k=args.k)
        finally:
            existing.close()
    if args.model_dir is None:
        raise SystemExit("eval: --meaning needs --model-dir (python -m sift_agent embed-fetch)")
    embedder = OnnxEmbedder(args.model_dir, threads=os.cpu_count() or 2)
    vectors = scratch / "vectors.db"
    store = VectorWriter.open(vectors, embedder.model_id)
    report = embed_mail(index, store, embedder, deadline=time.monotonic() + 3600)
    store.close()
    if report.pending or report.error:
        raise SystemExit(f"eval: embedding stopped ({report.error or 'out of time'})")
    meaning = MeaningSearch(vectors, embedder)
    try:
        return evals.run_meaning_eval(index, cases, meaning, k=args.k)
    finally:
        meaning.close()


async def _agent(
    index: MailIndex, cases: list[evals.EvalCase], args: argparse.Namespace, scratch: Path
) -> list[evals.CaseResult]:
    if args.runner == "fake":
        from sift_agent.runner.fake import FakeRunner

        return await evals.run_agent_eval(
            index, cases, FakeRunner(words_per_second=100_000), model="fake", effort="low",
            k=args.k, fake_commands=True,
        )  # fmt: skip

    from sift_agent.config import ConfigError, Settings, enforce_claude_auth_env
    from sift_agent.runner.claude import ClaudeRunner

    settings = Settings(
        api_token="eval-only-not-a-real-token-" + "x" * 16,  # type: ignore[arg-type]
        data_dir=scratch / "data",
        runner="claude",
        model=args.model,
        effort=args.effort,
    )
    try:
        enforce_claude_auth_env(settings, os.environ)  # never bill the wrong account
    except ConfigError as exc:
        raise SystemExit(f"eval: {exc}") from None
    settings.workspace_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    settings.claude_config_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    runner = ClaudeRunner(settings)
    version = await runner.self_check()
    print(f"claude CLI {version or '?'}; {len(cases)} turns", file=sys.stderr)
    return await evals.run_agent_eval(
        index, cases, runner, model=args.model, effort=args.effort, k=args.k
    )


if __name__ == "__main__":
    sys.exit(main())
