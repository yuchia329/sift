"""Actions the agent proposes and the owner carries out in the app.

The agent never changes anything outside SIFT. To act, it calls a propose_* tool: the tool
checks the details and adds a `proposal` event to the turn, which the app shows as a card.
Only the owner's tap there carries it out, on the phone. A calendar event goes through
iOS's own event editor, where the owner confirms it once more.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from claude_agent_sdk import SdkMcpTool, ToolAnnotations

from .logs import log_fields
from .mail.sanitize import sanitize_line, sanitize_text

logger = logging.getLogger(__name__)

SERVER_NAME = "sift"
PREFIX = f"mcp__{SERVER_NAME}__"
PROPOSE_EVENT = "propose_event"
ACTION_TOOL_NAMES = (PROPOSE_EVENT,)
ACTION_TOOLS = tuple(PREFIX + name for name in ACTION_TOOL_NAMES)

MAX_PROPOSALS_PER_TURN = 5
TITLE_MAX = 200
LOCATION_MAX = 200
NOTES_MAX = 1_000
MAX_DAYS = 31
PAST_GRACE = timedelta(days=1)
FUTURE_LIMIT = timedelta(days=3 * 366)

# Receives each proposal's payload: the turn's `proposal` event and its saved message.
Emit = Callable[[dict[str, Any]], None]

PROMPT_SECTION = """\
- You can propose a calendar event with propose_event, for example from an email about a \
booking, an appointment or a deadline. The user sees it as a card in the app and adds it \
with a tap; nothing is added until they do, so never say it was added. Give times in the \
user's local time from the <context> block. Propose only events the user asked for or \
clearly wants."""

_DESCRIPTION = (
    "Show the user a calendar event they can add with one tap in the app. Nothing is added"
    " until they do. Times are the user's local time."
)
_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "description": "Short title, e.g. Dentist (Dr. Lee)"},
        "start": {
            "type": "string",
            "description": "Local start: 2026-03-14T15:30, or 2026-03-14 for an all-day event",
        },
        "end": {
            "type": "string",
            "description": "Local end in the same form as start. Default: one hour after"
            " start, or the same day for an all-day event",
        },
        "location": {"type": "string", "description": "Place or address, if known"},
        "notes": {
            "type": "string",
            "description": "A line or two the user will want at hand (reference number,"
            " who is coming). Plain text, no links",
        },
    },
    "required": ["title", "start"],
    "additionalProperties": False,
}
# It changes nothing by itself: the owner carries the proposal out in the app.
_ANNOTATIONS = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
_DATE_ONLY = re.compile(r"\d{4}-\d{2}-\d{2}")


@dataclass(frozen=True, slots=True)
class EventProposal:
    id: str
    title: str
    start: datetime | date  # a date for an all-day event
    end: datetime | date  # all-day: the last day, inclusive
    time_zone: str
    location: str | None = None
    notes: str | None = None

    @property
    def all_day(self) -> bool:
        return not isinstance(self.start, datetime)

    def payload(self) -> dict[str, Any]:
        """The `proposal` event's data, also saved with the assistant message."""
        return {
            "id": self.id,
            "kind": "calendar_event",
            "title": self.title,
            "all_day": self.all_day,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "time_zone": self.time_zone,
            "location": self.location,
            "notes": self.notes,
        }

    def summary(self) -> str:
        """For the model: what the card shows."""
        if isinstance(self.start, datetime) and isinstance(self.end, datetime):
            if self.start.date() == self.end.date():
                when = f"{_day(self.start)}, {self.start:%H:%M}–{self.end:%H:%M}"
            else:
                when = f"{_day(self.start)} {self.start:%H:%M} – {_day(self.end)} {self.end:%H:%M}"
        elif self.start == self.end:
            when = f"{_day(self.start)}, all day"
        else:
            when = f"{_day(self.start)} – {_day(self.end)}, all day"
        where = f" at {self.location}" if self.location else ""
        return f"“{self.title}” on {when}{where} ({self.time_zone})"


def parse_event(args: dict[str, Any], tz: tzinfo, now: datetime) -> EventProposal:
    """Checks the model's arguments. ValueError messages are written for the model."""
    title = sanitize_line(str(args.get("title") or ""), TITLE_MAX).strip()
    if not title:
        raise ValueError("title is required")
    start = _when(args.get("start"), tz, "start")
    end_value = args.get("end")
    if end_value in (None, ""):
        end: datetime | date = start + timedelta(hours=1) if isinstance(start, datetime) else start
    else:
        end = _when(end_value, tz, "end")
    if isinstance(start, datetime) != isinstance(end, datetime):
        raise ValueError(
            "start and end must both be dates (an all-day event) or both dates with a time"
        )
    local_now = now.astimezone(tz)
    if isinstance(start, datetime) and isinstance(end, datetime):
        if end <= start:
            raise ValueError("end must be after start")
        too_long = end - start > timedelta(days=MAX_DAYS)
        past = end < local_now - PAST_GRACE
        far = start > local_now + FUTURE_LIMIT
    else:
        assert isinstance(start, date) and isinstance(end, date)
        if end < start:
            raise ValueError("end must be on or after start")
        too_long = (end - start).days >= MAX_DAYS
        past = end < (local_now - PAST_GRACE).date()
        far = start > (local_now + FUTURE_LIMIT).date()
    if too_long:
        raise ValueError(f"an event can last at most {MAX_DAYS} days")
    if past:
        raise ValueError(f"that is in the past (today is {local_now:%Y-%m-%d}): check the date")
    if far:
        raise ValueError("that is more than three years away: check the year")
    location = sanitize_line(str(args.get("location") or ""), LOCATION_MAX).strip()
    # not an email: nothing is cut as "reply history"
    notes = sanitize_text(str(args.get("notes") or ""), NOTES_MAX, history=False).strip()
    return EventProposal(
        id=uuid.uuid4().hex,
        title=title,
        start=start,
        end=end,
        time_zone=_zone_name(tz),
        location=location or None,
        notes=notes or None,
    )


class ActionTools:
    """The propose_* tools of one turn. Each accepted proposal goes to `emit`."""

    allowed_tools = ACTION_TOOLS

    def __init__(self, emit: Emit, *, now: Callable[[], datetime] | None = None) -> None:
        self._emit = emit
        self._now = now or (lambda: datetime.now(UTC))
        self._proposed = 0

    def build(self, tz: tzinfo) -> list[SdkMcpTool[Any]]:
        async def propose_event(args: dict[str, Any]) -> dict[str, Any]:
            if self._proposed >= MAX_PROPOSALS_PER_TURN:
                return _error(
                    f"at most {MAX_PROPOSALS_PER_TURN} events per reply: ask the user first"
                )
            event = parse_event(args, tz, self._now())
            self._proposed += 1
            self._emit(event.payload())
            return _text(
                f"Shown to the user as a card: {event.summary()}. Nothing is added until"
                " they tap Add in the app."
            )

        return [
            SdkMcpTool(
                name=PROPOSE_EVENT,
                description=_DESCRIPTION,
                input_schema=_SCHEMA,
                handler=_logged(PROPOSE_EVENT, propose_event),
                annotations=_ANNOTATIONS,
            )
        ]

    def describe(self, name: str, args: dict[str, Any] | None) -> str:
        return "Preparing a calendar event"

    def prompt_section(self) -> str:
        return PROMPT_SECTION

    async def call(self, name: str, args: dict[str, Any], tz_name: str = "UTC") -> str:
        """Run one tool directly (the fake runner and tests use this)."""
        for tool in self.build(zone(tz_name)):
            if tool.name == name.removeprefix(PREFIX):
                result = await tool.handler(args)
                return "\n".join(part.get("text", "") for part in result.get("content", []))
        raise KeyError(name)


def zone(name: str) -> tzinfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return UTC


def _when(value: Any, tz: tzinfo, field: str) -> datetime | date:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{field} is required")
    try:
        if _DATE_ONLY.fullmatch(text):
            return date.fromisoformat(text)
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(f"{field} must look like 2026-03-14T15:30 or 2026-03-14") from None
    # A time without an offset is the user's local time; one with an offset is converted.
    local = parsed.replace(tzinfo=tz) if parsed.tzinfo is None else parsed.astimezone(tz)
    return local.replace(second=0, microsecond=0)


def _day(value: date) -> str:
    return f"{value:%a} {value:%b} {value.day}, {value.year}"


def _zone_name(tz: tzinfo) -> str:
    return getattr(tz, "key", None) or str(tz)


def _text(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _error(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


def _logged(name: str, handler: Callable[[dict[str, Any]], Any]) -> Callable[[dict[str, Any]], Any]:
    async def run(args: dict[str, Any]) -> dict[str, Any]:
        started = time.monotonic()
        outcome = "ok"
        try:
            result: dict[str, Any] = await handler(args)
            if result.get("is_error"):
                outcome = "tool_error"
            return result
        except ValueError as exc:  # bad input from the model; the message is for it
            outcome = "bad_input"
            return _error(str(exc))
        except Exception:
            outcome = "exception"
            logger.exception("action tool failed", extra=log_fields(tool=name))
            return _error("the proposal could not be prepared; try again")
        finally:
            # never the title, place or notes
            logger.info(
                "action tool",
                extra=log_fields(
                    tool=name,
                    outcome=outcome,
                    duration_ms=int((time.monotonic() - started) * 1000),
                ),
            )

    return run
