"""Media: storage, previews and text, the index, the library and the tools."""

from __future__ import annotations

import asyncio
import io
import json
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from PIL import Image

from sift_agent.__main__ import main
from sift_agent.config import SyncSettings
from sift_agent.media.derive import derive, guess_mime, kind_of
from sift_agent.media.index import MediaIndex, MediaQuery, MediaRef
from sift_agent.media.library import MediaConfigError, MediaLibrary, open_library
from sift_agent.media.objects import LocalObjectStore, ObjectStoreError
from sift_agent.media.tools import ALLOWED_TOOLS, MediaToolkitSource, MediaTools
from sift_agent.toolkit import TurnToolkit

from .media_samples import PDF

T0 = datetime(2025, 3, 10, 18, 30, tzinfo=UTC)


def jpeg(width: int = 1600, height: int = 1200, color: str = "red") -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (width, height), color).save(out, "JPEG")
    return out.getvalue()


def ref(ref_id: str, **fields: object) -> MediaRef:
    values: dict[str, object] = {
        "source": "mail",
        "owner": "gmail",
        "ref": ref_id,
        "date": T0,
        "sender": "Sam Rivera <sam@mailbox.example>",
        "name": "summit.jpg",
        "title": "Photos from the hike",
    }
    values.update(fields)
    return MediaRef(**values)  # type: ignore[arg-type]


@pytest.fixture
def library(tmp_path: Path) -> MediaLibrary:
    index = MediaIndex.open(tmp_path / "media.db")
    return MediaLibrary(
        index,
        previews=tmp_path / "media" / "previews",
        objects=LocalObjectStore(tmp_path / "objects"),
    )


# ----- storage -----


def test_the_local_store_keeps_keys_inside_its_folder(tmp_path: Path) -> None:
    store = LocalObjectStore(tmp_path / "objects")
    store.put("o/ab/x", b"data")

    assert store.get("o/ab/x") == b"data" and store.exists("o/ab/x")
    with pytest.raises(ObjectStoreError):
        store.put("../escape", b"no")
    store.delete("o/ab/x")
    assert not store.exists("o/ab/x")


# ----- previews and text -----


def test_a_photo_gets_a_small_webp_preview() -> None:
    derived = derive(jpeg(), name="IMG_1.JPG")

    assert (derived.kind, derived.mime, derived.width, derived.height) == (
        "image",
        "image/jpeg",
        1600,
        1200,
    )
    assert derived.preview is not None
    with Image.open(io.BytesIO(derived.preview)) as preview:
        assert preview.format == "WEBP" and max(preview.size) == 512


def test_a_pdf_gets_its_first_page_and_its_text() -> None:
    derived = derive(PDF, name="lease.pdf", mime="application/octet-stream")

    assert (derived.kind, derived.pages) == ("pdf", 1)
    assert derived.text == "Lease renewal 2025"
    assert derived.preview is not None


def test_a_broken_file_keeps_its_kind_and_gets_no_preview() -> None:
    assert derive(b"not an image", name="x.png") == derive(b"not an image", name="x.png")
    broken = derive(b"not an image", name="x.png")
    assert (broken.kind, broken.preview, broken.text) == ("image", None, "")
    assert derive(b"%PDF-garbage", name="x.pdf").preview is None


def test_text_files_have_their_links_and_codes_cleaned() -> None:
    derived = derive(
        b"Notes https://example.com/reset?token=abc\nVerification code: 482913",
        name="notes.txt",
    )
    assert "example.com" in derived.text and "token=abc" not in derived.text
    assert "482913" not in derived.text


def test_mime_types_and_kinds() -> None:
    assert guess_mime("scan.PDF", "application/octet-stream") == "application/pdf"
    assert guess_mime("a.bin", "image/png; name=a.png") == "image/png"
    assert kind_of("video/mp4") == "video"
    assert kind_of("application/zip") == "other"


# ----- the library -----


def test_a_file_sent_twice_is_stored_once_as_it_is(library: MediaLibrary, tmp_path: Path) -> None:
    photo = jpeg()
    first = library.add(photo, ref("e1"))
    again = library.add(photo, ref("e2", title="Fwd: Photos from the hike"))

    assert first.new and not again.new and first.item_id == again.item_id
    assert first.stored and again.stored
    objects = [p for p in (tmp_path / "objects").rglob("*") if p.is_file()]
    assert len(objects) == 1
    assert objects[0].read_bytes() == photo
    key = objects[0].relative_to(tmp_path / "objects").as_posix()
    assert library.original(key) == photo
    assert len(list((tmp_path / "media" / "previews").rglob("*.webp"))) == 1


def test_without_storage_a_file_keeps_its_preview_and_text_only(tmp_path: Path) -> None:
    library = MediaLibrary(MediaIndex.open(tmp_path / "media.db"), previews=tmp_path / "p")

    added = library.add(PDF, ref("e1", name="lease.pdf"))

    assert not added.stored
    hit = library.index.search(MediaQuery(text="renewal")).hits[0]
    assert (hit.kind, hit.stored, hit.name) == ("pdf", False, "lease.pdf")


def test_a_failed_upload_records_nothing(tmp_path: Path) -> None:
    class Failing(LocalObjectStore):
        def put(self, key: str, data: bytes, content_type: str | None = None) -> None:
            raise ObjectStoreError("S3 upload failed (EndpointConnectionError)")

    library = MediaLibrary(
        MediaIndex.open(tmp_path / "media.db"),
        previews=tmp_path / "p",
        objects=Failing(tmp_path / "objects"),
    )

    with pytest.raises(ObjectStoreError):
        library.add(jpeg(), ref("e1"))
    assert library.index.search(MediaQuery()).total == 0
    assert not library.index.has_refs("mail", "gmail", "e1")
    assert not [f for f in (tmp_path / "p").rglob("*") if f.is_file()]  # its preview is gone


def test_a_failed_preview_uploads_nothing(tmp_path: Path) -> None:
    (tmp_path / "p").write_text("not a folder")
    library = MediaLibrary(
        MediaIndex.open(tmp_path / "media.db"),
        previews=tmp_path / "p",
        objects=LocalObjectStore(tmp_path / "objects"),
    )

    with pytest.raises(OSError):
        library.add(jpeg(), ref("e1"))
    assert not (tmp_path / "objects").exists() or not any((tmp_path / "objects").rglob("*"))
    assert library.index.search(MediaQuery()).total == 0


def test_previews_are_group_readable_without_setting_the_setgid_bit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sync job runs with RestrictSUIDSGID=yes: a chmod naming the setgid bit fails."""
    shared = tmp_path / "sift-mail"
    shared.mkdir()
    shared.chmod(0o2770)
    if not shared.stat().st_mode & stat.S_ISGID:
        pytest.skip("this filesystem does not keep the setgid bit")
    real_chmod = os.chmod

    def restricted_chmod(path: object, mode: int, *args: object, **kwargs: object) -> None:
        if mode & (stat.S_ISGID | stat.S_ISUID):
            raise PermissionError(1, "Operation not permitted")
        real_chmod(path, mode, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "chmod", restricted_chmod)
    previous = os.umask(0o077)  # the sync job's UMask
    try:
        library = MediaLibrary(
            MediaIndex.open(tmp_path / "media.db"),
            previews=shared / "media" / "previews",
            objects=LocalObjectStore(tmp_path / "objects"),
        )
        added = library.add(jpeg(), ref("e1"))
    finally:
        os.umask(previous)

    assert added.stored
    preview = next((shared / "media" / "previews").rglob("*.webp"))
    assert stat.S_IMODE(preview.stat().st_mode) == 0o640
    for folder in (shared / "media", shared / "media" / "previews", preview.parent):
        assert folder.stat().st_mode & 0o050 == 0o050, folder


def test_removing_the_last_appearance_deletes_the_file(
    library: MediaLibrary, tmp_path: Path
) -> None:
    photo = jpeg()
    library.add(photo, ref("e1"))
    library.add(photo, ref("e2"))
    library.add(PDF, ref("e3", name="lease.pdf"))

    library.index.remove_refs("mail", "gmail", ["e1"])
    assert library.collect_garbage() == 0  # e2 still has the photo
    library.index.remove_refs("mail", "gmail", ["e2"])
    assert library.collect_garbage() == 1

    assert len([p for p in (tmp_path / "objects").rglob("*") if p.is_file()]) == 1
    assert len(list((tmp_path / "media" / "previews").rglob("*.webp"))) == 1
    assert [h.name for h in library.index.search(MediaQuery()).hits] == ["lease.pdf"]


def test_open_library_needs_a_bucket_for_s3(tmp_path: Path) -> None:
    base = {"data_dir": tmp_path}
    with pytest.raises(MediaConfigError):
        open_library(SyncSettings(**base, media_store="s3"))  # type: ignore[arg-type]
    library = open_library(SyncSettings(**base, media_store="local"))  # type: ignore[arg-type]
    assert library.add(jpeg(), ref("e1")).stored
    assert library.objects is not None
    off = open_library(SyncSettings(data_dir=tmp_path / "off"))
    assert off.objects is None


# ----- the index -----


def test_search_by_name_caption_subject_sender_and_text(library: MediaLibrary) -> None:
    library.add(
        jpeg(color="blue"), ref("e1", name="IMG_2201.jpg", caption="menu at Little Lantern")
    )
    library.add(PDF, ref("e2", name="lease.pdf", title="Your lease", sender="Maple Grove"))
    library.add(
        jpeg(color="green"),
        ref("w1", source="chat", owner="whatsapp-sam", name="", caption="", title="Sam Rivera"),
    )
    index = library.index

    def names(**query: object) -> list[str]:
        return [h.name or h.title for h in index.search(MediaQuery(**query)).hits]  # type: ignore[arg-type]

    assert names(text="lantern menu") == ["IMG_2201.jpg"]
    assert names(text="renewal") == ["lease.pdf"]  # text inside the PDF
    assert names(text="maple") == ["lease.pdf"]
    assert names(kind="pdf") == ["lease.pdf"]
    assert names(source="chat") == ["Sam Rivera"]
    assert names(sender="maple") == ["lease.pdf"]
    assert names(after=T0 + timedelta(days=1)) == []


def test_search_finds_chinese_words_inside_text(library: MediaLibrary) -> None:
    library.add(jpeg(), ref("e1", name="", caption="媽媽生日的蛋糕照片", title=""))

    hits = library.index.search(MediaQuery(text="蛋糕")).hits

    assert len(hits) == 1 and "蛋糕" in hits[0].snippet


def test_an_index_from_nothing_is_absent_for_readers(tmp_path: Path) -> None:
    assert MediaIndex.open_readonly(tmp_path / "media.db") is None
    MediaIndex.open(tmp_path / "media.db").close()
    reader = MediaIndex.open_readonly(tmp_path / "media.db")
    assert reader is not None and reader.overview() == []


# ----- the tools -----


def test_search_and_view_media_show_details_text_and_the_preview(
    library: MediaLibrary, tmp_path: Path
) -> None:
    library.add(PDF, ref("e2", name="lease <b>.pdf", title="Your lease", sender="Maple Grove"))
    tools = MediaTools(library.index, tmp_path / "media" / "previews")

    found = asyncio.run(tools.call("search_media", {"query": "renewal"}, "America/Los_Angeles"))
    text = found["content"][0]["text"]
    assert text.startswith("Note: these files")
    assert 'id="m1"' in text and 'kind="pdf"' in text and "<b>" not in text

    viewed = asyncio.run(tools.call("view_media", {"id": "m1"}))
    kinds = [part["type"] for part in viewed["content"]]
    assert kinds == ["text", "image"]
    assert "Lease renewal 2025" in viewed["content"][0]["text"]
    assert viewed["content"][1]["mimeType"] == "image/webp"

    missing = asyncio.run(tools.call("view_media", {"id": "m99"}))
    assert missing.get("is_error")


def test_the_turn_gets_the_media_tools_once_a_file_is_indexed(
    library: MediaLibrary, tmp_path: Path
) -> None:
    path, previews = tmp_path / "media.db", tmp_path / "media" / "previews"
    clock = [0.0]
    source = MediaToolkitSource(path, previews, clock=lambda: clock[0])
    assert source() is None  # empty index: no tools

    library.add(jpeg(), ref("e1"))
    clock[0] += 31
    tools = source()

    assert tools is not None
    toolkit = TurnToolkit(None, None, media=tools)
    assert set(toolkit.allowed_tools) == set(ALLOWED_TOOLS)
    prompt = toolkit.prompt_section()
    assert "search_media" in prompt and "email attachments" in prompt
    reply = asyncio.run(toolkit.call("view_media", {"id": "m1"}))
    assert "[preview image]" in reply
    source.close()


def test_media_tools_can_be_switched_off(tmp_path: Path) -> None:
    assert MediaToolkitSource(tmp_path / "media.db", tmp_path, enabled=False)() is None


# ----- operations -----


def test_media_status_reports_counts_and_sizes_without_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SIFT_DATA_DIR", str(tmp_path))
    library = MediaLibrary(
        MediaIndex.open(tmp_path / "media.db"), previews=tmp_path / "media" / "previews"
    )
    library.add(jpeg(), ref("e1"))
    library.add(PDF, ref("e2", name="lease.pdf"), mime="application/pdf")
    library.index.close()

    assert main(["media-status"]) == 0
    out = capsys.readouterr().out
    status = json.loads(out)
    assert status["files"] == 2 and status["store"] == "off"
    assert {row["kind"] for row in status["by_kind"]} == {"image", "pdf"}
    assert status["preview_bytes"] > 0 and status["index_bytes"] > 0
    for private in ("lease", "summit", "hike", "Sam", "mailbox.example"):
        assert private not in out
