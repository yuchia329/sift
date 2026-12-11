"""Parsers for the text files WhatsApp and LINE export a chat to.

Both apps write each message's time in the phone's language and date format, without a time
zone, so the formats vary: `[12/25/23, 9:41:05 PM] Name: text` (WhatsApp, iPhone),
`25/12/2023, 21:41 - Name: text` (WhatsApp, Android), `[2023/12/25 下午9:41:05] Name: text`
(Chinese), and LINE's date lines followed by `21:41<TAB>Name<TAB>text`. Times are read in the
time zone the owner gives (their Mac's). Day and month order is taken from the file itself
(a 25 can only be a day); a file whose dates never tell defaults to month first, or the
order the owner gives.

A line that does not start a message continues the one before it (multi-line messages).
Lines before the first message that are not understood are counted, and their shapes (no
text) kept, so a format the parser does not know can be reported without showing the chat.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, tzinfo

from .model import ChatMessage, Kind, ParsedChat, shape

DateOrder = str  # "ymd", "mdy" or "dmy"
MAX_UNKNOWN_SHAPES = 5

# Spaces that are not plain spaces (iPhones put U+202F before AM/PM).
_SPACES = {"\u202f": " ", "\u00a0": " ", "\u2009": " "}
_PLAIN_SPACES = str.maketrans(_SPACES)
# ...and the direction marks phones put around names and media notes.
_MARKS = str.maketrans(
    {**_SPACES, "\u200e": None, "\u200f": None, "\ufeff": None, "\u202a": None, "\u202c": None}
)
_NUMERIC_DATE = r"\d{1,4}[./-]\d{1,2}[./-]\d{1,4}\.?"
_CJK_DATE = r"\d{4}年\d{1,2}月\d{1,2}日"
_DATE = rf"(?P<date>{_NUMERIC_DATE}|{_CJK_DATE})"
_DAY_PART = r"上午|下午|午前|午後|凌晨|早上|中午|晚上|傍晚"
_TIME_CORE = (
    rf"(?:(?:{_DAY_PART})\s?)?\d{{1,2}}[:.]\d{{2}}(?:[:.]\d{{2}})?(?:\s?(?:[AaPp]\.?\s?[Mm]\.?))?"
)
_TIME = rf"(?P<time>{_TIME_CORE})"


@dataclass(frozen=True, slots=True)
class _Head:
    raw_date: str
    raw_time: str
    rest: str


# ----- dates and times -----


def _date_parts(raw: str) -> tuple[int, int, int] | None:
    raw = raw.strip().rstrip(".")
    match = re.fullmatch(r"(\d{4})年(\d{1,2})月(\d{1,2})日", raw)
    if match:
        return int(match[1]), int(match[2]), int(match[3])
    parts = re.split(r"[./-]", raw)
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return None
    a, b, c = (int(p) for p in parts)
    return a, b, c


def detect_order(raw_dates: Iterable[str], default: DateOrder = "mdy") -> DateOrder:
    """The order of dates whose year is not first: day first if a first number is above 12,
    month first if a second number is, otherwise `default`. ymd when every year comes first
    (a 4-digit first number is always read as a year: see parse_date)."""
    first_big = second_big = other = False
    for raw in raw_dates:
        parts = _date_parts(raw)
        if parts is None or parts[0] > 31 or "年" in raw:
            continue
        other = True
        first_big = first_big or parts[0] > 12
        second_big = second_big or parts[1] > 12
    if not other:
        return "ymd"
    if first_big and not second_big:
        return "dmy"
    if second_big and not first_big:
        return "mdy"
    return default


def parse_date(raw: str, order: DateOrder) -> date | None:
    parts = _date_parts(raw)
    if parts is None:
        return None
    a, b, c = parts
    if "年" in raw or a > 31:
        year, month, day = a, b, c
    elif order == "dmy":
        day, month, year = a, b, c
    elif order == "ymd":
        year, month, day = a, b, c
    else:
        month, day, year = a, b, c
    if year < 100:
        year += 2000
    try:
        return date(year, month, day)
    except ValueError:
        return None


def parse_time(raw: str) -> time | None:
    text = raw.strip()
    part = ""
    match = re.match(rf"({_DAY_PART})\s?", text)
    if match:
        part, text = match[1], text[match.end() :]
    suffix = re.search(r"([AaPp])\.?\s?[Mm]\.?$", text)
    if suffix:
        part = "pm" if suffix[1].lower() == "p" else "am"
        text = text[: suffix.start()].strip()
    numbers = re.split(r"[:.]", text)
    try:
        hour, minute = int(numbers[0]), int(numbers[1])
        second = int(numbers[2]) if len(numbers) > 2 else 0
    except (ValueError, IndexError):
        return None
    if part in ("pm", "下午", "午後", "晚上", "傍晚") and hour < 12:
        hour += 12
    elif part == "中午" and hour < 11:
        hour += 12
    elif part in ("am", "上午", "午前", "凌晨", "早上") and hour == 12:
        hour = 0
    try:
        return time(hour, minute, second)
    except ValueError:
        return None


def _at(day: date | None, clock: time | None, tz: tzinfo) -> datetime | None:
    if day is None or clock is None:
        return None
    return datetime.combine(day, clock, tzinfo=tz)


# ----- WhatsApp -----

_WA_IOS = re.compile(rf"^\[{_DATE},?\s{_TIME}\]\s?(?P<rest>.*)$")
_WA_ANDROID = re.compile(rf"^{_DATE},?\s{_TIME}\s?[-–]\s(?P<rest>.*)$")
_WA_MEDIA_TEXT = re.compile(r"^<[^<>]{1,60}>$")  # Android: <Media omitted>
# iPhone exports put this notice under the other person's name, marked like a media note.
_WA_NOTICE = re.compile(r"end-to-end|端對端|端到端|エンドツーエンド|종단간", re.I)


def looks_like_whatsapp(lines: list[str]) -> bool:
    heads = sum(1 for line in lines[:50] if _wa_head(line))
    return heads >= 1


def _wa_head(line: str) -> _Head | None:
    # The marks inside the line stay: one before the text marks a media note (see _wa_message).
    clean = line.translate(_PLAIN_SPACES).lstrip("\u200e\u200f\ufeff")
    match = _WA_IOS.match(clean) or _WA_ANDROID.match(clean)
    if not match:
        return None
    return _Head(match["date"], match["time"], match["rest"])


def parse_whatsapp(
    text: str, *, tz: tzinfo, title: str | None = None, default_order: DateOrder = "mdy"
) -> ParsedChat:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    heads = [(_wa_head(line), line) for line in lines]
    order = detect_order((h.raw_date for h, _ in heads if h), default_order)
    chat = ParsedChat(app="whatsapp", title=title, date_order=order)
    current: dict[str, object] | None = None

    def flush() -> None:
        if current is not None:
            chat.messages.append(_wa_message(current))

    for head, line in heads:
        if head is not None:
            when = _at(parse_date(head.raw_date, order), parse_time(head.raw_time), tz)
            if when is not None:
                flush()
                current = {"date": when, "rest": head.rest, "more": []}
                continue
        if current is None:
            if line.strip():
                _skip(chat, line)
            continue
        current["more"].append(line)  # type: ignore[union-attr]
    flush()
    return chat


def _wa_message(raw: dict[str, object]) -> ChatMessage:
    rest = str(raw["rest"])
    more = [str(line) for line in raw["more"]]  # type: ignore[attr-defined]
    sender, sep, body = rest.partition(": ")
    if not sep:  # "Messages and calls are end-to-end encrypted", "Alex added Sam"
        sender, body = "", rest
    marked = body.startswith(("\u200e", "\u200f"))
    sender = sender.translate(_MARKS).strip()
    body = "\n".join([body, *more]).translate(_MARKS).strip()
    kind: Kind = "text"
    if not sender or (marked and _WA_NOTICE.search(body)):
        kind, sender = "system", ""
    elif marked or _WA_MEDIA_TEXT.match(body):  # media, or a group notice: see exports.py
        kind = "media"
    return ChatMessage(date=raw["date"], sender=sender, text=body, kind=kind)  # type: ignore[arg-type]


# ----- LINE -----

_LINE_HEADER = re.compile(r"^\[LINE\]\s*(?P<title>.+?)\s*$")
_LINE_SAVED = re.compile(r"^(?:Saved on|儲存日期|保存日期|保存日時|저장일시)\s*[:：]")
# "2023/12/25(Mon)", "2023/12/25（一）", "2023.12.25 Monday", "Mon, 12/25/2023", "2023/12/25 週一"
_LINE_DATE = re.compile(
    rf"^(?:[A-Za-z]{{2,9}}\.?,?\s)?{_DATE}\s*(?:[(（]?\s*(?:[A-Za-z]{{2,9}}\.?|"
    r"(?:週|周|星期)?[一二三四五六日天]|[月火水木金土日](?:曜日?)?)\s*[)）]?)?\s*$"
)
_LINE_MESSAGE = re.compile(rf"^(?P<time>{_TIME_CORE})\t(?P<rest>.*)$")
_LINE_MEDIA = re.compile(r"^\[[^\[\]]{1,24}\]$")  # [Photo], [Sticker], [照片], [貼圖]
_LINE_TITLES = (
    (re.compile(r"^Chat history with (?P<name>.+)$", re.I), False),
    (re.compile(r"^Chat history in (?P<name>.+)$", re.I), True),
    (re.compile(r"^(?:與|与)(?P<name>.+?)的聊天(?:記錄|记录|紀錄)$"), None),
    (re.compile(r"^(?P<name>.+?)的聊天(?:記錄|记录|紀錄)$"), None),
    (re.compile(r"^(?P<name>.+?)とのトーク履歴$"), False),
    (re.compile(r"^(?P<name>.+?)のトーク履歴$"), None),
)


def looks_like_line(lines: list[str]) -> bool:
    first = next((line.translate(_MARKS).strip() for line in lines if line.strip()), "")
    if _LINE_HEADER.match(first):
        return True
    return sum(1 for line in lines[:80] if _LINE_MESSAGE.match(line.translate(_MARKS))) >= 3


def line_title(header: str) -> tuple[str, bool | None]:
    """The chat's name in a LINE header, and whether the header says it is a group."""
    for pattern, group in _LINE_TITLES:
        match = pattern.match(header)
        if match:
            return match["name"].strip(), group
    return header.strip(), None


def parse_line(text: str, *, tz: tzinfo, default_order: DateOrder = "mdy") -> ParsedChat:
    lines = [line.translate(_MARKS) for line in text.replace("\r\n", "\n").split("\n")]
    date_lines = [m["date"] for line in lines if (m := _LINE_DATE.match(line.strip()))]
    order = detect_order(date_lines, default_order)
    chat = ParsedChat(app="line", title=None, date_order=order)
    day: date | None = None
    current: dict[str, object] | None = None
    previous_blank = True

    def flush() -> None:
        if current is not None:
            chat.messages.append(_line_message(current))

    for index, line in enumerate(lines):
        stripped = line.strip()
        if index < 3 and chat.title is None and (header := _LINE_HEADER.match(stripped)):
            chat.title, chat.is_group = line_title(header["title"])
            previous_blank = False
            continue
        if index < 4 and _LINE_SAVED.match(stripped):
            continue
        date_match = _LINE_DATE.match(stripped) if previous_blank or current is None else None
        if date_match and (found := parse_date(date_match["date"], order)) is not None:
            flush()
            current, day = None, found
            previous_blank = False
            continue
        previous_blank = not stripped
        message = _LINE_MESSAGE.match(line)
        if message and day is not None:
            when = _at(day, parse_time(message["time"]), tz)
            if when is not None:
                flush()
                current = {"date": when, "rest": message["rest"], "more": []}
                continue
        if current is None:
            if stripped:
                _skip(chat, line)
            continue
        current["more"].append(line)  # type: ignore[union-attr]
    flush()
    return chat


def _line_message(raw: dict[str, object]) -> ChatMessage:
    fields = str(raw["rest"]).split("\t", 1)
    more = [str(line) for line in raw["more"]]  # type: ignore[attr-defined]
    while more and not more[-1].strip():
        more.pop()
    if len(fields) == 1:  # "21:41<TAB>Sam joined the group"
        sender, body = "", fields[0]
    else:
        sender, body = fields[0].strip(), fields[1]
    body = "\n".join([body, *more])
    if more and body.startswith('"') and body.endswith('"'):  # a multi-line message is quoted
        body = body[1:-1].replace('""', '"')
    body = body.strip()
    kind: Kind = "text"
    if not sender:
        kind = "system"
    elif _LINE_MEDIA.match(body):
        kind = "media"
    return ChatMessage(date=raw["date"], sender=sender, text=body, kind=kind)  # type: ignore[arg-type]


def _skip(chat: ParsedChat, line: str) -> None:
    chat.skipped += 1
    if len(chat.unknown) < MAX_UNKNOWN_SHAPES:
        chat.unknown.append(shape(line.strip()))
