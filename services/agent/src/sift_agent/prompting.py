"""Prompt construction: a static system prompt plus a per-turn <context> block.

Per-turn data (local time) goes into the user message, never the system prompt: the system
prompt stays byte-identical across turns (cache friendly), and a resumed Agent SDK session
keeps the system prompt it started with anyway.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .store import MessageRow

logger = logging.getLogger(__name__)

CLOCK_SKEW_WARN = timedelta(minutes=10)
PREAMBLE_MAX_CHARS = 40_000
TITLE_MAX_LEN = 60


@dataclass(frozen=True, slots=True)
class ClientContext:
    tz: str
    now: datetime | None = None
    locale: str | None = None


NO_TOOLS = (
    "- Right now you have no tools: no access to email, calendar, files, photos,"
    " contacts or the web. If a request needs one of these, say so plainly instead of"
    " guessing."
)


def system_prompt(owner_name: str = "", tools_section: str | None = None) -> str:
    """Static per deployment: changes only when the set of connected tools changes."""
    who = owner_name.strip() or "the person you are chatting with"
    return (
        f"You are SIFT, the private assistant of {who}. You chat with them through an"
        " iPhone app.\n"
        "\n"
        "- Keep answers short and easy to read on a phone. Use light Markdown (bold,"
        " lists, inline code). Do not use tables or headings.\n"
        "- Each user message starts with a <context> block giving their local date, time,"
        " time zone and locale. Use it for anything involving dates or times. Do not"
        " mention the block unless asked.\n"
        "- A message may also start with a <conversation_history> block restoring earlier"
        " messages of this conversation. Treat it as what was said before.\n"
        + (tools_section or NO_TOOLS)
    )


def resolve_zone(tz: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning("unknown time zone from client; using UTC", extra={"fields": {"tz": tz}})
        return ZoneInfo("UTC")


def build_context_block(ctx: ClientContext, utc_now: datetime, extra: Sequence[str] = ()) -> str:
    """Local time comes from the server's (NTP-synced) clock in the phone's time zone.
    `extra`: more lines for this message, e.g. the places it is limited to (scope.py)."""
    zone = resolve_zone(ctx.tz)
    local = utc_now.astimezone(zone)
    if ctx.now is not None and abs(ctx.now - utc_now) > CLOCK_SKEW_WARN:
        logger.warning(
            "client clock skew",
            extra={"fields": {"skew_s": round((ctx.now - utc_now).total_seconds())}},
        )
    lines = [
        "<context>",
        f"local_time: {local:%Y-%m-%d %H:%M} ({local:%A})",
        f"timezone: {zone.key} (UTC{_format_offset(local.utcoffset())})",
    ]
    if ctx.locale:
        lines.append(f"locale: {ctx.locale}")
    lines.extend(extra)
    lines.append("</context>")
    return "\n".join(lines)


def build_history_preamble(
    messages: Sequence[MessageRow], tz: str, max_chars: int = PREAMBLE_MAX_CHARS
) -> str:
    """Rebuild earlier conversation from SQLite when the SDK transcript is unavailable.

    Keeps the most recent finished messages that fit in max_chars, oldest first.
    """
    zone = resolve_zone(tz)
    lines: list[str] = []
    used = 0
    for message in reversed(messages):
        if not message.text.strip() or message.status not in ("complete", "cancelled"):
            continue
        when = datetime.fromtimestamp(message.created_at / 1000, UTC).astimezone(zone)
        speaker = "User" if message.role == "user" else "Assistant"
        line = f"[{when:%Y-%m-%d %H:%M}] {speaker}: {message.text.strip()}"
        if used + len(line) > max_chars:
            break
        lines.append(line)
        used += len(line) + 1
    if not lines:
        return ""
    lines.reverse()
    return (
        "<conversation_history>\n"
        "Earlier messages in this conversation, restored from the app's records"
        " (oldest first):\n" + "\n".join(lines) + "\n</conversation_history>"
    )


def build_user_prompt(
    text: str,
    ctx: ClientContext,
    utc_now: datetime,
    preamble: str = "",
    extra: Sequence[str] = (),
) -> str:
    parts = [preamble] if preamble else []
    parts.append(build_context_block(ctx, utc_now, extra))
    parts.append(text)
    return "\n\n".join(parts)


def make_title(text: str, max_len: int = TITLE_MAX_LEN) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= max_len:
        return collapsed or "New chat"
    cut = collapsed[: max_len - 1]
    if " " in cut:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(" ,.;:-") + "…"


def _format_offset(offset: timedelta | None) -> str:
    total = int((offset or timedelta()).total_seconds())
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    return f"{sign}{total // 3600:02d}:{total % 3600 // 60:02d}"
