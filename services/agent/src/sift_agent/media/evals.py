"""Files evals: does the agent show the right files? See evals/files/README.md.

The cases ask for files a conversation settled on (media/demo.py: a choir chat where the
group posts sheet music, revises it, and picks a version), and for photos of a fictional
photo library (media/photo_demo.py: a trip, a person, receipts, a licence, a birthday
video). A case passes when the files the agent passed to show_media are exactly the expected
ones, in any order.

Two modes:
- tools (no LLM): checks that the tools make a right answer possible. read_chat must mark
  every photo with its own file id, view_media must return a large image of each, and
  show_media must report each file with its key; for the photo library, the filters (place,
  people, kind) and keywords must find the right photos, a video's key frames must open, and
  text read in a photo must be kept as read.
- agent: one agent turn per case with the chat and media tools. With the real runner this
  spends one turn of the owner's subscription per case.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..chats.index import ChatIndex, ChatQuery
from ..chats.tools import ChatTools
from ..prompting import ClientContext, build_user_prompt, system_prompt
from ..runner.base import AgentRunner, Phase, RateLimitSnapshot, RunRequest
from ..toolkit import TurnToolkit
from .demo import CHAT_ID, demo_files, load_demo_media
from .index import MediaIndex
from .library import MediaLibrary
from .photo_demo import demo_photos, load_demo_photos
from .tools import MAX_SHOWN, MediaTools

_KEY = re.compile(r"^[a-z0-9-]{1,80}$")
_FILE_ID = re.compile(r"\bm(\d+)\b")


@dataclass(frozen=True, slots=True)
class FileCase:
    id: str
    query: str
    expect: tuple[str, ...]  # demo keys a right answer shows (media/demo.py)
    avoid: tuple[str, ...] = ()  # keys that must not be shown (older or rejected versions)
    tz: str = "America/Los_Angeles"


@dataclass(slots=True)
class FileResult:
    id: str
    shown: list[str] = field(default_factory=list)  # demo keys, in the order shown
    exact: bool = False
    precision: float | None = None
    recall: float | None = None
    shown_avoided: list[str] = field(default_factory=list)
    error: str | None = None
    latency_ms: int | None = None
    cost_usd: float | None = None
    num_turns: int | None = None


def load_cases(lines: Iterable[str]) -> list[FileCase]:
    known = {f.key for f in demo_files()} | {p.key for p in demo_photos()}
    cases: list[FileCase] = []
    for number, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"line {number}: not JSON ({exc.msg})") from None
        expect = tuple(data.get("expect") or ())
        avoid = tuple(data.get("avoid") or ())
        unknown = [k for k in (*expect, *avoid) if not _KEY.match(k) or k not in known]
        if not data.get("id") or not data.get("query") or not expect or unknown:
            problem = f"unknown keys {unknown}" if unknown else "needs id, query and expect"
            raise ValueError(f"line {number}: {problem}")
        cases.append(
            FileCase(
                id=str(data["id"]),
                query=str(data["query"]),
                expect=expect,
                avoid=avoid,
                tz=str(data.get("tz") or "America/Los_Angeles"),
            )
        )
    return cases


def load_cases_file(path: Path) -> list[FileCase]:
    with path.open(encoding="utf-8") as handle:
        return load_cases(handle)


@dataclass(slots=True)
class DemoLibrary:
    """The demo chat and its files in a scratch directory, opened as the web service would."""

    chats: ChatIndex
    media: MediaIndex
    chat_tools: ChatTools
    media_tools: MediaTools
    key_of: dict[int, str]  # media id -> demo key

    def close(self) -> None:
        self.chats.close()
        self.media.close()


def open_demo(scratch: Path) -> DemoLibrary:
    chat_path, media_path = scratch / "chats.db", scratch / "media.db"
    previews, large = scratch / "media" / "previews", scratch / "media" / "large"
    ids = load_demo_media(chat_path, media_path, previews, large)
    library = MediaLibrary(MediaIndex.open(media_path), previews=previews, large=large)
    try:
        ids.update(load_demo_photos(library))
    finally:
        library.index.close()
    chats = ChatIndex.open_readonly(chat_path)
    media = MediaIndex.open_readonly(media_path)
    if chats is None or media is None:
        raise RuntimeError("the demo indexes could not be opened")
    return DemoLibrary(
        chats=chats,
        media=media,
        chat_tools=ChatTools(chats),
        media_tools=MediaTools(media, previews, large),
        key_of={media_id: key for key, media_id in ids.items()},
    )


# ----- tools mode (no LLM) -----


def check_tools(demo: DemoLibrary, tz_name: str = "America/Los_Angeles") -> list[str]:
    """Problems that would keep any agent from answering right; empty when there are none."""
    return asyncio.run(_check_tools(demo, tz_name))


async def _check_tools(demo: DemoLibrary, tz_name: str) -> list[str]:
    problems: list[str] = []
    files = demo.media_tools.chat_files
    stretches = demo.chats.search(ChatQuery(chat=CHAT_ID), sort="oldest", limit=50).hits
    labelled: dict[str, int] = {}
    for stretch in stretches:
        text = await demo.chat_tools.call(
            "read_chat", {"id": f"c{stretch.id}"}, tz_name, files=files
        )
        for line in text.splitlines():
            if "[photo" not in line:
                continue
            found = _FILE_ID.findall(line)
            if len(found) != 1:
                problems.append(f"read_chat: a photo line has {len(found)} file ids")
                continue
            key = demo.key_of.get(int(found[0]))
            if key is None:
                problems.append(f"read_chat: m{found[0]} is not a demo file")
                continue
            labelled[key] = labelled.get(key, 0) + 1
    for file in demo_files():
        if labelled.get(file.key) != 1:
            problems.append(f"read_chat: {file.key} labelled {labelled.get(file.key, 0)} times")
    shown: list[str] = []
    chat_keys = {file.key for file in demo_files()}
    for media_id, key in sorted(demo.key_of.items()):
        if key not in chat_keys:
            continue  # the photo library is checked below
        result = await demo.media_tools.call(
            "view_media", {"id": f"m{media_id}", "size": "large"}, tz_name
        )
        images = [part for part in result.get("content", []) if part.get("type") == "image"]
        text = "".join(part.get("text", "") for part in result.get("content", []))
        if len(images) != 1 or "large copy" not in text:
            problems.append(f"view_media: no large image of {key}")
    every = sorted(demo.key_of)
    for start in range(0, len(every), MAX_SHOWN):
        await demo.media_tools.call(
            "show_media",
            {"ids": [f"m{i}" for i in every[start : start + MAX_SHOWN]]},
            tz_name,
            on_show=lambda item, _sha: shown.append(demo.key_of[int(item["id"][1:])]),
        )
    if sorted(shown) != sorted(demo.key_of.values()):
        problems.append("show_media: did not report every file it was given")
    problems += await _check_photos(demo, tz_name)
    return problems


# What the photo library's filters and keywords must find (search_media arguments, keys).
_PHOTO_SEARCHES: tuple[tuple[dict[str, Any], set[str]], ...] = (
    ({"source": "photos", "place": "Kyoto"}, {"kyoto-temple", "kyoto-street"}),
    ({"source": "photos", "people": "Mina"}, {"mina-hike", "mina-dinner", "birthday-video"}),
    ({"source": "photos", "query": "ramen", "photo_kind": "screenshot"}, {"ramen-receipt"}),
    ({"source": "photos", "photo_kind": "video"}, {"birthday-video"}),
    ({"source": "photos", "query": "birthday"}, {"birthday-video"}),
    ({"source": "photos", "query": "driver license"}, {"licence"}),
)


async def _check_photos(demo: DemoLibrary, tz_name: str) -> list[str]:
    problems: list[str] = []
    id_of = {key: media_id for media_id, key in demo.key_of.items()}
    for args, expected in _PHOTO_SEARCHES:
        result = await demo.media_tools.call("search_media", {**args, "limit": 20}, tz_name)
        text = "".join(part.get("text", "") for part in result.get("content", []))
        found = {demo.key_of.get(int(i)) for i in re.findall(r'<photo id="m(\d+)"', text)}
        if found != expected:
            problems.append(f"search_media {args}: found {sorted(map(str, found))}")
    video = id_of["birthday-video"]
    first = await demo.media_tools.call("view_media", {"id": f"m{video}"}, tz_name)
    first_text = "".join(part.get("text", "") for part in first.get("content", []))
    if "Key frames at" not in first_text or "Happy birthday" not in first_text:
        problems.append("view_media: the video lists no key frames or no transcript")
    last = await demo.media_tools.call("view_media", {"id": f"m{video}", "page": 3}, tz_name)
    if not any(part.get("type") == "image" for part in last.get("content", [])):
        problems.append("view_media: no image of the video's third key frame")
    licence = await demo.media_tools.call("view_media", {"id": f"m{id_of['licence']}"}, tz_name)
    if "WDLK7Q2M8X1B" not in "".join(p.get("text", "") for p in licence.get("content", [])):
        problems.append("view_media: the licence number was not kept as read")
    return problems


# ----- agent mode -----


class _Sink:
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


async def run_agent_eval(
    demo: DemoLibrary,
    cases: list[FileCase],
    runner: AgentRunner,
    *,
    model: str,
    effort: str,
    max_agent_steps: int = 20,
    timeout_s: float = 480,
    fake_commands: bool = False,
) -> list[FileResult]:
    """One agent turn per case. Spends Claude quota with the real runner."""
    results: list[FileResult] = []
    for case in cases:
        result = FileResult(id=case.id)
        results.append(result)
        shown: list[str] = []

        def on_show(item: dict[str, Any], _sha: str, shown: list[str] = shown) -> None:
            key = demo.key_of.get(int(str(item.get("id", "m0"))[1:] or 0))
            if key is not None and key not in shown:
                shown.append(key)

        toolkit = TurnToolkit(
            None, None, chats=demo.chat_tools, media=demo.media_tools, on_media=on_show
        )
        text = "!show carolers" if fake_commands else case.query
        request = RunRequest(
            prompt=build_user_prompt(text, ClientContext(tz=case.tz), datetime.now(UTC)),
            user_text=text,
            system_prompt=system_prompt(tools_section=toolkit.prompt_section()),
            resume_session_id=None,
            model=model,
            effort=effort,
            max_agent_steps=max_agent_steps,
            timeout_s=timeout_s,
            client_tz=case.tz,
            toolkit=toolkit,
        )
        started = time.perf_counter()
        outcome = await runner.run(request, _Sink(), asyncio.Event())
        result.latency_ms = round((time.perf_counter() - started) * 1000)
        result.cost_usd = outcome.cost_usd
        result.num_turns = outcome.num_turns
        if outcome.status != "completed":
            result.error = str(outcome.error.code) if outcome.error else outcome.status
        score(result, case, shown)
    return results


def score(result: FileResult, case: FileCase, shown: list[str]) -> None:
    expected = set(case.expect)
    result.shown = list(shown)
    hits = len(expected & set(shown))
    result.recall = hits / len(expected)
    result.precision = hits / len(shown) if shown else None
    result.shown_avoided = [key for key in shown if key in case.avoid]
    result.exact = set(shown) == expected


def summarize(results: list[FileResult]) -> dict[str, Any]:
    scored = [r for r in results if r.recall is not None]
    exact = sum(r.exact for r in results)
    return {
        "cases": len(results),
        "exact": exact,
        "exact_rate": round(exact / len(results), 3) if results else None,
        "mean_recall": _mean([r.recall for r in scored]),
        "mean_precision": _mean([r.precision for r in scored]),
        "showed_avoided": sum(bool(r.shown_avoided) for r in results),
        "errors": sum(r.error is not None for r in results),
        "cost_usd": round(sum(r.cost_usd or 0 for r in results), 4),
    }


def _mean(values: list[float | None]) -> float | None:
    known = [v for v in values if v is not None]
    return round(sum(known) / len(known), 3) if known else None


def report(results: list[FileResult], cases: list[FileCase]) -> str:
    by_id = {case.id: case for case in cases}
    lines = []
    for result in results:
        case = by_id[result.id]
        mark = "PASS" if result.exact else "FAIL"
        lines.append(
            f"{mark} {result.id}: showed {len(result.shown)}, expected {len(case.expect)};"
            f" recall {_fmt(result.recall)}, precision {_fmt(result.precision)}"
            + (
                f"; showed avoided {', '.join(result.shown_avoided)}"
                if result.shown_avoided
                else ""
            )
            + (f"; error {result.error}" if result.error else "")
            + (f"; {result.num_turns} steps" if result.num_turns else "")
            + (f"; {result.latency_ms / 1000:.1f} s" if result.latency_ms else "")
        )
        missing = [k for k in case.expect if k not in result.shown]
        extra = [k for k in result.shown if k not in case.expect]
        if missing:
            lines.append(f"     missing: {', '.join(missing)}")
        if extra:
            lines.append(f"     extra:   {', '.join(extra)}")
    summary = summarize(results)
    lines.append(
        f"{summary['exact']}/{summary['cases']} exact; mean recall"
        f" {_fmt(summary['mean_recall'])}, mean precision {_fmt(summary['mean_precision'])};"
        f" {summary['showed_avoided']} showed a rejected version; {summary['errors']} errors;"
        f" ${summary['cost_usd']:.2f}"
    )
    return "\n".join(lines)


def _fmt(value: float | None) -> str:
    return "-" if value is None else f"{value:.2f}"
