"""Gmail connector: the Gmail API with read-only access (scope gmail.readonly).

Connect (`make connect-gmail`): the browser sign-in runs on the server and reaches the
owner's browser through an SSH tunnel; the refresh token never leaves the server.

Sync: a resumable backfill (newest first, limited to SIFT_MAIL_BACKFILL_DAYS), then
incremental updates from the Gmail history API. Spam, trash, drafts and chats are skipped.
Bodies come from `format=full`, which carries text parts but not attachment data.

The sync state (JSON in the index) is one of:
- {"phase": "backfill", "history_id", "after", "page_token"}: listing ids newest first;
  "after" is the start of the backfill window (YYYY/MM/DD), "history_id" where updates start.
- {"phase": "incremental", "history_id", "after", "pending"?}: each run lists the history
  since "history_id" (ids only, cheap), saves the new cursor with the changed ids queued in
  "pending" (new mail first), then fetches the queue. A change set bigger than one run (say,
  "mark all as read") is finished over several runs and never listed twice.
- {"phase": "reconcile", "history_id", "after", "page_token"?, "listed"?, "pending"?}: Gmail
  no longer had the history ("history_id" expired), so deletions in the gap are unknown.
  Every id in the same window is listed ("listed" and "page_token" carry a listing cut short
  by the time budget); then ids missing from the index, and indexed ids the listing did not
  return, are queued. Fetching an unlisted id tells a deleted or trashed email (removed) from
  one the listing skipped (kept). Then incremental again from the reconcile's start.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import time
from collections.abc import Callable, Collection, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from ..config import SyncSettings
from ..logs import log_fields
from ..mail.classify import classify, from_gmail_labels
from ..mail.model import MailItem
from ..mail.parse import decode_text_header, html_to_text, message_ids, parse_addresses, parse_date
from . import ConnectorContext, display_name, reconnect_hint, secret_name
from .base import AuthExpired, ConnectIO, MailWriter, SyncError, SyncReport
from .oauth import OAuthApp, TokenSource, exchange_code, loopback_authorize

logger = logging.getLogger(__name__)

ACCOUNT_ID = "gmail"
DISPLAY_NAME = "Gmail"
API = "https://gmail.googleapis.com/gmail/v1/users/me"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/gmail.readonly"

FETCH_CONCURRENCY = 5  # Gmail allows ~50 message reads per second per user
LIST_PAGE_SIZE = 500
CHANGES_CHUNK = 100
CHECKPOINT_EVERY_S = 15.0  # while fetching a long queue; a crash repeats at most this much
MAX_ATTEMPTS = 6
SKIP_LABELS = frozenset({"SPAM", "TRASH", "DRAFT", "CHAT"})
_SHORT_PLAIN = 40
_CHARSET = re.compile(r"charset\s*=\s*\"?([\w.:-]+)", re.IGNORECASE)
_RATE_REASONS = ("rateLimitExceeded", "userRateLimitExceeded", "backendError")
_REASON = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")  # a Google error reason code, nothing else
_ENABLE_API = (
    "enable the Gmail API for the Google Cloud project (APIs & Services > Library > Gmail API)."
)
_QUOTA = (
    "the Google Cloud project's Gmail API quota is used up (APIs & Services > Gmail API >"
    " Quotas); the next sync will try again."
)
_FORBIDDEN_HINTS = {
    "accessNotConfigured": _ENABLE_API,
    "SERVICE_DISABLED": _ENABLE_API,
    "dailyLimitExceeded": _QUOTA,
    "quotaExceeded": _QUOTA,
    "domainPolicy": "the Google Workspace administrator does not allow apps to read this mailbox.",
    "insufficientPermissions": "the sign-in does not allow reading email.",
    "ACCESS_TOKEN_SCOPE_INSUFFICIENT": "the sign-in does not allow reading email.",
}
_RESIGN_REASONS = ("insufficientPermissions", "ACCESS_TOKEN_SCOPE_INSUFFICIENT")
_FORBIDDEN_DEFAULT = (
    "check that the Gmail API is enabled for the Google Cloud project (APIs & Services >"
    " Library) and that its quota is not used up."
)


class _NotFound(Exception):
    pass


class _BadRequest(SyncError):
    """HTTP 400. For a list request that carried a page token: Gmail refused the token."""


async def _pause(seconds: float) -> None:
    await asyncio.sleep(seconds)


class _HistoryExpired(Exception):
    pass


def oauth_app(settings: SyncSettings) -> OAuthApp:
    secret = settings.gmail_client_secret.get_secret_value() if settings.gmail_client_secret else ""
    if not settings.gmail_client_id or not secret:
        raise SyncError(
            "Gmail is not configured: set SIFT_GMAIL_CLIENT_ID and SIFT_GMAIL_CLIENT_SECRET in"
            " /etc/sift/sync.env (a Google Cloud OAuth client of type Desktop app; see"
            " docs/integrations.md)."
        )
    return OAuthApp(token_url=TOKEN_URL, client_id=settings.gmail_client_id, client_secret=secret)


def build(ctx: ConnectorContext, *, account: str = ACCOUNT_ID) -> GmailConnector:
    return GmailConnector(ctx, account=account)


async def connect(ctx: ConnectorContext, io: ConnectIO, *, account: str = ACCOUNT_ID) -> str:
    app = oauth_app(ctx.settings)
    code, redirect_uri, verifier = await loopback_authorize(
        AUTH_URL,
        {
            "client_id": app.client_id,
            "scope": SCOPE,
            "access_type": "offline",
            "prompt": "consent",  # always return a refresh token
        },
        io,
        port=ctx.settings.connect_port,
    )
    tokens = await exchange_code(ctx.http, app, code, redirect_uri, verifier)
    if SCOPE not in str(tokens.get("scope", "")).split():
        raise SyncError(
            "Gmail read access was not granted. Run the sign-in again and allow SIFT to read"
            " your email."
        )
    response = await ctx.http.get(
        f"{API}/profile", headers={"Authorization": f"Bearer {tokens['access_token']}"}
    )
    if response.status_code != 200:
        raise SyncError(f"could not read the Gmail profile: HTTP {response.status_code}")
    address = str(response.json().get("emailAddress", "")).lower()
    ctx.secrets.put(
        secret_name(account),
        {
            "integration": ACCOUNT_ID,
            "refresh_token": tokens["refresh_token"],
            "access_token": tokens["access_token"],
            "expires_at": time.time() + float(tokens.get("expires_in") or 3600),
            "address": address,
        },
    )
    return address


class GmailConnector:
    provider = "gmail"

    def __init__(
        self,
        ctx: ConnectorContext,
        *,
        account: str = ACCOUNT_ID,
        sleep: Callable[[float], Any] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.account_id = account
        self.display_name = display_name(DISPLAY_NAME, ACCOUNT_ID, account)
        self._reconnect = reconnect_hint(ACCOUNT_ID, account)
        self._http = ctx.http
        self._settings = ctx.settings
        self._tokens = TokenSource(
            oauth_app(ctx.settings),
            ctx.secrets,
            secret_name(account),
            reconnect_hint=self._reconnect,
        )
        self._sleep = sleep or _pause
        self._now = now
        record = ctx.secrets.get(secret_name(account)) or {}
        self._address = str(record.get("address") or "")

    async def sync(self, writer: MailWriter, state: dict[str, Any]) -> SyncReport:
        if self._address:
            writer.set_address(self._address)
        labels = await self._label_names()
        report = SyncReport()
        phase = state.get("phase")
        if phase == "incremental":
            try:
                return await self._incremental(writer, state, labels, report)
            except _HistoryExpired:
                state = await self._start_reconcile(writer, state)
        elif phase != "reconcile":
            return await self._backfill(writer, state, labels, report)
        queued = await self._reconcile(writer, state, report)
        if queued is None:  # out of time: the listing continues next run
            return report
        return await self._drain(writer, queued, labels, report)

    def _window_start(self) -> str:
        """Gmail's `after:` date for the backfill window as of now."""
        cutoff = self._now() - timedelta(days=self._settings.mail_backfill_days)
        return f"{cutoff:%Y/%m/%d}"

    async def _list(self, after: str, page_token: str | None) -> dict[str, Any]:
        """One page of message ids in the window, newest first (no spam, trash or chats)."""
        params: dict[str, Any] = {
            "maxResults": LIST_PAGE_SIZE,
            "q": f"after:{after} -in:chats",
            "includeSpamTrash": "false",
        }
        if page_token:
            params["pageToken"] = page_token
        return await self._get("/messages", params)

    # ----- backfill -----

    async def _backfill(
        self,
        writer: MailWriter,
        state: dict[str, Any],
        labels: dict[str, str],
        report: SyncReport,
    ) -> SyncReport:
        if state.get("phase") != "backfill":
            profile = await self._get("/profile")
            if not self._address and profile.get("emailAddress"):
                self._address = str(profile["emailAddress"]).lower()
                writer.set_address(self._address)
            state = {
                "phase": "backfill",
                "history_id": str(profile["historyId"]),
                "after": self._window_start(),
                "page_token": None,
            }
            writer.checkpoint(state)
        known = writer.provider_ids()
        restarted = False
        while True:
            if writer.out_of_time():
                report.complete = False
                return report
            try:
                page = await self._list(state["after"], state.get("page_token"))
            except _BadRequest:
                if not state.get("page_token") or restarted:
                    raise
                # Gmail refused the saved page token: list again from the newest email.
                # Indexed ids are skipped, so only the listing is repeated.
                restarted = True
                state = {**state, "page_token": None}
                writer.checkpoint(state)
                logger.warning("gmail page token refused; listing from the start")
                continue
            new_ids = [m["id"] for m in page.get("messages", []) if m["id"] not in known]
            items, _gone = await self._fetch(new_ids, labels)
            writer.upsert(items)
            report.upserted += len(items)
            known.update(item.provider_id for item in items)
            next_token = page.get("nextPageToken")
            if not next_token:
                # Changes made during the backfill are picked up from its starting point. The
                # window is kept: a later reconcile compares against the same one.
                writer.checkpoint(
                    {
                        "phase": "incremental",
                        "history_id": state["history_id"],
                        "after": state["after"],
                    }
                )
                return report
            state = {**state, "page_token": next_token}
            writer.checkpoint(state)

    # ----- incremental -----

    async def _incremental(
        self,
        writer: MailWriter,
        state: dict[str, Any],
        labels: dict[str, str],
        report: SyncReport,
    ) -> SyncReport:
        """List the history since the saved id, queue its changes ahead of any backlog and
        save the new cursor before fetching: work done is never listed or fetched again."""
        ids, deleted, latest = await self._history(str(state["history_id"]))
        if deleted:
            writer.delete(sorted(deleted))
            report.deleted += len(deleted)
        pending = _queue(ids, state.get("pending") or (), drop=deleted)
        state = _with_pending({**state, "history_id": latest}, pending)
        writer.checkpoint(state)  # after the deletions: a crash in between repeats them
        return await self._drain(writer, state, labels, report)

    async def _history(self, start: str) -> tuple[list[str], set[str], str]:
        """Changes since `start`: (ids to fetch, new mail first; deleted ids; the mailbox's
        history id when the listing ended, from which the next listing starts)."""
        changed: dict[str, bool] = {}  # id -> arrived as new mail; ordered
        deleted: set[str] = set()
        latest = start
        page_token: str | None = None
        while True:
            params: list[tuple[str, str]] = [
                ("startHistoryId", start),
                ("maxResults", str(LIST_PAGE_SIZE)),
                ("historyTypes", "messageAdded"),
                ("historyTypes", "messageDeleted"),
                ("historyTypes", "labelAdded"),
                ("historyTypes", "labelRemoved"),
            ]
            if page_token:
                params.append(("pageToken", page_token))
            try:
                page = await self._get("/history", params)
            except _NotFound:
                raise _HistoryExpired from None
            for record in page.get("history", []):
                for entry in record.get("messagesAdded", []):
                    message_id = entry["message"]["id"]
                    changed[message_id] = True
                    deleted.discard(message_id)
                for entry in [*record.get("labelsAdded", []), *record.get("labelsRemoved", [])]:
                    message_id = entry["message"]["id"]
                    changed.setdefault(message_id, False)
                    deleted.discard(message_id)
                for entry in record.get("messagesDeleted", []):
                    message_id = entry["message"]["id"]
                    deleted.add(message_id)
                    changed.pop(message_id, None)
            latest = str(page.get("historyId") or latest)
            page_token = page.get("nextPageToken")
            if not page_token:
                break
        ids = [i for i, new in changed.items() if new] + [
            i for i, new in changed.items() if not new
        ]
        return ids, deleted, latest

    async def _drain(
        self,
        writer: MailWriter,
        state: dict[str, Any],
        labels: dict[str, str],
        report: SyncReport,
    ) -> SyncReport:
        """Fetch the queued ids ("pending") in chunks: index what exists, remove what is gone,
        trashed or spam. The rest of the queue is saved every CHECKPOINT_EVERY_S and on the way
        out (out of time or an error), so every run moves the queue forward."""
        pending = list(state.get("pending") or ())
        saved_at = time.monotonic()
        try:
            while pending:
                if writer.out_of_time():
                    report.complete = False
                    break
                chunk = pending[:CHANGES_CHUNK]
                items, gone = await self._fetch(chunk, labels)
                writer.upsert(items)
                report.upserted += len(items)
                if gone:
                    writer.delete(sorted(gone))
                    report.deleted += len(gone)
                del pending[: len(chunk)]
                if pending and time.monotonic() - saved_at >= CHECKPOINT_EVERY_S:
                    writer.checkpoint(_with_pending(state, pending))
                    saved_at = time.monotonic()
        finally:
            writer.checkpoint(_with_pending(state, pending))
        return report

    # ----- reconcile (after the history expired) -----

    async def _start_reconcile(self, writer: MailWriter, state: dict[str, Any]) -> dict[str, Any]:
        profile = await self._get("/profile")
        fresh: dict[str, Any] = {
            "phase": "reconcile",
            "history_id": str(profile["historyId"]),
            # The first backfill's window: the moving cutoff must not make old mail look
            # deleted. States saved before the window was kept use today's cutoff.
            "after": str(state.get("after") or self._window_start()),
        }
        fresh = _with_pending(fresh, list(state.get("pending") or ()))
        writer.checkpoint(fresh)
        logger.warning(
            "gmail history expired; reconciling the index",
            extra=log_fields(queued=len(fresh.get("pending", ()))),
        )
        return fresh

    async def _reconcile(
        self, writer: MailWriter, state: dict[str, Any], report: SyncReport
    ) -> dict[str, Any] | None:
        """List every id in the window (ids only, cheap), then queue the ids missing from the
        index and the indexed ids that were not listed. Returns the incremental state that
        carries the queue, or None when out of time: the partial listing is saved and
        continued next run, and nothing is deleted on the strength of it."""
        listed = dict.fromkeys(state.get("listed") or ())  # ordered set, newest first
        token: str | None = state.get("page_token") or None
        restarted = False
        while True:
            if writer.out_of_time():
                partial = {k: v for k, v in state.items() if k not in ("listed", "page_token")}
                if token:
                    partial.update(page_token=token, listed=list(listed))
                writer.checkpoint(partial)
                report.complete = False
                return None
            try:
                page = await self._list(state["after"], token)
            except _BadRequest:
                if not token or restarted:
                    raise
                restarted, token, listed = True, None, {}  # token refused: list from the start
                logger.warning("gmail page token refused; listing from the start")
                continue
            listed.update(dict.fromkeys(m["id"] for m in page.get("messages", [])))
            token = page.get("nextPageToken")
            if not token:
                break
        known = writer.provider_ids()
        missing = [message_id for message_id in listed if message_id not in known]
        unlisted = sorted(known.difference(listed))
        queued = _with_pending(
            {"phase": "incremental", "history_id": state["history_id"], "after": state["after"]},
            _queue(missing, state.get("pending") or (), unlisted),
        )
        writer.checkpoint(queued)
        logger.info(
            "gmail reconcile listed the mailbox",
            extra=log_fields(listed=len(listed), missing=len(missing), unlisted=len(unlisted)),
        )
        return queued

    # ----- fetching -----

    async def _fetch(
        self, ids: Iterable[str], labels: dict[str, str]
    ) -> tuple[list[MailItem], set[str]]:
        """Fetch messages. Returns the items to index and the ids that are gone or skipped."""
        id_list = list(ids)
        semaphore = asyncio.Semaphore(FETCH_CONCURRENCY)

        async def one(message_id: str) -> dict[str, Any] | None:
            async with semaphore:
                try:
                    return await self._get(f"/messages/{message_id}", {"format": "full"})
                except _NotFound:
                    return None

        results = await asyncio.gather(*(one(i) for i in id_list), return_exceptions=True)
        items: list[MailItem] = []
        gone: set[str] = set()
        for message_id, result in zip(id_list, results, strict=True):
            if isinstance(result, BaseException):
                raise result
            if result is None or SKIP_LABELS & set(result.get("labelIds") or []):
                gone.add(message_id)
                continue
            items.append(message_to_item(result, labels))
        return items, gone

    async def _label_names(self) -> dict[str, str]:
        try:
            data = await self._get("/labels")
        except AuthExpired:
            raise
        except (SyncError, _NotFound):
            return {}  # label names are a nicety; never fail a sync over them
        return {
            label["id"]: label.get("name", label["id"])
            for label in data.get("labels", [])
            if label.get("type") == "user"
        }

    async def _get(self, path: str, params: Any = None) -> dict[str, Any]:
        force_refresh = False
        refreshed = False
        for attempt in range(MAX_ATTEMPTS):
            token = await self._tokens.get(self._http, force_refresh=force_refresh)
            force_refresh = False
            try:
                response = await self._http.get(
                    API + path, params=params, headers={"Authorization": f"Bearer {token}"}
                )
            except httpx.HTTPError as exc:
                if attempt == MAX_ATTEMPTS - 1:
                    raise SyncError(f"Gmail request failed: {type(exc).__name__}") from None
                await self._sleep(min(2**attempt, 30))
                continue
            status = response.status_code
            if status == 200:
                body = response.json()
                return body if isinstance(body, dict) else {}
            if status == 401 and not refreshed:
                force_refresh = refreshed = True
                continue
            if status == 404:
                raise _NotFound(path)
            if status == 429 or status >= 500 or (status == 403 and _rate_limited(response)):
                await self._sleep(_retry_after(response, attempt))
                continue
            if status == 401:  # still refused with a freshly refreshed token
                raise AuthExpired(f"Gmail refused access (HTTP 401). {self._reconnect}")
            reason = _error_reason(response)
            if status == 403:  # not the sign-in: the project's API access or quota
                hint = _FORBIDDEN_HINTS.get(reason, _FORBIDDEN_DEFAULT)
                if reason in _RESIGN_REASONS:
                    hint = f"{hint} {self._reconnect}"
                detail = f"HTTP 403, {reason}" if reason else "HTTP 403"
                raise SyncError(f"Gmail refused the request ({detail}): {hint}")
            detail = f" ({reason})" if reason else ""
            if status == 400:
                raise _BadRequest(f"Gmail API error: HTTP 400{detail}")
            raise SyncError(f"Gmail API error: HTTP {status}{detail}")
        raise SyncError("Gmail kept failing; the next sync will try again")


def message_to_item(data: dict[str, Any], label_names: dict[str, str]) -> MailItem:
    payload = data.get("payload") or {}
    headers: dict[str, str] = {}
    for header in payload.get("headers") or []:
        headers.setdefault(str(header.get("name", "")).lower(), str(header.get("value", "")))
    plain: list[str] = []
    html: list[str] = []
    attachments: list[str] = []
    _walk(payload, plain, html, attachments)
    plain_text = "\n\n".join(p for p in plain if p.strip())
    body = (
        plain_text
        if len(plain_text.strip()) >= _SHORT_PLAIN or not html
        else html_to_text("\n".join(html))
    )
    label_ids = [str(label) for label in data.get("labelIds") or []]
    internal = data.get("internalDate")
    date = (
        datetime.fromtimestamp(int(internal) / 1000, UTC)
        if internal
        else parse_date(headers.get("date"))
    )
    senders = parse_addresses(headers.get("from"))
    own_ids = message_ids(headers.get("message-id"))
    subject = decode_text_header(headers.get("subject"))
    sender = senders[0] if senders else None
    return MailItem(
        provider_id=str(data["id"]),
        date=date,
        subject=subject,
        sender=sender,
        to=parse_addresses(headers.get("to")),
        cc=parse_addresses(headers.get("cc")),
        body=body,
        thread_id=data.get("threadId"),
        message_id=own_ids[0] if own_ids else None,
        folder="Inbox" if "INBOX" in label_ids else "Sent" if "SENT" in label_ids else "Archive",
        labels=[label_names.get(label, label) for label in label_ids if label != "UNREAD"],
        attachment_names=attachments,
        has_attachments=bool(attachments),
        is_from_me="SENT" in label_ids,
        unread="UNREAD" in label_ids,
        category=from_gmail_labels(label_ids) or classify(headers, sender=sender, subject=subject),
    )


def _walk(part: dict[str, Any], plain: list[str], html: list[str], attachments: list[str]) -> None:
    children = part.get("parts") or []
    if children:
        for child in children:
            _walk(child, plain, html, attachments)
        return
    filename = part.get("filename") or ""
    if filename:
        attachments.append(decode_text_header(filename))
        return
    data = (part.get("body") or {}).get("data")
    if not data:
        return
    mime = str(part.get("mimeType", "")).lower()
    if mime not in ("text/plain", "text/html"):
        return
    headers = {
        str(h.get("name", "")).lower(): str(h.get("value", "")) for h in part.get("headers") or []
    }
    text = _decode(data, headers.get("content-type", ""))
    (plain if mime == "text/plain" else html).append(text)


def _decode(data: str, content_type: str) -> str:
    raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    match = _CHARSET.search(content_type)
    charset = match.group(1) if match else "utf-8"
    try:
        return raw.decode(charset, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def _queue(*groups: Iterable[str], drop: Collection[str] = ()) -> list[str]:
    """The ids of all groups in order, each once, without those in `drop`."""
    return [i for i in dict.fromkeys(i for group in groups for i in group) if i not in drop]


def _with_pending(state: dict[str, Any], pending: list[str]) -> dict[str, Any]:
    """The state with this fetch queue ("pending" is left out when empty)."""
    updated = {key: value for key, value in state.items() if key != "pending"}
    if pending:
        updated["pending"] = list(pending)
    return updated


def _error_reason(response: httpx.Response) -> str:
    """The first reason code in a Google error body, or "". Never the human-readable message,
    which can quote request details."""
    try:
        error = response.json().get("error")
    except (ValueError, AttributeError):
        return ""
    if not isinstance(error, dict):
        return ""
    entries = [*_list_of(error.get("errors")), *_list_of(error.get("details"))]
    for entry in entries:
        reason = entry.get("reason") if isinstance(entry, dict) else None
        if isinstance(reason, str) and _REASON.fullmatch(reason):
            return reason
    return ""


def _list_of(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _rate_limited(response: httpx.Response) -> bool:
    try:
        errors = response.json().get("error", {}).get("errors", [])
    except (ValueError, AttributeError):
        return False
    return any(e.get("reason") in _RATE_REASONS for e in errors if isinstance(e, dict))


def _retry_after(response: httpx.Response, attempt: int) -> float:
    value = response.headers.get("retry-after", "")
    if value.isdigit():
        return min(float(value), 60.0)
    return float(min(2**attempt, 60))
