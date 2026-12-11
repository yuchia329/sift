"""Outlook connector: Microsoft Graph with read-only mail access (Mail.Read).

Connect (`make connect-outlook`): the device-code sign-in. The server prints Microsoft's
message with a short code; the owner enters it on any device at the page that message names
and approves read access.
The app registration is a public client (no client secret) for personal Microsoft accounts
(SIFT_OUTLOOK_TENANT, "consumers" by default). Microsoft rotates refresh tokens; TokenSource
saves the newest one.

Sync: one Graph delta query per mail folder. A folder's first round is its backfill (limited
to SIFT_MAIL_BACKFILL_DAYS); later rounds return only what changed since the stored
deltaLink. Inbox and Sent Items go first, so a long first backfill makes recent mail
searchable early. Junk Email, Deleted Items, Drafts and Outbox, with their subfolders, are
skipped. Graph gives a message a new id when it moves to another folder: it is removed from
the folder it left and arrives as new in the folder it moved to.

When Graph refuses a folder's delta token (it expired), the folder is read again from the
start, and that fresh round cannot say what was deleted meanwhile. So after the next complete
pass, every synced folder's message ids are listed (ids only); an indexed id listed nowhere is
read on its own and removed if Graph no longer has it.

The access token is only ever sent to Microsoft Graph: paging links from responses (and from
the stored state) are checked before they are followed or saved.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx

from ..config import SyncSettings
from ..logs import log_fields
from ..mail.attachments import Attachment, AttachmentInfo, wanted
from ..mail.classify import classify
from ..mail.model import Address, MailItem
from ..mail.parse import html_to_text, message_ids
from ..media.derive import guess_mime
from . import ConnectorContext, display_name, reconnect_hint, secret_name
from .base import AuthExpired, ConnectIO, MailWriter, SyncError, SyncReport
from .oauth import OAuthApp, TokenSource, device_code_authorize

logger = logging.getLogger(__name__)

ACCOUNT_ID = "outlook"
DISPLAY_NAME = "Outlook"
PROVIDER = "outlook"
GRAPH = "https://graph.microsoft.com/v1.0"
GRAPH_HOST = "graph.microsoft.com"
LOGIN = "https://login.microsoftonline.com"
SCOPE = "offline_access https://graph.microsoft.com/Mail.Read https://graph.microsoft.com/User.Read"
NOT_CONFIGURED = (
    "Outlook is not configured. Register an app in Azure (Microsoft Entra admin center >"
    " App registrations; supported account types: personal Microsoft accounts; under"
    " Authentication, allow public client flows), then put its Application (client) ID in"
    " /etc/sift/sync.env as SIFT_OUTLOOK_CLIENT_ID (see docs/integrations.md)."
)

BASE_FIELDS = (
    "id,conversationId,internetMessageId,subject,from,toRecipients,ccRecipients,"
    "receivedDateTime,hasAttachments,isRead,categories,body"
)
# The headers classify the email (mail/classify.py). If Graph ever refuses them in a delta
# query, the sync drops them (state "no_headers") and classifies from sender and subject.
MESSAGE_FIELDS = f"{BASE_FIELDS},internetMessageHeaders"
FOLDER_FIELDS = "id,displayName,childFolderCount,totalItemCount"
FILE_ATTACHMENT = "#microsoft.graph.fileAttachment"
TEXT_BODY = 'outlook.body-content-type="text"'
DELTA_PREFER = f"{TEXT_BODY}, odata.maxpagesize=50"
SKIPPED_FOLDERS = (
    "junkemail",
    "deleteditems",
    "drafts",
    "outbox",
    "syncissues",
    "conversationhistory",
)
# A delta round that uses $filter returns at most 5,000 messages. Folders that may hold more
# are read unfiltered, and the backfill window is applied here instead.
FILTER_MAX_ITEMS = 4_000
LISTING_PAGE_SIZE = 1_000  # message ids per page when checking for deleted emails (Graph max)
MAX_ATTEMPTS = 5  # tries per request while Graph throttles or is unavailable
MAX_WAIT_S = 60.0
RETRY_STATUSES = frozenset({429, 503, 504})
STATE_VERSION = 2  # 2: delta rounds select the headers (categories); 1 is read again
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

Sleep = Callable[[float], Awaitable[Any]]


async def _pause(seconds: float) -> None:
    await asyncio.sleep(seconds)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def oauth_app(settings: SyncSettings) -> OAuthApp:
    """The public-client app registration (no secret). Microsoft wants the scope on refresh."""
    return OAuthApp(
        token_url=_login_url(settings, "token"),
        client_id=settings.outlook_client_id.strip(),
        scope=SCOPE,
    )


def _login_url(settings: SyncSettings, endpoint: str) -> str:
    tenant = quote(settings.outlook_tenant.strip() or "consumers", safe="")
    return f"{LOGIN}/{tenant}/oauth2/v2.0/{endpoint}"


def build(ctx: ConnectorContext, *, account: str = ACCOUNT_ID) -> OutlookConnector:
    return OutlookConnector(ctx, account=account)


async def connect(ctx: ConnectorContext, io: ConnectIO, *, account: str = ACCOUNT_ID) -> str:
    """Device-code sign-in. Stores the tokens and the mailbox address; returns the address."""
    app = oauth_app(ctx.settings)
    if not app.client_id:
        raise SyncError(NOT_CONFIGURED)
    tokens = await device_code_authorize(
        ctx.http,
        device_code_url=_login_url(ctx.settings, "devicecode"),
        app=app,
        scope=SCOPE,
        io=io,
        sleep=_pause,
    )
    access_token = str(tokens.get("access_token") or "")
    if not access_token:
        raise SyncError("sign-in failed: Microsoft returned no access token")
    try:
        response = await ctx.http.get(
            f"{GRAPH}/me?$select=mail,userPrincipalName",
            headers={"Authorization": f"Bearer {access_token}"},
        )
    except httpx.HTTPError as exc:
        raise SyncError(f"could not read the Microsoft account: {type(exc).__name__}") from None
    if response.status_code != 200:
        raise SyncError(f"could not read the Microsoft account: HTTP {response.status_code}")
    profile = _json(response)
    address = _email(profile.get("mail")) or _email(profile.get("userPrincipalName"))
    if not address:
        raise SyncError("the Microsoft account has no email address")
    ctx.secrets.put(
        secret_name(account),
        {
            "integration": ACCOUNT_ID,
            "refresh_token": tokens["refresh_token"],
            "access_token": access_token,
            "expires_at": time.time() + float(tokens.get("expires_in") or 3600),
            "address": address,
        },
    )
    return address


@dataclass(frozen=True, slots=True)
class _Folder:
    id: str
    name: str
    total: int | None  # totalItemCount, when Graph reported it
    sent: bool  # the Sent Items folder: everything in it is from the owner


class OutlookConnector:
    """Sync state: {"v": 1, "address": ..., "folders": {folder_id: {"name", "since", "next"
    or "delta"}}, "reconcile"?: true, "reconcile_after"?: id}. "next" is the nextLink of an
    unfinished round, "delta" the deltaLink of a finished one; "since" is the start of the
    backfill window that round used. "reconcile" is set when a folder had to start over: the
    check for emails deleted meanwhile is still to run; "reconcile_after" is the last id it
    read before the time budget ran out."""

    provider = PROVIDER

    def __init__(
        self,
        ctx: ConnectorContext,
        *,
        account: str = ACCOUNT_ID,
        sleep: Sleep | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.account_id = account
        self.display_name = display_name(DISPLAY_NAME, ACCOUNT_ID, account)
        self._reconnect = reconnect_hint(ACCOUNT_ID, account)
        self._http = ctx.http
        self._settings = ctx.settings
        self._secrets = ctx.secrets
        self._app = oauth_app(ctx.settings)
        self._tokens = TokenSource(
            self._app, ctx.secrets, secret_name(account), reconnect_hint=self._reconnect
        )
        self._sleep: Sleep = sleep or _pause
        self._now = now or _utcnow
        self._address = ""
        self._pages = 0
        self._restarts = 0

    async def sync(self, writer: MailWriter, state: dict[str, Any]) -> SyncReport:
        if not self._app.client_id:
            raise SyncError(NOT_CONFIGURED)
        started = time.monotonic()
        self._pages = self._restarts = 0
        record = self._secrets.get(secret_name(self.account_id)) or {}
        self._address = _email(record.get("address"))
        if self._address:
            writer.set_address(self._address)
        report = SyncReport()
        state = self._load_state(state, writer, report)
        if writer.out_of_time():
            report.complete = False
            return report
        folders = await self._folders()
        saved: dict[str, Any] = state["folders"]
        current = {folder.id for folder in folders}
        for folder_id in [key for key in saved if key not in current]:
            # Deleted, moved under a skipped folder, or given a new id by Graph. Its emails
            # stay in the index: Graph cannot list them any more.
            del saved[folder_id]
        for folder in folders:
            if not await self._sync_folder(folder, writer, state, report):
                report.complete = False
                break
        if report.complete and state.get("reconcile"):
            if await self._reconcile(folders, writer, state, report):
                state.pop("reconcile", None)
                state.pop("reconcile_after", None)
            else:
                report.complete = False  # out of time: it continues next run
        writer.checkpoint(state)
        logger.info(
            "outlook sync pass",
            extra=log_fields(
                folders=len(folders),
                pages=self._pages,
                restarts=self._restarts,
                upserted=report.upserted,
                deleted=report.deleted,
                complete=report.complete,
                duration_ms=int((time.monotonic() - started) * 1000),
            ),
        )
        return report

    def _load_state(
        self, state: dict[str, Any], writer: MailWriter, report: SyncReport
    ) -> dict[str, Any]:
        folders = state.get("folders") if state.get("v") == STATE_VERSION else None
        if not isinstance(folders, dict):
            folders = {}
        previous = state.get("address")
        address = self._address or (previous if isinstance(previous, str) else "")
        if previous and self._address and previous != self._address:
            # Signed in to another mailbox: its emails replace the old one's.
            stale = sorted(writer.provider_ids())
            writer.delete(stale)
            report.deleted += len(stale)
            folders = {}
            logger.warning(
                "outlook mailbox changed; indexing it from the start",
                extra=log_fields(removed=len(stale)),
            )
            writer.checkpoint({"v": STATE_VERSION, "address": address, "folders": {}})
            return {"v": STATE_VERSION, "address": address, "folders": {}}
        loaded: dict[str, Any] = {"v": STATE_VERSION, "address": address, "folders": folders}
        if state.get("no_headers") is True and state.get("v") == STATE_VERSION:
            loaded["no_headers"] = True
        if state.get("reconcile") is True:
            loaded["reconcile"] = True
            if isinstance(state.get("reconcile_after"), str):
                loaded["reconcile_after"] = state["reconcile_after"]
        return loaded

    # ----- folders -----

    async def _folders(self) -> list[_Folder]:
        """Every folder to sync, Inbox and Sent Items first. Skipped folders' subtrees are
        left out (a deleted folder lives on under Deleted Items)."""
        wellknown: dict[str, str] = {}
        for name in ("inbox", "sentitems", *SKIPPED_FOLDERS):
            response = await self._get(f"{GRAPH}/me/mailFolders/{name}?$select=id", allow=(404,))
            folder_id = _json(response).get("id") if response.status_code == 200 else None
            if isinstance(folder_id, str) and folder_id:
                wellknown[name] = folder_id
        skipped = {wellknown[name] for name in SKIPPED_FOLDERS if name in wellknown}
        sent = wellknown.get("sentitems")
        folders: list[_Folder] = []
        seen: set[str] = set()
        pending = [f"{GRAPH}/me/mailFolders?$select={FOLDER_FIELDS}&$top=100"]
        while pending:
            for raw in await self._list(pending.pop(0)):
                folder_id = raw.get("id")
                if not isinstance(folder_id, str) or not folder_id:
                    continue
                if folder_id in skipped or folder_id in seen:
                    continue
                seen.add(folder_id)
                total = raw.get("totalItemCount")
                folders.append(
                    _Folder(
                        id=folder_id,
                        name=_str(raw.get("displayName")),
                        total=total if isinstance(total, int) else None,
                        sent=folder_id == sent,
                    )
                )
                if raw.get("childFolderCount") != 0:
                    pending.append(
                        f"{GRAPH}/me/mailFolders/{_segment(folder_id)}/childFolders"
                        f"?$select={FOLDER_FIELDS}&$top=100"
                    )
        first = {wellknown.get("inbox"): 0, sent: 1}
        folders.sort(key=lambda folder: first.get(folder.id, 2))  # stable: listing order
        return folders

    async def _list(self, url: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        next_url = url
        while next_url:
            body = _json(await self._get(next_url))
            values = body.get("value")
            if isinstance(values, list):
                items.extend(value for value in values if isinstance(value, dict))
            next_url = _str(body.get("@odata.nextLink"))
        return items

    # ----- messages -----

    async def _sync_folder(
        self, folder: _Folder, writer: MailWriter, state: dict[str, Any], report: SyncReport
    ) -> bool:
        """Run the folder's delta round up to its deltaLink. False when out of time."""
        saved_folders: dict[str, Any] = state["folders"]
        saved = saved_folders.get(folder.id)
        saved = saved if isinstance(saved, dict) else {}
        link = _str(saved.get("next")) or _str(saved.get("delta"))
        since = _parse_time(saved.get("since")) if link else None
        filtered = False  # the request about to be made is a new round's first, with $filter
        fresh = False  # the request about to be made is a new round's first (built here)
        restarted = False
        while True:
            if writer.out_of_time():
                return False
            if not link:
                since = self._cutoff()
                filtered = folder.total is not None and folder.total <= FILTER_MAX_ITEMS
                fresh = True
                link = _delta_url(folder.id, since if filtered else None, self._fields(state))
            response = await self._get(link, prefer=DELTA_PREFER, allow=(400, 404, 410))
            status = response.status_code
            if status != 200:
                code = _error_code(response).lower()
                if status == 410 or "syncstate" in code or "resync" in code:
                    # The delta token expired: read the folder again. Rows already indexed
                    # are upserted again, not wiped first.
                    if restarted:
                        raise SyncError(f"Outlook could not restart a folder's sync: HTTP {status}")
                    restarted = True
                    self._restarts += 1
                    logger.warning(
                        "outlook delta state expired; restarting the folder",
                        extra=log_fields(folder_id=folder.id, status=status),
                    )
                    saved_folders.pop(folder.id, None)
                    state["reconcile"] = True  # deletions in the gap: checked after the pass
                    state.pop("reconcile_after", None)  # a new gap: check every id again
                    writer.checkpoint(state)
                    link = ""
                    continue
                if status == 400 and filtered:
                    # The window filter was refused: read unfiltered; `since` still applies.
                    filtered = False
                    link = _delta_url(folder.id, None, self._fields(state))
                    continue
                if status == 400 and fresh and not state.get("no_headers"):
                    # The headers were refused: classify from sender and subject instead.
                    logger.warning("outlook refused the message headers; selecting without them")
                    state["no_headers"] = True
                    writer.checkpoint(state)
                    link = _delta_url(folder.id, since, self._fields(state))
                    continue
                if status == 404:  # the folder was deleted after it was listed
                    saved_folders.pop(folder.id, None)
                    writer.checkpoint(state)
                    return True
                raise SyncError(f"Outlook request failed: HTTP {status}")
            filtered = fresh = False
            body = _json(response)
            next_link = _str(body.get("@odata.nextLink"))
            delta_link = _str(body.get("@odata.deltaLink"))
            if not next_link and not delta_link:
                raise SyncError("Outlook returned a delta page without a next or delta link")
            _check_url(next_link or delta_link)
            upserts, deletes = await self._changes(body.get("value"), folder, since)
            if upserts:
                writer.upsert(upserts)
                report.upserted += len(upserts)
            if deletes:
                writer.delete(deletes)
                report.deleted += len(deletes)
            self._pages += 1
            entry: dict[str, Any] = {"name": folder.name}
            if since is not None:
                entry["since"] = _iso(since)
            if next_link:
                entry["next"] = next_link
            else:
                entry["delta"] = delta_link
            saved_folders[folder.id] = entry
            writer.checkpoint(state)
            if not next_link:
                return True
            link = next_link

    @staticmethod
    def _fields(state: dict[str, Any]) -> str:
        return BASE_FIELDS if state.get("no_headers") else MESSAGE_FIELDS

    async def _changes(
        self, values: Any, folder: _Folder, since: datetime | None
    ) -> tuple[list[MailItem], list[str]]:
        """One delta page as (emails to upsert, provider ids to delete). Last change wins."""
        changes: dict[str, MailItem | None] = {}
        for raw in values if isinstance(values, list) else []:
            if not isinstance(raw, dict):
                continue
            message_id = raw.get("id")
            if not isinstance(message_id, str) or not message_id:
                continue
            if "@removed" in raw:  # deleted, or moved to another folder (under a new id)
                changes[message_id] = None
                continue
            data: dict[str, Any] | None = raw
            if "receivedDateTime" not in raw:
                # A change reported without the message: fetch it rather than blank the row.
                data = await self._message(message_id)
                if data is None:
                    changes[message_id] = None
                    continue
            item = message_to_item(data, folder=folder.name, in_sent_items=folder.sent)
            if item is None or (since is not None and item.date < since):
                continue
            changes[message_id] = item
        upserts = [item for item in changes.values() if item is not None]
        deletes = [message_id for message_id, item in changes.items() if item is None]
        return upserts, deletes

    async def read_attachments(
        self,
        provider_ids: Sequence[str],
        *,
        max_bytes: int,
        out_of_time: Callable[[], bool],
    ) -> AsyncIterator[tuple[str, list[Attachment] | None]]:
        """Each email's wanted attachments (None: the email is gone). Lists the attachments
        without their content, then downloads only the wanted files."""
        if not self._app.client_id:
            raise SyncError(NOT_CONFIGURED)
        for message_id in provider_ids:
            if out_of_time():
                return
            base = f"{GRAPH}/me/messages/{_segment(message_id)}/attachments"
            response = await self._get(
                f"{base}?$select=id,name,contentType,size,isInline", allow=(404,)
            )
            if response.status_code == 404:
                yield message_id, None
                continue
            listed = _json(response).get("value")
            found: list[Attachment] = []
            for entry in listed if isinstance(listed, list) else []:
                if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
                    continue
                if entry.get("@odata.type", FILE_ATTACHMENT) != FILE_ATTACHMENT:
                    continue  # an attached email, event or cloud link: not a file
                name = _str(entry.get("name"))
                size = entry.get("size")
                info = AttachmentInfo(
                    name=name,
                    mime=_str(entry.get("contentType")),
                    size=size if isinstance(size, int) else 0,
                    inline=entry.get("isInline") is True,
                )
                if not wanted(info, max_bytes=max_bytes):
                    continue
                raw = await self._get(f"{base}/{_segment(entry['id'])}/$value", allow=(404, 405))
                if raw.status_code != 200 or len(raw.content) > max_bytes:
                    continue
                found.append(
                    Attachment(
                        name or "attachment", guess_mime(name, info.mime), raw.content, info.inline
                    )
                )
            yield message_id, found

    async def _message(self, message_id: str) -> dict[str, Any] | None:
        response = await self._get(
            f"{GRAPH}/me/messages/{_segment(message_id)}?$select={MESSAGE_FIELDS}",
            prefer=TEXT_BODY,
            allow=(404,),
        )
        return None if response.status_code == 404 else _json(response)

    async def _reconcile(
        self,
        folders: list[_Folder],
        writer: MailWriter,
        state: dict[str, Any],
        report: SyncReport,
    ) -> bool:
        """Remove indexed emails that are in none of the synced folders any more. Lists every
        folder's message ids, then reads each indexed id that was not listed, in id order:
        only a 404 deletes it, because folder listings page by offset and can skip an email
        when others are deleted meanwhile. False when out of time or a folder vanished: the
        next run lists again (nothing is deleted on the strength of a partial listing) and
        reads on from the last id read ("reconcile_after"), so every run makes progress.
        """
        present: set[str] = set()
        for folder in folders:
            url = (
                f"{GRAPH}/me/mailFolders/{_segment(folder.id)}/messages"
                f"?$select=id&$top={LISTING_PAGE_SIZE}"
            )
            while url:
                if writer.out_of_time():
                    return False
                response = await self._get(url, allow=(404,))
                if response.status_code == 404:  # deleted after it was listed
                    return False
                body = _json(response)
                values = body.get("value")
                for value in values if isinstance(values, list) else []:
                    message_id = value.get("id") if isinstance(value, dict) else None
                    if isinstance(message_id, str) and message_id:
                        present.add(message_id)
                url = _str(body.get("@odata.nextLink"))
        read_up_to = _str(state.get("reconcile_after"))
        unlisted = sorted(i for i in writer.provider_ids() - present if i > read_up_to)
        gone: list[str] = []
        finished = True
        for message_id in unlisted:
            if writer.out_of_time():
                finished = False
                break
            response = await self._get(
                f"{GRAPH}/me/messages/{_segment(message_id)}?$select=id", allow=(404,)
            )
            if response.status_code == 404:
                gone.append(message_id)
            state["reconcile_after"] = message_id
        if gone:
            writer.delete(gone)
            report.deleted += len(gone)
        logger.info(
            "outlook checked for deleted emails",
            extra=log_fields(
                listed=len(present), unlisted=len(unlisted), removed=len(gone), complete=finished
            ),
        )
        return finished

    def _cutoff(self) -> datetime:
        """Start of the backfill window (UTC, whole seconds)."""
        try:
            cutoff = self._now() - timedelta(days=self._settings.mail_backfill_days)
        except OverflowError:
            return _EPOCH
        return max(cutoff.astimezone(UTC).replace(microsecond=0), _EPOCH)

    # ----- HTTP -----

    async def _get(
        self, url: str, *, prefer: str | None = None, allow: tuple[int, ...] = ()
    ) -> httpx.Response:
        """GET a Graph URL. Returns a 200 (or an allowed status); raises SyncError otherwise.

        401: refresh the token once and retry. 429/503/504 and network errors: wait
        (Retry-After, at most 60 s) and retry, MAX_ATTEMPTS tries in all.
        """
        _check_url(url)
        force_refresh = refreshed = False
        failures = 0
        while True:
            token = await self._tokens.get(self._http, force_refresh=force_refresh)
            force_refresh = False
            headers = {"Authorization": f"Bearer {token}"}
            if prefer:
                headers["Prefer"] = prefer
            try:
                response = await self._http.get(url, headers=headers)
            except httpx.HTTPError as exc:
                failures += 1
                if failures >= MAX_ATTEMPTS:
                    raise SyncError(f"Outlook request failed: {type(exc).__name__}") from None
                await self._sleep(_backoff(failures))
                continue
            status = response.status_code
            if status == 200 or status in allow:
                return response
            if status == 401 and not refreshed:
                force_refresh = refreshed = True  # revoked or expired before its time
                continue
            if status in RETRY_STATUSES:
                failures += 1
                if failures >= MAX_ATTEMPTS:
                    raise SyncError(f"Outlook is busy (HTTP {status}); the next sync will retry")
                await self._sleep(_retry_after(response, failures))
                continue
            if status in (401, 403):
                raise AuthExpired(f"Outlook refused access (HTTP {status}). {self._reconnect}")
            raise SyncError(f"Outlook request failed: HTTP {status}")


# ----- mapping -----


def message_to_item(
    data: dict[str, Any], *, folder: str | None = None, in_sent_items: bool = False
) -> MailItem | None:
    """A Graph message as a MailItem. None when it has no id or no usable receivedDateTime.

    Only Sent Items marks an email as the owner's: a From header with the owner's address
    proves nothing (anyone can forge it on inbound mail)."""
    message_id = data.get("id")
    date = _parse_time(data.get("receivedDateTime"))
    if not isinstance(message_id, str) or not message_id or date is None:
        return None
    sender = _address(data.get("from"))
    body = data.get("body")
    text = ""
    if isinstance(body, dict):
        text = _str(body.get("content"))
        if _str(body.get("contentType")).lower() == "html":
            text = html_to_text(text)  # Graph may ignore the text preference on collections
    internet_id = _str(data.get("internetMessageId")).strip()
    found = message_ids(internet_id)
    categories = data.get("categories")
    is_read = _bool(data.get("isRead"))
    subject = _str(data.get("subject"))
    headers: dict[str, str] = {}
    raw_headers = data.get("internetMessageHeaders")
    for header in raw_headers if isinstance(raw_headers, list) else []:
        if isinstance(header, dict) and isinstance(header.get("name"), str):
            headers.setdefault(header["name"].lower(), _str(header.get("value"))[:500])
    return MailItem(
        provider_id=message_id,
        date=date,
        subject=subject,
        sender=sender,
        to=_addresses(data.get("toRecipients")),
        cc=_addresses(data.get("ccRecipients")),
        body=text,
        thread_id=_str(data.get("conversationId")) or None,
        message_id=found[0] if found else (internet_id.strip("<>").strip() or None),
        folder=folder or None,
        labels=[c for c in categories if isinstance(c, str) and c]
        if isinstance(categories, list)
        else [],
        has_attachments=_bool(data.get("hasAttachments")) is True,
        is_from_me=in_sent_items,
        unread=None if is_read is None else not is_read,
        category=classify(headers, sender=sender, subject=subject),
    )


def _address(value: Any) -> Address | None:
    entry = value.get("emailAddress") if isinstance(value, dict) else None
    if not isinstance(entry, dict):
        return None
    name = " ".join(_str(entry.get("name")).split())
    email = _email(entry.get("address"))  # "" for Exchange-internal (X.500) addresses
    if name.lower() == email:
        name = ""
    if not name and not email:
        return None
    return Address(name=name, email=email)


def _addresses(values: Any) -> list[Address]:
    if not isinstance(values, list):
        return []
    return [address for value in values if (address := _address(value)) is not None]


def _email(value: Any) -> str:
    text = value.strip().lower() if isinstance(value, str) else ""
    return text if "@" in text else ""


def _bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in ("true", "false"):
        return value.lower() == "true"
    return None


def _str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# ----- URLs and responses -----


def _segment(value: str) -> str:
    return quote(value, safe="")


def _delta_url(folder_id: str, since: datetime | None, fields: str = MESSAGE_FIELDS) -> str:
    url = f"{GRAPH}/me/mailFolders/{_segment(folder_id)}/messages/delta?$select={fields}"
    if since is not None:
        url += "&$filter=" + quote(f"receivedDateTime ge {_iso(since)}", safe=":")
    return url


def _check_url(url: str) -> None:
    """Refuse to send the token anywhere but Microsoft Graph v1.0 over HTTPS."""
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        parsed = None
    if (
        parsed is None
        or not url.startswith(GRAPH + "/")
        or parsed.scheme != "https"
        or parsed.host != GRAPH_HOST
        or parsed.userinfo
        or parsed.port not in (None, 443)
    ):
        raise SyncError("Outlook returned a link outside Microsoft Graph; refusing to follow it")


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _error_code(response: httpx.Response) -> str:
    error = _json(response).get("error")
    return _str(error.get("code")) if isinstance(error, dict) else ""


def _retry_after(response: httpx.Response, failures: int) -> float:
    value = response.headers.get("Retry-After", "").strip()
    return min(float(value), MAX_WAIT_S) if value.isdigit() else _backoff(failures)


def _backoff(failures: int) -> float:
    return min(2.0**failures, MAX_WAIT_S)
