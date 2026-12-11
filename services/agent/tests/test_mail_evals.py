"""The mail eval harness: case files, scoring, and the agent mode's plumbing (fake runner)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from sift_agent.mail import evals
from sift_agent.mail.demo import load_demo_mailbox
from sift_agent.mail.index import MailIndex
from sift_agent.runner.fake import FakeRunner

SAMPLE = Path(__file__).resolve().parents[3] / "evals" / "mail" / "cases.sample.jsonl"


@pytest.fixture
def demo_index(tmp_path: Path) -> MailIndex:
    load_demo_mailbox(tmp_path / "index.db")
    index = MailIndex.open_readonly(tmp_path / "index.db")
    assert index is not None
    return index


def test_case_files_are_validated() -> None:
    good = [
        "# comment",
        "",
        '{"id": "a", "query": "q", "expect": ["demo:demo-01"], "tz": "Asia/Tokyo"}',
    ]
    (case,) = evals.load_cases(good)
    assert case.expect == ("demo:demo-01",) and case.tz == "Asia/Tokyo"
    for bad, message in [
        ('{"id": "a", "query": "q"}', "line 1: not a valid case"),
        ('{"id": "a", "query": "q", "expect": ["demo-01"]}', "account:provider_id"),
        ("not json", "line 1"),
    ]:
        with pytest.raises(ValueError, match=message):
            evals.load_cases([bad])
    with pytest.raises(ValueError, match="duplicate id"):
        evals.load_cases([good[2], good[2]])


def test_the_sample_cases_all_pass_the_keyword_baseline(demo_index: MailIndex) -> None:
    """A regression guard for the index and the ranking: every sample case in the top 5."""
    cases = evals.load_cases_file(SAMPLE)
    assert len(cases) >= 20
    results = evals.run_search_eval(demo_index, cases)
    summary = evals.summarize(results)
    missed = [r.id for r in results if not r.rank or r.rank > 5]
    assert missed == [] and summary["hit_at_5"] == 1.0
    assert summary["hit_at_1"] >= 0.7


def test_missing_expected_emails_are_reported_not_scored(demo_index: MailIndex) -> None:
    cases = evals.load_cases(
        [
            '{"id": "gone", "query": "water heater", "expect": ["gmail:deleted-id"]}',
            '{"id": "ok", "query": "water heater", "expect": ["demo:demo-02"]}',
        ]
    )
    results = evals.run_search_eval(demo_index, cases)
    assert results[0].error == "none of the expected emails is in the index"
    summary = evals.summarize(results)
    assert summary["invalid"] == 1 and summary["scored"] == 1 and summary["hit_at_5"] == 1.0
    report = evals.report(results, cases)
    assert "water heater" not in report  # the report never shows the questions


def test_cited_ids_prefer_the_sources_line() -> None:
    answer = "It was e12 or maybe e40.\n\nSources: e40, e12, e40"
    assert evals.cited_ids(answer) == [40, 12]
    assert evals.cited_ids("See e7 and e3, then e7 again.") == [7, 3]
    assert evals.cited_ids("No sources.") == []


def test_agent_mode_runs_turns_and_records_tool_calls(demo_index: MailIndex) -> None:
    cases = evals.load_cases(['{"id": "skillet", "query": "skillet", "expect": ["demo:demo-17"]}'])
    results = asyncio.run(
        evals.run_agent_eval(
            demo_index,
            cases,
            FakeRunner(words_per_second=100_000),
            model="fake",
            effort="low",
            fake_commands=True,
        )
    )
    (result,) = results
    assert result.error is None and result.tool_calls == 1
    assert result.rank is not None and result.rank <= 2 and result.retrieved is True
    assert "demo:demo-17" in result.returned
    assert evals.summarize(results)["tool_calls_mean"] == 1
