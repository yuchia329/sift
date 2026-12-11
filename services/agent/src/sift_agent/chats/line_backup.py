"""A read-only look at LINE's data inside a Finder backup of the owner's iPhone.

LINE for Mac encrypts its history, but the iPhone app's data is part of a local Finder
backup. Before writing a collector for it, `check` reports what the backup holds for LINE:
its folders (with every id- or name-like part masked), file counts, sizes and file types
(sniffed from the first bytes), and, for each SQLite database, its tables, row counts and
column names. It never prints a file name, a chat name, a message or any row's content, and
it never writes to the backup. Its `links` part (see `line_links.py`) counts how many cached
photos, videos and other files tie to a message, again without a single id or name. Runs on
the Mac only (`make line-backup-check`), from a terminal with Full Disk
Access, because macOS guards the backup folder.

An encrypted backup needs its password (asked for on the terminal, never stored or printed).
Its Manifest.db and the LINE databases are decrypted into a private temporary folder that is
deleted at the end; for every other file only the first 16 bytes are decrypted, in memory.
"""

from __future__ import annotations

import plistlib
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .ios_backup import (
    BackupCryptoError,
    BackupKeys,
    FileInfo,
    WrongPassword,
    decrypt,
    decrypt_head,
    file_info,
)
from .line_links import MediaFile, Messages, links, media_file, read_messages

BACKUP_ROOT = Path.home() / "Library" / "Application Support" / "MobileSync" / "Backup"
LINE_DOMAIN = re.compile(r"naver\.line|linecorp", re.IGNORECASE)
MAX_DEPTH = 6
MAX_FOLDERS = 60
MAX_COLUMNS = 60
SNIFF_BYTES = 16

_SAFE_PART = re.compile(r"[A-Za-z][A-Za-z0-9_. \-]{0,47}")
_ID_LIKE = (
    re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-"),  # UUID
    re.compile(r"[0-9a-fA-F]{12,}"),  # long hex run
    re.compile(r"\d{5,}"),  # long number
    re.compile(r"^[ucrUCR][0-9a-f]{32}$"),  # LINE user, group and room ids
)
_FILE_ID = re.compile(r"[0-9a-f]{40}")
_EXTENSION = re.compile(r"\.([A-Za-z0-9]{1,5})$")


@dataclass(frozen=True, slots=True)
class Backup:
    path: Path
    date: datetime | None
    ios: str | None
    encrypted: bool | None


class BackupError(Exception):
    pass


def find_backups(root: Path = BACKUP_ROOT) -> list[Backup]:
    """The backups under root, newest first."""
    try:
        folders = [p for p in root.iterdir() if p.is_dir()]
    except PermissionError as exc:
        raise BackupError(
            "macOS blocked access to the iPhone backups: give the terminal app you use Full"
            " Disk Access (System Settings > Privacy & Security > Full Disk Access), then"
            " quit and reopen it"
        ) from exc
    except FileNotFoundError as exc:
        raise BackupError("no iPhone backups on this Mac (Finder > iPhone > Back Up Now)") from exc
    backups = [_backup(p) for p in folders if (p / "Manifest.plist").is_file()]
    return sorted(backups, key=lambda b: b.date or datetime.min, reverse=True)


def _backup(path: Path) -> Backup:
    info = _plist(path / "Info.plist")
    manifest = _plist(path / "Manifest.plist")
    date = info.get("Last Backup Date")
    encrypted = manifest.get("IsEncrypted")
    return Backup(
        path=path,
        date=date.replace(tzinfo=None) if isinstance(date, datetime) else None,
        ios=str(info["Product Version"]) if "Product Version" in info else None,
        encrypted=bool(encrypted) if encrypted is not None else None,
    )


def _plist(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as f:
            data = plistlib.load(f)
    except (OSError, plistlib.InvalidFileException, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def summary(backups: list[Backup]) -> list[dict[str, Any]]:
    """The backups without device names or ids."""
    return [
        {
            "backup": index,
            "date": b.date.isoformat(timespec="minutes") if b.date else None,
            "ios": b.ios,
            "encrypted": b.encrypted,
        }
        for index, b in enumerate(backups, start=1)
    ]


def mask_part(part: str) -> str:
    """A path part as the report shows it: kept only if it looks like a fixed folder name."""
    if not part:
        return part
    if any(p.search(part) for p in _ID_LIKE):
        return "<id>"
    if _SAFE_PART.fullmatch(part):
        return part
    return "<name>"


def masked_folder(relative_path: str) -> str:
    parts = relative_path.split("/")[:-1][:MAX_DEPTH]
    folder = "/".join(mask_part(p) for p in parts)
    if len(relative_path.split("/")) - 1 > MAX_DEPTH:
        folder += "/…"
    return folder or "."


def extension(relative_path: str) -> str:
    match = _EXTENSION.search(relative_path.rsplit("/", 1)[-1])
    return match[1].lower() if match else "(none)"


def sniff(head: bytes) -> str:
    """The kind of file its first bytes show."""
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head.startswith(b"\x89PNG"):
        return "png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"heic", b"heix", b"mif1", b"msf1", b"heim", b"heis", b"avif"):
            return "heic/avif"
        if brand in (b"M4A ", b"M4B "):
            return "m4a"
        return "video (mp4/mov)"
    if head.startswith(b"SQLite format 3\x00"):
        return "sqlite"
    if head.startswith(b"bplist") or head.startswith(b"<?xml"):
        return "plist/xml"
    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith(b"PK\x03\x04"):
        return "zip"
    if not head:
        return "empty"
    return "other"


def check(
    backup: Backup,
    password: str | None = None,
    *,
    names: bool = False,
    last: int = 0,
    chat_rank: int = 1,
) -> dict[str, Any]:
    """What the backup holds for LINE, as masked folders, counts, sizes and kinds only.

    An encrypted backup needs its password; without one, only the summary comes back. With
    `names`, the chats in `links` carry their names, and with `last` the chat ranked
    `chat_rank` shows its newest messages: for the owner's own terminal only.
    """
    report: dict[str, Any] = {
        "ios": backup.ios,
        "date": backup.date.isoformat(timespec="minutes") if backup.date else None,
        "encrypted": backup.encrypted,
    }
    if backup.encrypted and password is None:
        report["note"] = "this backup is encrypted: the check needs the backup password"
        return report
    if not (backup.path / "Manifest.db").is_file():
        raise BackupError("this backup has no Manifest.db (unfinished or an old format)")
    with TemporaryDirectory(prefix="sift-line-") as scratch:
        reader = _Reader.open(backup, password, Path(scratch))
        _layout(reader, report, names=names, last=last, chat_rank=chat_rank)
    return report


def _layout(
    reader: _Reader,
    report: dict[str, Any],
    *,
    names: bool = False,
    last: int = 0,
    chat_rank: int = 1,
) -> None:
    with _read_only(reader.manifest) as conn:
        domains = Counter[str]()
        rows: list[tuple[str, str, str, bytes | None]] = []
        for file_id, domain, relative_path, flags, blob in conn.execute(
            "SELECT fileID, domain, relativePath, flags, file FROM Files"
        ):
            if not domain or not LINE_DOMAIN.search(domain):
                continue
            domains[domain] += 1
            if flags == 1 and file_id and relative_path:
                rows.append((file_id, domain, relative_path, blob))
    report["line_domains"] = dict(domains.most_common())
    if not rows:
        report["note"] = "no LINE files in this backup"
        return
    folders: dict[str, dict[str, Any]] = {}
    kinds = Counter[str]()
    kind_bytes = Counter[str]()
    databases: list[dict[str, Any]] = []
    media: list[MediaFile] = []
    messages = Messages(keep_last=last if names else 0)
    missing = undecrypted = 0
    for file_id, domain, relative_path, blob in rows:
        try:
            size, head = reader.head(file_id, blob)
        except OSError:
            missing += 1
            continue
        except BackupCryptoError:
            undecrypted += 1
            continue
        kind = sniff(head)
        kinds[kind] += 1
        kind_bytes[kind] += size
        key = f"{_short_domain(domain)}:{masked_folder(relative_path)}"
        folder = folders.setdefault(key, {"files": 0, "bytes": 0, "kinds": Counter[str]()})
        folder["files"] += 1
        folder["bytes"] += size
        folder["kinds"][kind] += 1
        found = media_file(relative_path, kind)
        if found is not None:
            media.append(found)
        if kind == "sqlite":
            databases.append(
                {
                    "folder": key,
                    "extension": extension(relative_path),
                    "bytes": size,
                    **reader.database(file_id, blob, messages),
                }
            )
    report["files"] = len(rows) - missing - undecrypted
    if missing:
        report["files_missing_from_backup"] = missing
    if undecrypted:
        report["files_not_decrypted"] = undecrypted
    report["kinds"] = {
        kind: {"files": count, "mb": _mb(kind_bytes[kind])} for kind, count in kinds.most_common()
    }
    biggest = sorted(folders.items(), key=lambda item: item[1]["bytes"], reverse=True)
    report["folders"] = [
        {
            "folder": key,
            "files": value["files"],
            "mb": _mb(value["bytes"]),
            "kinds": dict(value["kinds"].most_common()),
        }
        for key, value in biggest[:MAX_FOLDERS]
    ]
    if len(biggest) > MAX_FOLDERS:
        report["folders_not_shown"] = len(biggest) - MAX_FOLDERS
    report["databases"] = sorted(databases, key=lambda d: d["bytes"], reverse=True)
    report["links"] = links(media, messages, names=names, chat_rank=chat_rank)


class _Reader:
    """The backup's files, decrypted in memory or in a private scratch folder when needed."""

    def __init__(self, root: Path, keys: BackupKeys | None, scratch: Path, manifest: Path) -> None:
        self.root = root
        self.keys = keys
        self.scratch = scratch
        self.manifest = manifest

    @classmethod
    def open(cls, backup: Backup, password: str | None, scratch: Path) -> _Reader:
        manifest = backup.path / "Manifest.db"
        if not backup.encrypted:
            return cls(backup.path, None, scratch, manifest)
        plist = _plist(backup.path / "Manifest.plist")
        keybag, manifest_key = plist.get("BackupKeyBag"), plist.get("ManifestKey")
        if not isinstance(keybag, bytes) or not isinstance(manifest_key, bytes):
            raise BackupError("this encrypted backup has no keybag in Manifest.plist")
        try:
            keys = BackupKeys.unlock(keybag, password or "")
            plain = decrypt(keys.manifest_key(manifest_key), manifest.read_bytes())
        except WrongPassword as exc:
            raise BackupError("wrong backup password") from exc
        except BackupCryptoError as exc:
            raise BackupError(f"could not decrypt the backup: {exc}") from exc
        if not plain.startswith(b"SQLite format 3\x00"):
            raise BackupError("Manifest.db did not decrypt to a database (unknown format)")
        decrypted = scratch / "Manifest.db"
        decrypted.write_bytes(plain)
        return cls(backup.path, keys, scratch, decrypted)

    def _physical(self, file_id: str) -> Path:
        if not _FILE_ID.fullmatch(file_id):
            raise OSError("not a backup file id")
        return self.root / file_id[:2] / file_id

    def _file_key(self, info: FileInfo) -> bytes:
        assert self.keys is not None
        if info.wrapped_key is None or info.protection_class is None:
            raise BackupCryptoError("a file has no key")
        return self.keys.unwrap(info.protection_class, info.wrapped_key)

    def head(self, file_id: str, blob: bytes | None) -> tuple[int, bytes]:
        """The file's size and its first bytes, decrypted if needed."""
        path = self._physical(file_id)
        stored = path.stat().st_size
        with path.open("rb") as f:
            first = f.read(SNIFF_BYTES)
        if self.keys is None:
            return stored, first
        info = file_info(blob)
        if stored == 0:
            return 0, b""
        head = decrypt_head(self._file_key(info), first)
        return (info.size if info.size is not None else stored), head

    def size(self, file_id: str, blob: bytes | None) -> int:
        """The file's plaintext size (from its Files row when encrypted)."""
        stored = self._physical(file_id).stat().st_size
        if self.keys is None:
            return stored
        size = file_info(blob).size
        return size if size is not None else stored

    def read(self, file_id: str, blob: bytes | None) -> bytes:
        """The whole file, decrypted if needed, in memory."""
        data = self._physical(file_id).read_bytes()
        if self.keys is None:
            return data
        if not data:
            return b""
        info = file_info(blob)
        return decrypt(self._file_key(info), data, size=info.size)

    def database(
        self, file_id: str, blob: bytes | None, messages: Messages | None = None
    ) -> dict[str, Any]:
        """A database's layout; its messages, if it has any, are counted into `messages`."""
        if self.keys is None:
            path = self._physical(file_id)
            if messages is not None:
                read_messages(path, messages)
            return _database(path)
        try:
            info = file_info(blob)
            plain = decrypt(
                self._file_key(info), self._physical(file_id).read_bytes(), size=info.size
            )
        except (OSError, BackupCryptoError):
            return {"readable": False, "note": "could not decrypt it"}
        copy = self.scratch / f"db-{file_id[:12]}.sqlite"
        copy.write_bytes(plain)
        try:
            if messages is not None:
                read_messages(copy, messages)
            return _database(copy)
        finally:
            copy.unlink(missing_ok=True)


def _short_domain(domain: str) -> str:
    return domain.removeprefix("AppDomainGroup-").removeprefix("AppDomain-")


def _mb(size: int) -> float:
    return round(size / 1_000_000, 1)


class _read_only:
    """A SQLite file opened so that nothing, not even a journal, is written next to it."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def __enter__(self) -> sqlite3.Connection:
        uri = f"{self.path.resolve().as_uri()}?mode=ro&immutable=1"
        self.conn = sqlite3.connect(uri, uri=True)
        return self.conn

    def __exit__(self, *exc: object) -> None:
        self.conn.close()


def _database(path: Path) -> dict[str, Any]:
    """A database's tables, row counts and column names; never a row's content."""
    try:
        with _read_only(path) as conn:
            names = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
                )
            ]
            tables: dict[str, Any] = {}
            for name in names:
                quoted = '"' + name.replace('"', '""') + '"'
                columns = [row[1] for row in conn.execute(f"PRAGMA table_info({quoted})")]
                count = conn.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0]
                shown = mask_part(name)
                if shown in tables:
                    shown = f"{shown}#{len(tables) + 1}"
                tables[shown] = {
                    "rows": count,
                    "columns": [mask_part(c) for c in columns[:MAX_COLUMNS]],
                    **(
                        {"more_columns": len(columns) - MAX_COLUMNS}
                        if len(columns) > MAX_COLUMNS
                        else {}
                    ),
                }
    except sqlite3.DatabaseError:
        return {"readable": False, "note": "could not open it (encrypted or not SQLite)"}
    return {"readable": True, "tables": tables}
