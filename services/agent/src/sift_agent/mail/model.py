"""The normalized email record that every connector produces."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True, slots=True)
class Address:
    name: str
    email: str  # lowercased; empty when the header had no usable address

    def display(self) -> str:
        if self.name and self.email:
            return f"{self.name} <{self.email}>"
        return self.name or self.email


@dataclass(slots=True)
class MailItem:
    """One email as a connector sees it. The index sanitizes `body` and `subject`."""

    provider_id: str  # unique within the account: Gmail id, Graph id, IMAP folder/uidvalidity/uid
    date: datetime  # timezone-aware
    subject: str = ""
    sender: Address | None = None
    to: list[Address] = field(default_factory=list)
    cc: list[Address] = field(default_factory=list)
    body: str = ""  # plain text
    thread_id: str | None = None
    message_id: str | None = None  # RFC 5322 Message-ID: spots the same email in two accounts
    folder: str | None = None
    labels: list[str] = field(default_factory=list)
    attachment_names: list[str] = field(default_factory=list)
    has_attachments: bool = False
    is_from_me: bool = False
    unread: bool | None = None
    # personal, updates, promotions, social or forums (mail/classify.py); None: not known
    category: str | None = None
