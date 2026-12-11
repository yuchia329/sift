"""collect-google: Google Search, YouTube, Maps and Chrome history from a fictional Google
Takeout, as Takeout lays it out (My Activity chosen as JSON)."""

from __future__ import annotations

import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from sift_agent.__main__ import main
from sift_agent.chats.archive import Archive
from sift_agent.chats.collect import load_state, plan, send
from sift_agent.chats.index import ChatIndex
from sift_agent.chats.takeout import Takeout
from sift_agent.chats.tools import ChatTools

from .test_chats import run_tool
from .test_whatsapp_collect import Server, settings_for

USEC = int(datetime(2026, 11, 5, 21, 0, tzinfo=UTC).timestamp() * 1_000_000)


def _activity(product: str, title: str, time: str, **extra: Any) -> dict[str, Any]:
    return {"header": product, "title": title, "time": time, "products": [product], **extra}


WONDERWALL = _activity(
    "YouTube",
    "Watched How to play Wonderwall",
    "2026-11-04T20:00:00.000Z",
    titleUrl="https://www.youtube.com/watch?v=abc",
    subtitles=[{"name": "Marty Music", "url": "https://www.youtube.com/channel/UC1"}],
)

FILES: dict[str, Any] = {
    "Takeout/My Activity/Search/MyActivity.json": [
        _activity(
            "Search",
            "Searched for fingerstyle guitar tabs",
            "2026-11-02T10:00:00.000Z",
            titleUrl="https://www.google.com/search?q=fingerstyle+guitar+tabs",
            activityControls=["Web & App Activity"],
        ),
        _activity(
            "Search",
            "Visited Justin Guitar - Barre chords",
            "2026-11-02T10:01:00.000Z",
            titleUrl="https://www.google.com/url?q=https://www.justinguitar.com/barre&usg=AOv",
        ),
        _activity(
            "Search",
            "Searched for cheap flights",
            "2026-11-03T10:00:00.000Z",
            details=[{"name": "From Google Ads"}],
        ),
        _activity(
            "Search",
            "搜尋了 拉麵 台北",
            "2026-11-03T11:00:00Z",
            locationInfos=[
                {
                    "name": "At this general area",
                    "url": "https://www.google.com/maps/@?api=1&center=25.0330,121.5654",
                }
            ],
        ),
    ],
    "Takeout/My Activity/YouTube/MyActivity.json": [WONDERWALL],
    "Takeout/YouTube and YouTube Music/history/watch-history.json": [
        WONDERWALL,
        _activity(
            "YouTube",
            "Watched Lo-fi beats to study to",
            "2026-11-06T22:00:00.000Z",
            subtitles=[{"name": "Chillhop"}],
        ),
    ],
    "Takeout/My Activity/Maps/MyActivity.json": [
        _activity("Maps", "Searched for ramen near Daan", "2026-11-07T12:00:00.000Z")
    ],
    "Takeout/My Activity/Gemini Apps/MyActivity.json": [
        _activity("Gemini Apps", "Prompted chord ideas for a ballad", "2026-11-08T09:00:00Z")
    ],
    "Takeout/Maps (your places)/Saved Places.json": {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [121.56, 25.04]},
                "properties": {
                    "date": "2025-06-01T08:00:00Z",
                    "google_maps_url": "http://maps.google.com/?cid=1",
                    "location": {"name": "Ichiran Taipei", "address": "Xinyi, Taipei"},
                },
            }
        ],
    },
    "Takeout/Maps (your places)/Reviews.json": {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {
                    "date": "2025-07-01T08:00:00Z",
                    "five_star_rating_published": 5,
                    "review_text_published": "Rich broth",
                    "location": {"name": "Ichiran Taipei"},
                },
            }
        ],
    },
    "Takeout/Maps/My labeled places/Labeled places.json": {
        "type": "FeatureCollection",
        "features": [{"type": "Feature", "properties": {"name": "Home", "address": "1 Secret Rd"}}],
    },
    "Takeout/Chrome/History.json": {
        "Browser History": [
            {
                "title": "Barre chords lesson",
                "url": "https://www.justinguitar.com/barre?session=SECRET123",
                "time_usec": USEC,
            },
            {
                "title": "Reset your password",
                "url": "https://bank.example/reset?token=abc",
                "time_usec": USEC + 1,
            },
            {"title": "Settings", "url": "chrome://settings", "time_usec": USEC + 2},
        ]
    },
    "Takeout/Drive/my notes.json": {"diary": "private words"},
}
SUBSCRIPTIONS = (
    "Channel Id,Channel Url,Channel Title\nUC1,http://www.youtube.com/channel/UC1,Marty Music\n"
)


def make_takeout(folder: Path, files: dict[str, Any] = FILES) -> Path:
    path = folder / "takeout-20261209T000000Z-001.zip"
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, json.dumps(data, ensure_ascii=False))
        archive.writestr(
            "Takeout/YouTube and YouTube Music/subscriptions/subscriptions.csv", SUBSCRIPTIONS
        )
    return path


@pytest.fixture
def takeout(tmp_path: Path) -> Path:
    folder = tmp_path / "downloads"
    folder.mkdir()
    return make_takeout(folder)


def read(path: Path, **kw: Any) -> tuple[dict[str, Any], Any]:
    with Archive.open([path]) as archive:
        source = Takeout(archive)
        chats = source.read(me="Alex", **kw)
        return {c.chat_id: c for c in chats}, source.report


def lines(chat: Any) -> list[tuple[str, str]]:
    return [(m.sender, m.text) for m in chat.messages]


def test_each_product_becomes_a_history(takeout: Path) -> None:
    chats, report = read(takeout)

    assert {c: (chats[c].app, chats[c].title) for c in chats} == {
        "google-search": ("google", "Google Search history"),
        "youtube-history": ("youtube", "YouTube history"),
        "google-maps": ("google", "Google Maps history"),
        "google-chrome": ("google", "Chrome history"),
        "google-activity": ("google", "Google activity"),
    }
    assert all(c.history and c.me == "Alex" and not c.files for c in chats.values())
    assert lines(chats["google-search"]) == [
        ("Alex", "Searched for fingerstyle guitar tabs"),
        ("justinguitar.com", "Visited Justin Guitar - Barre chords (justinguitar.com)"),
        ("Alex", "搜尋了 拉麵 台北"),
    ]
    assert report.ads_left_out == 1
    youtube = lines(chats["youtube-history"])
    assert ("Marty Music", "Watched How to play Wonderwall") in youtube
    assert ("Chillhop", "Watched Lo-fi beats to study to") in youtube
    assert ("Marty Music", "[you subscribe to this channel]") in youtube
    assert len(youtube) == 3 and report.duplicates == 1  # the same video in two files
    assert lines(chats["google-maps"]) == [
        ("Ichiran Taipei", "[you saved a place] Ichiran Taipei, Xinyi, Taipei"),
        ("Ichiran Taipei", "[your review, 5★] Ichiran Taipei: Rich broth"),
        ("Alex", "Searched for ramen near Daan"),
    ]
    assert lines(chats["google-chrome"]) == [
        ("justinguitar.com", "[you visited] Barre chords lesson"),
        ("bank.example", "[you visited] Reset your password"),
    ]
    assert lines(chats["google-activity"]) == [("Alex", "Prompted chord ideas for a ballad")]
    everything = " ".join(t for c in chats.values() for _, t in lines(c))
    for private in ("SECRET123", "token", "25.0330", "1 Secret Rd", "Home", "private words"):
        assert private not in everything


def test_the_skip_list_and_dates(takeout: Path) -> None:
    chats, _ = read(takeout, skip={"google-chrome"})
    assert "google-chrome" not in chats
    first = chats["google-search"].messages[0]
    assert first.date == datetime(2026, 11, 2, 10, 0, tzinfo=UTC)


def test_my_activity_in_html_is_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "takeout-html.zip"
    html = '<html><div class="outer-cell mdl-cell mdl-cell--12-col">Searched for x</div>'
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("Takeout/我的活動/搜尋/我的活動.html", html + " " * 300)
    assert main(["collect-google", str(path), "--check"]) == 0
    captured = capsys.readouterr()
    assert "came as HTML" in captured.err and "Multiple formats > JSON" in captured.err
    assert "Histories: none" in captured.out


def test_my_activity_in_html_with_a_long_style_block_is_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Takeout's HTML now opens with ~140 KB of styles, and its entries are marked
    # content-cell rather than outer-cell.
    path = tmp_path / "takeout-html.zip"
    style = "<style>" + ".mdl-cell{margin:0}" * 8000 + "</style>"
    entry = '<div class="content-cell mdl-cell mdl-cell--6-col">Searched for x</div>'
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("Takeout/My Activity/Search/MyActivity.html", f"<html>{style}{entry}")
    assert main(["collect-google", str(path), "--check"]) == 0
    assert "1 My Activity files came as HTML" in capsys.readouterr().err


def test_histories_reach_the_server(takeout: Path, tmp_path: Path) -> None:
    settings = settings_for(tmp_path)
    state = load_state(tmp_path / "state.json")
    chats, _ = read(takeout)
    server = Server(settings)
    report = send(
        plan(list(chats.values()), state),
        state,
        me="Alex",
        stdin=server.stdin,
        stdout=server.stdout,
    )
    server.join()
    assert server.code == 0 and report.error is None and report.chats == 5
    assert plan(list(chats.values()), state) == []

    index = ChatIndex.open_readonly(settings.chat_index_path)
    assert index is not None
    tools = ChatTools(index)
    ranked = run_tool(tools, "count_chat_messages", {"app": "youtube", "group_by": "sender"})
    assert "Marty Music: 2" in ranked
    found = run_tool(tools, "search_chats", {"query": "barre"})
    assert "Chrome history" in found and "Google Search history" in found
    assert "YouTube (1 history), Google (4 histories)" in tools.prompt_section()
    index.close()


def test_cli_check_and_list(
    takeout: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = ["collect-google", str(takeout), "--skip-file", str(tmp_path / "skip.json")]
    assert main([*base, "--check"]) == 0
    out = capsys.readouterr().out
    assert "google-search 3" in out and "youtube-history 3" in out
    assert "1 ads Google showed" in out
    assert "Takeout/aaaaa/aa aaaaa.json" in out  # a file of the owner's Drive: masked
    for private in ("fingerstyle", "Wonderwall", "Marty", "Ichiran", "notes", "diary"):
        assert private not in out

    assert main([*base, "--skip", "google-chrome"]) == 0
    assert main([*base, "--skip", "chrome"]) == 2
    capsys.readouterr()
    assert main([*base, "--list"]) == 0
    listed = capsys.readouterr().out
    assert "google-chrome" in listed and "[skipped]" in listed


def _gemini(title: str, time: str, conversation: str, html: str | None = None, **extra: Any):
    link = f"https://gemini.google.com/app/{conversation}"
    entry = _activity(
        "Gemini Apps",
        title,
        time,
        details=[{"name": link, "url": link}],
        activityControls=["Gemini Apps Activity"],
        **extra,
    )
    if html is not None:
        entry["safeHtmlItem"] = [{"html": html}]
    return entry


GEMINI_FILES: dict[str, Any] = {
    "Takeout/My Activity/Gemini Apps/MyActivity.json": [
        # Takeout lists the newest first.
        _gemini(
            "Prompted And for a dinner party of six?",
            "2026-11-09T09:05:00Z",
            "a1b2c3d4e5f60718",
            "<p>Double it: <strong>2 kg</strong> of lamb.</p>",
        ),
        _gemini(
            "Prompted How long do I roast a lamb shoulder for a slow Sunday lunch at home?",
            "2026-11-09T09:00:00Z",
            "a1b2c3d4e5f60718",
            "<h3>Slow roast</h3><ul><li>160 &deg;C</li><li>4 hours</li></ul>"
            "<table><tr><th>Weight</th><th>Time</th></tr><tr><td>1 kg</td><td>3 h</td></tr></table>"
            "<pre><code>oven.set(160)\n  wait(4h)</code></pre>",
        ),
        _gemini(
            "Prompted Summarise this lease",
            "2026-11-10T08:00:00Z",
            "ffee00112233aabb",
            "<p>It runs 12 months.</p>",
            attachedFiles=["lease draft.pdf", "floor plan.png"],
        ),
        _gemini("Prompted Is this broken?", "2026-11-10T08:30:00Z", "ffee00112233aabb"),
        _activity("Gemini Apps", "Cleared your chats", "2026-11-11T08:00:00Z"),
    ]
}


def test_gemini_conversations_become_chats_with_answers(tmp_path: Path) -> None:
    path = make_takeout(tmp_path, GEMINI_FILES)
    chats, report = read(path)

    gemini = {c.title: c for c in chats.values() if c.chat_id.startswith("gemini-")}
    assert set(gemini) == {
        "Gemini: How long do I roast a lamb shoulder for a slow Sunday lunch…",
        "Gemini: Summarise this lease",
    }
    roast = gemini["Gemini: How long do I roast a lamb shoulder for a slow Sunday lunch…"]
    assert roast.app == "google" and not roast.history and not roast.is_group and roast.me == "Alex"
    assert lines(roast) == [
        ("Alex", "How long do I roast a lamb shoulder for a slow Sunday lunch at home?"),
        (
            "Gemini",
            "Slow roast\n\n- 160 °C\n- 4 hours\n\n| Weight | Time\n| 1 kg | 3 h\n\n"
            "oven.set(160)\n  wait(4h)",
        ),
        ("Alex", "And for a dinner party of six?"),
        ("Gemini", "Double it: 2 kg of lamb."),
    ]
    assert roast.messages[1].date > roast.messages[0].date
    lease = gemini["Gemini: Summarise this lease"]
    assert lines(lease) == [
        ("Alex", "Summarise this lease\n[attached: lease draft.pdf, floor plan.png]"),
        ("Gemini", "It runs 12 months."),
        ("Alex", "Is this broken?"),
    ]
    assert lines(chats["google-activity"]) == [("Alex", "Cleared your chats")]
    assert (report.gemini_conversations, report.gemini_messages) == (2, 7)
    assert "gemini" not in report.histories

    chats, report = read(path, skip={"gemini"})
    assert not any(c.startswith("gemini-") for c in chats) and report.gemini_conversations == 0


def test_gemini_in_check_and_on_the_server(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = make_takeout(tmp_path, GEMINI_FILES)
    assert main(["collect-google", str(path), "--check"]) == 0
    out = capsys.readouterr().out
    assert "Gemini: 2 conversations, 7 prompts and answers." in out
    assert "lamb" not in out and "lease" not in out

    settings = settings_for(tmp_path)
    state = load_state(tmp_path / "state.json")
    chats, _ = read(path)
    server = Server(settings)
    report = send(
        plan(list(chats.values()), state),
        state,
        me="Alex",
        stdin=server.stdin,
        stdout=server.stdout,
    )
    server.join()
    assert server.code == 0 and report.error is None and report.chats == 4
    index = ChatIndex.open_readonly(settings.chat_index_path)
    assert index is not None
    found = run_tool(ChatTools(index), "search_chats", {"query": "lamb"})
    assert "«lamb»" in found and "Gemini: Slow roast" in found


def test_answer_html_becomes_plain_text() -> None:
    from sift_agent.chats.takeout import html_text

    assert html_text("<p>a &amp; b</p><script>x()</script><p>c</p>") == "a & b\n\nc"
    assert html_text("") == ""
    assert html_text("<ol><li>one</li><li>two <code>x</code></li></ol>") == "- one\n- two x"
