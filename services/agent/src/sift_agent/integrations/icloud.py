"""iCloud Mail connector: IMAP over TLS with an app-specific password.

Connect (`make connect-icloud`): asks for the iCloud Mail address and an app-specific password
(account.apple.com > Sign-In and Security > App-Specific Passwords; two-factor authentication
required), checks them by signing in, and stores them in the SecretStore as
{"username", "password", "host", "port", "address"}.

Sync: every folder except Junk, Deleted Messages and Drafts. Folders are opened read-only
(EXAMINE) and bodies read with BODY.PEEK, so a sync never marks mail as read. Mail in Sent
Messages is the owner's. An email's provider id is "<folder>/<UIDVALIDITY>/<UID>", the folder
being its IMAP name. Each run first picks up new mail in every folder (UIDs above the folder's
high-water mark, oldest first), then continues the backfill: newest first, back to
SIFT_MAIL_BACKFILL_DAYS, INBOX and Sent before the other folders, checkpointed after every
batch so a long first backfill spans several runs. Once a folder's backfill is complete, mail
that is gone from it (deleted, moved) is removed from the index. A new UIDVALIDITY voids the
folder's UIDs: its rows are deleted and it starts over. A lost connection is reopened (twice
at most per run) when it was making progress.

State: {"folders": {<IMAP name>: {"uidvalidity", "last_uid", "backfill_below", "complete"}}}

The IMAP engine here (sessions, cursors, backfill) serves other app-password IMAP services
too: an `ImapService` says which folders to sync and how a fetched message becomes a MailItem
(see gmail_imap.py).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import imaplib
import itertools
import logging
import re
import socket
import ssl
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any, NamedTuple, Protocol

from ..config import SyncSettings
from ..logs import log_fields
from ..mail.attachments import Attachment, extract
from ..mail.model import MailItem
from ..mail.parse import parse_rfc822
from . import ConnectorContext, display_name, reconnect_hint, secret_name
from .base import AuthExpired, ConnectIO, MailWriter, SyncError, SyncReport

logger = logging.getLogger(__name__)

ACCOUNT_ID = "icloud"
DISPLAY_NAME = "iCloud Mail"
PROVIDER = "imap"
REJECTED = "iCloud rejected the app-specific password: create a new one."
AUTH_REJECTED = f"{REJECTED} {reconnect_hint(ACCOUNT_ID, ACCOUNT_ID)}"

FETCH_BATCH = 50
CATEGORIZE_BATCH = 500  # UIDs per category search when categorizing indexed mail
CATEGORIES_VERSION = 1  # bump to ask the provider for every indexed email's category again
BODY_PEEK_BYTES = 262_144  # the first 256 KB: headers and text, not the big attachments
FETCH_ITEMS = f"(UID FLAGS INTERNALDATE BODY.PEEK[]<0.{BODY_PEEK_BYTES}>)"
IMAP_TIMEOUT_S = 60
MAX_LINE_BYTES = 32_000_000  # a SEARCH answer lists every matching UID on one line
MAX_RECONNECTS = 2  # per run, after a connection that made progress was lost

SKIP_FLAGS = frozenset({"\\junk", "\\trash", "\\drafts", "\\noselect", "\\nonexistent"})
SKIP_NAMES = frozenset({"junk", "deleted messages", "drafts"})  # iCloud's names, if unflagged
SENT_NAMES = frozenset({"sent messages"})
APPLE_DOMAINS = frozenset({"icloud.com", "me.com", "mac.com"})

INSTRUCTIONS = """\
SIFT reads iCloud Mail over IMAP with an app-specific password, never your Apple Account
password. To create one (two-factor authentication must be on for your Apple Account):
  1. Open https://account.apple.com and go to Sign-In and Security > App-Specific Passwords.
  2. Create a password named "SIFT" and copy it (it looks like abcd-efgh-ijkl-mnop).
Sign in with your iCloud Mail address (name@icloud.com, @me.com or @mac.com). The password is
stored encrypted on this server; revoking it on the same page disconnects SIFT.
"""

_ADDRESS = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_BUSY = re.compile(r"\[(UNAVAILABLE|LIMIT|INUSE|SERVERBUG)\]", re.IGNORECASE)
_PROVIDER_ID = re.compile(r"(.+)/(\d+)/(\d+)", re.ASCII | re.DOTALL)
_APPLE_NOTE = re.compile(
    rb"^x-uniform-type-identifier:[ \t]*com\.apple\.mail-note", re.IGNORECASE | re.MULTILINE
)
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_INTERNALDATE = re.compile(
    r"\s*(\d{1,2})-([A-Za-z]{3})-(\d{4}) (\d{2}):(\d{2}):(\d{2}) ([+-])(\d{2})(\d{2})\s*"
)
_LITERAL_MARK = re.compile(rb"~?\{\d+\+?\}\s*$")


# ----- the session interface -----


class ImapError(Exception):
    """An IMAP failure. The message is a short fixed text: never server output or secrets."""


class ImapAuthError(ImapError):
    """The server rejected the username or the password."""


class ImapUnavailable(ImapError):
    """No usable connection: network, TLS, timeout, or the server refuses sessions for now."""


class ImapCommandError(ImapError):
    """The server answered NO or BAD to a command; the connection is still usable."""


@dataclass(frozen=True, slots=True)
class ImapFolder:
    """A LIST entry. `name` is the server's (modified UTF-7) name, sent back as is."""

    name: str
    delimiter: str | None = "/"
    flags: frozenset[str] = frozenset()

    @property
    def display_name(self) -> str:
        return "Inbox" if self.name.upper() == "INBOX" else decode_mutf7(self.name)


class SelectInfo(NamedTuple):
    uidvalidity: int
    exists: int
    uidnext: int | None  # None when the server did not say


class FetchedMessage(NamedTuple):
    uid: int
    flags: frozenset[str]
    internaldate: datetime | None
    raw: bytes  # the first BODY_PEEK_BYTES of the RFC 822 message
    labels: tuple[str, ...] = ()  # Gmail's X-GM-LABELS, when asked for
    thread_id: str | None = None  # Gmail's X-GM-THRID, when asked for


class ImapSession(Protocol):
    """The IMAP commands the connector uses: ImaplibSession, or a fake in tests."""

    async def login(self, username: str, password: str) -> None: ...

    async def list_folders(self) -> list[ImapFolder]: ...

    async def select(self, folder: str, readonly: bool = True) -> SelectInfo: ...

    async def uid_search(self, criteria: str) -> list[int]:
        """UIDs matching ASCII criteria (`UID 5:*`, `SINCE 01-Jan-2025`, `ALL`), ascending."""
        ...

    async def uid_fetch(self, uids: Sequence[int]) -> list[FetchedMessage]: ...

    async def uid_fetch_whole(self, uid: int) -> bytes | None:
        """The whole message, attachments included (None: no such UID)."""
        ...

    async def logout(self) -> None:
        """End the session and close the connection."""
        ...


type SessionFactory = Callable[[str, int], Awaitable[ImapSession]]


@dataclass(frozen=True, slots=True)
class ImapService:
    """What differs between app-password IMAP services; the engine is shared."""

    integration: str  # the integration's ACCOUNT_ID
    name: str  # in messages and the app: "iCloud Mail"
    rejected: str  # why the sync's sign-in failed; the reconnect hint follows
    plan: Callable[[Iterable[ImapFolder]], list[SyncFolder]]
    make_item: Callable[[SyncFolder, str, FetchedMessage], MailItem | None]
    open_session: SessionFactory  # the real connection (tests hand the connector a fake)
    server: Callable[[SyncSettings], tuple[str, int]]  # host and port from the settings
    # The provider's own category for these UIDs of the selected folder (Gmail's tabs):
    # {uid: category}, UIDs it does not know left out. None: classify from headers only.
    categorize: Callable[[ImapSession, Sequence[int]], Awaitable[dict[int, str]]] | None = None


# ----- connect -----


def build(
    ctx: ConnectorContext,
    *,
    account: str = ACCOUNT_ID,
    session_factory: SessionFactory | None = None,
) -> ImapConnector:
    return ImapConnector(ctx, ICLOUD, account=account, session_factory=session_factory)


async def connect(
    ctx: ConnectorContext,
    io: ConnectIO,
    *,
    account: str = ACCOUNT_ID,
    session_factory: SessionFactory | None = None,
) -> str:
    """Ask for the address and an app-specific password, check them, store them.

    Apple's IMAP settings give the user name as "usually the name part of your iCloud Mail
    address", else the whole address: both are tried, in that order.
    """
    io.say(INSTRUCTIONS)
    address = io.ask("iCloud Mail address: ").strip()
    if not _ADDRESS.fullmatch(address):
        raise SyncError("Enter the whole iCloud Mail address, for example name@icloud.com.")
    password = "".join(io.ask_secret("App-specific password: ").split())
    if not password or not password.isascii() or not password.isprintable():
        raise SyncError("That is not an app-specific password (it looks like abcd-efgh-ijkl-mnop).")
    host, port = ctx.settings.icloud_imap_host, ctx.settings.icloud_imap_port
    name, _, domain = address.rpartition("@")
    usernames = [name, address] if domain.lower() in APPLE_DOMAINS else [address]
    io.say(f"Checking the sign-in with {host}…")
    for username in usernames:
        try:
            await check_sign_in(
                session_factory or open_imap_session,
                host,
                port,
                username,
                password,
                service=DISPLAY_NAME,
            )
        except ImapAuthError:
            continue
        ctx.secrets.put(
            secret_name(account),
            {
                "integration": ACCOUNT_ID,
                "username": username,
                "password": password,
                "host": host,
                "port": port,
                "address": address.lower(),
            },
        )
        return address.lower()
    raise AuthExpired(
        "iCloud rejected the sign-in. Check the address, create a new app-specific password and"
        " try again."
    )


async def check_sign_in(
    factory: SessionFactory,
    host: str,
    port: int,
    username: str,
    password: str,
    *,
    service: str,
    check: Callable[[ImapSession], Awaitable[None]] | None = None,
) -> None:
    """Sign in and open INBOX read-only, then run `check`. A rejected sign-in raises
    ImapAuthError."""
    try:
        session = await factory(host, port)
    except ImapError as exc:
        raise SyncError(f"Could not reach {service} at {host}:{port} ({exc}).") from None
    try:
        await session.login(username, password)
        await session.select("INBOX", readonly=True)
        if check is not None:
            await check(session)
    except ImapUnavailable as exc:
        raise SyncError(f"Could not reach {service} ({exc}).") from None
    except ImapCommandError:
        raise SyncError(f"Signed in, but {service} would not open the inbox.") from None
    finally:
        await _close(session)


# ----- sync -----


class ImapConnector:
    provider = PROVIDER

    def __init__(
        self,
        ctx: ConnectorContext,
        service: ImapService,
        *,
        account: str | None = None,
        session_factory: SessionFactory | None = None,
    ) -> None:
        self.service = service
        self.account_id = account or service.integration
        self.display_name = display_name(service.name, service.integration, self.account_id)
        self._settings = ctx.settings
        self._secrets = ctx.secrets
        self._session_factory = session_factory

    def _sign_in(self) -> tuple[str, int, str, str, str]:
        """(host, port, username, password, address) from the stored sign-in."""
        service = self.service
        record = self._secrets.get(secret_name(self.account_id)) or {}
        username = str(record.get("username") or "")
        password = str(record.get("password") or "")
        if not username or not password:
            raise AuthExpired(
                f"{service.name} is not connected. "
                + reconnect_hint(service.integration, self.account_id).replace(" again", "")
            )
        default_host, default_port = service.server(self._settings)
        host = str(record.get("host") or default_host)
        port = int(record.get("port") or default_port)
        return host, port, username, password, str(record.get("address") or username)

    async def read_attachments(
        self,
        provider_ids: Sequence[str],
        *,
        max_bytes: int,
        out_of_time: Callable[[], bool],
    ) -> AsyncIterator[tuple[str, list[Attachment] | None]]:
        """Each email's wanted attachments, downloading the whole email (None: it is gone).
        Stops early, without an error, once `out_of_time()`."""
        service = self.service
        host, port, username, password, _ = self._sign_in()
        by_folder: dict[str, list[tuple[str, int, int]]] = {}
        for provider_id in provider_ids:
            parts = split_provider_id(provider_id)
            if parts is not None:
                by_folder.setdefault(parts[0], []).append((provider_id, parts[1], parts[2]))
        try:
            session = await (self._session_factory or service.open_session)(host, port)
        except ImapError as exc:
            raise SyncError(f"Could not reach {service.name} ({exc}).") from None
        try:
            try:
                await session.login(username, password)
            except ImapAuthError:
                hint = reconnect_hint(service.integration, self.account_id)
                raise AuthExpired(f"{service.rejected} {hint}") from None
            for folder, entries in by_folder.items():
                try:
                    info = await session.select(folder, readonly=True)
                except ImapCommandError:  # the folder is gone: so are its emails
                    for provider_id, _, _ in entries:
                        yield provider_id, None
                    continue
                for provider_id, uidvalidity, uid in entries:
                    if out_of_time():
                        return
                    if uidvalidity != info.uidvalidity:
                        yield provider_id, None
                        continue
                    raw = await session.uid_fetch_whole(uid)
                    yield provider_id, None if raw is None else extract(raw, max_bytes=max_bytes)
        except ImapError as exc:
            raise SyncError(f"{service.name} failed while reading attachments ({exc}).") from None
        finally:
            await _close(session)

    async def sync(self, writer: MailWriter, state: dict[str, Any]) -> SyncReport:
        service = self.service
        host, port, username, password, address = self._sign_in()
        writer.set_address(address)
        if writer.out_of_time():
            return SyncReport(complete=False)
        since = (datetime.now(UTC) - timedelta(days=self._settings.mail_backfill_days)).date()
        run = _Run(writer, state, since, service)
        started = time.monotonic()
        try:
            while True:
                fetched_before = run.fetched
                try:
                    return await self._attempt(run, host, port, username, password)
                except ImapUnavailable as exc:
                    # A long first sync can outlive a connection: carry on over a new one, but
                    # only while the dropped one was getting somewhere.
                    if (
                        run.fetched == fetched_before
                        or run.reconnects >= MAX_RECONNECTS
                        or writer.out_of_time()
                    ):
                        raise SyncError(
                            f"The connection to {service.name} failed ({exc});"
                            " the next sync retries."
                        ) from None
                    run.reconnects += 1
        finally:
            logger.info(
                f"{service.integration} sync stats",
                extra=log_fields(
                    **run.stats(), duration_ms=int((time.monotonic() - started) * 1000)
                ),
            )

    async def _attempt(
        self, run: _Run, host: str, port: int, username: str, password: str
    ) -> SyncReport:
        """One connection: sign in and sync. ImapUnavailable means it was lost."""
        service = self.service
        try:
            session = await (self._session_factory or service.open_session)(host, port)
        except ImapError as exc:
            raise SyncError(
                f"Could not reach {service.name} ({exc}); the next sync retries."
            ) from None
        try:
            try:
                await session.login(username, password)
            except ImapAuthError:
                hint = reconnect_hint(service.integration, self.account_id)
                raise AuthExpired(f"{service.rejected} {hint}") from None
            return await run.execute(session)
        except ImapCommandError as exc:
            raise SyncError(f"{service.name} refused a command ({exc}).") from None
        finally:
            await _close(session)


@dataclass(slots=True)
class FolderState:
    """Where the sync stands in one folder."""

    uidvalidity: int
    last_uid: int  # new mail: every UID up to this one has been looked at
    backfill_below: int  # backfill: the UIDs below this one are still owed
    complete: bool  # the backfill is done

    def dump(self) -> dict[str, Any]:
        return {
            "uidvalidity": self.uidvalidity,
            "last_uid": self.last_uid,
            "backfill_below": self.backfill_below,
            "complete": self.complete,
        }

    @classmethod
    def load(cls, value: object) -> FolderState | None:
        if not isinstance(value, dict):
            return None
        numbers = [value.get(key) for key in ("uidvalidity", "last_uid", "backfill_below")]
        complete = value.get("complete")
        if not all(type(n) is int and n >= 0 for n in numbers) or type(complete) is not bool:
            return None
        return cls(numbers[0], numbers[1], numbers[2], complete)


def load_folder_states(state: dict[str, Any]) -> dict[str, FolderState]:
    """The per-folder cursors of a checkpointed state; anything unreadable starts over."""
    folders = state.get("folders")
    if not isinstance(folders, dict):
        return {}
    loaded: dict[str, FolderState] = {}
    for name, value in folders.items():
        parsed = FolderState.load(value)
        if isinstance(name, str) and parsed is not None:
            loaded[name] = parsed
    return loaded


@dataclass(frozen=True, slots=True)
class SyncFolder:
    name: str  # the IMAP name: commands, provider ids and state
    display: str  # MailItem.folder
    sent: bool  # the owner's sent mail


def plan_folders(folders: Iterable[ImapFolder]) -> list[SyncFolder]:
    """The folders to sync: INBOX first, then Sent, then the rest by name."""
    plan: dict[str, SyncFolder] = {}
    for folder in folders:
        flags = {flag.lower() for flag in folder.flags}
        display = folder.display_name
        if flags & SKIP_FLAGS or display.casefold() in SKIP_NAMES or folder.name in plan:
            continue
        if not sendable(folder.name):
            logger.warning("imap folder skipped: its name cannot be sent back to the server")
            continue
        sent = "\\sent" in flags or display.casefold() in SENT_NAMES
        plan[folder.name] = SyncFolder(folder.name, display, sent)
    return sorted(
        plan.values(),
        key=lambda f: (f.name.upper() != "INBOX", not f.sent, f.display.casefold()),
    )


def split_provider_id(provider_id: str) -> tuple[str, int, int] | None:
    """(folder, uidvalidity, uid) from "<folder>/<uidvalidity>/<uid>"."""
    match = _PROVIDER_ID.fullmatch(provider_id)
    if match is None:
        return None
    return match.group(1), int(match.group(2)), int(match.group(3))


class _Run:
    """One sync of the account: its cursors and counts, over one or more IMAP sessions."""

    session: ImapSession

    def __init__(
        self, writer: MailWriter, state: dict[str, Any], since: date, service: ImapService
    ) -> None:
        self.writer = writer
        self.service = service
        self.since = since
        self.other_state = {key: value for key, value in state.items() if key != "folders"}
        self.folders = load_folder_states(state)
        self.report = SyncReport()
        self.planned = 0
        self.fetched = 0
        self.skipped = 0  # not indexed: gone before the fetch, Apple Notes, unparsable
        self.failed: set[str] = set()
        self.reconnects = 0

    def stats(self) -> dict[str, Any]:
        return {
            "folders": self.planned,
            "fetched": self.fetched,
            "skipped": self.skipped,
            "failed_folders": len(self.failed),
            "reconnects": self.reconnects,
        }

    async def execute(self, session: ImapSession) -> SyncReport:
        """Sync every folder. Run again over a new session, it carries on where it stopped."""
        self.session = session
        listed = await self.session.list_folders()
        plan = self.service.plan(listed)
        self.planned = len(plan)
        self.forget_missing(listed, plan)
        finished = await self.each(plan, self.refresh) and await self.each(plan, self.backfill)
        if finished and self.service.categorize is not None:
            finished = await self.categorize_indexed(plan)
        self.report.complete = finished
        self.checkpoint()
        if self.failed:
            raise SyncError(
                f"{self.service.name}: {len(self.failed)} folder(s) could not be synced;"
                " the next sync retries."
            )
        return self.report

    async def each(
        self, plan: list[SyncFolder], step: Callable[[SyncFolder], Awaitable[bool]]
    ) -> bool:
        """Run one step on every folder. False once the time budget is spent."""
        for folder in plan:
            if folder.name in self.failed:
                continue
            if self.writer.out_of_time():
                return False
            try:
                if not await step(folder):
                    return False
            except ImapCommandError as exc:  # one bad folder must not stop the others
                self.failed.add(folder.name)
                logger.warning("imap folder failed", extra=log_fields(error=str(exc)))
        return True

    async def refresh(self, folder: SyncFolder) -> bool:
        """New mail, oldest first; then, once the backfill is complete, deleted mail."""
        info, state = await self.open(folder)
        # "UID n:*" also matches the highest UID when n is above it (RFC 3501), hence the filter.
        found = await self.session.uid_search(f"UID {state.last_uid + 1}:*")
        new = sorted(uid for uid in set(found) if uid > state.last_uid)
        for batch in itertools.batched(new, FETCH_BATCH):
            if self.writer.out_of_time():
                return False
            await self.store(folder, state, list(batch))
            state.last_uid = batch[-1]
            self.checkpoint()
        if state.complete:
            await self.remove_deleted(folder, info, state)
        return True

    async def backfill(self, folder: SyncFolder) -> bool:
        """Older mail, newest first, back to the backfill window."""
        known = self.folders.get(folder.name)
        if known is not None and known.complete:
            return True
        _, state = await self.open(folder)
        if state.complete:
            return True
        owed: list[int] = []
        if state.backfill_below > 1:
            found = await self.session.uid_search(
                f"UID 1:{state.backfill_below - 1} SINCE {imap_date(self.since)}"
            )
            owed = sorted((uid for uid in set(found) if uid < state.backfill_below), reverse=True)
        for batch in itertools.batched(owed, FETCH_BATCH):
            if self.writer.out_of_time():
                return False
            await self.store(folder, state, list(batch))
            state.backfill_below = batch[-1]
            self.checkpoint()
        state.complete = True
        self.checkpoint()
        return True

    async def open(self, folder: SyncFolder) -> tuple[SelectInfo, FolderState]:
        info = await self.session.select(folder.name, readonly=True)
        state = self.folders.get(folder.name)
        if state is None or state.uidvalidity != info.uidvalidity:
            state = await self.start(folder, info)
        return info, state

    async def start(self, folder: SyncFolder, info: SelectInfo) -> FolderState:
        """A folder seen for the first time, or with a new UIDVALIDITY (old UIDs are void)."""
        self.delete(
            [
                provider_id
                for provider_id, (uidvalidity, _) in self.indexed(folder.name).items()
                if uidvalidity != info.uidvalidity
            ]
        )
        if info.uidnext:
            top = info.uidnext - 1
        else:
            top = max(await self.session.uid_search("ALL"), default=0)
        top = max(top, 0)
        state = FolderState(info.uidvalidity, top, top + 1, complete=top == 0)
        self.folders[folder.name] = state
        self.checkpoint()
        return state

    async def remove_deleted(
        self, folder: SyncFolder, info: SelectInfo, state: FolderState
    ) -> None:
        present = set(await self.session.uid_search("ALL"))
        if not present and info.exists:
            logger.warning("imap folder answered no UIDs despite messages; deletions skipped")
            return
        self.delete(
            [
                provider_id
                for provider_id, (uidvalidity, uid) in self.indexed(folder.name).items()
                if uidvalidity == state.uidvalidity and uid not in present
            ]
        )

    async def categorize_indexed(self, plan: list[SyncFolder]) -> bool:
        """Once per account: the provider's categories for mail indexed before SIFT asked
        for them. False once the time budget is spent (the next run starts it again)."""
        categorize = self.service.categorize
        if categorize is None or self.other_state.get("categories") == CATEGORIES_VERSION:
            return True
        for folder in plan:
            if folder.name in self.failed:
                continue
            _, state = await self.open(folder)
            by_uid = {
                uid: provider_id
                for provider_id, (uidvalidity, uid) in self.indexed(folder.name).items()
                if uidvalidity == state.uidvalidity
            }
            for batch in itertools.batched(sorted(by_uid), CATEGORIZE_BATCH):
                if self.writer.out_of_time():
                    return False
                found = await categorize(self.session, batch)
                if found:
                    self.writer.set_categories({by_uid[u]: c for u, c in found.items()})
        self.other_state["categories"] = CATEGORIES_VERSION
        self.checkpoint()
        return True

    async def store(self, folder: SyncFolder, state: FolderState, uids: list[int]) -> None:
        wanted = set(uids)
        found = {m.uid: m for m in await self.session.uid_fetch(uids) if m.uid in wanted}
        missing = [uid for uid in uids if uid not in found]
        if missing:  # expunged since the search, or a server hiccup: ask once more
            found.update(
                (m.uid, m) for m in await self.session.uid_fetch(missing) if m.uid in wanted
            )
        self.fetched += len(found)
        categories: dict[int, str] = {}
        if self.service.categorize is not None and found:
            categories = await self.service.categorize(self.session, sorted(found))
        items: list[MailItem] = []
        for uid in uids:
            message = found.get(uid)
            item = None if message is None else self.item(folder, state, message)
            if item is None:
                self.skipped += 1
            else:
                item.category = categories.get(uid, item.category)
                items.append(item)
        if items:
            self.writer.upsert(items)
            self.report.upserted += len(items)

    def item(
        self, folder: SyncFolder, state: FolderState, message: FetchedMessage
    ) -> MailItem | None:
        provider_id = f"{folder.name}/{state.uidvalidity}/{message.uid}"
        try:
            return self.service.make_item(folder, provider_id, message)
        except Exception as exc:  # one broken email must not wedge the folder's cursor
            logger.warning(
                "imap message not parsed",
                extra=log_fields(uid=message.uid, error=type(exc).__name__),
            )
            return None

    def forget_missing(self, listed: list[ImapFolder], plan: list[SyncFolder]) -> None:
        """Delete the rows of folders that are gone (deleted, renamed) or no longer synced."""
        keep = {folder.name for folder in plan}
        gone = [name for name in self.folders if name not in keep]
        if not gone:
            return
        if not any(folder.name.upper() == "INBOX" for folder in listed):
            logger.warning("imap folder list has no INBOX; keeping folders that look gone")
            return
        for name in gone:
            self.delete(list(self.indexed(name)))
            del self.folders[name]
        self.checkpoint()

    def indexed(self, folder: str) -> dict[str, tuple[int, int]]:
        """{provider_id: (uidvalidity, uid)} of this folder's rows (not its subfolders')."""
        rows: dict[str, tuple[int, int]] = {}
        for provider_id in self.writer.provider_ids(prefix=f"{folder}/"):
            parts = split_provider_id(provider_id)
            if parts is not None and parts[0] == folder:
                rows[provider_id] = (parts[1], parts[2])
        return rows

    def delete(self, provider_ids: list[str]) -> None:
        if provider_ids:
            self.writer.delete(provider_ids)
            self.report.deleted += len(provider_ids)

    def checkpoint(self) -> None:
        folders = {name: state.dump() for name, state in self.folders.items()}
        self.writer.checkpoint({**self.other_state, "folders": folders})


async def _close(session: ImapSession) -> None:
    try:
        await session.logout()
    except Exception:  # the connection is being dropped either way
        logger.debug("imap logout failed")


def icloud_item(folder: SyncFolder, provider_id: str, message: FetchedMessage) -> MailItem | None:
    """An iCloud message as a MailItem; None for an Apple Note."""
    if _is_apple_note(message.raw):
        return None
    return parse_rfc822(
        message.raw,
        provider_id=provider_id,
        fallback_date=message.internaldate,
        folder=folder.display,
        unread=not is_seen(message),
        is_from_me=folder.sent,
    )


def is_seen(message: FetchedMessage) -> bool:
    return any(flag.lower() == "\\seen" for flag in message.flags)


async def _open_icloud_session(host: str, port: int) -> ImapSession:
    return await open_imap_session(host, port)  # looked up when called, so tests can patch it


def _is_apple_note(raw: bytes) -> bool:
    """Apple Notes stored over IMAP (an iCloud "Notes" folder) are not email."""
    end = raw.find(b"\r\n\r\n")
    if end < 0:
        end = raw.find(b"\n\n")
    return _APPLE_NOTE.search(raw if end < 0 else raw[:end]) is not None


def sendable(name: str) -> bool:
    """Whether a folder name can go back to the server as a quoted string (7-bit, no CR/LF)."""
    return bool(name) and all(0 < ord(c) < 128 and c not in "\r\n" for c in name)


ICLOUD = ImapService(
    integration=ACCOUNT_ID,
    name=DISPLAY_NAME,
    rejected=REJECTED,
    plan=plan_folders,
    make_item=icloud_item,
    open_session=_open_icloud_session,
    server=lambda settings: (settings.icloud_imap_host, settings.icloud_imap_port),
)


# ----- imaplib -----


class IMAP4SSLClient(imaplib.IMAP4_SSL):
    """imaplib's TLS client with a longer line limit (imaplib's own is 1 MB)."""

    def readline(self) -> bytes:
        line = self.file.readline(MAX_LINE_BYTES + 1)
        if len(line) > MAX_LINE_BYTES:  # the rest of the line is unread: the session is lost
            raise self.abort(f"got more than {MAX_LINE_BYTES} bytes")
        return line


async def open_imap_session(host: str, port: int, *, fetch_items: str = FETCH_ITEMS) -> ImapSession:
    """Connect with TLS (certificate and host name checked) and read the greeting.

    `fetch_items` is what each UID FETCH asks for (FETCH_ITEMS plus any server extensions).
    """

    def connect() -> imaplib.IMAP4:
        context = ssl.create_default_context()
        return IMAP4SSLClient(host, port, ssl_context=context, timeout=IMAP_TIMEOUT_S)

    try:
        imap = await asyncio.to_thread(connect)
    except (imaplib.IMAP4.error, OSError, EOFError) as exc:
        raise ImapUnavailable(_describe(exc)) from None
    return ImaplibSession(imap, fetch_items=fetch_items)


class ImaplibSession:
    """ImapSession over a connected imaplib client.

    imaplib blocks, so every command runs in a worker thread, one at a time. Errors become
    ImapError with fixed messages: imaplib's own texts can quote the server.
    """

    def __init__(self, imap: imaplib.IMAP4, *, fetch_items: str = FETCH_ITEMS) -> None:
        imap.debug = 0  # imaplib's debug output would include the LOGIN command line
        self._imap = imap
        self._fetch_items = fetch_items
        self._lock = threading.Lock()
        self._broken = False

    async def login(self, username: str, password: str) -> None:
        await self._run("LOGIN", self._login, username, password)

    async def list_folders(self) -> list[ImapFolder]:
        return await self._run("LIST", self._list)

    async def select(self, folder: str, readonly: bool = True) -> SelectInfo:
        return await self._run("SELECT", self._select, folder, readonly)

    async def uid_search(self, criteria: str) -> list[int]:
        return await self._run("SEARCH", self._search, criteria)

    async def uid_fetch_whole(self, uid: int) -> bytes | None:
        return await self._run("FETCH", self._fetch_whole, uid)

    async def uid_fetch(self, uids: Sequence[int]) -> list[FetchedMessage]:
        return await self._run("FETCH", self._fetch, list(uids))

    async def logout(self) -> None:
        await asyncio.to_thread(self._logout)

    async def _run[T](self, command: str, call: Callable[..., T], *args: object) -> T:
        return await asyncio.to_thread(self._locked, command, call, *args)

    def _locked[T](self, command: str, call: Callable[..., T], *args: object) -> T:
        with self._lock:
            if self._broken:
                raise ImapUnavailable("connection closed")
            try:
                return call(*args)
            except imaplib.IMAP4.abort as exc:
                self._broken = True
                raise ImapUnavailable(_describe(exc)) from None
            except imaplib.IMAP4.error:  # a BAD answer, or a command in the wrong state
                raise ImapCommandError(f"{command} was rejected") from None
            except (OSError, EOFError) as exc:
                self._broken = True
                raise ImapUnavailable(_describe(exc)) from None

    def _login(self, username: str, password: str) -> None:
        try:
            self._imap.login(quote_string(username), password)  # imaplib quotes the password
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error as exc:
            if _BUSY.search(str(exc)):
                raise ImapUnavailable("the server refuses sign-ins for now") from None
            raise ImapAuthError("sign-in rejected") from None

    def _list(self) -> list[ImapFolder]:
        typ, data = self._imap.list()
        _expect_ok(typ, "LIST")
        return parse_list_response(data)

    def _select(self, folder: str, readonly: bool) -> SelectInfo:
        typ, data = self._imap.select(quote_string(folder), readonly=readonly)
        _expect_ok(typ, "SELECT")
        uidvalidity = _last_number(self._imap.response("UIDVALIDITY")[1])
        if uidvalidity is None:
            raise ImapCommandError("SELECT returned no UIDVALIDITY")
        uidnext = _last_number(self._imap.response("UIDNEXT")[1])
        return SelectInfo(uidvalidity, _last_number(data) or 0, uidnext)

    def _search(self, criteria: str) -> list[int]:
        typ, data = self._imap.uid("SEARCH", criteria)
        _expect_ok(typ, "SEARCH")
        return parse_search_response(data)

    def _fetch_whole(self, uid: int) -> bytes | None:
        self._imap.untagged_responses.pop("FETCH", None)
        typ, data = self._imap.uid("FETCH", str(uid), "(UID BODY.PEEK[])")
        _expect_ok(typ, "FETCH")
        found = [m for m in parse_fetch_response(data) if m.uid == uid]
        return found[0].raw if found else None

    def _fetch(self, uids: list[int]) -> list[FetchedMessage]:
        if not uids:
            return []
        self._imap.untagged_responses.pop("FETCH", None)  # stale unsolicited flag updates
        typ, data = self._imap.uid("FETCH", uid_set(uids), self._fetch_items)
        _expect_ok(typ, "FETCH")
        return parse_fetch_response(data)

    def _logout(self) -> None:
        with self._lock:
            if not self._broken:
                self._broken = True
                try:
                    self._imap.logout()  # sends LOGOUT, then closes the socket
                except Exception:
                    pass
                else:
                    return
            try:
                self._imap.shutdown()
            except Exception:
                pass


def _expect_ok(typ: str, command: str) -> None:
    if typ != "OK":
        raise ImapCommandError(f"{command} failed")


def _describe(exc: BaseException) -> str:
    """A short reason that is safe to show: never the server's text."""
    if isinstance(exc, TimeoutError):
        return "timed out"
    if isinstance(exc, ssl.SSLCertVerificationError):
        return "certificate check failed"
    if isinstance(exc, ssl.SSLError):
        return "TLS error"
    if isinstance(exc, socket.gaierror):
        return "host not found"
    if isinstance(exc, ConnectionRefusedError):
        return "connection refused"
    if isinstance(exc, ConnectionError | EOFError | imaplib.IMAP4.abort):
        return "connection lost"
    if isinstance(exc, imaplib.IMAP4.error):
        return "unexpected server answer"
    return type(exc).__name__


# ----- IMAP syntax -----

# A parsed IMAP value: atom (str), quoted string or literal (bytes), NIL (None), or a list.
type ImapValue = str | bytes | None | list[ImapValue]


def parse_list_response(data: Iterable[object]) -> list[ImapFolder]:
    """Folders from imaplib's LIST data: `(\\Flags) "/" Name`, the name an atom, a quoted
    string or a literal."""
    folders: list[ImapFolder] = []
    for values in _responses(data):
        if len(values) < 3 or not isinstance(values[0], list):
            continue
        flags, delimiter, name = values[0], values[1], values[2]
        if not isinstance(name, str | bytes) or not name:
            continue
        folders.append(
            ImapFolder(
                name=_text(name),
                delimiter=_text(delimiter) if isinstance(delimiter, str | bytes) else None,
                flags=frozenset(flag for flag in flags if isinstance(flag, str)),
            )
        )
    return folders


def parse_search_response(data: Iterable[object]) -> list[int]:
    """UIDs from imaplib's SEARCH data ([b"1 2 3"], [b""] or [None]), ascending."""
    uids: set[int] = set()
    for item in data:
        if isinstance(item, bytes):
            uids.update(int(token) for token in item.split() if token.isdigit())
    return sorted(uids)


def parse_fetch_response(data: Iterable[object]) -> list[FetchedMessage]:
    """Messages from imaplib's FETCH data.

    Data items can come in any order, before or after the body literal, and a server may
    split one message over several responses (merged by message number). Responses without
    a UID or a body, such as unsolicited flag updates, are skipped.
    """
    by_number: dict[str, dict[str, ImapValue]] = {}
    for values in _responses(data):
        if len(values) < 2 or not isinstance(values[0], str) or not isinstance(values[1], list):
            continue
        fields = by_number.setdefault(values[0], {})
        attributes = values[1]
        for key, value in zip(attributes[::2], attributes[1::2], strict=False):
            if isinstance(key, str):
                fields[key.upper()] = value
    messages: dict[int, FetchedMessage] = {}
    for fields in by_number.values():
        uid = _number(fields.get("UID"))
        body = next((v for k, v in fields.items() if k.startswith("BODY[") or k == "RFC822"), None)
        if uid is None or not isinstance(body, bytes):
            continue
        flags = fields.get("FLAGS")
        labels = fields.get("X-GM-LABELS")
        thread = _number(fields.get("X-GM-THRID"))
        messages[uid] = FetchedMessage(
            uid=uid,
            flags=frozenset(f for f in flags if isinstance(f, str))
            if isinstance(flags, list)
            else frozenset(),
            internaldate=parse_internaldate(fields.get("INTERNALDATE")),
            raw=body,
            labels=tuple(_text(v) for v in labels if isinstance(v, str | bytes) and v)
            if isinstance(labels, list)
            else (),
            thread_id=None if thread is None else str(thread),
        )
    return list(messages.values())


def parse_internaldate(value: ImapValue) -> datetime | None:
    """An INTERNALDATE ("17-Jul-1996 02:44:25 -0700"), independent of the locale."""
    text = value.decode("latin-1") if isinstance(value, bytes) else value
    if not isinstance(text, str):
        return None
    match = _INTERNALDATE.fullmatch(text)
    if match is None:
        return None
    day, month, year, hour, minute, second, sign, offset_h, offset_m = match.groups()
    try:
        offset = timedelta(hours=int(offset_h), minutes=int(offset_m))
        return datetime(
            int(year),
            [m.lower() for m in _MONTHS].index(month.lower()) + 1,
            int(day),
            int(hour),
            int(minute),
            int(second),
            tzinfo=timezone(-offset if sign == "-" else offset),
        )
    except ValueError:
        return None


def imap_date(day: date) -> str:
    """A SEARCH date ("05-Dec-2025"), independent of the locale."""
    return f"{day.day:02d}-{_MONTHS[day.month - 1]}-{day.year:04d}"


def decode_mutf7(name: str) -> str:
    """A folder name for display: IMAP's modified UTF-7 (RFC 3501, 5.1.3) decoded.

    Returns the name unchanged when it is not valid modified UTF-7.
    """
    if "&" not in name:
        return name
    out: list[str] = []
    i = 0
    while i < len(name):
        start = name.find("&", i)
        if start < 0:
            out.append(name[i:])
            break
        out.append(name[i:start])
        end = name.find("-", start)
        if end < 0:
            return name
        encoded = name[start + 1 : end]
        if not encoded:
            out.append("&")
        else:
            padded = encoded.replace(",", "/") + "=" * (-len(encoded) % 4)
            try:
                out.append(base64.b64decode(padded, validate=True).decode("utf-16-be"))
            except (binascii.Error, ValueError):
                return name
        i = end + 1
    return "".join(out)


def quote_string(value: str) -> str:
    """An IMAP quoted string (imaplib sends mailbox names and the username as given)."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def uid_set(uids: Iterable[int]) -> str:
    """A compact UID set: [1, 2, 3, 7] -> "1:3,7"."""
    ranges: list[list[int]] = []
    for uid in sorted(set(uids)):
        if ranges and uid == ranges[-1][1] + 1:
            ranges[-1][1] = uid
        else:
            ranges.append([uid, uid])
    return ",".join(str(low) if low == high else f"{low}:{high}" for low, high in ranges)


def _responses(data: Iterable[object]) -> list[list[ImapValue]]:
    """imaplib's untagged data as parsed responses.

    imaplib returns each response line as bytes. A line that ends in a literal `{n}` comes
    as a tuple (line, literal), and the rest of that response follows as the next item.
    """
    responses: list[list[ImapValue]] = []
    pending: list[tuple[bool, bytes]] | None = None
    for item in data:
        if isinstance(item, tuple) and len(item) == 2:
            head, literal = item
            if isinstance(head, bytes) and isinstance(literal, bytes):
                pending = [] if pending is None else pending
                pending.append((False, _LITERAL_MARK.sub(b"", head)))
                pending.append((True, literal))
        elif isinstance(item, bytes):
            responses.append(_parse_values([*(pending or []), (False, item)]))
            pending = None
    if pending:
        responses.append(_parse_values(pending))
    return responses


def _parse_values(segments: Iterable[tuple[bool, bytes]]) -> list[ImapValue]:
    """Nested values from response text segments and literals (is_literal, data)."""
    root: list[ImapValue] = []
    stack = [root]
    for is_literal, chunk in segments:
        if is_literal:
            stack[-1].append(chunk)
            continue
        for kind, value in _tokens(chunk):
            if kind == "(":
                child: list[ImapValue] = []
                stack[-1].append(child)
                stack.append(child)
            elif kind == ")":
                if len(stack) > 1:
                    stack.pop()
            else:
                stack[-1].append(value)
    return root


def _tokens(text: bytes) -> Iterator[tuple[str, ImapValue]]:
    """Lex response text: parentheses, "quoted strings", NIL and atoms.

    An atom keeps a [section] whole, so `BODY[HEADER.FIELDS (DATE)]<0>` is one token.
    """
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c <= 0x20 or c == 0x7F:
            i += 1
        elif c in b"()":
            yield chr(c), None
            i += 1
        elif c == 0x22:  # a quoted string; a backslash escapes the next byte
            i += 1
            value = bytearray()
            while i < n and text[i] != 0x22:
                if text[i] == 0x5C and i + 1 < n:
                    i += 1
                value.append(text[i])
                i += 1
            i += 1
            yield "string", bytes(value)
        else:
            start, depth = i, 0
            while i < n:
                c = text[i]
                if c == 0x5B:
                    depth += 1
                elif c == 0x5D:
                    depth = max(0, depth - 1)
                elif depth == 0 and (c <= 0x20 or c == 0x7F or c in b'()"'):
                    break
                i += 1
            atom = text[start:i].decode("latin-1")
            yield ("nil", None) if atom.upper() == "NIL" else ("atom", atom)


def _text(value: str | bytes) -> str:
    return value.decode("latin-1") if isinstance(value, bytes) else value


def _number(value: ImapValue) -> int | None:
    text = value.decode("latin-1") if isinstance(value, bytes) else value
    if isinstance(text, str) and text.isascii() and text.isdigit():
        return int(text)
    return None


def _last_number(values: Iterable[object]) -> int | None:
    """The last number in an imaplib response list such as [b"172"] or [None]."""
    found: int | None = None
    for value in values:
        if isinstance(value, str | bytes):
            number = _number(value.strip())
            if number is not None:
                found = number
    return found
