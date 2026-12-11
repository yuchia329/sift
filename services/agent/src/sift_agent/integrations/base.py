"""The contract every mail integration implements.

An integration has two parts:
- connect: a one-time, interactive sign-in run by the owner on the server
  (`python -m sift_agent connect <name>`). It stores credentials in the SecretStore.
- sync: pulls new and changed emails into the mail index. Runs from a systemd timer, never
  from the web service, and never calls an LLM.

A new source copies this shape (see docs/integrations.md). Actions (tools the agent can
call) are separate: the agent only ever reads the index.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from ..mail.model import MailItem


class SyncError(Exception):
    """A sync failed. The message is stored and shown in /v1/status: never put secrets in it."""


class AuthExpired(SyncError):
    """The stored sign-in no longer works (revoked, expired, password changed). Reconnect."""


@dataclass(slots=True)
class SyncReport:
    upserted: int = 0
    deleted: int = 0
    complete: bool = True  # False: stopped at the time budget; the next run continues


class MailWriter(Protocol):
    """What a connector may do to the index during one sync of its account."""

    def upsert(self, items: list[MailItem]) -> None: ...

    def delete(self, provider_ids: list[str]) -> None: ...

    def provider_ids(self, prefix: str = "") -> set[str]:
        """Provider ids already indexed for this account (optionally with this prefix)."""
        ...

    def set_categories(self, categories: dict[str, str]) -> None:
        """Set the category of emails already indexed ({provider_id: category})."""
        ...

    def checkpoint(self, state: dict[str, Any]) -> None:
        """Persist the sync cursor now, so an interrupted backfill resumes here."""
        ...

    def set_address(self, address: str) -> None:
        """The mailbox's own address (marks emails the owner sent)."""
        ...

    def out_of_time(self) -> bool:
        """True once this run's time budget is spent: checkpoint and return early."""
        ...


class MailConnector(Protocol):
    account_id: str  # "gmail", "outlook", "icloud"
    provider: str  # "gmail", "outlook", "imap"
    display_name: str  # "Gmail", "Outlook", "iCloud Mail"

    async def sync(self, writer: MailWriter, state: dict[str, Any]) -> SyncReport:
        """Bring the index up to date. `state` is the last checkpointed cursor ({} at first)."""
        ...


@dataclass(slots=True)
class ConnectIO:
    """Terminal I/O for the interactive connect commands (replaced in tests)."""

    say: Callable[[str], None]
    ask: Callable[[str], str]
    ask_secret: Callable[[str], str]  # no echo
