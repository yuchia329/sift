"""Search-quality evals for the mail tools: does the right email come up in the top 5?

Two modes:

- search (default, no LLM): the question goes straight into the index's full-text search,
  exactly as typed. This is the baseline: cheap, deterministic, run it after every change
  to the index, the sanitizer or the ranking.
- agent (uses Claude quota, opt-in): one real agent turn per case, with the mail tools. The
  answer must cite the expected email among its first five sources. This measures what the
  owner experiences: query rewriting, several searches, reading the emails.

Cases are JSON lines (blank lines and lines starting with # are skipped):

    {"id": "ramen", "query": "that ramen place Sam told me about", "expect": ["demo:demo-13"]}

`expect` lists `account:provider_id` keys, as `mail-search` prints them; finding any one
counts. Optional fields: "tz" (IANA zone the question is asked from), "notes".
"""

from __future__ import annotations

import asyncio
import json
import re
import statistics
import time
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..prompting import ClientContext, build_user_prompt, system_prompt
from ..runner.base import AgentRunner, Phase, RateLimitSnapshot, RunRequest
from .index import MailIndex, MailQuery
from .tools import MailTools, ToolObserver

DEFAULT_K = 5
CITE_INSTRUCTION = (
    "\n\n(Evaluation run: after your answer, add one last line `Sources: e12, e40` listing"
    " the ids of the emails your answer relies on, most relevant first.)"
)
_SOURCES_LINE = re.compile(r"^\W*sources?\W*:(.*)$", re.IGNORECASE | re.MULTILINE)
_EMAIL_ID = re.compile(r"\be(\d+)\b")


@dataclass(frozen=True, slots=True)
class EvalCase:
    id: str
    query: str
    expect: tuple[str, ...]
    tz: str = "UTC"
    notes: str = ""


@dataclass(slots=True)
class CaseResult:
    id: str
    rank: int | None = None  # 1-based position of the first expected email; None: not found
    returned: list[str] = field(default_factory=list)  # keys, in order (top k)
    latency_ms: int = 0
    error: str | None = None
    # agent mode only
    retrieved: bool | None = None  # an expected email appeared in any tool result
    tool_calls: int | None = None
    cost_usd: float | None = None


def load_cases(lines: Iterable[str]) -> list[EvalCase]:
    cases: list[EvalCase] = []
    seen: set[str] = set()
    for number, line in enumerate(lines, start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            raw = json.loads(line)
            case = EvalCase(
                id=str(raw["id"]),
                query=str(raw["query"]),
                expect=tuple(str(key) for key in raw["expect"]),
                tz=str(raw.get("tz") or "UTC"),
                notes=str(raw.get("notes") or ""),
            )
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"line {number}: not a valid case ({type(exc).__name__})") from None
        if not case.expect or any(":" not in key for key in case.expect):
            raise ValueError(f"line {number}: expect must list account:provider_id keys")
        if case.id in seen:
            raise ValueError(f"line {number}: duplicate id {case.id!r}")
        seen.add(case.id)
        cases.append(case)
    return cases


def load_cases_file(path: Path) -> list[EvalCase]:
    with path.open(encoding="utf-8") as handle:
        return load_cases(handle)


def indexed_keys(index: MailIndex) -> set[str]:
    return {
        f"{account}:{provider_id}"
        for account in index.account_names()
        for provider_id in index.provider_ids(account, "")
    }


def _rank(returned: list[str], expect: tuple[str, ...]) -> int | None:
    for position, key in enumerate(returned, start=1):
        if key in expect:
            return position
    return None


def run_search_eval(
    index: MailIndex, cases: list[EvalCase], *, k: int = DEFAULT_K
) -> list[CaseResult]:
    """The no-LLM baseline: the question as typed, straight into full-text search."""
    known = indexed_keys(index)
    results: list[CaseResult] = []
    for case in cases:
        result = CaseResult(id=case.id)
        if not any(key in known for key in case.expect):
            result.error = "none of the expected emails is in the index"
            results.append(result)
            continue
        started = time.perf_counter()
        hits = index.search(MailQuery(text=case.query), limit=k).hits
        result.latency_ms = round((time.perf_counter() - started) * 1000)
        result.returned = [hit.key for hit in hits]
        result.rank = _rank(result.returned, case.expect)
        results.append(result)
    return results


def run_meaning_eval(
    index: MailIndex, cases: list[EvalCase], meaning: Any, *, k: int = DEFAULT_K
) -> list[CaseResult]:
    """Search by meaning (semantic/search.py): the question as typed, as search_email's
    `about`, with no filters. `meaning` is a MeaningSearch over vectors of this index."""
    known = indexed_keys(index)
    total = index.message_count()
    results: list[CaseResult] = []
    for case in cases:
        result = CaseResult(id=case.id)
        if not any(key in known for key in case.expect):
            result.error = "none of the expected emails is in the index"
            results.append(result)
            continue
        started = time.perf_counter()
        ranked = meaning.rank("mail", case.query, None, limit=k * 2, total=total)
        hits = index.hits_by_ids(ranked.ids if ranked else [], k)
        result.latency_ms = round((time.perf_counter() - started) * 1000)
        result.returned = [hit.key for hit in hits]
        result.rank = _rank(result.returned, case.expect)
        if ranked is None:
            result.error = "search by meaning failed"
        results.append(result)
    return results


class _CollectingSink:
    def __init__(self) -> None:
        self.text: list[str] = []

    def on_session(self, session_id: str) -> None:
        pass

    def on_status(self, phase: Phase, detail: str | None = None) -> None:
        pass

    def on_text(self, delta: str) -> None:
        self.text.append(delta)

    def on_rate_limit(self, snapshot: RateLimitSnapshot) -> None:
        pass


def _recorder(calls: list[tuple[str, dict[str, Any], str]]) -> ToolObserver:
    def record(name: str, args: dict[str, Any], text: str) -> None:
        calls.append((name, args, text))

    return record


def cited_ids(answer: str) -> list[int]:
    """Email ids the answer cites: its `Sources:` line, else every e123 in order."""
    sources = _SOURCES_LINE.findall(answer)
    text = sources[-1] if sources else answer
    ids: list[int] = []
    for match in _EMAIL_ID.findall(text):
        if int(match) not in ids:
            ids.append(int(match))
    return ids


async def run_agent_eval(
    index: MailIndex,
    cases: list[EvalCase],
    runner: AgentRunner,
    *,
    model: str,
    effort: str,
    max_agent_steps: int = 8,
    timeout_s: float = 300,
    k: int = DEFAULT_K,
    fake_commands: bool = False,
) -> list[CaseResult]:
    """One agent turn per case. Spends Claude quota with the real runner."""
    known = indexed_keys(index)

    def key_of(mail_id: int) -> str | None:
        stored = index.get(mail_id)
        return stored.hit.key if stored else None

    results: list[CaseResult] = []
    for case in cases:
        result = CaseResult(id=case.id)
        results.append(result)
        if not any(key in known for key in case.expect):
            result.error = "none of the expected emails is in the index"
            continue
        calls: list[tuple[str, dict[str, Any], str]] = []
        tools = MailTools(index, observer=_recorder(calls))
        text = f"!mail {case.query}" if fake_commands else case.query + CITE_INSTRUCTION
        request = RunRequest(
            prompt=build_user_prompt(text, ClientContext(tz=case.tz), datetime.now(UTC)),
            user_text=text,
            system_prompt=system_prompt(tools_section=tools.prompt_section()),
            resume_session_id=None,
            model=model,
            effort=effort,
            max_agent_steps=max_agent_steps,
            timeout_s=timeout_s,
            client_tz=case.tz,
            toolkit=tools,
        )
        sink = _CollectingSink()
        started = time.perf_counter()
        outcome = await runner.run(request, sink, asyncio.Event())
        result.latency_ms = round((time.perf_counter() - started) * 1000)
        result.cost_usd = outcome.cost_usd
        result.tool_calls = len(calls)
        if outcome.status != "completed":
            result.error = str(outcome.error.code) if outcome.error else outcome.status
        answer = outcome.text or "".join(sink.text)
        returned = [key_of(mail_id) for mail_id in cited_ids(answer)[:k]]
        result.returned = [key for key in returned if key]
        result.rank = _rank(result.returned, case.expect)
        seen = {key_of(int(m)) for _, _, out in calls for m in _EMAIL_ID.findall(out)}
        result.retrieved = any(key in seen for key in case.expect)
    return results


def summarize(results: list[CaseResult], *, k: int = DEFAULT_K) -> dict[str, Any]:
    scored = [r for r in results if r.error != "none of the expected emails is in the index"]
    n = len(scored)
    latencies = [r.latency_ms for r in scored]
    summary: dict[str, Any] = {
        "cases": len(results),
        "scored": n,
        "invalid": len(results) - n,
        "hit_at_1": _ratio(sum(1 for r in scored if r.rank == 1), n),
        f"hit_at_{k}": _ratio(sum(1 for r in scored if r.rank is not None and r.rank <= k), n),
        "mrr": round(sum(1 / r.rank for r in scored if r.rank) / n, 3) if n else None,
        "latency_ms_median": round(statistics.median(latencies)) if latencies else None,
        "errors": sum(1 for r in scored if r.error),
    }
    if any(r.tool_calls is not None for r in scored):
        summary["retrieved"] = _ratio(sum(1 for r in scored if r.retrieved), n)
        summary["tool_calls_mean"] = (
            round(statistics.mean(r.tool_calls or 0 for r in scored), 1) if n else None
        )
        costs = [r.cost_usd for r in scored if r.cost_usd is not None]
        summary["cost_usd_estimate"] = round(sum(costs), 4) if costs else None
    return summary


def _ratio(count: int, total: int) -> float | None:
    return round(count / total, 3) if total else None


def report(results: list[CaseResult], cases: list[EvalCase], *, k: int = DEFAULT_K) -> str:
    """A plain-text table. Shows case ids and ranks only, never the queries."""
    by_id = {case.id: case for case in cases}
    lines = [f"{'case':<28} {'rank':>4}  {'ms':>6}  note"]
    for result in results:
        rank = str(result.rank) if result.rank else "-"
        note = result.error or ("" if result.rank and result.rank <= k else "missed")
        if result.tool_calls is not None:
            note = f"{note} tools={result.tool_calls}".strip()
        lines.append(f"{result.id[:28]:<28} {rank:>4}  {result.latency_ms:>6}  {note}")
        if by_id.get(result.id) is None:
            lines[-1] += " (unknown case)"
    summary = summarize(results, k=k)
    lines.append("")
    lines.append(json.dumps(summary))
    return "\n".join(lines)


def results_json(results: list[CaseResult], *, k: int = DEFAULT_K) -> str:
    return json.dumps(
        {"summary": summarize(results, k=k), "results": [asdict(r) for r in results]}, indent=2
    )
