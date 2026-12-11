"""A data download on the owner's Mac (Meta's "Download your information", Google Takeout):
one or more folders or .zip files, read as one tree of files. A folder can also hold several
downloads unpacked side by side (instagram-…/, facebook-…/, threads-…/): each is then a part
of its own (Member.root), so a reader can tell which download a file came from.

Nothing is extracted to disk: JSON is read from the zip into memory, and a photo is read only
when it is sent. Folders are walked without following links, so a link inside a download
cannot make SIFT read a file outside it. Paths are posix and relative to the download's root
(a zip member's name, or the path under the folder).

`shape_of` and `masked_path` describe a file the readers do not know without showing its
content: keys and value types only, and only folder names that are part of the download's
own layout. `make collect-meta CHECK=1` and `make collect-google CHECK=1` print them, for the
owner to share when a download's format changed.
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import zipfile
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .model import shape

MAX_JSON_BYTES = 1024 * 1024 * 1024  # Takeout's search history can be hundreds of MB


class ArchiveError(ValueError):
    """The download cannot be read. The message never contains content."""


@dataclass(frozen=True, slots=True)
class Member:
    path: str  # posix, relative to its source's root
    size: int
    mtime: datetime | None  # when the download was made, for entries that carry no date
    source: int  # which of the paths given it came from
    root: str = ""  # its download's folder ("instagram-…/") when a folder holds several


@dataclass(slots=True)
class _Source:
    path: Path
    zip: zipfile.ZipFile | None = None


class Archive:
    def __init__(
        self, sources: list[_Source], members: dict[str, Member], skipped: int = 0
    ) -> None:
        self._sources = sources
        self.members = members  # by path; the first source wins on a duplicate path
        self.skipped = skipped  # folders beside unpacked downloads, not read (see open)
        self._by_name: dict[str, list[Member]] | None = None

    @classmethod
    @contextmanager
    def open(cls, paths: list[Path], *, zip_prefixes: tuple[str, ...] = ()) -> Iterator[Archive]:
        """`zip_prefixes`: a folder given as a path that holds .zip files whose names start
        with one of these (a download in several parts, left in one folder such as
        ~/Downloads) is read as those .zip files only, never as the folder's other files.
        Without such .zip files, a folder that holds subfolders whose names start with one
        of these (downloads unpacked side by side) is read as those subfolders only, each a
        part of its own; the other folders beside them are counted in `skipped`. Any other
        folder is read as one unpacked download."""
        with ExitStack() as stack:
            sources: list[_Source] = []
            members: dict[str, Member] = {}
            skipped = 0
            for given in paths:
                path = Path(os.path.expanduser(str(given)))
                if path.is_dir():
                    entries = sorted(path.iterdir())
                    zips = [
                        p
                        for p in entries
                        if p.suffix.lower() == ".zip"
                        and p.is_file()
                        and p.name.lower().startswith(zip_prefixes)
                    ]
                    parts = [
                        p
                        for p in entries
                        if p.is_dir()
                        and not p.is_symlink()
                        and p.name.lower().startswith(zip_prefixes)
                    ]
                    if zips:
                        for zipped in zips:
                            _add_zip(stack, zipped, sources, members)
                    elif parts:
                        number = len(sources)
                        sources.append(_Source(path))
                        for part in parts:
                            _walk(part, f"{part.name}/", number, members)
                        skipped += sum(
                            1
                            for p in entries
                            if p.is_dir() and p not in parts and not p.name.startswith(".")
                        )
                    else:
                        _add_folder(path, sources, members)
                elif path.is_file() and zipfile.is_zipfile(path):
                    _add_zip(stack, path, sources, members)
                elif path.exists():
                    raise ArchiveError(f"{path.name}: not a folder or a .zip file")
                else:
                    raise ArchiveError(f"{path}: no such file or folder")
            yield cls(sources, members, skipped)

    def source_name(self, member: Member) -> str:
        """The name of the download the member came from: its .zip file's or folder's, or
        its own folder's when a folder holds several."""
        return member.root.rstrip("/") or self._sources[member.source].path.name

    def read(self, path: str) -> bytes:
        """The file's bytes. OSError when it cannot be read (a broken zip, a moved file)."""
        member = self.members.get(path)
        if member is None:
            raise OSError("not in the download")
        source = self._sources[member.source]
        try:
            if source.zip is not None:
                return source.zip.read(path)
            return (source.path / path).read_bytes()
        except (zipfile.BadZipFile, KeyError, ValueError, EOFError) as exc:
            raise OSError(f"unreadable ({type(exc).__name__})") from None

    def head(self, path: str, size: int) -> bytes:
        """The file's first bytes, without reading the rest."""
        member = self.members.get(path)
        if member is None:
            raise OSError("not in the download")
        source = self._sources[member.source]
        try:
            if source.zip is not None:
                with source.zip.open(path) as stream:
                    return stream.read(size)
            with (source.path / path).open("rb") as stream:
                return stream.read(size)
        except (zipfile.BadZipFile, KeyError, ValueError, EOFError) as exc:
            raise OSError(f"unreadable ({type(exc).__name__})") from None

    def json(self, path: str, *, fix: Callable[[Any], Any] | None = None) -> Any:
        """The file's JSON; None when it is too large, unreadable or not JSON."""
        member = self.members.get(path)
        if member is None or member.size > MAX_JSON_BYTES:
            return None
        try:
            data = json.loads(self.read(path))
        except (OSError, ValueError):
            return None
        return fix(data) if fix is not None else data

    def find(self, path: str) -> Member | None:
        """The member at `path`, or one whose path ends with it (a download unzipped into a
        folder of its own adds a level the download's own references do not have)."""
        path = path.strip().lstrip("/")
        if not path or ".." in path.split("/"):
            return None
        member = self.members.get(path)
        if member is not None:
            return member
        if self._by_name is None:
            self._by_name = {}
            for candidate in self.members.values():
                self._by_name.setdefault(candidate.path.rsplit("/", 1)[-1], []).append(candidate)
        for candidate in self._by_name.get(path.rsplit("/", 1)[-1], []):
            if candidate.path.endswith("/" + path):
                return candidate
        return None


def _add_zip(stack: ExitStack, path: Path, sources: list[_Source], members: dict) -> None:
    try:
        archive = stack.enter_context(zipfile.ZipFile(path))
    except (zipfile.BadZipFile, OSError) as exc:
        raise ArchiveError(f"{path.name}: not a readable .zip ({type(exc).__name__})") from None
    number = len(sources)
    sources.append(_Source(path, archive))
    for info in archive.infolist():
        if info.is_dir():
            continue
        name = info.filename
        if name.startswith("/") or ".." in name.split("/"):
            continue  # never read, but never listed either
        try:
            mtime = datetime(*info.date_time).astimezone()
        except ValueError:
            mtime = None
        members.setdefault(name, Member(name, info.file_size, mtime, number))


def _add_folder(path: Path, sources: list[_Source], members: dict) -> None:
    number = len(sources)
    sources.append(_Source(path))
    _walk(path, "", number, members)


def _walk(top: Path, root: str, number: int, members: dict) -> None:
    """Every file under `top`, as `root` + its path under `top`."""
    for folder, dirs, files in os.walk(top, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(files):
            full = Path(folder) / name
            if name.startswith(".") or full.is_symlink() or name.lower().endswith(".zip"):
                continue
            try:
                stat = full.stat()
            except OSError:
                continue
            relative = root + full.relative_to(top).as_posix()
            mtime = datetime.fromtimestamp(stat.st_mtime).astimezone()
            members.setdefault(relative, Member(relative, stat.st_size, mtime, number, root))


@dataclass(slots=True)
class ArchiveFile:
    """A photo, video or file inside a download, read only when it is sent (collect.py reads
    any file with read() and read_thumbnail() this way)."""

    ref: str
    date: datetime
    sender: str
    name: str
    caption: str
    mime: str
    size: int
    _archive: Archive = field(repr=False)
    _path: str = field(repr=False)
    small_only: bool = False

    def read(self) -> bytes:
        return self._archive.read(self._path)

    def read_thumbnail(self) -> bytes:
        return b""


def guess_mime(name: str) -> str:
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


_REF = re.compile(r"[\x21-\x7e]{1,200}")


def file_ref(path: str) -> str:
    """A file's ref: its name in the download (Meta's are ids, unique and stable), or a hash
    of its path when the name will not do."""
    import hashlib

    name = path.rsplit("/", 1)[-1]
    if _REF.fullmatch(name):
        return name
    return hashlib.sha256(path.encode()).hexdigest()[:24]


# ----- describing a file without its content -----


def shape_of(value: Any, depth: int = 0, *, mask_keys: bool = False) -> Any:
    """The JSON's layout: keys (masked unless they look like field names; all of them with
    `mask_keys`), and value types in place of values. Lists show the merged layout of their
    first items."""
    if depth > 6:
        return "…"
    if isinstance(value, dict):
        return {
            (shape(k) if mask_keys else _key(k)): shape_of(v, depth + 1, mask_keys=mask_keys)
            for k, v in list(value.items())[:30]
        }
    if isinstance(value, list):
        if not value:
            return []
        merged: dict[str, Any] = {}
        kinds: list[Any] = []
        for item in value[:20]:
            described = shape_of(item, depth + 1, mask_keys=mask_keys)
            if isinstance(described, dict):
                for k, v in described.items():
                    merged.setdefault(k, v)
            elif described not in kinds:
                kinds.append(described)
        return [merged, *kinds] if merged else kinds
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int | float):
        return "number"
    if isinstance(value, str):
        return "str"
    return "null" if value is None else type(value).__name__


_FIELD = re.compile(r"[A-Za-z][A-Za-z0-9_ ]{0,39}")


def _key(key: str) -> str:
    return key if _FIELD.fullmatch(key) and not re.search(r"\d{4}", key) else shape(key)


def masked_path(
    path: str,
    layout: frozenset[str],
    private_after: frozenset[str],
    *,
    plain: re.Pattern[str] | None = None,
) -> str:
    """A path with every folder or file name that is not part of the download's own layout
    (or does not fully match `plain`) masked (see model.shape), and always the one after a
    folder in `private_after` (a message thread's folder carries the other person's name)."""
    out = []
    hide_next = False
    pattern = plain
    for part in path.split("/"):
        plain = re.sub(r"_\d+(?=\.json$)", "_N", part)  # message_3.json, posts_2.json
        known = bool({plain, plain.lower(), part} & layout) or bool(
            pattern and pattern.fullmatch(plain)
        )
        if hide_next or not known:
            stem, dot, suffix = part.rpartition(".")
            if dot and stem and len(suffix) <= 5 and suffix.isalnum():
                out.append(f"{shape(stem, 60)}.{suffix.lower()}")
            else:
                out.append(shape(part, 60))
        else:
            out.append(plain)
        hide_next = part.lower() in private_after
    return "/".join(out)
