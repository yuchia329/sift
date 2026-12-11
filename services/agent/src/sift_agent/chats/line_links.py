"""Whether LINE's cached files in an iPhone backup can be tied to their messages.

LINE for iOS keeps full-size files under `Message Attachments/<chat>/<name>` and previews
under `Message Thumbnails/<chat>/<name>`, and its messages in Core Data tables (`ZMESSAGE`,
whose `ZCHAT` points at `ZCHAT`, whose `ZMID` is the chat's LINE id). If the folder is the
chat's id and the file name starts with the message's server id (`ZMESSAGE.ZID`), each file
belongs to exactly one message. `links` measures that, in counts only: it never returns an
id, a name, a file name or a message's text. Name shapes (such as `N18.thumb`) keep only the
lengths of digit and letter runs and a known extension.
"""

from __future__ import annotations

import heapq
import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

MEDIA_FOLDERS = {"Message Attachments": "attachments", "Message Thumbnails": "thumbnails"}
MAX_SHAPES = 8
TOP_CHATS = 5
# LINE's content types for messages that carry a file (checked against the counts this reports)
MEDIA_TYPES = (1, 2, 3, 14)
_KNOWN_EXTENSIONS = frozenset(
    "jpg jpeg png gif heic webp mp4 mov m4a aac thumb pdf zip txt dat tmp".split()
)
_TOKEN = re.compile(r"[^._\- ]+|[._\- ]+")
_HEX = re.compile(r"[0-9a-fA-F]+")
_LEADING_DIGITS = re.compile(r"\d+")
_APPLE_EPOCH = datetime(2001, 1, 1, tzinfo=UTC)

_MESSAGE_COLUMNS = {"ZID", "ZCHAT", "ZCONTENTTYPE", "ZTIMESTAMP", "ZTEXT"}


@dataclass(frozen=True, slots=True)
class MediaFile:
    role: str  # "attachments" or "thumbnails"
    chat: str | None  # the folder right under the media folder
    name: str
    kind: str  # sniffed from the first bytes


def media_file(relative_path: str, kind: str) -> MediaFile | None:
    """The media file a backup path names, or None if it is not under a media folder."""
    parts = relative_path.split("/")
    for index, part in enumerate(parts[:-1]):
        role = MEDIA_FOLDERS.get(part)
        if role:
            chat = parts[index + 1] if index + 2 < len(parts) else None
            return MediaFile(role=role, chat=chat, name=parts[-1], kind=kind)
    return None


def name_shape(name: str) -> str:
    """A file name with its content removed: `N18.thumb`, `H32`, `A5 N4.pdf`."""
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        stem, ext = name, ""
    shown = []
    for token in _TOKEN.findall(stem):
        if token[0] in "._- ":
            shown.append(token)
        elif token.isdigit():
            shown.append(f"N{len(token)}")
        elif _HEX.fullmatch(token):
            shown.append(f"H{len(token)}")
        elif token.isalpha():
            shown.append(f"A{len(token)}")
        else:
            shown.append(f"X{len(token)}")
    if ext:
        shown.append("." + (ext.lower() if ext.lower() in _KNOWN_EXTENSIONS else "?"))
    return "".join(shown)


def message_id(name: str) -> str | None:
    """The server message id a file name starts with, if it starts with digits."""
    match = _LEADING_DIGITS.match(name)
    return match[0] if match else None


def chat_shape(folder: str | None) -> str:
    if folder is None:
        return "(no chat folder)"
    if re.fullmatch(r"[ucrstp][0-9a-f]{32}", folder):
        return "line id"
    return name_shape(folder)


@dataclass(slots=True)
class Messages:
    """Every message's chat, content type and year, keyed by its server id; counts only."""

    by_id: dict[str, tuple[str | None, int | None, int | None]] = field(default_factory=dict)
    databases: int = 0
    chats: int = 0
    count: int = 0
    without_id: int = 0
    text_types: Counter[str] = field(default_factory=Counter)
    text_wordlike: int = 0
    content_types: Counter[int | None] = field(default_factory=Counter)
    years: Counter[int] = field(default_factory=Counter)
    timestamp_units: Counter[str] = field(default_factory=Counter)
    # names, read from every database but shown only when the owner asks (`names=True`)
    people: dict[str, str] = field(default_factory=dict)
    titles: dict[str, str] = field(default_factory=dict)
    group_sizes: dict[str, int] = field(default_factory=dict)
    members: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    # with keep_last > 0, each chat's newest messages, for the owner's own terminal only
    keep_last: int = 0
    recent: dict[str, list[tuple[float, int, Recent]]] = field(
        default_factory=lambda: defaultdict(list)
    )

    def add_names(self, conn: sqlite3.Connection) -> None:
        """Contact names (your nickname for them first), group and open-chat titles, members."""
        if _has_columns(conn, "ZUSER", {"ZMID", "ZNAME"}):
            custom = "ZCUSTOMNAME" if _has_columns(conn, "ZUSER", {"ZCUSTOMNAME"}) else "NULL"
            for mid, name, nickname in conn.execute(f"SELECT ZMID, ZNAME, {custom} FROM ZUSER"):
                shown = nickname or name
                if isinstance(mid, str) and isinstance(shown, str) and shown:
                    self.people.setdefault(mid, shown)
        for table in ("ZGROUP", "ZUNIFIEDGROUP", "ZCHAT"):
            key = "ZMID" if table == "ZCHAT" else "ZID"
            if not _has_columns(conn, table, {key, "ZNAME"}):
                continue
            size = "ZMEMBERSCOUNT" if _has_columns(conn, table, {"ZMEMBERSCOUNT"}) else "NULL"
            for mid, name, count in conn.execute(f"SELECT {key}, ZNAME, {size} FROM {table}"):
                if isinstance(mid, str) and isinstance(name, str) and name:
                    self.titles.setdefault(mid, name)
                if isinstance(mid, str) and isinstance(count, int):
                    self.group_sizes.setdefault(mid, count)
        if not _has_columns(conn, "ZCHAT", {"Z_PK", "ZMID"}) or not _has_columns(
            conn, "ZUSER", {"Z_PK", "ZMID"}
        ):
            return
        tables = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        for (table,) in tables:
            columns = [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]
            chats = [c for c in columns if re.fullmatch(r"Z_\d+CHATS", c)]
            users = [c for c in columns if re.fullmatch(r"Z_\d+MEMBERS\d*", c)]
            if len(columns) != 2 or len(chats) != 1 or len(users) != 1:
                continue
            rows = conn.execute(
                f'SELECT c.ZMID, u.ZMID FROM "{table}" t JOIN ZCHAT c ON c.Z_PK = t.{chats[0]}'
                f" JOIN ZUSER u ON u.Z_PK = t.{users[0]}"
            )
            for chat, user in rows:
                if isinstance(chat, str) and isinstance(user, str):
                    self.members[chat].add(user)

    def describe(self, chat: str) -> dict[str, Any]:
        """A chat's kind, name and size, for the owner's own terminal only."""
        kind = {"u": "one-to-one", "c": "group", "r": "multi-person chat (not a group)"}.get(
            chat[:1], "open chat or other"
        )
        members = self.members.get(chat, set())
        name = self.titles.get(chat) or self.people.get(chat)
        if name is None and members:
            shown = sorted(self.people.get(m, "?") for m in members)
            name = ", ".join(shown[:5]) + (f" and {len(shown) - 5} more" if len(shown) > 5 else "")
        size = self.group_sizes.get(chat) or (len(members) + 1 if members else None)
        return {"type": kind, "name": name or "(no name found)", "members": size}

    def add_database(self, conn: sqlite3.Connection) -> bool:
        """Read one database's ZMESSAGE table; False if it has none."""
        if not _has_columns(conn, "ZMESSAGE", _MESSAGE_COLUMNS) or not _has_columns(
            conn, "ZCHAT", {"Z_PK", "ZMID"}
        ):
            return False
        self.databases += 1
        self.chats += conn.execute("SELECT COUNT(*) FROM ZCHAT").fetchone()[0]
        senders = _has_columns(conn, "ZMESSAGE", {"ZSENDER"}) and _has_columns(
            conn, "ZUSER", {"Z_PK", "ZMID"}
        )
        rows = conn.execute(
            "SELECT m.ZID, c.ZMID, m.ZCONTENTTYPE, m.ZTIMESTAMP, m.ZTEXT, "
            + ("m.ZSENDER, u.ZMID" if senders else "NULL, NULL")
            + " FROM ZMESSAGE m LEFT JOIN ZCHAT c ON c.Z_PK = m.ZCHAT"
            + (" LEFT JOIN ZUSER u ON u.Z_PK = m.ZSENDER" if senders else "")
        )
        for zid, chat, content_type, timestamp, text, sender_key, sender in rows:
            self.count += 1
            content = content_type if isinstance(content_type, int) else None
            self.content_types[content] += 1
            self.text_types[_sql_type(text)] += 1
            if isinstance(text, str) and _wordlike(text):
                self.text_wordlike += 1
            year = self._year(timestamp)
            if self.keep_last and isinstance(chat, str) and isinstance(timestamp, int | float):
                kept = self.recent[chat]
                item = Recent(
                    when=timestamp,
                    sender=sender if isinstance(sender, str) else None,
                    from_owner=sender_key is None and senders,
                    content=content,
                    text=text if isinstance(text, str) else None,
                    message_id=str(zid) if zid not in (None, "") else None,
                )
                entry = (float(timestamp), self.count, item)
                if len(kept) < self.keep_last:
                    heapq.heappush(kept, entry)
                elif entry[0] > kept[0][0]:
                    heapq.heapreplace(kept, entry)
            if zid is None or zid == "":
                self.without_id += 1
                continue
            self.by_id[str(zid)] = (chat if isinstance(chat, str) else None, content, year)
        return True

    def _year(self, value: object) -> int | None:
        when, unit = timestamp(value)
        self.timestamp_units[unit] += 1
        if when is None:
            return None
        self.years[when.year] += 1
        return when.year

    def report(self) -> dict[str, Any]:
        return {
            "message_databases": self.databases,
            "chats": self.chats,
            "messages": self.count,
            "messages_without_id": self.without_id,
            "text_column_types": dict(self.text_types.most_common()),
            "texts_that_look_like_words": self.text_wordlike,
            "content_types": {str(key): count for key, count in self.content_types.most_common(20)},
            "timestamp_units": dict(self.timestamp_units.most_common()),
            "years": {str(year): self.years[year] for year in sorted(self.years)},
        }


@dataclass(frozen=True, slots=True)
class Recent:
    when: int | float
    sender: str | None  # the sender's LINE id, if the database names one
    from_owner: bool  # no sender recorded: LINE stores the owner's own messages that way
    content: int | None
    text: str | None
    message_id: str | None


# LINE's content types as this backup showed them (112 and 96 carry photos too)
CONTENT_LABELS = {
    0: "",
    1: "[photo]",
    2: "[video]",
    3: "[voice message]",
    6: "[call]",
    7: "[sticker]",
    14: "[file]",
    96: "[photo]",
    112: "[photo]",
}
MAX_SHOWN_TEXT = 300


def recent_lines(
    messages: Messages,
    chat: str,
    full: set[str] | dict[str, Any],
    thumbs: set[str] | dict[str, Any],
) -> list[str]:
    """A chat's newest messages as lines for the owner's terminal, oldest first."""
    lines = []
    for _, _, item in sorted(messages.recent.get(chat, [])):
        when, _ = timestamp(item.when)
        shown_time = when.astimezone().strftime("%Y-%m-%d %H:%M") if when else "????-??-?? ??:??"
        if item.from_owner:
            who = "you"
        elif item.sender:
            who = messages.people.get(item.sender, "(unknown contact)")
        else:
            who = "(sender not recorded)"
        label = CONTENT_LABELS.get(item.content, f"[type {item.content}]")
        if label and item.message_id:
            if item.message_id in full:
                label += " (file in backup)"
            elif item.message_id in thumbs:
                label += " (thumbnail only)"
            else:
                label += " (no file)"
        text = (item.text or "").replace("\n", " / ")
        if len(text) > MAX_SHOWN_TEXT:
            text = text[:MAX_SHOWN_TEXT] + "…"
        if item.content not in (0, None) and text and not _wordlike(text):
            text = ""  # a sticker's or a photo's metadata, not words
        lines.append(f"{shown_time}  {who}: {' '.join(p for p in (label, text) if p)}")
    return lines


def timestamp(value: object) -> tuple[datetime | None, str]:
    """A LINE timestamp as a time, and the unit it seemed to be in."""
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return None, "text"
    if not isinstance(value, int | float) or value <= 0:
        return None, "missing"
    try:
        if value > 1e14:
            return datetime.fromtimestamp(value / 1e6, UTC), "microseconds since 1970"
        if value > 1e11:
            return datetime.fromtimestamp(value / 1e3, UTC), "milliseconds since 1970"
        if value > 1e9:
            return datetime.fromtimestamp(value, UTC), "seconds since 1970"
        return _APPLE_EPOCH + timedelta(seconds=value), "seconds since 2001"
    except (OverflowError, OSError, ValueError):
        return None, "out of range"


def links(
    files: list[MediaFile], messages: Messages, *, names: bool = False, chat_rank: int = 1
) -> dict[str, Any]:
    """How many media files tie to a message, and how many media messages have a file.

    With `names`, the chats with the most photo messages also carry their names: only for the
    owner's own terminal (`make line-backup-check NAMES=1`). If `messages.keep_last` is set, the
    newest messages of the chat ranked `chat_rank` come back too, as lines, also for the owner.
    """
    report: dict[str, Any] = messages.report()
    chat_ids = {chat for chat, _, _ in messages.by_id.values() if chat}
    found: dict[str, dict[str, set[str]]] = {"attachments": {}, "thumbnails": {}}
    for role in ("attachments", "thumbnails"):
        mine = [f for f in files if f.role == role]
        folders = {f.chat for f in mine}
        result = Counter[str]()
        kinds: dict[str, Counter[str]] = defaultdict(Counter)
        for f in mine:
            zid = message_id(f.name)
            known = messages.by_id.get(zid) if zid else None
            if known is None:
                outcome = "no message with that id" if zid else "name has no id"
            elif f.chat is not None and known[0] == f.chat:
                outcome = "message in the same chat"
                found[role].setdefault(zid, set()).add(f.kind)
            else:
                outcome = "message in another chat"
            result[outcome] += 1
            kinds[f.kind][outcome] += 1
        report[role] = {
            "files": len(mine),
            "chat_folders": len(folders),
            "chat_folders_that_are_chat_ids": len(folders & chat_ids),
            "chat_folder_shapes": dict(Counter(chat_shape(c) for c in folders).most_common(4)),
            "name_shapes": dict(Counter(name_shape(f.name) for f in mine).most_common(MAX_SHAPES)),
            "files_by_link": dict(result.most_common()),
            "by_kind": {kind: dict(c.most_common()) for kind, c in kinds.items()},
        }
    full, thumbs = found["attachments"], found["thumbnails"]
    coverage: dict[str, Counter[str]] = defaultdict(Counter)
    per_chat: dict[str, Counter[str]] = defaultdict(Counter)
    chat_years: dict[str, set[int]] = defaultdict(set)
    linked_types = {messages.by_id[z][1] for z in (*full, *thumbs)}
    for zid, (chat, content, year) in messages.by_id.items():
        if content not in MEDIA_TYPES and content not in linked_types:
            continue
        has = "full size" if zid in full else "thumbnail only" if zid in thumbs else "no file"
        coverage[str(content)]["messages"] += 1
        coverage[str(content)][has] += 1
        if content == 1 and chat:
            per_chat[chat]["photo messages"] += 1
            per_chat[chat][has] += 1
            if year:
                chat_years[chat].add(year)
    report["media_messages_by_content_type"] = {
        key: dict(value) for key, value in sorted(coverage.items())
    }
    biggest = sorted(per_chat, key=lambda c: per_chat[c]["photo messages"], reverse=True)
    report["chats_with_most_photo_messages"] = [
        {
            "rank": rank,
            **(messages.describe(chat) if names else {}),
            **dict(per_chat[chat]),
            "years": (
                f"{min(chat_years[chat])}-{max(chat_years[chat])}" if chat_years[chat] else None
            ),
        }
        for rank, chat in enumerate(biggest[:TOP_CHATS], start=1)
    ]
    if names and messages.keep_last and 1 <= chat_rank <= len(biggest):
        chosen = biggest[chat_rank - 1]
        report["last_messages"] = {
            "rank": chat_rank,
            **messages.describe(chosen),
            "lines": recent_lines(messages, chosen, full, thumbs),
        }
    return report


def _has_columns(conn: sqlite3.Connection, table: str, columns: set[str]) -> bool:
    found = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
    return columns <= found


def _sql_type(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, str):
        return "text"
    if isinstance(value, bytes):
        return "blob"
    return "number"


def _wordlike(text: str) -> bool:
    """Whether a text looks like something a person wrote, not an encrypted or encoded value."""
    return any(ch.isspace() or ord(ch) >= 0x2E80 for ch in text) or (
        len(text) <= 12 and text.isalpha()
    )


def read_messages(path: Path, into: Messages) -> bool:
    """Add a decrypted database's names, and its messages if it has a ZMESSAGE table."""
    uri = f"{path.resolve().as_uri()}?mode=ro&immutable=1"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error:
        return False
    try:
        into.add_names(conn)
        return into.add_database(conn)
    except sqlite3.DatabaseError:
        return False
    finally:
        conn.close()
