"""What Photos itself knows of each photo, read from the library's database with osxphotos
(read-only): the people the owner named, Photos' place names and scene labels, albums,
captions and keywords. PhotoKit (the helper) does not give these.

osxphotos is a Mac-only dependency (`uv run --group mac`); without it, `collect-photos` still
works with PhotoKit's details only. Reading the library needs Full Disk Access for the
terminal, as `collect-imessage` does.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

UNNAMED = {"_UNKNOWN_", ""}


class AppleUnavailable(RuntimeError):
    """osxphotos is missing or cannot read the library. The message holds no content."""


@dataclass(frozen=True, slots=True)
class AppleInfo:
    uuid: str
    name: str = ""  # the original file name (IMG_4521.HEIC)
    people: tuple[str, ...] = ()
    place: str = ""
    labels: tuple[str, ...] = ()
    albums: tuple[str, ...] = ()
    caption: str = ""  # title, description and keywords
    hidden: bool = False
    in_trash: bool = False
    shared_album: bool = False  # in an iCloud Shared Album (from someone else)
    shared_library: bool = False  # in the iCloud Shared Photo Library
    missing: bool = False  # the original is only in iCloud
    uti: str = ""
    size: int = 0  # the original's size in bytes


@dataclass(slots=True)
class AppleReport:
    items: int = 0
    people_named: int = 0  # distinct names
    with_people: int = 0
    with_place: int = 0
    with_labels: int = 0
    with_caption: int = 0
    hidden: int = 0
    in_trash: int = 0
    shared_album: int = 0
    shared_library: int = 0
    missing: int = 0
    albums: int = 0
    names: set[str] = field(default_factory=set)


def read_library(
    progress: Callable[[str], None] = lambda line: None, *, db: Any = None
) -> tuple[dict[str, AppleInfo], AppleReport]:
    """Photos' details of every item, by Photos id (uuid), and a count-only report."""
    if db is None:
        try:
            import osxphotos  # type: ignore[import-not-found]
        except ImportError:
            raise AppleUnavailable(
                "osxphotos is not installed (make collect-photos installs it)"
            ) from None
        progress("Reading the Photos database (osxphotos)...")
        try:
            db = osxphotos.PhotosDB()
        except Exception as exc:  # no Full Disk Access, or a library it cannot read
            raise AppleUnavailable(
                f"osxphotos could not read the Photos library ({type(exc).__name__});"
                " give the terminal Full Disk Access in System Settings"
            ) from None
    found: dict[str, AppleInfo] = {}
    report = AppleReport()
    albums: set[str] = set()
    for photo in db.photos(intrash=False) + list(_trashed(db)):
        info = _info(photo)
        found[info.uuid] = info
        report.items += 1
        report.with_people += bool(info.people)
        report.with_place += bool(info.place)
        report.with_labels += bool(info.labels)
        report.with_caption += bool(info.caption)
        report.hidden += info.hidden
        report.in_trash += info.in_trash
        report.shared_album += info.shared_album
        report.shared_library += info.shared_library
        report.missing += info.missing
        report.names.update(info.people)
        albums.update(info.albums)
    report.people_named = len(report.names)
    report.albums = len(albums)
    return found, report


def _trashed(db: Any) -> list[Any]:
    try:
        return list(db.photos(intrash=True))
    except Exception:
        return []


def _info(photo: Any) -> AppleInfo:
    def text(name: str) -> str:
        value = getattr(photo, name, None)
        return value.strip() if isinstance(value, str) else ""

    def flag(name: str) -> bool:
        return bool(getattr(photo, name, False))

    def listed(name: str) -> tuple[str, ...]:
        value = getattr(photo, name, None) or []
        try:
            return tuple(dict.fromkeys(str(v).strip() for v in value if str(v).strip()))
        except TypeError:
            return ()

    place = getattr(photo, "place", None)
    place_name = getattr(place, "name", "") if place is not None else ""
    caption = " · ".join(
        part for part in (text("title"), text("description"), ", ".join(listed("keywords"))) if part
    )
    return AppleInfo(
        uuid=text("uuid"),
        name=text("original_filename") or text("filename"),
        people=tuple(p for p in listed("persons") if p not in UNNAMED),
        place=place_name.strip() if isinstance(place_name, str) else "",
        labels=listed("labels"),
        albums=listed("albums"),
        caption=caption,
        hidden=flag("hidden"),
        in_trash=flag("intrash"),
        shared_album=flag("shared"),
        shared_library=flag("shared_library"),
        missing=flag("ismissing"),
        uti=text("uti_original") or text("uti"),
        size=_size(getattr(photo, "original_filesize", 0)),
    )


def _size(value: Any) -> int:
    return value if isinstance(value, int) and value > 0 else 0
