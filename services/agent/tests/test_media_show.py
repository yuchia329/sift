"""Showing files: large copies, show_media, file ids in read_chat and get_email, the turn's
`media` events, the media endpoint and the files eval."""

from __future__ import annotations

import asyncio
import io
import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from sift_agent.app import create_app
from sift_agent.chats.index import ChatIndex, StoredMessage
from sift_agent.chats.model import ChatMessage
from sift_agent.chats.tools import ChatTools, file_labels
from sift_agent.config import Settings
from sift_agent.mail.index import MailIndex
from sift_agent.mail.model import MailItem
from sift_agent.mail.tools import MailTools
from sift_agent.media import evals
from sift_agent.media.demo import CHAT_ID, demo_files, final_keys, load_demo_media
from sift_agent.media.derive import LARGE_PDF_PAGES, LARGE_PX, PREVIEW_PX, derive
from sift_agent.media.index import MediaHit, MediaIndex, MediaRef, large_name
from sift_agent.media.library import MediaLibrary
from sift_agent.media.objects import LocalObjectStore, ObjectStoreError
from sift_agent.media.photo_demo import load_demo_photos
from sift_agent.media.tools import ALLOWED_TOOLS, MAX_SHOWN, MediaTools, media_payload
from sift_agent.runner.fake import FakeRunner
from sift_agent.store import TurnRecords
from sift_agent.toolkit import TurnToolkit
from sift_agent.turns import MAX_MEDIA, Turn, _TurnSink

from .conftest import AUTH, make_settings, new_id
from .media_samples import PDF
from .test_api import run_turn

T0 = datetime(2026, 12, 1, 20, 15, tzinfo=UTC)
TZ = "America/Los_Angeles"
EVENT_FIELDS = {
    "id", "kind", "date", "sender", "name", "caption", "where", "title", "width", "height",
    "pages", "preview", "cloud_id", "place", "duration",
}  # fmt: skip


def jpeg(width: int = 2400, height: int = 1800, color: str = "navy") -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (width, height), color).save(out, "JPEG")
    return out.getvalue()


def pdf_pages(count: int) -> bytes:
    """A PDF of `count` blank A4 pages, made with Pillow."""
    pages = [Image.new("RGB", (595, 842), "white") for _ in range(count)]
    out = io.BytesIO()
    pages[0].save(out, "PDF", save_all=True, append_images=pages[1:])
    return out.getvalue()


def ref(ref_id: str, **fields: Any) -> MediaRef:
    values: dict[str, Any] = {
        "source": "chat",
        "owner": "whatsapp-choir",
        "ref": ref_id,
        "date": T0,
        "sender": "Mei Chen",
        "name": "IMG_1.jpg",
        "title": "Choir",
    }
    values.update(fields)
    return MediaRef(**values)


def size_of(data: bytes) -> tuple[int, int]:
    return Image.open(io.BytesIO(data)).size


@pytest.fixture
def library(tmp_path: Path) -> MediaLibrary:
    return MediaLibrary(
        MediaIndex.open(tmp_path / "media.db"),
        previews=tmp_path / "media" / "previews",
        large=tmp_path / "media" / "large",
        objects=LocalObjectStore(tmp_path / "objects"),
    )


# ----- large copies -----


def test_a_big_photo_gets_a_large_copy_and_a_small_one_does_not() -> None:
    big = derive(jpeg(), name="IMG_1.jpg")
    assert len(big.large) == 1 and big.preview is not None
    assert max(size_of(big.large[0])) == LARGE_PX and max(size_of(big.preview)) == PREVIEW_PX

    medium = derive(jpeg(900, 600), name="IMG_2.jpg")
    assert [size_of(copy) for copy in medium.large] == [(900, 600)]  # never enlarged

    small = derive(jpeg(400, 300), name="IMG_3.jpg")
    assert small.large == () and small.preview is not None  # the preview is the whole photo
    assert derive(jpeg(), name="IMG_1.jpg", large=False).large == ()


def test_a_pdf_keeps_large_copies_of_its_first_pages() -> None:
    long = derive(pdf_pages(LARGE_PDF_PAGES + 3), name="score.pdf")
    assert long.pages == LARGE_PDF_PAGES + 3
    assert len(long.large) == LARGE_PDF_PAGES
    assert all(max(size_of(page)) == LARGE_PX for page in long.large)
    assert len(derive(PDF, name="a.pdf").large) == 1


def test_the_library_keeps_large_copies_and_deletes_them_with_the_file(
    library: MediaLibrary,
) -> None:
    added = library.add(jpeg(), ref("1"))
    item = library.index.item(added_sha(library, added.item_id))
    assert item is not None
    path = library.large / large_name(item.sha256, 1)
    assert path.exists() and max(size_of(path.read_bytes())) == LARGE_PX
    found = library.index.images(sha256=item.sha256)
    assert found is not None and found.large == 1

    library.index.remove_refs("chat", "whatsapp-choir")
    assert library.index.images(sha256=item.sha256) is None  # nothing points to it any more
    library.collect_garbage()
    assert not path.exists() and not list(library.large.rglob("*.webp"))


def added_sha(library: MediaLibrary, item_id: int) -> str:
    rows = library.index._read("SELECT sha256 FROM media_items WHERE id = ?", (item_id,))
    return str(rows[0]["sha256"])


def test_a_photo_the_server_cannot_decode_gets_its_large_copy_from_the_macs_jpeg(
    library: MediaLibrary,
) -> None:
    heic = b"\x00\x00\x00\x18ftypheic" + b"\x00" * 64  # not decodable here
    added = library.add(heic, ref("1", name="IMG_9.HEIC"), mime="image/heic", thumbnail=jpeg())
    found = library.index.images(item_id=added.item_id)
    assert found is not None and found.preview is not None and found.large == 1

    video = library.add(b"\x00" * 100, ref("2", name="v.mp4"), mime="video/mp4", thumbnail=jpeg())
    found = library.index.images(item_id=video.item_id)
    assert found is not None and found.preview is not None and found.large == 0  # thumbnail only


def test_the_sync_job_catches_up_large_copies_for_older_files(
    library: MediaLibrary, tmp_path: Path
) -> None:
    ids = [library.add(jpeg(color=c), ref(c)).item_id for c in ("red", "green", "blue")]
    pdf = library.add(pdf_pages(3), ref("pdf", name="score.pdf"), mime="application/pdf")
    small = library.add(jpeg(300, 200), ref("small"))
    for path in library.large.rglob("*.webp"):
        path.unlink()  # as if stored before large copies existed
    with library.index._write() as conn:
        conn.execute("UPDATE media_items SET large = NULL")
    assert library.index.large_pending() == 5

    clock = [0.0]

    def tick() -> float:
        clock[0] += 1
        return clock[0]

    report = library.catch_up_large(deadline=3.5, clock=tick, batch=2)  # runs out of time
    assert 0 < report.files < 5 and report.remaining == 5 - report.files
    report = library.catch_up_large(deadline=1e9, clock=tick)
    assert report.remaining == 0 and library.index.large_pending() == 0

    counts = {i: library.index.images(item_id=i) for i in [*ids, pdf.item_id, small.item_id]}
    assert [counts[i].large for i in ids] == [1, 1, 1]  # type: ignore[union-attr]
    assert counts[pdf.item_id].large == 3  # type: ignore[union-attr]
    assert counts[small.item_id].large == 0  # type: ignore[union-attr]
    assert len(list(library.large.rglob("*.webp"))) == 6


def test_catching_up_leaves_a_file_whose_original_cannot_be_fetched_for_next_time(
    tmp_path: Path,
) -> None:
    class Flaky(LocalObjectStore):
        def get(self, key: str) -> bytes:
            raise ObjectStoreError("S3 is down")

    store = Flaky(tmp_path / "objects")
    library = MediaLibrary(
        MediaIndex.open(tmp_path / "media.db"), previews=tmp_path / "p", objects=store
    )
    library.add(jpeg(), ref("1"))
    with library.index._write() as conn:
        conn.execute("UPDATE media_items SET large = NULL")
    report = library.catch_up_large(deadline=1e9)
    assert (report.files, report.failed, report.remaining) == (0, 1, 1)


def test_an_older_media_index_is_upgraded_and_read_before_that(tmp_path: Path) -> None:
    path = tmp_path / "media.db"
    library = MediaLibrary(
        MediaIndex.open(path), previews=tmp_path / "p", objects=LocalObjectStore(tmp_path / "o")
    )
    library.add(jpeg(), ref("1"))
    library.index.close()
    with sqlite3.connect(path) as conn:  # back to version 1: no large column, no photos
        conn.execute("DROP TABLE photo_meta")
        conn.execute("DROP INDEX media_items_large_todo")
        conn.execute("ALTER TABLE media_items DROP COLUMN large")
        conn.execute("PRAGMA user_version = 1")

    reader = MediaIndex.open_readonly(path)
    assert reader is not None  # the web service keeps its tools meanwhile
    sha = reader._read("SELECT sha256 FROM media_items")[0]["sha256"]
    found = reader.images(sha256=sha)
    assert found is not None and found.large == 0 and reader.large_pending() == 0

    writer = MediaIndex.open(path)  # the sync job upgrades it
    assert writer.large_pending() == 1
    writer.close()
    found = reader.images(sha256=sha)
    assert found is not None and found.large == 0  # the reader sees the new column
    assert reader.large_pending() == 1
    reader.close()


# ----- view_media and show_media -----


@pytest.mark.anyio
async def test_view_media_shows_the_large_copy_or_a_pdf_page(library: MediaLibrary) -> None:
    photo = library.add(jpeg(), ref("1"))
    score = library.add(pdf_pages(4), ref("2", name="score.pdf"), mime="application/pdf")
    small = library.add(jpeg(300, 200), ref("3"))
    tools = MediaTools(library.index, library.previews, library.large)

    def parts(result: dict[str, Any]) -> tuple[str, list[bytes]]:
        import base64

        text = "".join(p.get("text", "") for p in result["content"])
        images = [base64.b64decode(p["data"]) for p in result["content"] if p["type"] == "image"]
        return text, images

    text, images = parts(await tools.call("view_media", {"id": f"m{photo.media_id}"}))
    assert len(images) == 1 and max(size_of(images[0])) == PREVIEW_PX
    text, images = parts(
        await tools.call("view_media", {"id": f"m{photo.media_id}", "size": "large"})
    )
    assert "large copy" in text and max(size_of(images[0])) == LARGE_PX

    text, images = parts(await tools.call("view_media", {"id": f"m{score.media_id}", "page": 3}))
    assert "page 3 of the kept 4" in text and max(size_of(images[0])) == LARGE_PX
    text, images = parts(await tools.call("view_media", {"id": f"m{score.media_id}", "page": 9}))
    assert "Page 9 is not kept" in text and images == []

    text, images = parts(
        await tools.call("view_media", {"id": f"m{small.media_id}", "size": "large"})
    )
    assert "showing the preview" in text and size_of(images[0]) == (300, 200)


@pytest.mark.anyio
async def test_show_media_reports_each_file_once_in_order(library: MediaLibrary) -> None:
    first = library.add(jpeg(color="red"), ref("1", caption="v2, lower"))
    second = library.add(jpeg(color="blue"), ref("2", date=T0 + timedelta(minutes=1)))
    tools = MediaTools(library.index, library.previews, library.large)
    shown: list[tuple[dict[str, Any], str]] = []

    text = await TurnToolkit(
        None, None, media=tools, on_media=lambda item, sha: shown.append((item, sha))
    ).call(
        "show_media",
        {"ids": [f"m{second.media_id}", f"m{first.media_id}", f"m{second.media_id}", "m999"]},
        TZ,
    )
    assert [item["id"] for item, _ in shown] == [f"m{second.media_id}", f"m{first.media_id}"]
    assert "Not found, so not shown: m999" in text and "in this order" in text
    item, sha = shown[1]
    assert set(item) == EVENT_FIELDS
    assert item == {
        "id": f"m{first.media_id}", "kind": "image", "date": "2026-12-01T20:15:00.000Z",
        "sender": "Mei Chen", "name": "IMG_1.jpg", "caption": "v2, lower", "where": "chat",
        "title": "Choir", "width": 2400, "height": 1800, "pages": None, "preview": True,
        "cloud_id": None, "place": None, "duration": None,
    }  # fmt: skip
    assert len(sha) == 64 and library.index.images(sha256=sha) is not None

    error = await tools.call("show_media", {"ids": ["m999"]})
    assert error.get("is_error") and "no file with id m999" in error["content"][0]["text"]
    bad = await tools.call("show_media", {"ids": ["photo"]})
    assert bad.get("is_error")
    assert "mcp__sift__show_media" in ALLOWED_TOOLS


def test_a_reply_shows_each_file_once_and_at_most_max_media() -> None:
    records = TurnRecords(
        turn_id=new_id(), conversation_id=new_id(), user_message_id=new_id(),
        assistant_message_id=new_id(),
    )  # fmt: skip
    turn = Turn(records, model="test")
    sink = _TurnSink(None, turn)  # type: ignore[arg-type]
    for n in range(MAX_MEDIA + 5):
        sink.on_media({"id": f"m{n}"}, f"{n:064x}")
    sink.on_media({"id": "m0"}, "0" * 64)
    assert list(turn.media) == [f"m{n}" for n in range(MAX_MEDIA)]
    assert [e.type for e in turn.events] == ["media"] * MAX_MEDIA
    assert turn.media_keys["m3"] == f"{3:064x}"
    turn.finalizing = True
    turn.media.clear()
    sink.on_media({"id": "m1"}, "1" * 64)
    assert not turn.media
    assert MAX_SHOWN == MAX_MEDIA


# ----- file ids in read_chat and get_email -----


def stored(seq: int, date: datetime, text: str = "[photo]", kind: str = "media") -> StoredMessage:
    return StoredMessage(seq, date, "Mei Chen", False, kind, text)


def kept(media_id: int, date: datetime) -> MediaHit:
    return MediaHit(
        id=media_id, item_id=media_id, source="chat", owner="c", ref=str(media_id), date=date,
        sender="Mei Chen", name="", caption="", title="", kind="image", mime="image/jpeg",
        bytes=1, width=None, height=None, pages=None, preview=None, stored=True,
    )  # fmt: skip


def test_file_labels_match_photos_by_time_and_say_when_a_file_is_not_kept() -> None:
    later = T0 + timedelta(seconds=30)
    messages = [
        stored(1, T0),
        stored(2, T0 + timedelta(seconds=1)),
        stored(3, later, "[photo] first of two"),  # one message, two attachments
        stored(4, later),
        stored(5, T0 + timedelta(minutes=5)),  # not downloaded on the Mac
        stored(6, T0 + timedelta(minutes=6), "[sticker]"),
        stored(7, T0 + timedelta(minutes=7), "[video]"),  # two lines, one kept file
        stored(8, T0 + timedelta(minutes=7), "[photo]"),
    ]
    files = [
        kept(11, T0), kept(12, T0 + timedelta(seconds=1)), kept(13, later), kept(14, later),
        kept(15, T0 + timedelta(minutes=7)),
    ]  # fmt: skip
    assert file_labels(messages, files) == {
        1: "m11", 2: "m12", 3: "m13", 4: "m14", 5: "file not kept", 7: "m15", 8: "see above",
    }  # fmt: skip


@pytest.mark.anyio
async def test_read_chat_marks_each_photo_with_its_file_id(tmp_path: Path) -> None:
    ids = load_demo_media(
        tmp_path / "chats.db", tmp_path / "media.db", tmp_path / "p", tmp_path / "l"
    )
    chats = ChatIndex.open_readonly(tmp_path / "chats.db")
    media = MediaIndex.open_readonly(tmp_path / "media.db")
    assert chats is not None and media is not None
    tools = MediaTools(media, tmp_path / "p", tmp_path / "l")
    toolkit = TurnToolkit(None, None, chats=ChatTools(chats), media=tools)
    found = await toolkit.call("search_chats", {"query": "version 2"}, TZ)
    chunk = found.split('<conversation id="')[1].split('"')[0]
    text = await toolkit.call("read_chat", {"id": chunk}, TZ)
    v2 = [ids[key] for key in final_keys()]
    assert f"[photo m{v2[0]}] v2, all a third lower" in text
    assert all(f"[photo m{n}]" in text for n in v2)

    without = await TurnToolkit(None, None, chats=ChatTools(chats)).call(
        "read_chat", {"id": chunk}, TZ
    )
    assert "[photo] v2" in without and f"m{v2[0]}" not in without  # no media tools: no ids
    chats.close()
    media.close()


@pytest.mark.anyio
async def test_read_chat_still_works_when_the_file_lookup_fails(tmp_path: Path) -> None:
    index = ChatIndex.open(tmp_path / "chats.db")
    index.replace_chat(
        "c1", app="whatsapp", title="Choir", is_group=True, me=None,
        messages=[ChatMessage(T0, "Mei", "[photo]", "media")],
    )  # fmt: skip

    def broken(*args: Any) -> list[MediaHit]:
        raise sqlite3.OperationalError("database is locked")

    text = await ChatTools(index).call("read_chat", {"id": "c1"}, TZ, files=broken)
    assert "Mei: [photo]" in text


@pytest.mark.anyio
async def test_get_email_lists_the_kept_attachments_with_their_ids(
    tmp_path: Path, library: MediaLibrary
) -> None:
    mail = MailIndex.open(tmp_path / "index.db")
    mail.ensure_account("gmail", "gmail", "Gmail")
    mail.upsert(
        "gmail",
        [
            MailItem(
                provider_id="p1", date=T0, subject="Sheets", body="Attached.",
                attachment_names=["silent-night.pdf", "logo.png"],
            )
        ],
    )  # fmt: skip
    added = library.add(
        pdf_pages(2),
        ref("p1", source="mail", owner="gmail", part="0", name="silent-night.pdf"),
        mime="application/pdf",
    )
    tools = MediaTools(library.index, library.previews, library.large)
    text = await MailTools(mail).call("get_email", {"id": "e1"}, files=tools.email_files)
    assert (
        f"Kept as files (for view_media and show_media): m{added.media_id} silent-night.pdf" in text
    )
    plain = await MailTools(mail).call("get_email", {"id": "e1"})
    assert "names only" in plain and "m1 " not in plain
    mail.close()


# ----- the turn and the endpoint -----


@pytest.fixture
def demo_settings(tmp_path: Path) -> Settings:
    settings = make_settings(tmp_path)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    load_demo_media(
        settings.chat_index_path,
        settings.media_index_path,
        settings.media_previews_dir,
        settings.media_large_dir,
    )
    return settings


@pytest.fixture
async def demo_client(demo_settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(demo_settings, runner=FakeRunner(words_per_second=5000))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://sift.test", headers=AUTH
        ) as http:
            yield http


def media_url(cid: str, mid: str, media_id: str) -> str:
    return f"/v1/conversations/{cid}/messages/{mid}/media/{media_id}"


@pytest.mark.anyio
async def test_shown_files_stream_with_the_reply_and_their_images_can_be_fetched(
    demo_client: httpx.AsyncClient, demo_settings: Settings
) -> None:
    cid = new_id()
    started, events = await run_turn(demo_client, cid, "!show carolers")
    assert [e.id for e in events] == list(range(1, len(events) + 1))
    streamed = [e.data for e in events if e.event == "media"]
    assert len(streamed) == 6 and all(set(m) == EVENT_FIELDS for m in streamed)
    assert events[-1].event == "done" and "Here are 6 files" in events[-1].data["text"]

    detail = (await demo_client.get(f"/v1/conversations/{cid}")).json()
    user, reply = detail["messages"]
    assert user["media"] == [] and reply["media"] == streamed and "media_keys" not in reply

    mid = started["assistant_message_id"]
    first = streamed[0]["id"]
    small = await demo_client.get(media_url(cid, mid, first))
    assert small.status_code == 200 and small.headers["content-type"] == "image/webp"
    assert small.headers["cache-control"] == "private, max-age=86400"
    assert max(size_of(small.content)) == PREVIEW_PX
    large = await demo_client.get(media_url(cid, mid, first), params={"size": "large"})
    assert max(size_of(large.content)) == LARGE_PX
    page = await demo_client.get(media_url(cid, mid, first), params={"size": "large", "page": 2})
    assert page.status_code == 404 and page.json()["error"]["code"] == "preview_not_found"
    for params in ({"size": "huge"}, {"page": 0}):
        assert (await demo_client.get(media_url(cid, mid, first), params=params)).status_code == 422

    listed = {m["id"] for m in streamed}
    other = next(f"m{n}" for n in range(1, 12) if f"m{n}" not in listed)
    for url in (
        media_url(cid, mid, other),  # kept, but not shown in this reply
        media_url(cid, started["user_message_id"], first),
        media_url(new_id(), mid, first),
    ):
        response = await demo_client.get(url)
        assert response.status_code == 404 and response.json()["error"]["code"] == "media_not_found"
    no_token = await demo_client.get(media_url(cid, mid, first), headers={"Authorization": ""})
    assert no_token.status_code == 401

    media = MediaIndex.open(demo_settings.media_index_path)
    media.remove_refs("chat", CHAT_ID)  # the chat was removed
    media.close()
    gone = await demo_client.get(media_url(cid, mid, first))
    assert gone.status_code == 404 and "no longer kept" in gone.json()["error"]["message"]


@pytest.mark.anyio
async def test_a_saved_reply_finds_its_files_after_the_chat_is_collected_again(
    demo_client: httpx.AsyncClient, demo_settings: Settings
) -> None:
    cid = new_id()
    started, events = await run_turn(demo_client, cid, "!show carolers")
    mid = started["assistant_message_id"]
    first = next(e.data for e in events if e.event == "media")
    before = (await demo_client.get(media_url(cid, mid, first["id"]))).content

    load_demo_media(  # collected again: every appearance gets a new id
        demo_settings.chat_index_path,
        demo_settings.media_index_path,
        demo_settings.media_previews_dir,
        demo_settings.media_large_dir,
    )
    after = await demo_client.get(media_url(cid, mid, first["id"]))
    assert after.status_code == 200 and after.content == before


@pytest.mark.anyio
async def test_without_media_a_reply_shows_no_files(client: httpx.AsyncClient) -> None:
    _, events = await run_turn(client, new_id(), "!show anything")
    assert not [e for e in events if e.event == "media"]
    assert "No files are indexed yet" in events[-1].data["text"]


# ----- the files eval -----


def test_the_files_eval_tools_check_passes_and_scores_answers(tmp_path: Path) -> None:
    demo = evals.open_demo(tmp_path)
    try:
        assert evals.check_tools(demo) == []
        cases = evals.load_cases_file(
            Path(__file__).resolve().parents[3] / "evals" / "files" / "cases.jsonl"
        )
        assert {c.id for c in cases} >= {"carol-final-sheets", "carol-rejected-version"}
        results = asyncio.run(
            evals.run_agent_eval(
                demo, cases, FakeRunner(words_per_second=100_000), model="fake", effort="low",
                fake_commands=True,
            )
        )  # fmt: skip
        assert len(results) == len(cases) and all(r.error is None for r in results)
        assert all(r.shown for r in results)  # the plumbing reports what show_media showed
    finally:
        demo.close()

    case = evals.FileCase(id="x", query="q", expect=("a", "b"), avoid=("c",))
    result = evals.FileResult(id="x")
    evals.score(result, case, ["a", "c"])
    assert (result.recall, result.precision, result.exact, result.shown_avoided) == (
        0.5, 0.5, False, ["c"],
    )  # fmt: skip
    evals.score(result, case, ["b", "a"])
    assert result.exact
    with pytest.raises(ValueError, match="unknown keys"):
        evals.load_cases(['{"id": "x", "query": "q", "expect": ["nope"]}'])
    assert len(demo_files()) == 11 and media_payload  # the demo stays the size the cases expect


@pytest.mark.anyio
async def test_the_photo_library_is_a_place_and_its_photos_survive_a_reload(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    previews, large = settings.media_previews_dir, settings.media_large_dir
    load_demo_media(settings.chat_index_path, settings.media_index_path, previews, large)
    library = MediaLibrary(
        MediaIndex.open(settings.media_index_path), previews=previews, large=large
    )
    try:
        load_demo_photos(library)
    finally:
        library.index.close()
    app = create_app(settings, runner=FakeRunner(words_per_second=5000))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://sift.test", headers=AUTH
        ) as client:
            places = await client.get("/v1/places")
            assert places.status_code == 200, places.text
            assert "photos" in {p["kind"] for p in places.json()["places"]}

            cid = new_id()
            _, events = await run_turn(client, cid, "!show kyoto")
            streamed = [e.data for e in events if e.event == "media"]
            assert streamed and all(m["where"] == "photos" and m["cloud_id"] for m in streamed)
            detail = await client.get(f"/v1/conversations/{cid}")
            assert detail.status_code == 200
            reply = detail.json()["messages"][1]
            assert [m["id"] for m in reply["media"]] == [m["id"] for m in streamed]
            assert all(m["cloud_id"] and m["where"] == "photos" for m in reply["media"])
