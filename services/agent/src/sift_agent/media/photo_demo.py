"""A fictional photo library for the files evals (evals/files/README.md): a few photos, a
screenshot and a video as `make collect-photos` would send them, stored through the server's
own photo records (photos/server.py). Everything here is made up: the people, the places, the
receipt and the licence. Each image is drawn with what it shows written on it, so a model
that looks at it (`view_media`) can check.

| Key | What |
|---|---|
| kyoto-temple, kyoto-street | A trip to Kyoto, April 2026 |
| osaka-castle | Osaka, a year earlier (not the Kyoto trip) |
| mina-hike, mina-dinner | Mina Lee, named in Photos |
| ramen-receipt | A screenshot of a receipt from a ramen shop |
| coffee-receipt | A screenshot of a coffee shop's receipt (not the ramen one) |
| licence | A photo of a driving licence, its number read as text |
| birthday-video | A video of a birthday party: people sing, a cake |
"""

from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from ..photos import server as photos
from .library import MediaLibrary

TZ = ZoneInfo("America/Los_Angeles")


@dataclass(frozen=True, slots=True)
class DemoPhoto:
    key: str
    date: datetime
    kind: str  # photo | video | screenshot
    drawn: str  # written on the made-up image
    color: str
    people: tuple[str, ...] = ()
    place: str = ""
    labels: tuple[str, ...] = ()
    albums: tuple[str, ...] = ()
    caption: str = ""
    text: str = ""
    frames: tuple[str, ...] = field(default=())  # what each key frame shows (videos)
    duration: float | None = None


def _at(year: int, month: int, day: int, hour: int = 12) -> datetime:
    return datetime(year, month, day, hour, 0, tzinfo=TZ)


def demo_photos() -> list[DemoPhoto]:
    return [
        DemoPhoto(
            "kyoto-temple",
            _at(2026, 4, 6, 10),
            "photo",
            "Kyoto: temple gate",
            "darkred",
            place="Higashiyama, Kyoto, Japan",
            labels=("temple", "architecture", "outdoor"),
            albums=("Japan 2026",),
        ),
        DemoPhoto(
            "kyoto-street",
            _at(2026, 4, 7, 18),
            "photo",
            "Kyoto: lantern street at dusk",
            "darkorange",
            place="Gion, Kyoto, Japan",
            labels=("street", "lantern", "night"),
            albums=("Japan 2026",),
        ),
        DemoPhoto(
            "osaka-castle",
            _at(2025, 3, 30, 14),
            "photo",
            "Osaka: castle",
            "steelblue",
            place="Chuo, Osaka, Japan",
            labels=("castle", "architecture", "sky"),
        ),
        DemoPhoto(
            "mina-hike",
            _at(2026, 8, 15, 11),
            "photo",
            "Mina on a mountain trail",
            "forestgreen",
            people=("Mina Lee",),
            place="Mount Rainier National Park, Washington, United States",
            labels=("mountain", "hiking", "outdoor"),
        ),
        DemoPhoto(
            "mina-dinner",
            _at(2026, 9, 20, 20),
            "photo",
            "Mina and Alex at dinner",
            "saddlebrown",
            people=("Mina Lee", "Alex Kim"),
            place="Capitol Hill, Seattle, Washington, United States",
            labels=("food", "restaurant", "people"),
        ),
        DemoPhoto(
            "ramen-receipt",
            _at(2026, 10, 3, 13),
            "screenshot",
            "Receipt: Ramen Kaze",
            "white",
            labels=("document", "receipt"),
            text="RAMEN KAZE\n412 Pine St, Seattle\nTonkotsu ramen 16.50\nGyoza 7.00\n"
            "Tax 2.36\nTotal 25.86\nVisa ending 4417\n2026-10-03 13:02",
        ),
        DemoPhoto(
            "coffee-receipt",
            _at(2026, 10, 9, 8),
            "screenshot",
            "Receipt: Hilltop Coffee",
            "white",
            labels=("document", "receipt"),
            text="HILLTOP COFFEE\nOat latte 5.75\nCroissant 4.25\nTotal 10.00\n2026-10-09 08:11",
        ),
        DemoPhoto(
            "licence",
            _at(2025, 6, 2, 9),
            "photo",
            "Driver licence (made up)",
            "lightblue",
            labels=("document", "identity card"),
            text="WASHINGTON\nDRIVER LICENSE\nDL WDLK7Q2M8X1B\nKIM, ALEX\nDOB 03/14/1994"
            "\nEXP 03/14/2031",
        ),
        DemoPhoto(
            "birthday-video",
            _at(2026, 11, 22, 19),
            "video",
            "Birthday party (video)",
            "purple",
            people=("Jun Park", "Mina Lee"),
            place="Ballard, Seattle, Washington, United States",
            labels=("party", "cake", "candle"),
            text="Speech:\nHappy birthday to you, happy birthday dear Jun! Make a wish!\n"
            "Blow out the candles!\nOn screen:\nHAPPY 30TH JUN",
            frames=("Friends around a table", "A cake with candles", "Jun blows out candles"),
            duration=21.0,
        ),
    ]


def _ref(key: str) -> str:
    return "DEMO" + hashlib.sha256(key.encode()).hexdigest()[:28].upper()


def drawing(text: str, color: str, size: tuple[int, int] = (1600, 1200)) -> bytes:
    """A made-up picture: a coloured field with what it shows written large."""
    from PIL import Image, ImageDraw

    from .demo import _font

    image = Image.new("RGB", size, color)
    draw = ImageDraw.Draw(image)
    ink = "black" if color in ("white", "lightblue") else "white"
    draw.text((size[0] // 2, size[1] // 2), text, fill=ink, font=_font(72), anchor="mm")
    out = io.BytesIO()
    image.save(out, "JPEG", quality=85)
    return out.getvalue()


def photo_record(photo: DemoPhoto) -> tuple[dict[str, Any], list[bytes]]:
    """The record collect-photos would send for this photo, and its blocks."""
    size = (1170, 2532) if photo.kind == "screenshot" else (1600, 1200)
    image = drawing(photo.drawn, photo.color, size)
    frames = [drawing(shown, photo.color, (1600, 900)) for shown in photo.frames]
    header: dict[str, Any] = {
        "t": "photo",
        "ref": _ref(photo.key),
        "sha256": hashlib.sha256(image).hexdigest(),
        "date": int(photo.date.timestamp() * 1000),
        "kind": photo.kind,
        "name": f"IMG_{int(hashlib.sha256(photo.key.encode()).hexdigest()[:4], 16) % 9000 + 1000}"
        + (".MOV" if photo.kind == "video" else ".HEIC"),
        "bytes": 2_000_000,
        "width": size[0] * 2,
        "height": size[1] * 2,
        "cloud_id": f"{_ref(photo.key)}:001:DemoCloudId",
        "people": list(photo.people),
        "place": photo.place,
        "labels": list(photo.labels),
        "albums": list(photo.albums),
        "caption": photo.caption,
        "text": photo.text,
        "frames": [round(i * 8.0 + 1.0, 1) for i in range(len(frames))],
    }
    if photo.duration is not None:
        header["duration"] = photo.duration
    return header, [image, *frames]


def load_demo_photos(library: MediaLibrary) -> dict[str, int]:
    """Store the demo library through the server's photo records. Returns {key: media id}."""
    stats = photos.PhotoStats()
    ids: dict[str, int] = {}
    for photo in demo_photos():
        header, blocks = photo_record(photo)
        photos.handle(header, blocks, library, stats, store="off")
        stored = library.index.photo(header["ref"])
        if stored is None:
            raise RuntimeError("a demo photo was not stored")
        ids[photo.key] = stored.media_id
    return ids
