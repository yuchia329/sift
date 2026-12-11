"""A fictional group chat with photos of sheet music, for local development, tests and the
files eval (`evals/files/`).

The choir agrees on a set of five carols for a street performance, posts the sheets, finds the
keys too high, posts a lower second version, and someone suggests a third version of one song
that the group turns down. Answering "show me the sheets we're playing" means reading the
conversation to see which version was settled on, not matching file names: the photos have
camera names (IMG_….jpg), and only some have captions.

Every person, place and group here is made up. The sheet images are drawn with Pillow: a
title, a version mark and staff lines, so a model looking at them can read which is which.
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ..chats.index import ChatIndex
from ..chats.model import ChatMessage
from .index import MediaIndex, MediaRef
from .library import MediaLibrary

TZ = ZoneInfo("America/Los_Angeles")
CHAT_ID = "whatsapp-maple-carolers"
CHAT_TITLE = "Maple Street Carolers"
OWNER = "Alex Kim"
SONGS = (
    "Silent Night",
    "Joy to the World",
    "O Come, All Ye Faithful",
    "Hark! The Herald Angels Sing",
    "Deck the Halls",
)
# key per version: v1 as first posted, v2 a third lower (the one the group settles on)
KEYS = {
    "v1": ("Bb", "D", "G", "F", "F"),
    "v2": ("G", "Bb", "E", "D", "D"),
}


@dataclass(frozen=True, slots=True)
class DemoFile:
    key: str  # stable name for evals: "silent-night-v2"
    song: str
    version: str  # v1, v2, v3
    name: str  # the file name the phone gave it
    caption: str
    date: datetime
    sender: str


def _at(day: int, hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, second, tzinfo=TZ)


def _slug(song: str) -> str:
    keep = "".join(c.lower() if c.isalnum() else "-" for c in song)
    return "-".join(part for part in keep.split("-") if part)


def demo_files() -> list[DemoFile]:
    files: list[DemoFile] = []
    for n, song in enumerate(SONGS):
        files.append(
            DemoFile(
                key=f"{_slug(song)}-v1",
                song=song,
                version="v1",
                name=f"IMG_{4120 + n}.jpg",
                caption="",
                date=_at(1, 20, 15, n),
                sender="Mei Chen",
            )
        )
    for n, song in enumerate(SONGS):
        files.append(
            DemoFile(
                key=f"{_slug(song)}-v2",
                song=song,
                version="v2",
                name=f"IMG_{4188 + n}.jpg",
                caption="v2, all a third lower" if n == 0 else "",
                date=_at(3, 21, 2, n),
                sender="Daniel Ortiz",
            )
        )
    files.append(
        DemoFile(
            key="silent-night-v3",
            song="Silent Night",
            version="v3",
            name="IMG_4203.jpg",
            caption="Silent Night with a descant, if we want something fancier",
            date=_at(4, 19, 40),
            sender="Priya Shah",
        )
    )
    return files


def demo_messages() -> list[ChatMessage]:
    """The conversation; each photo is a media message at its file's exact time."""
    said = [
        (
            _at(1, 20, 10),
            "Mei Chen",
            "Street caroling is on! Saturday Dec 12, 4 to 6 pm, in front "
            "of the Maple Street Library. Here are the five sheets we'll sing",
        ),
        (_at(2, 9, 5), "Priya Shah", "Tried them at home, the keys are really high for the altos"),
        (
            _at(2, 9, 30),
            "Alex Kim",
            "Agreed, Joy to the World tops out way too high outside in the cold",
        ),
        (_at(2, 10, 12), "Daniel Ortiz", "I can transpose all five down a third tonight"),
        (_at(3, 21, 1), "Daniel Ortiz", "Here's version 2, everything lower"),
        (_at(3, 21, 30), "Mei Chen", "Much better, thanks Daniel!"),
        (_at(4, 19, 41), "Alex Kim", "Pretty, but we only have one rehearsal"),
        (
            _at(5, 10, 0),
            "Mei Chen",
            "Final decision: we use Daniel's v2 sheets for all five songs. "
            "No descant this year, we don't have time to learn it. Please print the v2 ones",
        ),
        (_at(5, 10, 3), "Priya Shah", "👍 printing v2"),
        (_at(5, 10, 20), "Alex Kim", "Should I bring a music stand?"),
        (_at(5, 10, 25), "Mei Chen", "Yes please, and a clip light, it gets dark at 5"),
    ]
    messages = [ChatMessage(date, sender, text, "text") for date, sender, text in said]
    for file in demo_files():
        body = f"[photo] {file.caption}".strip()
        messages.append(ChatMessage(file.date, file.sender, body, "media"))
    return sorted(messages, key=lambda m: m.date)


def sheet_image(song: str, version: str, key: str | None) -> bytes:
    """A made-up sheet of music: the title, the version and key, staves with note heads."""
    from PIL import Image, ImageDraw

    width, height = 1240, 1754  # A4 at 150 dpi: big enough for a large copy
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    title = _font(64)
    small = _font(36)
    draw.text((width // 2, 110), song, fill="black", font=title, anchor="mm")
    mark = f"Version {version[1:]}" + (f" - key of {key}" if key else " - with descant")
    draw.text((width // 2, 190), mark, fill="black", font=small, anchor="mm")
    draw.text((width - 90, 60), version.upper(), fill="black", font=title, anchor="rm")
    seed = sum(map(ord, song + version))
    for staff in range(9):
        top = 290 + staff * 160
        for line in range(5):
            y = top + line * 16
            draw.line((90, y, width - 90, y), fill="black", width=2)
        for note in range(14):
            x = 150 + note * 70
            y = top + ((seed * (note + 3) + staff * 7) % 9) * 8
            draw.ellipse((x - 11, y - 8, x + 11, y + 8), fill="black")
            draw.line((x + 10, y, x + 10, y - 52), fill="black", width=3)
    out = io.BytesIO()
    image.save(out, "JPEG", quality=85)
    return out.getvalue()


def _font(size: int):  # type: ignore[no-untyped-def]
    from PIL import ImageFont

    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow before 10.1: one small built-in font
        return ImageFont.load_default()


def file_bytes(file: DemoFile) -> bytes:
    keys = KEYS.get(file.version)
    key = keys[SONGS.index(file.song)] if keys else None
    return sheet_image(file.song, file.version, key)


def load_demo_media(
    chat_index: Path, media_index: Path, previews: Path, large: Path
) -> dict[str, int]:
    """Load the carol chat into the chat index and its photos into the media library (no
    object storage: previews and large copies only). Returns {demo key: media id}."""
    chats = ChatIndex.open(chat_index)
    try:
        chats.replace_chat(
            CHAT_ID,
            app="whatsapp",
            title=CHAT_TITLE,
            is_group=True,
            me=OWNER,
            messages=demo_messages(),
        )
    finally:
        chats.close()
    library = MediaLibrary(MediaIndex.open(media_index), previews=previews, large=large)
    ids: dict[str, int] = {}
    try:
        library.index.remove_refs("chat", CHAT_ID)
        for file in demo_files():
            added = library.add(
                file_bytes(file),
                MediaRef(
                    source="chat",
                    owner=CHAT_ID,
                    ref=f"demo-{file.key}",
                    part="0",
                    date=file.date,
                    sender=file.sender,
                    name=file.name,
                    caption=file.caption,
                    title=CHAT_TITLE,
                ),
                mime="image/jpeg",
            )
            ids[file.key] = added.media_id
        library.collect_garbage()
    finally:
        library.index.close()
    return ids


def final_keys() -> list[str]:
    """The files a right answer shows: the five v2 sheets, in song order."""
    return [f"{_slug(song)}-v2" for song in SONGS]


def stale_keys() -> list[str]:
    return [f.key for f in demo_files() if f.version != "v2"]


__all__ = [
    "CHAT_ID",
    "CHAT_TITLE",
    "DemoFile",
    "demo_files",
    "demo_messages",
    "file_bytes",
    "final_keys",
    "load_demo_media",
    "stale_keys",
]
