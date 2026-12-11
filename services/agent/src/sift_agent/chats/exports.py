"""Reading an export file on the owner's Mac, and the upload sent to the server.

`make import-chat FILE=…` runs `chat-parse` here, on the Mac: the file never goes to the
server, only the parsed messages do (`payload`), piped over SSH to `import-chat`.

Which sender is the owner: given with ME=…, or worked out. In a one-to-one chat the export
is named after the other person (WhatsApp's file name, LINE's first line), so the owner is
the other sender. Otherwise the server tries the names the owner had in earlier imports of
the same app.
"""

from __future__ import annotations

import io
import re
import zipfile
from datetime import UTC, tzinfo
from pathlib import Path
from typing import Any

from .model import APP_NAMES, App, ChatMessage, ParsedChat
from .parse import DateOrder, looks_like_line, looks_like_whatsapp, parse_line, parse_whatsapp

PAYLOAD_FORMAT = "sift-chat/1"
MAX_FILE_BYTES = 200 * 1024 * 1024
# "WhatsApp Chat - Sam Rivera.zip", "WhatsApp Chat with Sam Rivera.txt", localized variants
_WHATSAPP_NAME = re.compile(r"^WhatsApp\b.*?(?:\swith\s|\s[-–]\s|：|:\s)(?P<name>.+)$", re.I)


class ExportError(Exception):
    """The file is not a chat export this version can read."""


def read_export(path: Path) -> tuple[str, str]:
    """(the text of the export, a title from its file name). A WhatsApp .zip is opened and
    its chat text taken (media files in it are ignored)."""
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ExportError(f"{path.name} is over {MAX_FILE_BYTES // 2**20} MB")
    data = path.read_bytes()
    if zipfile.is_zipfile(io.BytesIO(data)):
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            texts = [n for n in archive.namelist() if n.lower().endswith(".txt")]
            if not texts:
                raise ExportError(f"{path.name} has no .txt chat file in it")
            name = "_chat.txt" if "_chat.txt" in texts else min(texts, key=len)
            data = archive.read(name)
    return _decode(data), title_from_file_name(path.stem)


def _decode(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ExportError("the file is not UTF-8 text") from None


def title_from_file_name(stem: str) -> str | None:
    match = _WHATSAPP_NAME.match(stem.strip())
    return match["name"].strip() if match else None


def parse_export(
    text: str,
    *,
    tz: tzinfo,
    title_hint: str | None = None,
    app: App | None = None,
    date_order: DateOrder = "mdy",
) -> ParsedChat:
    lines = text.replace("\r\n", "\n").split("\n")
    if app is None:
        app = (
            "line" if looks_like_line(lines) else "whatsapp" if looks_like_whatsapp(lines) else None
        )
    if app == "line":
        chat = parse_line(text, tz=tz, default_order=date_order)
        chat.title = chat.title or title_hint
    elif app == "whatsapp":
        chat = parse_whatsapp(text, tz=tz, title=title_hint, default_order=date_order)
    else:
        raise ExportError("this does not look like a WhatsApp or LINE chat export")
    if not chat.messages:
        raise ExportError(f"no messages found in this {APP_NAMES[app]} export")
    _settle_group(chat)
    return chat


def _settle_group(chat: ParsedChat) -> None:
    """Group or one-to-one, from the senders; a WhatsApp group's own notices ("Ana added
    Sam", sent under the group's name) become system messages."""
    senders = set(chat.senders())
    if chat.is_group is None:
        chat.is_group = len(senders) > 2 or (chat.title is not None and chat.title not in senders)
        if len(senders) <= 1:
            chat.is_group = False
    if chat.app == "whatsapp" and chat.is_group and chat.title:
        chat.messages = [
            ChatMessage(m.date, "", m.text, "system")
            if m.sender == chat.title and m.kind == "media"
            else m
            for m in chat.messages
        ]


def guess_me(chat: ParsedChat, me: str | None = None) -> str | None:
    """The owner's name in this chat, or None when it cannot be told."""
    senders = chat.senders()
    if me:
        return me if me in senders else _closest(me, senders)
    if not chat.is_group and chat.title and len(senders) == 2 and chat.title in senders:
        return next(name for name in senders if name != chat.title)
    return None


def _closest(me: str, senders: Any) -> str | None:
    folded = me.casefold().strip()
    matches = [name for name in senders if name.casefold().strip() == folded]
    return matches[0] if matches else None


def payload(chat: ParsedChat, *, me: str | None) -> dict[str, Any]:
    """What `import-chat` receives. Dates in UTC milliseconds."""
    return {
        "format": PAYLOAD_FORMAT,
        "app": chat.app,
        "title": chat.title or "",
        "is_group": bool(chat.is_group),
        "history": bool(chat.history),
        "me": me,
        "messages": [
            [int(m.date.astimezone(UTC).timestamp() * 1000), m.sender, m.text, m.kind]
            for m in chat.messages
        ],
    }


def summary(chat: ParsedChat, me: str | None, *, names: bool = True) -> list[str]:
    """Lines for the terminal: counts and dates; sender names only when `names` is set
    (the owner's own terminal, never a log)."""
    first, last = chat.messages[0].date, chat.messages[-1].date
    kinds = {kind: sum(m.kind == kind for m in chat.messages) for kind in ("text", "media")}
    lines = [
        f"{APP_NAMES[chat.app]} chat{' (group)' if chat.is_group else ''}:"
        f" {len(chat.messages)} messages ({kinds['text']} text, {kinds['media']} media),"
        f" {first:%Y-%m-%d} to {last:%Y-%m-%d}, dates read as {chat.date_order.upper()}.",
    ]
    if names:
        lines.append(f"Title: {chat.title or '(none)'}")
        top = ", ".join(f"{name} ({n})" for name, n in chat.senders().most_common(8))
        lines.append(f"Senders: {top}")
        lines.append(f"You: {me or 'not known (give ME="your name as shown in the chat")'}")
    if chat.skipped:
        lines.append(
            f"{chat.skipped} lines before the first message were not understood; their shapes"
            " (9 = digit, a = letter, 字 = Chinese/Japanese): " + " | ".join(chat.unknown)
        )
    return lines
