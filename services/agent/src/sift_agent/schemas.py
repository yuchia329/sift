"""HTTP request and response models: the v1 wire contract in docs/architecture.md."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


def ms_to_iso(ms: int) -> str:
    """Epoch milliseconds to ISO-8601 UTC with milliseconds, e.g. 2026-12-05T21:04:05.123Z."""
    return dt_to_iso(datetime.fromtimestamp(ms / 1000, UTC))


def dt_to_iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def iso_to_ms(value: str) -> int:
    """Parse an ISO-8601 timestamp (naive means UTC). Raises ValueError."""
    parsed = datetime.fromisoformat(value.strip())
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return int(parsed.timestamp() * 1000)


class _In(BaseModel):
    # Clients may send fields this server does not know yet.
    model_config = ConfigDict(extra="ignore")


class ClientContextIn(_In):
    tz: str = Field(min_length=1, max_length=64)
    now: datetime | None = None
    locale: str | None = Field(default=None, max_length=35)

    @field_validator("now")
    @classmethod
    def _aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value


_PLACE_ID = re.compile(r"^(mail|chat):[a-z][a-z0-9-]{0,23}$")


class ScopeIn(_In):
    """The places one message may look in (ids from GET /v1/places). Leave scope out to
    look everywhere."""

    places: list[str] = Field(min_length=1, max_length=32)

    @field_validator("places")
    @classmethod
    def _place_ids(cls, value: list[str]) -> list[str]:
        for place_id in value:
            if not _PLACE_ID.match(place_id):
                raise ValueError(f"not a place id: {place_id[:40]!r}")
        return list(dict.fromkeys(value))


class StartTurnIn(_In):
    text: str
    client_message_id: uuid.UUID
    client_context: ClientContextIn
    scope: ScopeIn | None = None

    @field_validator("text")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("text must not be empty")
        return value


class StartTurnOut(BaseModel):
    turn_id: str
    conversation_id: str
    user_message_id: str
    assistant_message_id: str


class ConversationOut(BaseModel):
    id: str
    title: str
    created_at: str
    updated_at: str


class ConversationSummaryOut(ConversationOut):
    preview: str
    active_turn_id: str | None


class ConversationListOut(BaseModel):
    conversations: list[ConversationSummaryOut]
    next_before: str | None


class MessageErrorOut(BaseModel):
    code: str
    message: str


class ProposalOut(BaseModel):
    """An action the agent proposed in this reply; the owner carries it out in the app.

    Same fields as the `proposal` SSE event. `kind` is "calendar_event" for now; clients skip
    kinds they don't know. All-day events have dates for start and end (end inclusive),
    others local date-times with their UTC offset.
    """

    id: str
    kind: str
    title: str
    all_day: bool
    start: str
    end: str
    time_zone: str
    location: str | None = None
    notes: str | None = None


class AddressOut(BaseModel):
    name: str | None = None
    email: str | None = None


class SourceOut(BaseModel):
    """An email the agent was shown while writing this reply. `opened`: read in full;
    otherwise it only appeared in search results. Same fields as the `source` SSE event."""

    id: str
    opened: bool
    date: str
    sender: AddressOut
    subject: str
    mailbox: str


class SourceEmailOut(BaseModel):
    """One source email as the agent read it: links reduced to their domain, codes masked,
    quoted history cut."""

    id: str
    date: str
    sender: AddressOut
    to: list[AddressOut] = Field(default_factory=list)
    cc: list[AddressOut] = Field(default_factory=list)
    subject: str
    mailbox: str
    folder: str | None = None
    attachments: list[str] = Field(default_factory=list)
    body: str


class MediaOut(BaseModel):
    """A file the agent showed the owner in this reply (show_media). Same fields as the
    `media` SSE event; the images come from the media endpoint."""

    id: str
    kind: str
    date: str
    sender: str | None = None
    name: str | None = None
    caption: str | None = None
    where: Literal["chat", "email", "photos"]
    title: str | None = None
    width: int | None = None
    height: int | None = None
    pages: int | None = None
    preview: bool
    # A photo or video of the owner's library: its iCloud id (the iPhone opens the same item
    # from its own library), Photos' place, and a video's length in seconds.
    cloud_id: str | None = None
    place: str | None = None
    duration: float | None = None


class PlaceOut(BaseModel):
    """A place to search: one mailbox (`mail:gmail`), one chat app (`chat:line`) or the photo
    library (`photos:icloud`). `items`: emails, chat messages, or photos and videos; `detail`:
    the mailbox's address, "12 chats", or "31,881 photos and videos"."""

    id: str
    kind: Literal["mail", "chat", "photos"]
    name: str
    detail: str | None = None
    items: int


class PlacesOut(BaseModel):
    places: list[PlaceOut]


class PlaceRefOut(BaseModel):
    """A place a user message was limited to."""

    id: str
    kind: Literal["mail", "chat", "photos"]
    name: str


class SearchedOut(PlaceRefOut):
    """A place the agent searched for a reply, and how many searches and counts it ran
    there. Same fields as the `searched` SSE event's places."""

    searches: int


class MessageOut(BaseModel):
    id: str
    turn_id: str
    role: Literal["user", "assistant"]
    text: str
    status: Literal["streaming", "complete", "cancelled", "error", "interrupted"]
    created_at: str
    error: MessageErrorOut | None
    proposals: list[ProposalOut] = Field(default_factory=list)
    sources: list[SourceOut] = Field(default_factory=list)
    media: list[MediaOut] = Field(default_factory=list)
    scope: list[PlaceRefOut] = Field(default_factory=list)  # user messages: where it could look
    searched: list[SearchedOut] = Field(default_factory=list)  # replies: where it looked


class ActiveTurnOut(BaseModel):
    id: str
    last_seq: int


class ConversationDetailOut(BaseModel):
    conversation: ConversationOut
    messages: list[MessageOut]
    active_turn: ActiveTurnOut | None


class RateLimitOut(BaseModel):
    status: str
    resets_at: str | None
    rate_limit_type: str | None
    utilization: float | None
    observed_at: str


class LastRunOut(BaseModel):
    """What the Claude CLI reported at the start of the most recent run (for smoke checks)."""

    observed_at: str
    tools: list[str] | None
    api_key_source: str | None
    model: str | None
    cli_version: str | None


class MailAccountOut(BaseModel):
    id: str
    provider: str
    display_name: str
    address: str | None
    messages: int
    oldest: str | None
    newest: str | None
    last_sync_at: str | None
    last_success_at: str | None
    last_error: str | None


class MailStatusOut(BaseModel):
    """Connected mailboxes. `enabled`: the agent has the mail tools on its next turn."""

    enabled: bool
    accounts: list[MailAccountOut]


class StatusOut(BaseModel):
    version: str
    revision: str | None
    runner: str
    model: str
    effort: str
    claude_auth: str
    cli_version: str | None
    active_turns: int
    max_concurrent_turns: int
    rate_limit: RateLimitOut | None
    last_run: LastRunOut | None
    mail: MailStatusOut | None = None  # None: mail switched off (SIFT_MAIL=off)


class CancelOut(BaseModel):
    accepted: bool = True
