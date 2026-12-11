"""Gmail over IMAP with an app password: no Google Cloud project, no OAuth consent screen.

Connect (`make connect-gmail-imap`): asks for the Gmail address and an app password
(myaccount.google.com/apppasswords; 2-Step Verification required), checks them by signing in
to imap.gmail.com, and stores them in the SecretStore as
{"integration", "username", "password", "host", "port", "address"}.

Sync: the iCloud connector's IMAP engine (read-only EXAMINE, BODY.PEEK, new mail first, then the
backfill, checkpointed), on one folder: All Mail (the folder LIST flags `\\All`). Gmail shows
each label as a folder holding the same messages again, so All Mail alone is every email once;
it leaves out Spam and Trash. Gmail's IMAP extensions supply each message's labels
(X-GM-LABELS), which give its folder (Inbox, Sent or Archive), whether the owner sent it, and
its labels, and its thread (X-GM-THRID). Drafts are skipped.

Labels and read state are those at indexing time: archiving or relabelling later is not
picked up (the iCloud connector keeps flags the same way). Deleting an email removes it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

from ..mail.classify import GMAIL_SEARCHES
from ..mail.model import MailItem
from ..mail.parse import parse_rfc822
from . import ConnectorContext, secret_name
from . import icloud as imap
from .base import AuthExpired, ConnectIO, SyncError
from .icloud import (
    BODY_PEEK_BYTES,
    FetchedMessage,
    ImapAuthError,
    ImapConnector,
    ImapFolder,
    ImapService,
    ImapSession,
    SessionFactory,
    SyncFolder,
    check_sign_in,
    decode_mutf7,
    is_seen,
    sendable,
    uid_set,
)

ACCOUNT_ID = "gmail-imap"
DISPLAY_NAME = "Gmail"
PROVIDER = imap.PROVIDER
REJECTED = "Gmail rejected the app password: create a new one."
FETCH_ITEMS = f"(UID FLAGS INTERNALDATE X-GM-LABELS X-GM-THRID BODY.PEEK[]<0.{BODY_PEEK_BYTES}>)"
NO_ALL_MAIL = (
    "Gmail does not show All Mail over IMAP. In Gmail on the web: Settings > See all settings"
    ' > Labels, tick "Show in IMAP" for All Mail, then try again.'
)

_ADDRESS = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")

INSTRUCTIONS = """\
SIFT reads Gmail over IMAP with an app password, never your Google Account password.
To create one (2-Step Verification must be on for your Google Account):
  1. Open https://myaccount.google.com/apppasswords and sign in.
  2. Create an app password named "SIFT" and copy the 16 letters (spaces don't matter).
The password is stored encrypted on this server; deleting it on the same page disconnects SIFT.
"""


def build(
    ctx: ConnectorContext,
    *,
    account: str = ACCOUNT_ID,
    session_factory: SessionFactory | None = None,
) -> ImapConnector:
    return ImapConnector(ctx, GMAIL, account=account, session_factory=session_factory)


async def connect(
    ctx: ConnectorContext,
    io: ConnectIO,
    *,
    account: str = ACCOUNT_ID,
    session_factory: SessionFactory | None = None,
) -> str:
    """Ask for the address and an app password, check them, store them."""
    io.say(INSTRUCTIONS)
    address = io.ask("Gmail address: ").strip()
    if not _ADDRESS.fullmatch(address):
        raise SyncError("Enter the whole Gmail address, for example name@gmail.com.")
    password = "".join(io.ask_secret("App password: ").split())
    if not password or not password.isascii() or not password.isprintable():
        raise SyncError(
            "That is not an app password (16 letters, for example abcd efgh ijkl mnop)."
        )
    host, port = ctx.settings.gmail_imap_host, ctx.settings.gmail_imap_port
    io.say(f"Checking the sign-in with {host}…")
    try:
        await check_sign_in(
            session_factory or _open_gmail_session,
            host,
            port,
            address,
            password,
            service=DISPLAY_NAME,
            check=_check_all_mail,
        )
    except ImapAuthError:
        raise AuthExpired(
            "Gmail rejected the sign-in. Check the address, create a new app password and try"
            " again (2-Step Verification must be on)."
        ) from None
    ctx.secrets.put(
        secret_name(account),
        {
            "integration": ACCOUNT_ID,
            "username": address,
            "password": password,
            "host": host,
            "port": port,
            "address": address.lower(),
        },
    )
    return address.lower()


async def _check_all_mail(session: ImapSession) -> None:
    plan_folders(await session.list_folders())


def plan_folders(folders: Iterable[ImapFolder]) -> list[SyncFolder]:
    """All Mail only: every other Gmail folder is a label view of the same messages."""
    for folder in folders:
        if "\\all" in {flag.lower() for flag in folder.flags} and sendable(folder.name):
            return [SyncFolder(folder.name, "All Mail", sent=False)]
    raise SyncError(NO_ALL_MAIL)


def gmail_item(folder: SyncFolder, provider_id: str, message: FetchedMessage) -> MailItem | None:
    """A Gmail message as a MailItem, its place from its labels; None for a draft."""
    system = {label.lower() for label in message.labels if label.startswith("\\")}
    if "\\draft" in system or any(flag.lower() == "\\draft" for flag in message.flags):
        return None
    item = parse_rfc822(
        message.raw,
        provider_id=provider_id,
        fallback_date=message.internaldate,
        folder="Inbox" if "\\inbox" in system else "Sent" if "\\sent" in system else "Archive",
        labels=[label_name(label) for label in message.labels],
        unread=not is_seen(message),
        is_from_me="\\sent" in system,
    )
    if message.thread_id:
        item.thread_id = message.thread_id
    return item


def label_name(label: str) -> str:
    """`\\Important` -> "Important"; a user label decoded from modified UTF-7."""
    return label[1:] if label.startswith("\\") else decode_mutf7(label)


async def gmail_categories(session: ImapSession, uids: Sequence[int]) -> dict[int, str]:
    """Gmail's tab for each of these UIDs (selected folder), one X-GM-RAW search per tab.

    An email in no tab (Gmail did not file it, or tabs are off) is left out, and keeps the
    category its headers gave it."""
    if not uids:
        return {}
    found: dict[int, str] = {}
    wanted = set(uids)
    for name, category in GMAIL_SEARCHES.items():
        for uid in await session.uid_search(f'UID {uid_set(uids)} X-GM-RAW "category:{name}"'):
            if uid in wanted:
                found.setdefault(uid, category)
    return found


async def _open_gmail_session(host: str, port: int) -> ImapSession:
    return await imap.open_imap_session(host, port, fetch_items=FETCH_ITEMS)


GMAIL = ImapService(
    integration=ACCOUNT_ID,
    name=DISPLAY_NAME,
    rejected=REJECTED,
    plan=plan_folders,
    make_item=gmail_item,
    open_session=_open_gmail_session,
    server=lambda settings: (settings.gmail_imap_host, settings.gmail_imap_port),
    categorize=gmail_categories,
)
