"""The photo library on the server: the bundle's photo records (photos/server.py), how the
media index keeps them, what the agent's tools show of them, and the photo place in a scope.
All photos here are made up (solid colours made with Pillow)."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from sift_agent.chats.bundle import import_bundle, write_record
from sift_agent.config import SyncSettings
from sift_agent.media.index import MediaIndex, MediaQuery
from sift_agent.media.library import open_library
from sift_agent.media.tools import MediaTools, media_payload
from sift_agent.photos import server as photos
from sift_agent.scope import PHOTOS_PLACE, Scope, TurnScope, context_line, list_places

UUID_A = "6F1C2B9A-0D3E-4C5B-8A7F-1E2D3C4B5A69"
UUID_B = "9A8B7C6D-5E4F-4A3B-9C2D-1E0F9A8B7C6D"
UUID_V = "11112222-3333-4444-5555-666677778888"
DAY = 1_780_000_000_000  # 2026-05-28


def jpeg(color: str = "navy", size: tuple[int, int] = (1600, 1200)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "JPEG")
    return out.getvalue()


def settings_for(tmp_path: Path, store: str = "local") -> SyncSettings:
    return SyncSettings(data_dir=tmp_path / "server", media_store=store)


def photo_header(ref: str, image: bytes, **fields: Any) -> dict[str, Any]:
    header: dict[str, Any] = {
        "t": "photo",
        "ref": ref,
        "sha256": hashlib.sha256(image).hexdigest(),
        "date": DAY,
        "kind": "photo",
        "name": "IMG_4521.HEIC",
        "bytes": 3_400_000,
        "width": 4032,
        "height": 3024,
        "cloud_id": f"{ref}:001:AcmEhash",
        "people": ["Alex Chen"],
        "place": "Shibuya, Tokyo, Japan",
        "labels": ["food", "ramen", "restaurant"],
        "albums": ["Japan 2026"],
        "caption": "Dinner on the first night",
        "text": "",
        "frames": [],
    }
    header.update(fields)
    return header


def run(settings: SyncSettings, *records: tuple[dict[str, Any], tuple[bytes, ...]]) -> list[dict]:
    stream = io.BytesIO()
    for header, blocks in records:
        write_record(stream, header, *blocks)
    write_record(stream, {"t": "end"})
    stream.seek(0)
    out = io.BytesIO()
    import_bundle(settings, stream, out)
    return [json.loads(line) for line in out.getvalue().splitlines()]


def tools_for(settings: SyncSettings) -> tuple[MediaIndex, MediaTools]:
    index = MediaIndex.open(settings.media_index_path)
    return index, MediaTools(index, settings.media_previews_dir)


def call(tools: MediaTools, name: str, args: dict[str, Any], **kw: Any) -> dict[str, Any]:
    return asyncio.run(tools.call(name, args, "Asia/Tokyo", **kw))


def text_of(result: dict[str, Any]) -> str:
    return "".join(part.get("text", "") for part in result["content"])


@pytest.fixture
def stored(tmp_path: Path) -> SyncSettings:
    """Three items: a dinner photo, a licence screenshot and a birthday video."""
    settings = settings_for(tmp_path)
    licence = jpeg("white", (1170, 2532))
    poster, frame1, frame2 = jpeg("red"), jpeg("blue", (1280, 720)), jpeg("green", (1280, 720))
    answers = run(
        settings,
        (photo_header(UUID_A, jpeg()), (jpeg(),)),
        (
            photo_header(
                UUID_B,
                licence,
                kind="screenshot",
                people=[],
                place="",
                labels=["document"],
                albums=[],
                caption="",
                text="DRIVER LICENSE No. D1234567\nExpires 2031-05-04\nVerification code 482913"
                "\nhttps://dmv.example.gov/renew?id=99",
            ),
            (licence,),
        ),
        (
            photo_header(
                UUID_V,
                poster,
                kind="video",
                name="IMG_0042.MOV",
                duration=42.5,
                frames=[1.0, 8.0],
                labels=["cake", "party"],
                text="[speech]\nHappy birthday Alex, let's cut the cake.",
                language="en",
            ),
            (poster, frame1, frame2),
        ),
    )
    assert [a["t"] for a in answers] == ["hello", "ok", "ok", "ok", "done"]
    assert answers[0]["photos"] is True
    assert answers[-1]["photo_photos"] == 3 and answers[-1]["photo_new_photos"] == 3
    return settings


def test_photos_are_kept_with_their_details_and_frames(stored: SyncSettings) -> None:
    index, _ = tools_for(stored)
    found = index.search(MediaQuery(source="photos"), limit=10)
    assert found.total == 3
    by_ref = {hit.ref: hit for hit in found.hits}
    metas = index.photo_metas(hit.id for hit in found.hits)
    dinner = by_ref[UUID_A]
    assert dinner.kind == "image" and dinner.width == 4032 and dinner.bytes == 3_400_000
    assert dinner.sender == "Alex Chen" and dinner.title == "Photos · Japan 2026"
    assert not dinner.stored  # no original is uploaded with a photo record
    meta = metas[dinner.id]
    assert meta.place == "Shibuya, Tokyo, Japan" and meta.labels == ("food", "ramen", "restaurant")
    assert meta.cloud_id == f"{UUID_A}:001:AcmEhash"
    video = by_ref[UUID_V]
    assert video.kind == "video" and video.pages == 2
    assert metas[video.id].frames == (1.0, 8.0) and metas[video.id].duration == 42.5
    assert index.images(item_id=video.item_id).large == 2  # the key frames are its pages


def test_text_in_a_photo_keeps_its_numbers(stored: SyncSettings) -> None:
    index, _ = tools_for(stored)
    hit = index.search(MediaQuery(text="D1234567"), limit=5).hits[0]
    _, text = index.get(hit.id)
    assert "D1234567" in text and "482913" in text  # the owner wants their IDs found
    assert "[link: dmv.example.gov]" in text and "renew?id" not in text  # links: domain only


def test_search_filters_by_place_people_and_kind(stored: SyncSettings) -> None:
    _, tools = tools_for(stored)
    tokyo = text_of(call(tools, "search_media", {"place": "tokyo"}))
    assert "1 file match" not in tokyo and "<photo" in tokyo and 'place="Shibuya' in tokyo
    assert "IMG_4521" not in tokyo or "Shows: food, ramen" in tokyo
    shots = text_of(call(tools, "search_media", {"photo_kind": "screenshot"}))
    assert shots.count("<photo") == 1 and 'kind="screenshot"' in shots
    alex = text_of(call(tools, "search_media", {"people": "alex", "photo_kind": "video"}))
    assert alex.count("<photo") == 1 and 'duration="42.5s"' in alex and 'frames="2"' in alex
    ramen = text_of(call(tools, "search_media", {"query": "ramen", "source": "photos"}))
    assert ramen.count("<photo") == 1
    birthday = text_of(call(tools, "search_media", {"query": "birthday cake"}))
    assert 'kind="video"' in birthday


def test_view_media_shows_a_video_frame_and_its_speech(stored: SyncSettings) -> None:
    index, tools = tools_for(stored)
    video = index.search(MediaQuery(source="photos", photo_kind="video")).hits[0]
    first = call(tools, "view_media", {"id": f"m{video.id}"})
    text = text_of(first)
    assert "Key frames at 1s, 8s: view_media with page=1..2." in text
    assert "Speech and text on screen:" in text and "Happy birthday Alex" in text
    second = call(tools, "view_media", {"id": f"m{video.id}", "page": 2})
    assert "Showing key frame 2 of 2, at 8s." in text_of(second)
    image = next(part for part in second["content"] if part["type"] == "image")
    assert image["mimeType"] == "image/webp"


def test_show_media_gives_the_app_the_cloud_id(stored: SyncSettings) -> None:
    index, tools = tools_for(stored)
    hit = index.search(MediaQuery(source="photos", place="tokyo", photo_kind="photo")).hits[0]
    shown: list[dict[str, Any]] = []
    result = call(
        tools, "show_media", {"ids": [f"m{hit.id}"]}, on_show=lambda e, sha: shown.append(e)
    )
    assert "photo from Photos, Shibuya, Tokyo, Japan" in text_of(result)
    assert shown[0]["where"] == "photos" and shown[0]["cloud_id"] == f"{UUID_A}:001:AcmEhash"
    assert shown[0]["place"] == "Shibuya, Tokyo, Japan"
    plain = media_payload(index.search(MediaQuery(source="photos")).hits[0])
    assert plain["cloud_id"] is None  # only a library photo has one


def test_new_details_keep_the_image(stored: SyncSettings) -> None:
    index, _ = tools_for(stored)
    before = index.photo(UUID_A)
    header = photo_header(UUID_A, b"", people=["Alex Chen", "Mom"], albums=["Family"])
    header = {k: v for k, v in header.items() if k not in ("sha256", "frames")}
    answers = run(stored, ({**header, "t": "photo_meta"}, ()))
    assert answers[1] == {"t": "ok", "photo": UUID_A, "updated": True}
    after = index.photo(UUID_A)
    assert after is not None and before is not None and after.item_id == before.item_id
    hit = index.search(MediaQuery(people="mom")).hits[0]
    assert hit.ref == UUID_A and hit.title == "Photos · Family"
    video = index.photo(UUID_V)
    header = photo_header(UUID_V, b"", kind="video", albums=["Birthdays"])
    header = {k: v for k, v in header.items() if k not in ("sha256", "frames")}
    run(stored, ({**header, "t": "photo_meta"}, ()))
    assert video is not None
    assert index.photo_metas([index.photo(UUID_V).media_id])[
        index.photo(UUID_V).media_id
    ].frames == (1.0, 8.0)  # an update keeps the frames


def test_an_edited_photo_replaces_its_image_and_keeps_its_original(stored: SyncSettings) -> None:
    index, _ = tools_for(stored)
    before = index.photo(UUID_A)
    assert before is not None
    index.set_object_key(before.item_id, "o/ab/abc")  # its original was copied earlier
    edited = jpeg("orange")
    answers = run(stored, (photo_header(UUID_A, edited), (edited,)))
    assert answers[1]["original"] is True
    after = index.photo(UUID_A)
    assert after is not None and after.item_id != before.item_id
    assert after.object_key == "o/ab/abc"
    assert index.item(before.sha256) is None  # the old image is gone
    preview = stored.media_previews_dir / f"{before.sha256[:2]}/{before.sha256}.webp"
    assert not preview.exists()


def test_the_photo_list_forgets_deleted_photos_but_not_too_many(stored: SyncSettings) -> None:
    index, _ = tools_for(stored)
    answers = run(stored, ({"t": "photos", "refs": [UUID_A]}, ()))
    assert answers[1]["t"] == "error" and "PRUNE=1" in answers[1]["error"]
    assert index.search(MediaQuery(source="photos")).total == 3
    answers = run(stored, ({"t": "photos", "refs": [UUID_A], "prune": True}, ()))
    assert answers[1] == {"t": "ok", "photos": 1, "forgotten": 2}
    assert index.search(MediaQuery(source="photos")).total == 1


def test_the_photo_list_can_come_in_parts(stored: SyncSettings) -> None:
    index, _ = tools_for(stored)
    answers = run(
        stored,
        ({"t": "photos", "refs": [UUID_A], "more": True}, ()),
        ({"t": "photos", "refs": [UUID_B], "more": True}, ()),
        ({"t": "photos", "refs": [UUID_V]}, ()),
    )
    assert answers[1:4] == [
        {"t": "ok", "listed": 1},
        {"t": "ok", "listed": 2},
        {"t": "ok", "photos": 3, "forgotten": 0},
    ]
    assert answers[0]["photo_list_parts"] is True
    answers = run(
        stored,
        ({"t": "photos", "refs": [UUID_A], "more": True}, ()),
        ({"t": "photos", "refs": [], "prune": True}, ()),
    )
    assert answers[2] == {"t": "ok", "photos": 1, "forgotten": 2}
    assert index.search(MediaQuery(source="photos")).total == 1
    assert "listed" not in answers[-1]  # the done line holds counts only


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"ref": "../etc"}, "bad photo id"),
        ({"sha256": "0" * 64}, "does not match its hash"),
        ({"kind": "selfie"}, "bad photo kind"),
        ({"frames": [1.0]}, "frame times do not match"),
        ({"date": "yesterday"}, "bad photo date"),
        ({"cloud_id": "has space"}, "bad cloud id"),
    ],
)
def test_bad_photo_records_are_refused(
    tmp_path: Path, change: dict[str, Any], problem: str
) -> None:
    image = jpeg()
    answers = run(settings_for(tmp_path), ({**photo_header(UUID_A, image), **change}, (image,)))
    assert answers[1]["t"] == "error" and problem in answers[1]["error"]


def test_a_scope_can_take_in_or_leave_out_the_photos(stored: SyncSettings) -> None:
    index, tools = tools_for(stored)
    places = list_places(None, None, media=tools)
    assert [(p.id, p.kind, p.name, p.items) for p in places] == [
        (PHOTOS_PLACE, "photos", "Photos", 3)
    ]
    only_photos = Scope.of([PHOTOS_PLACE])
    assert only_photos.photos is True and only_photos.place_ids == [PHOTOS_PLACE]
    assert context_line(only_photos, {p.id: p for p in places}) == "search_only: Photos (library)"
    searched: list[list[str]] = []
    scoped = TurnScope(only_photos, {p.id: p for p in places}, searched.append)
    result = text_of(call(tools, "search_media", {"query": "ramen"}, scope=scoped))
    assert "<photo" in result and searched == [[PHOTOS_PLACE]]
    mail_only = TurnScope(Scope.of(["mail:gmail"]), {p.id: p for p in places})
    refused = text_of(call(tools, "search_media", {"source": "photos"}, scope=mail_only))
    assert "limited this message" in refused
    hit = index.search(MediaQuery(source="photos")).hits[0]
    assert "limited this message" in text_of(
        call(tools, "view_media", {"id": f"m{hit.id}"}, scope=mail_only)
    )
    assert "No files match" in text_of(
        call(tools, "search_media", {"query": "ramen"}, scope=mail_only)
    )


def test_the_prompt_tells_the_agent_about_the_library(stored: SyncSettings) -> None:
    _, tools = tools_for(stored)
    section = tools.prompt_section()
    assert "photo library (iCloud Photos, 3 photos and videos)" in section
    schema = next(t for t in tools.build(photos_tz()) if t.name == "search_media").input_schema
    assert {"photo_kind", "place", "people"} <= set(schema["properties"])


def photos_tz():  # noqa: ANN201
    from zoneinfo import ZoneInfo

    return ZoneInfo("Asia/Tokyo")


class FakeBucket:
    """Stands in for S3: presigned uploads land when `upload` is called."""

    def __init__(self) -> None:
        self.objects: dict[str, int] = {}
        self.presigned: list[tuple[str, str, int]] = []

    def put(self, key: str, data: bytes, content_type: str | None = None) -> None:
        self.objects[key] = len(data)

    def get(self, key: str) -> bytes:
        return b"x" * self.objects[key]

    def delete(self, key: str) -> None:
        self.objects.pop(key, None)

    def exists(self, key: str) -> bool:
        return key in self.objects

    def size(self, key: str) -> int | None:
        return self.objects.get(key)

    def presign_put(self, key: str, sha: str, size: int, ttl: int) -> tuple[str, dict[str, str]]:
        self.presigned.append((key, sha, size))
        return f"https://bucket.example/{key}?sig", {"x-amz-checksum-sha256": "b64"}


def test_originals_go_to_the_bucket_with_a_presigned_upload(
    stored: SyncSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    bucket = FakeBucket()
    library = open_library(stored)
    library.objects = bucket
    stats = photos.PhotoStats()

    def handle(header: dict[str, Any]) -> dict[str, Any]:
        return photos.handle(header, [], library, stats, store="s3")

    needed = handle({"t": "originals_needed"})
    assert set(needed["refs"]) == {UUID_A, UUID_B, UUID_V}
    sha = "ab" * 32
    url = handle({"t": "original_url", "ref": UUID_A, "sha256": sha, "bytes": 3_400_000})
    assert url["url"].startswith("https://bucket.example/o/ab/") and bucket.presigned
    not_there = handle({"t": "original_done", "ref": UUID_A, "sha256": sha, "bytes": 3_400_000})
    assert not_there["original"] is False  # nothing was uploaded yet
    bucket.objects[f"o/ab/{sha}"] = 3_400_000  # the Mac's PUT
    done = handle({"t": "original_done", "ref": UUID_A, "sha256": sha, "bytes": 3_400_000})
    assert done["original"] is True and stats.originals == 1
    assert UUID_A not in handle({"t": "originals_needed"})["refs"]
    again = handle({"t": "original_url", "ref": UUID_A, "sha256": sha, "bytes": 3_400_000})
    assert again["skip"] == "already kept"
    huge = handle({"t": "original_url", "ref": UUID_V, "sha256": sha, "bytes": 6 * 1024**3})
    assert huge["skip"] == "larger than 5 GB"
    off = photos.handle(
        {"t": "original_url", "ref": UUID_B, "sha256": sha, "bytes": 10},
        [],
        library,
        stats,
        store="local",
    )
    assert off["skip"] == "the bucket is not set up"
    library.index.close()


# ----- search by meaning (semantic/media_pass.py, search_media's about) -----

_MEANING_WORDS = {"licence": "license", "driving": "driver", "noodles": "ramen", "party": "cake"}


class WordEmbedder:
    """Bag of words in hashed slots (a few synonyms share one), like a tiny model."""

    model_id = "fake-1"

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.fail = False

    def embed(self, texts: list[str], kind: str = "document") -> Any:
        import numpy as np

        from sift_agent.semantic.model import DIMS

        if self.fail:
            raise OSError("embedding service unavailable")
        if kind == "document":
            self.texts += texts
        out = np.zeros((len(texts), DIMS), dtype=np.float32)
        for row, text in enumerate(texts):
            for word in text.lower().replace(":", " ").replace(",", " ").split():
                word = _MEANING_WORDS.get(word, word)
                out[row, int(hashlib.sha256(word.encode()).hexdigest(), 16) % DIMS] += 1.0
            out[row, 0] += 0.01
        return out / np.linalg.norm(out, axis=1, keepdims=True)


def embed_now(settings: SyncSettings, path: Path, embedder: WordEmbedder) -> Any:
    import time

    from sift_agent.semantic.media_pass import embed_media
    from sift_agent.semantic.store import VectorWriter

    index = MediaIndex.open(settings.media_index_path)
    store = VectorWriter.open(path, embedder.model_id)
    try:
        return embed_media(index, store, embedder, deadline=time.monotonic() + 60)
    finally:
        store.close()
        index.close()


def test_a_file_is_embedded_as_its_title_names_and_text() -> None:
    from sift_agent.semantic.media_pass import media_parts

    parts = media_parts("Photos · Japan 2026", "IMG_1.HEIC · Alex", "Place: Tokyo\n\nramen")
    assert parts == ["Photos · Japan 2026\nIMG_1.HEIC · Alex\nPlace: Tokyo\nramen"]
    parts = media_parts("Photos", "", "收據 " * 2000)
    assert len(parts) == 3 and all(p.startswith("Photos\n") for p in parts)


def test_the_media_pass_embeds_each_file_once_and_keeps_vectors_of_an_unchanged_rewrite(
    stored: SyncSettings, tmp_path: Path
) -> None:
    embedder = WordEmbedder()
    first = embed_now(stored, tmp_path / "v.db", embedder)
    assert (first.embedded, first.total, first.pending, first.error) == (3, 3, 0, None)
    assert any("DRIVER LICENSE" in text and "Expires" in text for text in embedder.texts)
    assert embed_now(stored, tmp_path / "v.db", embedder).embedded == 0
    # The same details sent again rewrite the row under a new id: its vectors move.
    header = photo_header(UUID_A, b"")
    run(stored, ({**{k: v for k, v in header.items() if k != "frames"}, "t": "photo_meta"}, ()))
    again = embed_now(stored, tmp_path / "v.db", embedder)
    assert (again.embedded, again.unchanged, again.removed) == (0, 1, 0)
    # New people named: new text, new vectors; the old ones go.
    header = photo_header(UUID_A, b"", people=["Alex Chen", "Mom"])
    run(stored, ({**{k: v for k, v in header.items() if k != "frames"}, "t": "photo_meta"}, ()))
    changed = embed_now(stored, tmp_path / "v.db", embedder)
    assert (changed.embedded, changed.unchanged, changed.removed) == (1, 0, 1)


def meaning_tools(settings: SyncSettings, path: Path, embedder: WordEmbedder) -> MediaTools:
    from sift_agent.semantic.search import MeaningSearch

    index = MediaIndex.open(settings.media_index_path)
    return MediaTools(index, settings.media_previews_dir, meaning=MeaningSearch(path, embedder))


def schema_of(tools: MediaTools) -> dict[str, Any]:
    return next(t for t in tools.build(photos_tz()) if t.name == "search_media").input_schema


def test_search_media_offers_about_only_once_files_have_vectors(
    stored: SyncSettings, tmp_path: Path
) -> None:
    embedder = WordEmbedder()
    tools = meaning_tools(stored, tmp_path / "v.db", embedder)
    assert "about" not in schema_of(tools)["properties"]
    assert "search_media's about" not in tools.prompt_section()
    embed_now(stored, tmp_path / "v.db", embedder)
    tools = meaning_tools(stored, tmp_path / "v.db", embedder)  # a fresh reader sees them
    assert "about" in schema_of(tools)["properties"]
    assert "search_media's about" in tools.prompt_section()


def test_about_finds_a_photo_by_meaning_within_the_filters(
    stored: SyncSettings, tmp_path: Path
) -> None:
    embedder = WordEmbedder()
    embed_now(stored, tmp_path / "v.db", embedder)
    tools = meaning_tools(stored, tmp_path / "v.db", embedder)
    found = text_of(call(tools, "search_media", {"about": "my driving licence", "limit": 1}))
    assert "closest in meaning" in found and 'kind="screenshot"' in found
    assert "D1234567" in found  # the photo's text is kept as read
    videos = text_of(call(tools, "search_media", {"about": "noodles", "photo_kind": "video"}))
    assert "closest in meaning" in videos and videos.count("<photo ") == 1
    assert 'kind="video"' in videos
    # A scope without the photos leaves them out of the ranking too.
    places = list_places(None, None, media=tools)
    mail_only = TurnScope(Scope.of(["mail:gmail"]), {p.id: p for p in places})
    assert "No files match these filters" in text_of(
        call(tools, "search_media", {"about": "my driving licence"}, scope=mail_only)
    )


def test_media_about_falls_back_to_keywords_when_the_service_is_down(
    stored: SyncSettings, tmp_path: Path
) -> None:
    embedder = WordEmbedder()
    embed_now(stored, tmp_path / "v.db", embedder)
    tools = meaning_tools(stored, tmp_path / "v.db", embedder)
    embedder.fail = True
    found = text_of(call(tools, "search_media", {"about": "ramen"}))
    assert "not available right now; these are keyword matches" in found
    assert UUID_A[:8] not in found and "<photo" in found


def test_status_commands_count_the_library_without_details(
    stored: SyncSettings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from sift_agent.mailcli import _embed_status, _media_status

    embed_now(stored, stored.vectors_path, WordEmbedder())
    _media_status(stored)
    out = capsys.readouterr().out
    status = json.loads(out)
    assert status["photos"] == {
        "photo": {"items": 1, "originals_kept": 0},
        "screenshot": {"items": 1, "originals_kept": 0},
        "video": {"items": 1, "originals_kept": 0},
    }
    _embed_status(stored)
    embed = capsys.readouterr().out
    counts = json.loads(embed)
    assert (counts["files"], counts["files_with_vectors"], counts["files_pending"]) == (3, 3, 0)
    for private in ("Alex", "Tokyo", "Japan", "D1234567", "ramen", "IMG_"):
        assert private not in out and private not in embed
