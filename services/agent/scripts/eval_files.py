"""Files evals: does the agent show the right files? See evals/files/README.md.

    uv run python scripts/eval_files.py                          tools check, no LLM
    uv run python scripts/eval_files.py --agent --runner fake    plumbing check, no LLM
    uv run python scripts/eval_files.py --agent --confirm-quota  real agent turns (quota)

Agent mode with the real runner needs CLAUDE_CODE_OAUTH_TOKEN in the environment (the Makefile
reads the dev token from the keychain) and spends one agent turn per case on the subscription.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path

from sift_agent.media import evals

CASES = Path(__file__).resolve().parents[3] / "evals" / "files" / "cases.jsonl"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--cases", type=Path, default=CASES)
    parser.add_argument("--agent", action="store_true", help="run agent turns")
    parser.add_argument("--runner", choices=("claude", "fake"), default="claude")
    parser.add_argument("--confirm-quota", action="store_true", help="allow real Claude turns")
    parser.add_argument("--model", default="claude-opus-5-5")
    parser.add_argument("--effort", default="medium")
    parser.add_argument("--json", type=Path, help="also write the results here")
    args = parser.parse_args()

    try:
        cases = evals.load_cases_file(args.cases)
    except (OSError, ValueError) as exc:
        print(f"eval: cannot read the cases: {exc}", file=sys.stderr)
        return 2
    if args.agent and args.runner == "claude" and not args.confirm_quota:
        print(
            f"eval: agent mode runs {len(cases)} real agent turns on your Claude subscription."
            " Add --confirm-quota to go ahead, or use --runner fake.",
            file=sys.stderr,
        )
        return 2

    with tempfile.TemporaryDirectory(prefix="sift-eval-files-") as scratch:
        demo = evals.open_demo(Path(scratch) / "media-demo")
        try:
            if not args.agent:
                problems = evals.check_tools(demo)
                for problem in problems:
                    print(f"FAIL {problem}")
                print(
                    f"tools check: {len(demo.key_of)} files, {len(problems)} problems"
                    f" ({len(cases)} cases need these tools)"
                )
                return 1 if problems else 0
            results = asyncio.run(_agent(demo, cases, args, Path(scratch)))
        finally:
            demo.close()

    if args.runner == "fake":
        print("(fake runner: checks the plumbing only; the scores below mean nothing)")
    print(evals.report(results, cases))
    if args.json:
        args.json.write_text(
            json.dumps({"summary": evals.summarize(results), "cases": [asdict(r) for r in results]})
        )
    return 0


async def _agent(
    demo: evals.DemoLibrary, cases: list[evals.FileCase], args: argparse.Namespace, scratch: Path
) -> list[evals.FileResult]:
    if args.runner == "fake":
        from sift_agent.runner.fake import FakeRunner

        return await evals.run_agent_eval(
            demo, cases, FakeRunner(words_per_second=100_000), model="fake", effort="low",
            fake_commands=True,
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
        demo,
        cases,
        runner,
        model=args.model,
        effort=args.effort,
        max_agent_steps=settings.max_agent_steps,
        timeout_s=settings.turn_timeout_s,
    )


if __name__ == "__main__":
    sys.exit(main())
