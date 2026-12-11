"""A chat as an export file gives it: one conversation, its messages in order.

A history is stored the same way: the owner's own activity in an app (searches, watched
videos, posts liked or saved, accounts followed), one message per thing they did, whose
sender is the account, channel or site it is about, or the owner (chats/meta_export.py,
chats/takeout.py). Search, counts, search by meaning and scopes then work on it unchanged."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

App = Literal[
    "whatsapp",
    "line",
    "imessage",
    "instagram",
    "messenger",
    "facebook",
    "threads",
    "youtube",
    "google",
]
APPS: tuple[App, ...] = (
    "whatsapp",
    "line",
    "imessage",
    "instagram",
    "messenger",
    "facebook",
    "threads",
    "youtube",
    "google",
)
EXPORT_APPS: tuple[App, ...] = ("whatsapp", "line")  # what chat-parse reads from export files
APP_NAMES: dict[str, str] = {
    "whatsapp": "WhatsApp",
    "line": "LINE",
    "imessage": "iMessage",
    "instagram": "Instagram",
    "messenger": "Messenger",
    "facebook": "Facebook",
    "threads": "Threads",
    "youtube": "YouTube",
    "google": "Google",
}
Kind = Literal["text", "media", "system"]
KINDS: tuple[Kind, ...] = ("text", "media", "system")


@dataclass(frozen=True, slots=True)
class ChatMessage:
    date: datetime  # timezone-aware
    sender: str  # the name the export shows; "" for a system message
    text: str
    kind: Kind = "text"  # media: a photo, sticker or file (only its placeholder text)


@dataclass(slots=True)
class ParsedChat:
    app: App
    title: str | None  # the chat's name, when the export names it
    messages: list[ChatMessage] = field(default_factory=list)
    is_group: bool | None = None  # None: the export does not say
    skipped: int = 0  # lines before the first message that were not understood
    unknown: list[str] = field(default_factory=list)  # their shapes (no text): see shape()
    date_order: str = "ymd"
    history: bool = False  # the owner's activity in an app, not a conversation

    def senders(self) -> Counter[str]:
        return Counter(m.sender for m in self.messages if m.sender and m.kind != "system")


def count_words(chats: int, histories: int = 0) -> str:
    """ "3 chats", "1 history", "2 chats, 1 history"."""
    parts = []
    if chats or not histories:
        parts.append(f"{chats} chat{'s' if chats != 1 else ''}")
    if histories:
        parts.append(f"{histories} histor{'ies' if histories != 1 else 'y'}")
    return ", ".join(parts)


def shape(line: str, limit: int = 40) -> str:
    """A line with its content hidden, to report a format the parser does not know:
    digits become 9, letters a, Chinese or Japanese characters 字; punctuation stays."""
    out = []
    for ch in line[:limit]:
        if ch.isdigit():
            out.append("9")
        elif ch.isalpha():
            out.append("a" if ch.isascii() else "字")
        elif ch == "\t":
            out.append("⇥")
        else:
            out.append(ch)
    return "".join(out)
