"""`make collect-photos` on the Mac (photos/collect.py), with a fake photo helper and the real
server side (import-bundle) over pipes. No Photos library is read: the library, its photos
and their details are made up here."""

from __future__ import annotations

import argparse
import io
import os
import threading
import wave
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from sift_agent.chats.bundle import MAX_HEADER_BYTES, import_bundle, write_record
from sift_agent.chats.collect import load_state
from sift_agent.config import SyncSettings
from sift_agent.media.index import MediaIndex, MediaQuery
from sift_agent.photos import collect
from sift_agent.photos.apple import AppleInfo, read_library
from sift_agent.photos.collect import (
    LibraryItem,
    Maker,
    Run,
    Session,
    library_items,
    plan,
    print_check,
    send_all,
    send_originals,
)
from sift_agent.photos.helper import HelperError

DINNER = "6F1C2B9A-0D3E-4C5B-8A7F-1E2D3C4B5A69"
LICENCE = "9A8B7C6D-5E4F-4A3B-9C2D-1E0F9A8B7C6D"
PARTY = "11112222-3333-4444-5555-666677778888"
SECRET = "AAAABBBB-CCCC-DDDD-EEEE-FFFF00001111"
BROKEN = "22223333-4444-5555-6666-777788889999"
T = 1_780_000_000_000


def jpeg(color: str, size: tuple[int, int] = (1600, 1200)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "JPEG")
    return out.getvalue()


def wav(path: Path, seconds: float = 2.0) -> None:
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(16000)
        out.writeframes(b"\x10\x20" * int(16000 * seconds))


LIBRARY = [
    {"id": f"{DINNER}/L0/001", "uuid": DINNER, "kind": "image", "subtypes": ["live"],
     "created": T, "modified": T, "width": 4032, "height": 3024, "duration": 0,
     "favorite": True, "burst": False},
    {"id": f"{LICENCE}/L0/001", "uuid": LICENCE, "kind": "image", "subtypes": ["screenshot"],
     "created": T - 1000, "modified": T - 1000, "width": 1170, "height": 2532, "duration": 0,
     "favorite": False, "burst": False},
    {"id": f"{PARTY}/L0/001", "uuid": PARTY, "kind": "video", "subtypes": [],
     "created": T - 2000, "modified": T - 2000, "width": 1920, "height": 1080, "duration": 42.5,
     "favorite": False, "burst": False},
    {"id": f"{SECRET}/L0/001", "uuid": SECRET, "kind": "image", "subtypes": [],
     "created": T - 3000, "modified": T - 3000, "width": 100, "height": 100, "duration": 0,
     "favorite": False, "burst": False},
    {"id": f"{BROKEN}/L0/001", "uuid": BROKEN, "kind": "image", "subtypes": [],
     "created": T - 4000, "modified": T - 4000, "width": 100, "height": 100, "duration": 0,
     "favorite": False, "burst": False},
]  # fmt: skip
APPLE = {
    DINNER: AppleInfo(
        DINNER,
        name="IMG_4521.HEIC",
        people=("Alex Chen",),
        place="Shibuya, Tokyo, Japan",
        labels=("food", "ramen"),
        albums=("Japan 2026",),
        uti="public.heic",
        size=3_400_000,
    ),
    LICENCE: AppleInfo(LICENCE, name="IMG_0001.PNG", labels=("document",), uti="public.png"),
    PARTY: AppleInfo(PARTY, name="IMG_0042.MOV", labels=("cake",), uti="com.apple.quicktime-movie"),
    SECRET: AppleInfo(SECRET, hidden=True),
    BROKEN: AppleInfo(BROKEN),
}


class FakeHelper:
    """Answers like photokit-helper, from the made-up library above."""

    def __init__(self, library: list[dict[str, Any]] | None = None) -> None:
        self.library = library if library is not None else [dict(i) for i in LIBRARY]
        self.calls: list[str] = []
        self.no_cloud_ids = False

    def items(self):  # noqa: ANN201
        yield from self.library

    def call(self, cmd: str, **fields: Any) -> dict[str, Any]:
        self.calls.append(cmd)
        if cmd == "cloud_ids":
            if self.no_cloud_ids:
                return {"map": {}}
            return {"map": {i: f"{i.split('/')[0]}:001:cloud" for i in fields["ids"]}}
        if cmd == "render":
            if fields["id"].startswith(BROKEN):
                raise HelperError("Photos could not give the image (PHPhotosErrorDomain 3164)")
            color = {DINNER: "navy", LICENCE: "white", PARTY: "red"}[fields["id"].split("/")[0]]
            Path(fields["out"]).write_bytes(jpeg(color))
            return {"ok": True, "ms": 400, "in_cloud": True, "bytes": 1000}
        if cmd == "ocr":
            name = Path(fields["path"]).name
            if name.startswith("frame-"):
                return {"text": "HAPPY BIRTHDAY"}
            return {"text": self.ocr_text}
        if cmd == "video":
            folder = Path(fields["dir"])
            folder.mkdir(parents=True, exist_ok=True)
            frames = []
            for n, color in enumerate(("blue", "green"), start=1):
                path = folder / f"frame-0{n}.jpg"
                path.write_bytes(jpeg(color, (1280, 720)))
                frames.append({"t": float(n * 7), "path": str(path)})
            wav(folder / "audio.wav")
            audio = {"path": str(folder / "audio.wav"), "seconds": 2.0, "rms": 0.05}
            return {"ok": True, "frames": frames, "audio": audio, "ms": 900, "fetch_ms": 500}
        if cmd == "original":
            path = Path(fields["dir"]) / "original.heic"
            path.write_bytes(b"heic original " * 100)
            return {"ok": True, "path": str(path)}
        raise HelperError("unknown command")

    ocr_text = "DRIVER LICENSE No. D1234567"

    def close(self) -> None:
        pass


class FakeTranscriber:
    def __init__(self) -> None:
        self.calls = 0

    def transcribe(self, path: Path, audio: dict | None = None) -> tuple[str, str]:
        assert path.exists()
        self.calls += 1
        return "en", "Happy birthday Alex, let's cut the cake."

    def problem(self) -> None:
        return None


def items_of(helper: FakeHelper) -> list[LibraryItem]:
    items, _ = library_items(helper, APPLE)  # type: ignore[arg-type]
    collect.add_cloud_ids(helper, items)  # type: ignore[arg-type]
    return items


class Server:
    """import-bundle in a thread, wired to the Mac side by OS pipes."""

    def __init__(self, settings: SyncSettings) -> None:
        to_server_r, to_server_w = os.pipe()
        from_server_r, from_server_w = os.pipe()
        self.stdin = os.fdopen(to_server_w, "wb")
        self.stdout = os.fdopen(from_server_r, "rb")
        src, out = os.fdopen(to_server_r, "rb"), os.fdopen(from_server_w, "wb")

        def run() -> None:
            try:
                self.code = import_bundle(settings, src, out)
            finally:
                out.close()
                src.close()

        self.thread = threading.Thread(target=run)
        self.thread.start()

    def session(self) -> Session:
        return Session(self.stdin, self.stdout)


def send_library(
    settings: SyncSettings, state: dict[str, Any], helper: FakeHelper, **kw: Any
) -> collect.Report:
    server = Server(settings)
    lines: list[str] = []
    run = Run(server.session, state, None, lines.append)
    items, _ = library_items(helper, APPLE)  # type: ignore[arg-type]
    work = plan(items, state, everything=kw.pop("everything", False))
    collect.add_cloud_ids(helper, work.full + work.details)  # type: ignore[arg-type]  # as the command does
    maker = Maker(lambda: helper, transcriber=kw.pop("transcriber", FakeTranscriber()))  # type: ignore[arg-type,return-value]
    send_all(run, maker, work, workers=kw.pop("workers", 2))
    if kw.pop("full_list", True):
        run.send_list([i.uuid for i in items], prune=kw.pop("prune", False))
    report = run.finish()
    server.thread.join(timeout=30)
    return report


@pytest.fixture
def settings(tmp_path: Path) -> SyncSettings:
    return SyncSettings(data_dir=tmp_path / "server", media_store="local")


def test_the_library_leaves_out_hidden_items_and_names_kinds() -> None:
    items, left_out = library_items(FakeHelper(), APPLE)  # type: ignore[arg-type]
    assert [(i.uuid, i.kind) for i in items] == [
        (DINNER, "photo"),
        (LICENCE, "screenshot"),
        (PARTY, "video"),
        (BROKEN, "photo"),
    ]
    assert left_out["hidden"] == 1
    trash = {**APPLE, DINNER: AppleInfo(DINNER, in_trash=True)}
    shared = {**APPLE, LICENCE: AppleInfo(LICENCE, shared_album=True)}
    assert library_items(FakeHelper(), trash)[1]["deleted"] == 1  # type: ignore[arg-type]
    assert library_items(FakeHelper(), shared)[1]["shared album"] == 1  # type: ignore[arg-type]
    assert library_items(FakeHelper(), None)[0][3].uuid == SECRET  # type: ignore[arg-type]


class BrokenTranscriber(FakeTranscriber):
    def transcribe(self, path: Path, audio: dict | None = None) -> tuple[str, str]:
        raise UnicodeDecodeError("utf-8", b"\xe9", 0, 1, "invalid continuation byte")


def test_an_unexpected_error_fails_that_item_only(settings: SyncSettings) -> None:
    state: dict[str, Any] = {"photos": {}}
    report = send_library(settings, state, FakeHelper(), transcriber=BrokenTranscriber())
    assert report.error is None, report.error
    assert (report.photos, report.videos, report.failed) == (2, 0, 2)
    assert report.failures["unexpected UnicodeDecodeError"] == 1
    assert len(state["photos"]) == 2  # the video is tried again next run


def test_photos_reach_the_server_once_with_text_frames_and_speech(
    settings: SyncSettings,
) -> None:
    state: dict[str, Any] = {"photos": {}}
    transcriber = FakeTranscriber()
    report = send_library(settings, state, FakeHelper(), transcriber=transcriber)
    assert report.error is None, report.error
    assert (report.photos, report.videos, report.failed) == (2, 1, 1)
    assert report.failures == {"Photos could not give the image (PHPhotosErrorDomain 3164)": 1}
    assert report.acked == 3 and transcriber.calls == 1
    assert len(state["photos"]) == 3  # the failed one is tried again next run
    assert all(DINNER not in key for key in state["photos"])  # ids are hashed
    index = MediaIndex.open(settings.media_index_path)
    found = index.search(MediaQuery(source="photos"), limit=10)
    assert found.total == 3
    video = index.search(MediaQuery(photo_kind="video")).hits[0]
    _, text = index.get(video.id)
    assert "Speech:\nHappy birthday Alex" in text and "On screen:\nHAPPY BIRTHDAY" in text
    meta = index.photo_metas([video.id])[video.id]
    assert meta.frames == (7.0, 14.0) and meta.cloud_id == f"{PARTY}:001:cloud"
    assert meta.language == "en"
    licence = index.search(MediaQuery(text="D1234567")).hits[0]
    assert licence.ref == LICENCE
    dinner = index.photo(DINNER)
    assert dinner is not None
    dinner_meta = index.photo_metas([dinner.media_id])[dinner.media_id]
    assert dinner_meta.subtypes == ("live",) and dinner_meta.favorite
    hit = index.search(MediaQuery(people="alex")).hits[0]
    assert hit.name == "IMG_4521.HEIC" and hit.bytes == 3_400_000 and hit.mime == "image/heic"
    index.close()

    again = send_library(settings, state, FakeHelper())
    assert (again.photos, again.videos, again.details) == (0, 0, 0)
    assert again.failed == 1  # only the broken one is tried again


def test_a_face_named_later_sends_details_only(settings: SyncSettings) -> None:
    state: dict[str, Any] = {"photos": {}}
    send_library(settings, state, FakeHelper())
    APPLE[LICENCE] = AppleInfo(LICENCE, name="IMG_0001.PNG", people=("Mom",), uti="public.png")
    try:
        helper = FakeHelper()
        report = send_library(settings, state, helper)
    finally:
        APPLE[LICENCE] = AppleInfo(
            LICENCE, name="IMG_0001.PNG", labels=("document",), uti="public.png"
        )
    assert report.details == 1 and report.photos == 0
    assert helper.calls.count("render") == 1  # only the broken photo is rendered again
    index = MediaIndex.open(settings.media_index_path)
    assert index.search(MediaQuery(people="mom")).hits[0].ref == LICENCE
    index.close()


def test_a_second_run_with_no_changes_sends_nothing(settings: SyncSettings) -> None:
    state: dict[str, Any] = {"photos": {}}
    send_library(settings, state, FakeHelper())
    helper = FakeHelper()
    report = send_library(settings, state, helper)
    assert report.photos == 0 and report.videos == 0 and report.details == 0
    assert helper.calls.count("render") == 1  # only the broken photo is tried again


def test_an_item_without_a_cloud_id_sends_its_details_again(settings: SyncSettings) -> None:
    state: dict[str, Any] = {"photos": {}}
    helper = FakeHelper()
    helper.no_cloud_ids = True
    send_library(settings, state, helper)
    report = send_library(settings, state, FakeHelper())
    assert report.photos == 0 and report.details > 0
    third = send_library(settings, state, FakeHelper())
    assert third.details == 0


def test_an_edited_photo_is_sent_again(settings: SyncSettings) -> None:
    state: dict[str, Any] = {"photos": {}}
    send_library(settings, state, FakeHelper())
    helper = FakeHelper()
    helper.library[0]["modified"] = T + 60_000
    report = send_library(settings, state, helper)
    assert report.photos == 1 and report.videos == 0


def test_deleted_photos_are_forgotten_only_with_a_full_list(settings: SyncSettings) -> None:
    state: dict[str, Any] = {"photos": {}}
    send_library(settings, state, FakeHelper())
    fewer = FakeHelper([i for i in LIBRARY if i["uuid"] in (DINNER, BROKEN)])
    refused = send_library(settings, state, fewer)
    assert refused.error and "PRUNE=1" in refused.error  # 2 of 3 would go
    pruned = send_library(settings, state, fewer, prune=True)
    assert pruned.error is None and pruned.forgotten == 2
    index = MediaIndex.open(settings.media_index_path)
    assert index.search(MediaQuery(source="photos")).total == 1
    index.close()


def test_a_big_photo_list_goes_in_parts(
    settings: SyncSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    state: dict[str, Any] = {"photos": {}}
    send_library(settings, state, FakeHelper())
    monkeypatch.setattr(collect, "LIST_PART", 1)
    fewer = FakeHelper([i for i in LIBRARY if i["uuid"] in (DINNER, BROKEN, PARTY)])
    refused = send_library(settings, state, fewer)
    assert refused.error and "forget 1 of 3" in refused.error  # all parts counted, not the last
    report = send_library(settings, state, fewer, prune=True)
    assert report.error is None and report.forgotten == 1  # the licence, in no part
    index = MediaIndex.open(settings.media_index_path)
    assert index.search(MediaQuery(source="photos")).total == 2
    index.close()


def test_a_real_library_list_fits_in_its_parts() -> None:
    sent: list[bytes] = []

    class FakeSession:
        list_parts = True

        def send(self, header: dict, *blocks: bytes) -> None:
            stream = io.BytesIO()
            write_record(stream, header, *blocks)
            sent.append(stream.getvalue())

        def pending(self):  # noqa: ANN201
            return iter(())

    run = Run(lambda: FakeSession(), {"photos": {}}, None, lambda line: None)  # type: ignore[arg-type,return-value]
    run.send_list([f"{n:08X}-0D3E-4C5B-8A7F-1E2D3C4B5A69" for n in range(32_000)], prune=False)
    assert len(sent) == 7
    assert all(len(record.split(b"\n")[0]) < MAX_HEADER_BYTES // 4 for record in sent)


def test_an_old_server_skips_a_big_list(settings: SyncSettings) -> None:
    lines: list[str] = []

    class OldSession:
        list_parts = False
        sent = 0

        def send(self, header: dict, *blocks: bytes) -> None:
            OldSession.sent += 1

    run = Run(lambda: OldSession(), {"photos": {}}, None, lines.append)  # type: ignore[arg-type,return-value]
    run.send_list(["A" * 36] * (collect.LIST_PART + 1), prune=False)
    assert OldSession.sent == 0 and run.report.error is None
    assert "make deploy" in lines[0]


def test_originals_are_uploaded_with_the_servers_url() -> None:
    class FakeSession:
        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []

        def request(self, header: dict, answer: str, on_other: Any) -> dict[str, Any]:
            self.sent.append(header)
            if answer == "originals":
                return {"t": "originals", "refs": [PARTY, DINNER, "not-in-library-0000"]}
            if header["ref"] == PARTY:
                return {"t": "original_url", "photo": PARTY, "skip": "larger than 5 GB"}
            return {
                "t": "original_url",
                "photo": DINNER,
                "url": "https://s3/x",
                "headers": {"a": "b"},
            }

        def send(self, header: dict, *blocks: bytes) -> None:
            self.sent.append(header)

        def pending(self):  # noqa: ANN201
            return iter(())

    session = FakeSession()
    run = Run(lambda: session, {"photos": {}}, None, lambda line: None)  # type: ignore[arg-type,return-value]
    uploads: list[tuple[int, str, dict]] = []
    items = {i.uuid: i for i in items_of(FakeHelper())}
    send_originals(
        run,
        FakeHelper(),  # type: ignore[arg-type]
        items,
        limit=None,
        upload=lambda path, url, headers: uploads.append((path.stat().st_size, url, headers)),
    )
    assert uploads == [(1400, "https://s3/x", {"a": "b"})]
    assert run.report.originals == 1 and run.report.originals_skipped == {"larger than 5 GB": 1}
    done = session.sent[-1]
    assert done["t"] == "original_done" and done["ref"] == DINNER and done["bytes"] == 1400


def test_check_shows_counts_but_no_names_places_or_text(
    capsys: pytest.CaptureFixture[str],
) -> None:
    helper = FakeHelper()
    items = items_of(helper)
    code = print_check(
        helper,  # type: ignore[arg-type]
        items,
        {"hidden": 1, "deleted": 0, "shared album": 0, "audio or other": 0},
        access="authorized",
        apple_report=None,
        apple_problem="osxphotos is not installed",
        transcriber=FakeTranscriber(),  # type: ignore[arg-type]
        binary=Path("/nonexistent"),
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "Library: 4 items to collect (photos 2, screenshots 1, videos 1)" in out
    assert "Left out: hidden 1." in out and "Videos: 1, 1 minutes in all." in out
    assert "speech: 40 characters, language en" in out
    for private in ("Alex", "Shibuya", "Tokyo", "ramen", "D1234567", "Happy", "IMG_4521"):
        assert private not in out


def test_photos_own_details_are_read_without_unnamed_faces() -> None:
    class Place:
        name = "Shibuya, Tokyo, Japan"

    class Photo:
        uuid = DINNER
        original_filename = "IMG_4521.HEIC"
        persons = ["Alex Chen", "_UNKNOWN_"]
        place = Place()
        labels = ["food", "ramen"]
        albums = ["Japan 2026"]
        title = "First night"
        description = ""
        keywords = ["trip"]
        hidden = False
        intrash = False
        shared = False
        shared_library = True
        ismissing = True
        uti_original = "public.heic"
        original_filesize = 3_400_000

    class DB:
        def photos(self, intrash: bool = False) -> list[Any]:
            return [] if intrash else [Photo()]

    found, report = read_library(db=DB())
    info = found[DINNER]
    assert info.people == ("Alex Chen",) and info.place == "Shibuya, Tokyo, Japan"
    assert info.caption == "First night · trip" and info.size == 3_400_000
    assert (report.people_named, report.shared_library, report.missing) == (1, 1, 1)


def test_the_command_needs_a_server_to_send(capsys: pytest.CaptureFixture[str]) -> None:
    from sift_agent.chatcli import run

    args = argparse.Namespace(
        command="collect-photos", check=False, preview=False, host=None, remote_command=None
    )
    assert run(args) == 2
    assert "--host" in capsys.readouterr().err


def test_a_fresh_state_file_has_no_photos(tmp_path: Path) -> None:
    assert load_state(tmp_path / "none.json").get("photos") in (None, {})
