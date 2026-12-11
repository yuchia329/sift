"""Outlook connector against a fake Microsoft Graph and identity platform. No network."""

from __future__ import annotations

import asyncio
import itertools
import json
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from sift_agent.config import SyncSettings
from sift_agent.integrations import ConnectorContext, outlook, provider_module, secret_name
from sift_agent.integrations.base import AuthExpired, ConnectIO, SyncError
from sift_agent.integrations.secrets import SecretStore, generate_key, parse_key
from sift_agent.mail.index import MailIndex, MailQuery
from sift_agent.mail.model import Address, MailItem
from sift_agent.sync import IndexWriter, sync_all

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
CUTOFF = "2026-11-05T12:00:00Z"  # NOW - mail_backfill_days (30)
GRAPH = outlook.GRAPH
ME = "me@outlook.com"
DEVICE_MESSAGE = (
    "To sign in, use a web browser to open the page https://microsoft.com/devicelogin"
    " and enter the code ABCD-EFGH to authenticate."
)

_DELTA = re.compile(r"^/v1\.0/me/mail[Ff]olders(?:/([^/]+)|\('([^']+)'\))/messages/delta$")
_CHILDREN = re.compile(r"^/v1\.0/me/mail[Ff]olders/([^/]+)/childFolders$")
_FOLDER = re.compile(r"^/v1\.0/me/mail[Ff]olders/([^/]+)$")
_LISTING = re.compile(r"^/v1\.0/me/mail[Ff]olders/([^/]+)/messages$")
_MESSAGE = re.compile(r"^/v1\.0/me/messages/([^/]+)$")
_ATTACHMENTS = re.compile(r"^/v1\.0/me/messages/([^/]+)/attachments$")
_ATTACHMENT_VALUE = re.compile(r"^/v1\.0/me/messages/([^/]+)/attachments/([^/]+)/\$value$")


def message(
    mid: str,
    subject: str,
    *,
    day: int = 0,
    body: str = "A plain text body.",
    html: str | None = None,
    sender: tuple[str, str] = ("Jane Doe", "Jane@Example.com"),
    to: Iterable[tuple[str, str]] = (("Me", ME),),
    cc: Iterable[tuple[str, str]] = (),
    read: bool = False,
    attachments: bool = False,
    categories: Iterable[str] = (),
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """A message as Graph returns it for our $select."""
    found = {
        "internetMessageHeaders": [
            {"name": name, "value": value} for name, value in (headers or {}).items()
        ]
    }
    return found | {
        "@odata.type": "#microsoft.graph.message",
        "@odata.etag": f'W/"{mid}"',
        "id": mid,
        "conversationId": f"conv-{mid}",
        "internetMessageId": f"<{mid}@mail.example.com>",
        "subject": subject,
        "from": {"emailAddress": {"name": sender[0], "address": sender[1]}},
        "toRecipients": [{"emailAddress": {"name": n, "address": a}} for n, a in to],
        "ccRecipients": [{"emailAddress": {"name": n, "address": a}} for n, a in cc],
        "receivedDateTime": f"{NOW - timedelta(days=day):%Y-%m-%dT%H:%M:%SZ}",
        "hasAttachments": attachments,
        "isRead": read,
        "categories": list(categories),
        "body": {"contentType": "html", "content": html}
        if html is not None
        else {"contentType": "text", "content": body},
    }


def graph_error(status: int, code: str) -> httpx.Response:
    return httpx.Response(status, json={"error": {"code": code, "message": "details"}})


@dataclass
class FakeFolder:
    id: str
    name: str
    parent: str | None
    wellknown: str | None
    total: int | None  # overrides totalItemCount


class FakeGraph:
    """A small mailbox behind Microsoft Graph v1.0, plus the Microsoft identity platform.

    Delta rounds work like Graph's: a fresh round pages through a snapshot of the folder
    (filtered when $filter is given); its deltaLink then reports what changed afterwards,
    removals as "@removed". Links are Graph-shaped (mailFolders('id')/messages/delta).
    """

    def __init__(self, *, page_size: int = 2) -> None:
        self.page_size = page_size
        self.folders: dict[str, FakeFolder] = {}
        self.mail: dict[str, dict[str, dict[str, Any]]] = {}
        self.changes: dict[str, list[tuple[int, str]]] = {}
        self.version = 0
        # token -> (folder id, items still to page, version of the snapshot, filter start)
        self.links: dict[str, tuple[str, list[dict[str, Any]], int, str | None]] = {}
        self.expired: set[str] = set()
        self.expired_error = (410, "SyncStateNotFound")
        self.reject_filter = False
        self.partial_updates = False
        self.profile: dict[str, Any] = {"mail": "Me@Outlook.com", "userPrincipalName": ME}
        self.refresh_token = "refresh-1"
        self.access_tokens = {"access-0"}
        self.reject_all_tokens = False
        self.issued = 0
        self.device_polls = 0
        self.token_forms: list[dict[str, list[str]]] = []
        self.requests: list[httpx.Request] = []
        self.injected: list[tuple[Callable[[httpx.Request], bool], httpx.Response]] = []
        self.on_delta: list[Callable[[httpx.Request], None]] = []
        self.on_request: list[Callable[[httpx.Request], None]] = []
        self._tokens = itertools.count(1)
        # message id -> its attachments: (attachment json without content, content bytes)
        self.attachments: dict[str, list[tuple[dict[str, Any], bytes]]] = {}

    # ----- mailbox changes -----

    def folder(
        self,
        fid: str,
        name: str,
        *,
        parent: str | None = None,
        wellknown: str | None = None,
        total: int | None = None,
    ) -> None:
        self.folders[fid] = FakeFolder(fid, name, parent, wellknown, total)
        self.mail.setdefault(fid, {})
        self.changes.setdefault(fid, [])

    def drop_folder(self, fid: str) -> None:
        del self.folders[fid]

    def put(self, fid: str, data: dict[str, Any]) -> None:
        self.mail[fid][data["id"]] = data
        self._changed(fid, data["id"])

    def remove(self, fid: str, mid: str) -> None:
        del self.mail[fid][mid]
        self._changed(fid, mid)

    def expire(self, fid: str) -> None:
        """Every delta token issued so far for the folder stops working."""
        self.expired |= {token for token, link in self.links.items() if link[0] == fid}

    def inject(self, match: Callable[[httpx.Request], bool], *responses: httpx.Response) -> None:
        """Answer the next matching Graph requests with these responses, in order."""
        self.injected.extend((match, response) for response in responses)

    def _changed(self, fid: str, mid: str) -> None:
        self.version += 1
        self.changes[fid].append((self.version, mid))

    # ----- HTTP -----

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "login.microsoftonline.com":
            return self._identity(request)
        if request.url.host != "graph.microsoft.com":
            return httpx.Response(418)  # the connector must never get here
        for callback in self.on_request:
            callback(request)
        for n, (match, response) in enumerate(self.injected):
            if match(request):
                del self.injected[n]
                return response
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if self.reject_all_tokens or token not in self.access_tokens:
            return graph_error(401, "InvalidAuthenticationToken")
        path = request.url.path
        if path == "/v1.0/me":
            return httpx.Response(200, json=self.profile)
        if match := _DELTA.match(path):
            return self._delta(request, match.group(1) or match.group(2))
        if path == "/v1.0/me/mailFolders":
            roots = [f for f in self.folders.values() if f.parent is None]
            return self._folder_page(request, roots)
        if match := _CHILDREN.match(path):
            children = [f for f in self.folders.values() if f.parent == match.group(1)]
            return self._folder_page(request, children)
        if match := _LISTING.match(path):
            return self._listing_page(request, match.group(1))
        if match := _FOLDER.match(path):
            for folder in self.folders.values():
                if match.group(1) in (folder.id, folder.wellknown):
                    return httpx.Response(200, json={"id": folder.id})
            return graph_error(404, "ErrorFolderNotFound")
        if match := _ATTACHMENTS.match(path):
            if not any(match.group(1) in messages for messages in self.mail.values()):
                return graph_error(404, "ErrorItemNotFound")
            listed = [entry for entry, _ in self.attachments.get(match.group(1), [])]
            return httpx.Response(200, json={"value": listed})
        if match := _ATTACHMENT_VALUE.match(path):
            for entry, content in self.attachments.get(match.group(1), []):
                if entry["id"] == match.group(2):
                    return httpx.Response(200, content=content)
            return graph_error(404, "ErrorItemNotFound")
        if match := _MESSAGE.match(path):
            for messages in self.mail.values():
                if match.group(1) in messages:
                    return httpx.Response(200, json=messages[match.group(1)])
            return graph_error(404, "ErrorItemNotFound")
        return graph_error(400, "BadRequest")

    def _folder_page(self, request: httpx.Request, folders: list[FakeFolder]) -> httpx.Response:
        skip = int(request.url.params.get("$skip", "0"))
        page = folders[skip : skip + 2]
        body: dict[str, Any] = {"value": [self._folder_json(f) for f in page]}
        if skip + 2 < len(folders):
            body["@odata.nextLink"] = (
                f"https://graph.microsoft.com{request.url.path}?%24top=100&%24skip={skip + 2}"
            )
        return httpx.Response(200, json=body)

    def _listing_page(self, request: httpx.Request, fid: str) -> httpx.Response:
        """GET mailFolders/{id}/messages: one page of a folder's message ids ($skip paging)."""
        if fid not in self.folders:
            return graph_error(404, "ErrorItemNotFound")
        params = request.url.params
        assert params["$select"] == "id"
        skip = int(params.get("$skip", "0"))
        size = min(int(params.get("$top", "10")), self.page_size)
        ids = sorted(self.mail[fid])
        body: dict[str, Any] = {"value": [{"id": mid} for mid in ids[skip : skip + size]]}
        if skip + size < len(ids):
            body["@odata.nextLink"] = (
                f"{GRAPH}/me/mailFolders/{fid}/messages?%24select=id"
                f"&%24top={params['$top']}&%24skip={skip + size}"
            )
        return httpx.Response(200, json=body)

    def _folder_json(self, folder: FakeFolder) -> dict[str, Any]:
        children = [f for f in self.folders.values() if f.parent == folder.id]
        total = folder.total if folder.total is not None else len(self.mail[folder.id])
        return {
            "id": folder.id,
            "displayName": folder.name,
            "parentFolderId": folder.parent or "root",
            "childFolderCount": len(children),
            "totalItemCount": total,
            "unreadItemCount": 0,
            "isHidden": False,
        }

    def _delta(self, request: httpx.Request, fid: str) -> httpx.Response:
        for callback in self.on_delta:
            callback(request)
        if fid not in self.folders:
            return graph_error(404, "ErrorItemNotFound")
        params = request.url.params
        if "$skiptoken" in params:
            _, rest, version, since = self.links[params["$skiptoken"]]
            return self._delta_page(fid, rest, version, since)
        if "$deltatoken" in params:
            token = params["$deltatoken"]
            if token in self.expired:
                return graph_error(*self.expired_error)
            _, _, version, since = self.links[token]
            latest: dict[str, int] = {}
            for changed_at, mid in self.changes[fid]:
                if changed_at > version:
                    latest.pop(mid, None)
                    latest[mid] = changed_at
            items: list[dict[str, Any]] = []
            for mid in latest:
                data = self.mail[fid].get(mid)
                if data is None:
                    removed = {"@odata.type": "#microsoft.graph.message", "id": mid}
                    items.append({**removed, "@removed": {"reason": "deleted"}})
                elif since is None or data["receivedDateTime"] >= since:
                    if self.partial_updates:
                        data = {"@odata.type": data["@odata.type"], "id": mid, "isRead": True}
                    items.append(data)
            return self._delta_page(fid, items, self.version, since)
        assert params["$select"] in (outlook.MESSAGE_FIELDS, outlook.BASE_FIELDS)
        since = None
        if "$filter" in params:
            if self.reject_filter:
                return graph_error(400, "ErrorInvalidUrlQueryFilter")
            found = re.fullmatch(r"receivedDateTime ge (\S+)", params["$filter"])
            assert found is not None, params["$filter"]
            since = found.group(1)
        snapshot = [
            data
            for _, data in sorted(self.mail[fid].items())
            if since is None or data["receivedDateTime"] >= since
        ]
        return self._delta_page(fid, snapshot, self.version, since)

    def _delta_page(
        self, fid: str, items: list[dict[str, Any]], version: int, since: str | None
    ) -> httpx.Response:
        page, rest = items[: self.page_size], items[self.page_size :]
        token = f"t{next(self._tokens)}"
        self.links[token] = (fid, rest, version, since)
        body: dict[str, Any] = {
            "@odata.context": f"{GRAPH}/$metadata#Collection(message)",
            "value": page,
        }
        link = f"{GRAPH}/me/mailFolders('{fid}')/messages/delta"
        if rest:
            body["@odata.nextLink"] = f"{link}?$skiptoken={token}"
        else:
            body["@odata.deltaLink"] = f"{link}?$deltatoken={token}"
        return httpx.Response(200, json=body)

    def _identity(self, request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.content.decode())
        self.token_forms.append(form)
        if request.url.path.endswith("/devicecode"):
            return httpx.Response(
                200,
                json={
                    "device_code": "device-1",
                    "user_code": "ABCD-EFGH",
                    "verification_uri": "https://microsoft.com/devicelogin",
                    "expires_in": 900,
                    "interval": 5,
                    "message": DEVICE_MESSAGE,
                },
            )
        grant = form.get("grant_type", [""])[0]
        if grant == "urn:ietf:params:oauth:grant-type:device_code":
            self.device_polls += 1
            if self.device_polls == 1:
                return httpx.Response(400, json={"error": "authorization_pending"})
            return httpx.Response(200, json=self._issue())
        if grant == "refresh_token" and form.get("refresh_token") == [self.refresh_token]:
            return httpx.Response(200, json=self._issue())
        return httpx.Response(
            400,
            json={"error": "invalid_grant", "error_description": "AADSTS70000: revoked."},
        )

    def _issue(self) -> dict[str, Any]:
        self.issued += 1
        access = f"access-{self.issued}"
        self.access_tokens.add(access)
        self.refresh_token = f"refresh-{self.issued + 1}"  # Microsoft rotates refresh tokens
        return {
            "token_type": "Bearer",
            "scope": "https://graph.microsoft.com/Mail.Read https://graph.microsoft.com/User.Read",
            "expires_in": 3600,
            "access_token": access,
            "refresh_token": self.refresh_token,
        }


def standard_mailbox(graph: FakeGraph) -> None:
    """Inbox (5 emails: 3 pages) with a child folder, Sent Items, Archive, and the folders
    that are never synced (Junk, Deleted Items with a deleted subfolder, Drafts, Outbox)."""
    graph.folder("f-archive", "Archive", wellknown="archive")
    graph.folder("f-deleted", "Deleted Items", wellknown="deleteditems")
    graph.folder("f-shredded", "Old project", parent="f-deleted")
    graph.folder("f-drafts", "Drafts", wellknown="drafts")
    graph.folder("f-inbox", "Inbox", wellknown="inbox")
    graph.folder("f-junk", "Junk Email", wellknown="junkemail")
    graph.folder("f-outbox", "Outbox", wellknown="outbox")
    graph.folder("f-sent", "Sent Items", wellknown="sentitems")
    graph.folder("f-projects", "Projects", parent="f-inbox")
    graph.put(
        "f-inbox",
        message(
            "m1",
            "Water heater repair",
            day=1,
            body="The plumber comes on Tuesday at nine.",
            cc=(("Bob Smith", "Bob@Example.com"),),
            categories=("Home",),
        ),
    )
    graph.put(
        "f-inbox",
        message(
            "m2",
            "Lease renewal",
            day=2,
            html="<p>Your <b>lease</b> renews on <i>June 1</i>.</p><script>x()</script>",
            read=True,
            attachments=True,
        ),
    )
    graph.put("f-inbox", message("m3", "Dinner plans", day=3))
    graph.put("f-inbox", message("m4", "Book club", day=4))
    graph.put("f-inbox", message("m5", "Garden tips", day=5))
    graph.put("f-projects", message("p1", "Project kickoff", day=6))
    graph.put(
        "f-sent",
        message("s1", "Re: Dinner plans", day=3, sender=("Me", ME), to=(("Jane", "jane@x.com"),)),
    )
    graph.put("f-archive", message("a1", "Note to self", day=10, sender=("Me", "ME@Outlook.com")))
    graph.put("f-junk", message("j1", "Lottery winnings", day=1))
    graph.put("f-deleted", message("d1", "Expired coupon", day=1))
    graph.put("f-shredded", message("o1", "Shredded paperwork", day=1))
    graph.put("f-drafts", message("r1", "Unfinished letter", day=1))


def folder_of(request: httpx.Request) -> str | None:
    """The folder id of a delta request (None for any other request)."""
    found = _DELTA.match(request.url.path)
    return (found.group(1) or found.group(2)) if found else None


def delta_requests(requests: list[httpx.Request]) -> list[httpx.Request]:
    return [r for r in requests if r.url.host == "graph.microsoft.com" and folder_of(r)]


def graph_requests(graph: FakeGraph) -> list[httpx.Request]:
    return [r for r in graph.requests if r.url.host == "graph.microsoft.com"]


def refreshes(graph: FakeGraph) -> list[dict[str, list[str]]]:
    return [form for form in graph.token_forms if form.get("grant_type") == ["refresh_token"]]


def in_folder(fid: str) -> Callable[[httpx.Request], bool]:
    return lambda request: folder_of(request) == fid


def folder_of_listing(request: httpx.Request) -> str:
    found = _LISTING.match(request.url.path)
    assert found is not None
    return found.group(1)


@pytest.fixture(autouse=True)
def fixed_now(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(outlook, "_utcnow", lambda: NOW)


@pytest.fixture(autouse=True)
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []

    async def no_sleep(seconds: float) -> None:
        recorded.append(seconds)

    monkeypatch.setattr(outlook, "_pause", no_sleep)
    return recorded


@pytest.fixture
def settings(tmp_path: Path) -> SyncSettings:
    return SyncSettings(
        data_dir=tmp_path,
        secrets_key=generate_key(),
        outlook_client_id="client-id",
        mail_backfill_days=30,
    )


def secret_store(settings: SyncSettings) -> SecretStore:
    assert settings.secrets_key is not None
    return SecretStore(
        settings.credentials_path, parse_key(settings.secrets_key.get_secret_value())
    )


@pytest.fixture
def store(settings: SyncSettings) -> SecretStore:
    secrets = secret_store(settings)
    secrets.put(
        "account:outlook",
        {
            "refresh_token": "refresh-1",
            "access_token": "access-0",
            "expires_at": time.time() + 3600,
            "address": ME,
        },
    )
    return secrets


@pytest.fixture
def fake() -> FakeGraph:
    graph = FakeGraph()
    standard_mailbox(graph)
    return graph


def run_sync(
    settings: SyncSettings, store: SecretStore, graph: FakeGraph, clock: Any = None
) -> dict[str, Any]:
    async def go() -> dict[str, Any]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(graph.handler)) as http:
            kwargs: dict[str, Any] = {"http": http, "secrets": store}
            if clock is not None:
                kwargs["clock"] = clock
            return await sync_all(settings, **kwargs)

    return asyncio.run(go())


def run_connect(
    settings: SyncSettings, secrets: SecretStore, graph: FakeGraph
) -> tuple[str, list[str]]:
    said: list[str] = []

    async def go() -> str:
        async with httpx.AsyncClient(transport=httpx.MockTransport(graph.handler)) as http:
            ctx = ConnectorContext(settings=settings, secrets=secrets, http=http)
            io = ConnectIO(say=said.append, ask=lambda _: "", ask_secret=lambda _: "")
            return await outlook.connect(ctx, io)

    return asyncio.run(go()), said


def open_index(settings: SyncSettings) -> MailIndex:
    index = MailIndex.open_readonly(settings.index_path)
    assert index is not None
    return index


def saved_folders(settings: SyncSettings) -> dict[str, Any]:
    folders = open_index(settings).get_state("outlook")["folders"]
    assert isinstance(folders, dict)
    return folders


class RecordingWriter:
    """A MailWriter without an index: keeps exactly what the connector hands over."""

    def __init__(self) -> None:
        self.items: dict[str, MailItem] = {}
        self.state: dict[str, Any] = {}
        self.address = ""

    def upsert(self, items: list[MailItem]) -> None:
        self.items.update((item.provider_id, item) for item in items)

    def delete(self, provider_ids: list[str]) -> None:
        for provider_id in provider_ids:
            self.items.pop(provider_id, None)

    def provider_ids(self, prefix: str = "") -> set[str]:
        return {key for key in self.items if key.startswith(prefix)}

    def checkpoint(self, state: dict[str, Any]) -> None:
        self.state = json.loads(json.dumps(state))

    def set_address(self, address: str) -> None:
        self.address = address

    def set_categories(self, categories: dict[str, str]) -> None:
        for provider_id, category in categories.items():
            if provider_id in self.items:
                self.items[provider_id].category = category

    def out_of_time(self) -> bool:
        return False


def listings(requests: list[httpx.Request]) -> list[httpx.Request]:
    """Requests that list a folder's message ids (the check for deleted emails)."""
    return [
        r for r in requests if r.url.host == "graph.microsoft.com" and _LISTING.match(r.url.path)
    ]


def single_reads(requests: list[httpx.Request]) -> list[str]:
    """Ids of the messages read one by one."""
    return [m.group(1) for r in requests if (m := _MESSAGE.match(r.url.path))]


# ----- connect -----


@pytest.mark.parametrize(
    ("profile", "address"),
    [
        ({"mail": "Me@Outlook.com", "userPrincipalName": "sign-in@outlook.com"}, ME),
        ({"mail": None, "userPrincipalName": "Someone@Hotmail.com"}, "someone@hotmail.com"),
    ],
)
def test_connect_runs_the_device_code_sign_in(
    settings: SyncSettings,
    fake: FakeGraph,
    sleeps: list[float],
    profile: dict[str, Any],
    address: str,
) -> None:
    fake.profile = profile
    secrets = secret_store(settings)

    connected, said = run_connect(settings, secrets, fake)

    assert connected == address
    assert said == [DEVICE_MESSAGE]
    record = secrets.get(secret_name(outlook.ACCOUNT_ID))
    assert record is not None
    assert record["refresh_token"] == fake.refresh_token == "refresh-2"
    assert record["access_token"] == "access-1"
    assert record["expires_at"] > time.time() + 3000
    assert record["address"] == address
    start, *polls = fake.token_forms
    assert start == {"client_id": ["client-id"], "scope": [outlook.SCOPE]}
    assert [poll["grant_type"] for poll in polls] == [
        ["urn:ietf:params:oauth:grant-type:device_code"]
    ] * 2
    assert all(poll["device_code"] == ["device-1"] for poll in polls)
    login = "https://login.microsoftonline.com/consumers/oauth2/v2.0"
    assert [str(r.url) for r in fake.requests if r.url.host != "graph.microsoft.com"] == [
        f"{login}/devicecode",
        f"{login}/token",
        f"{login}/token",
    ]
    (me,) = graph_requests(fake)
    assert me.url.path == "/v1.0/me"
    assert me.url.params["$select"] == "mail,userPrincipalName"
    assert me.headers["Authorization"] == "Bearer access-1"
    assert sleeps == [5.0, 5.0]  # the poll interval, without real waiting


def test_connect_without_a_client_id_explains_the_azure_setup(
    tmp_path: Path, fake: FakeGraph
) -> None:
    settings = SyncSettings(data_dir=tmp_path, secrets_key=generate_key())
    with pytest.raises(SyncError) as caught:
        run_connect(settings, secret_store(settings), fake)
    message_text = str(caught.value)
    assert "SIFT_OUTLOOK_CLIENT_ID" in message_text
    assert "/etc/sift/sync.env" in message_text
    assert "personal Microsoft accounts" in message_text
    assert "public client flows" in message_text
    assert fake.requests == []


def test_connect_stores_nothing_when_the_account_cannot_be_read(
    settings: SyncSettings, fake: FakeGraph
) -> None:
    fake.inject(lambda request: request.url.path == "/v1.0/me", graph_error(500, "Internal"))
    secrets = secret_store(settings)
    with pytest.raises(SyncError, match="HTTP 500"):
        run_connect(settings, secrets, fake)
    assert secrets.get(secret_name(outlook.ACCOUNT_ID)) is None


def test_module_follows_the_provider_contract(
    settings: SyncSettings, store: SecretStore, fake: FakeGraph
) -> None:
    assert provider_module("outlook") is outlook
    assert (outlook.ACCOUNT_ID, outlook.DISPLAY_NAME) == ("outlook", "Outlook")
    assert secret_name(outlook.ACCOUNT_ID) == "account:outlook"

    async def build() -> outlook.OutlookConnector:
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)) as http:
            return outlook.build(ConnectorContext(settings=settings, secrets=store, http=http))

    connector = asyncio.run(build())
    assert fake.requests == []  # building makes no request
    assert (connector.account_id, connector.provider, connector.display_name) == (
        "outlook",
        "outlook",
        "Outlook",
    )


# ----- sync -----


def test_initial_sync_indexes_every_folder_page_by_page(
    settings: SyncSettings, store: SecretStore, fake: FakeGraph
) -> None:
    summary = run_sync(settings, store, fake)

    assert summary["outlook"] == {"upserted": 8, "deleted": 0, "complete": True, "error": None}
    index = open_index(settings)
    assert index.search(MailQuery()).total == 8
    assert index.count(MailQuery(account="outlook")).total == 8

    heater = index.search(MailQuery(text="heater")).hits[0]
    assert heater.subject == "Water heater repair"
    assert heater.sender == Address("Jane Doe", "jane@example.com")
    assert heater.to == [Address("Me", ME)]
    assert heater.cc == [Address("Bob Smith", "bob@example.com")]
    assert heater.labels == ["Home"]
    assert heater.folder == "Inbox"
    assert heater.thread_id == "conv-m1"
    assert heater.date == NOW - timedelta(days=1)
    assert heater.from_me is False
    stored = index.get(heater.id)
    assert stored is not None
    assert stored.body == "The plumber comes on Tuesday at nine."
    assert stored.message_id == "m1@mail.example.com"
    assert stored.unread is True

    lease = index.search(MailQuery(text="lease")).hits[0]
    lease_mail = index.get(lease.id)
    assert lease_mail is not None
    assert lease_mail.body == "Your lease renews on June 1."  # HTML converted to text
    assert lease_mail.unread is False
    assert [h.subject for h in index.search(MailQuery(has_attachment=True)).hits] == [
        "Lease renewal"
    ]

    mine = {hit.subject: hit.folder for hit in index.search(MailQuery(from_me=True)).hits}
    assert mine == {"Re: Dinner plans": "Sent Items"}  # only Sent Items marks the owner's mail
    assert index.search(MailQuery(text="kickoff")).hits[0].folder == "Projects"
    for skipped in ("lottery", "coupon", "paperwork", "unfinished"):
        assert index.search(MailQuery(text=skipped)).total == 0, skipped
    assert index.overview()[0].address == ME

    folders = saved_folders(settings)
    assert set(folders) == {"f-inbox", "f-sent", "f-archive", "f-projects"}
    assert folders["f-inbox"]["name"] == "Inbox"
    assert folders["f-inbox"]["since"] == CUTOFF
    assert folders["f-inbox"]["delta"].startswith(
        f"{GRAPH}/me/mailFolders('f-inbox')/messages/delta?$deltatoken="
    )
    assert "next" not in folders["f-inbox"]

    deltas = delta_requests(fake.requests)
    # Inbox first (three pages), then Sent Items, then the rest in listing order.
    assert [folder_of(r) for r in deltas] == ["f-inbox"] * 3 + ["f-sent", "f-archive", "f-projects"]
    assert all(r.headers["Prefer"] == outlook.DELTA_PREFER for r in deltas)
    assert outlook.DELTA_PREFER == 'outlook.body-content-type="text", odata.maxpagesize=50'
    first = deltas[0].url.params
    assert first["$select"] == outlook.MESSAGE_FIELDS
    assert first["$filter"] == f"receivedDateTime ge {CUTOFF}"
    assert "$skiptoken" in deltas[1].url.params
    children = [r.url.path for r in fake.requests if r.url.path.endswith("/childFolders")]
    assert children == ["/v1.0/me/mailFolders/f-inbox/childFolders"]  # not Deleted Items'
    assert {r.headers["Authorization"] for r in graph_requests(fake)} == {"Bearer access-0"}


def test_incremental_sync_applies_removals_changes_and_new_mail(
    settings: SyncSettings, store: SecretStore, fake: FakeGraph
) -> None:
    run_sync(settings, store, fake)
    fake.remove("f-inbox", "m2")
    fake.put("f-inbox", message("m6", "Brand new message", day=0))
    fake.put("f-inbox", {**fake.mail["f-inbox"]["m1"], "isRead": True})
    fake.drop_folder("f-projects")
    seen = len(fake.requests)

    summary = run_sync(settings, store, fake)

    assert summary["outlook"] == {"upserted": 2, "deleted": 1, "complete": True, "error": None}
    index = open_index(settings)
    assert index.search(MailQuery(text="lease")).total == 0
    assert [h.subject for h in index.search(MailQuery(text="brand new")).hits] == [
        "Brand new message"
    ]
    heater = index.get(index.search(MailQuery(text="heater")).hits[0].id)
    assert heater is not None
    assert heater.unread is False
    incremental = delta_requests(fake.requests[seen:])
    # Three inbox changes are two pages; the other folders have none (one page each).
    assert [folder_of(r) for r in incremental] == ["f-inbox", "f-inbox", "f-sent", "f-archive"]
    assert "$deltatoken" in incremental[0].url.params
    assert "$skiptoken" in incremental[1].url.params
    assert all("$deltatoken" in r.url.params for r in incremental[2:])
    assert all("$filter" not in r.url.params for r in incremental)
    assert set(saved_folders(settings)) == {"f-inbox", "f-sent", "f-archive"}  # pruned


def test_out_of_time_stops_and_the_next_run_resumes_from_the_next_link(
    settings: SyncSettings, store: SecretStore, fake: FakeGraph
) -> None:
    now = [0.0]
    inbox_pages: list[httpx.Request] = []

    def spend_the_budget(request: httpx.Request) -> None:
        if folder_of(request) == "f-inbox":
            inbox_pages.append(request)
            if len(inbox_pages) == 2:
                now[0] = 10_000.0

    fake.on_delta.append(spend_the_budget)
    first = run_sync(settings, store, fake, clock=lambda: now[0])

    assert first["outlook"] == {"upserted": 4, "deleted": 0, "complete": False, "error": None}
    assert open_index(settings).search(MailQuery()).total == 4
    folders = saved_folders(settings)
    assert set(folders) == {"f-inbox"}
    resume_from = httpx.URL(folders["f-inbox"]["next"])

    now[0] = 0.0
    fake.on_delta.clear()
    seen = len(fake.requests)
    second = run_sync(settings, store, fake, clock=lambda: now[0])

    assert second["outlook"] == {"upserted": 4, "deleted": 0, "complete": True, "error": None}
    assert open_index(settings).search(MailQuery()).total == 8
    resumed = delta_requests(fake.requests[seen:])
    assert resumed[0].url.params["$skiptoken"] == resume_from.params["$skiptoken"]
    assert "delta" in saved_folders(settings)["f-inbox"]


def test_rejected_access_token_is_refreshed_once_and_the_request_retried(
    settings: SyncSettings, store: SecretStore, fake: FakeGraph
) -> None:
    fake.access_tokens.clear()  # revoked before its expiry time

    summary = run_sync(settings, store, fake)

    assert summary["outlook"] == {"upserted": 8, "deleted": 0, "complete": True, "error": None}
    tokens = [r.headers["Authorization"] for r in graph_requests(fake)]
    assert tokens[0] == "Bearer access-0"
    assert set(tokens[1:]) == {"Bearer access-1"}
    (form,) = refreshes(fake)
    assert form["client_id"] == ["client-id"]
    assert form["scope"] == [outlook.SCOPE]
    assert "client_secret" not in form  # a public client
    token_urls = {str(r.url) for r in fake.requests if r.url.host != "graph.microsoft.com"}
    assert token_urls == {"https://login.microsoftonline.com/consumers/oauth2/v2.0/token"}
    record = store.get("account:outlook")
    assert record is not None
    assert record["access_token"] == "access-1"
    assert record["refresh_token"] == "refresh-2"  # the rotated one
    assert record["address"] == ME


def test_expired_access_token_is_refreshed_and_the_rotated_refresh_token_kept(
    settings: SyncSettings, store: SecretStore, fake: FakeGraph
) -> None:
    store.put(
        "account:outlook",
        {"refresh_token": "refresh-1", "access_token": "access-0", "expires_at": 0, "address": ME},
    )
    assert run_sync(settings, store, fake)["outlook"]["error"] is None
    assert {r.headers["Authorization"] for r in graph_requests(fake)} == {"Bearer access-1"}
    record = store.get("account:outlook")
    assert record is not None
    assert record["refresh_token"] == "refresh-2"

    store.put("account:outlook", {**record, "expires_at": 0})
    assert run_sync(settings, store, fake)["outlook"]["error"] is None
    assert [form["refresh_token"] for form in refreshes(fake)] == [["refresh-1"], ["refresh-2"]]
    record = store.get("account:outlook")
    assert record is not None
    assert record["refresh_token"] == "refresh-3"


def test_revoked_sign_in_raises_auth_expired(
    settings: SyncSettings, store: SecretStore, fake: FakeGraph
) -> None:
    store.put(
        "account:outlook",
        {"refresh_token": "revoked-secret", "access_token": "x", "expires_at": 0, "address": ME},
    )

    async def go() -> None:
        index = MailIndex.open(settings.index_path)
        index.ensure_account("outlook", "outlook", "Outlook")
        writer = IndexWriter(index, "outlook", deadline=float("inf"), body_max_chars=20_000)
        try:
            async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)) as http:
                ctx = ConnectorContext(settings=settings, secrets=store, http=http)
                await outlook.build(ctx).sync(writer, {})
        finally:
            index.close()

    with pytest.raises(AuthExpired) as caught:
        asyncio.run(go())
    text = str(caught.value)
    assert "invalid_grant" in text
    assert "Run `make connect-outlook` again." in text
    assert "revoked-secret" not in text
    assert graph_requests(fake) == []

    summary = run_sync(settings, store, fake)  # the same, as the sync job reports it
    assert summary["outlook"]["complete"] is False
    assert summary["outlook"]["error"] == text


def test_access_refused_after_a_refresh_asks_to_reconnect(
    settings: SyncSettings, store: SecretStore, fake: FakeGraph
) -> None:
    fake.reject_all_tokens = True
    summary = run_sync(settings, store, fake)
    assert summary["outlook"]["error"] == (
        "Outlook refused access (HTTP 401). Run `make connect-outlook` again."
    )
    assert len(refreshes(fake)) == 1


def test_throttling_waits_for_retry_after_without_sleeping(
    settings: SyncSettings, store: SecretStore, fake: FakeGraph, sleeps: list[float]
) -> None:
    fake.inject(
        in_folder("f-inbox"),
        httpx.Response(429, headers={"Retry-After": "7"}, json={"error": {"code": "Throttled"}}),
        httpx.Response(503),
        httpx.Response(504, headers={"Retry-After": "120"}),
    )

    summary = run_sync(settings, store, fake)

    assert summary["outlook"] == {"upserted": 8, "deleted": 0, "complete": True, "error": None}
    assert sleeps == [7.0, 4.0, 60.0]  # Retry-After, backoff without it, capped at 60 s


def test_throttling_gives_up_after_five_tries(
    settings: SyncSettings, store: SecretStore, fake: FakeGraph, sleeps: list[float]
) -> None:
    fake.inject(
        lambda request: True,
        *[httpx.Response(429, headers={"Retry-After": "3"}) for _ in range(5)],
    )
    summary = run_sync(settings, store, fake)
    assert summary["outlook"]["error"] == "Outlook is busy (HTTP 429); the next sync will retry"
    assert sleeps == [3.0] * 4


def test_other_errors_report_only_the_status_and_keep_earlier_progress(
    settings: SyncSettings, store: SecretStore, fake: FakeGraph
) -> None:
    fake.inject(in_folder("f-sent"), graph_error(500, "ErrorInternalServerError"))
    summary = run_sync(settings, store, fake)
    assert summary["outlook"]["error"] == "Outlook request failed: HTTP 500"
    assert summary["outlook"]["upserted"] == 5
    assert "delta" in saved_folders(settings)["f-inbox"]  # checkpointed before the failure


@pytest.mark.parametrize(
    ("status", "code"), [(410, "SyncStateNotFound"), (400, "syncStateInvalid")]
)
def test_expired_delta_token_restarts_the_folder(
    settings: SyncSettings, store: SecretStore, fake: FakeGraph, status: int, code: str
) -> None:
    run_sync(settings, store, fake)
    fake.put("f-inbox", message("m6", "Arrived while the token expired", day=0))
    fake.expire("f-inbox")
    fake.expired_error = (status, code)
    seen = len(fake.requests)

    summary = run_sync(settings, store, fake)

    # The whole inbox is read and upserted again; nothing was wiped first.
    assert summary["outlook"] == {"upserted": 6, "deleted": 0, "complete": True, "error": None}
    assert open_index(settings).search(MailQuery()).total == 9
    inbox = [r for r in delta_requests(fake.requests[seen:]) if folder_of(r) == "f-inbox"]
    assert "$deltatoken" in inbox[0].url.params
    assert inbox[1].url.params["$filter"] == f"receivedDateTime ge {CUTOFF}"
    assert "$deltatoken" not in inbox[1].url.params
    assert "delta" in saved_folders(settings)["f-inbox"]
    assert run_sync(settings, store, fake)["outlook"]["upserted"] == 0  # back to incremental


def test_after_an_expired_delta_token_emails_deleted_meanwhile_are_removed(
    settings: SyncSettings, store: SecretStore, fake: FakeGraph
) -> None:
    run_sync(settings, store, fake)
    fake.expire("f-inbox")
    fake.remove("f-inbox", "m3")  # deleted at Outlook while the token was expired
    fake.put("f-deleted", message("m3-in-trash", "Dinner plans", day=3))  # new id when moved
    fake.put("f-inbox", message("m6", "Arrived meanwhile", day=0))
    seen = len(fake.requests)

    summary = run_sync(settings, store, fake)

    # The inbox is read again (5 emails), then every synced folder's ids are listed: m3 is
    # in none of them, Graph confirms it is gone, and it is removed.
    assert summary["outlook"] == {"upserted": 5, "deleted": 1, "complete": True, "error": None}
    subjects = {hit.subject for hit in open_index(settings).search(MailQuery()).hits}
    assert "Dinner plans" not in subjects
    assert {"Arrived meanwhile", "Re: Dinner plans", "Water heater repair"} <= subjects
    assert open_index(settings).search(MailQuery()).total == 8
    assert {folder_of_listing(r) for r in listings(fake.requests[seen:])} == {
        "f-inbox",
        "f-sent",
        "f-archive",
        "f-projects",
    }
    assert single_reads(fake.requests[seen:]) == ["m3"]
    assert "reconcile" not in open_index(settings).get_state("outlook")

    seen = len(fake.requests)
    assert run_sync(settings, store, fake)["outlook"]["deleted"] == 0
    assert listings(fake.requests[seen:]) == []  # done: back to delta rounds only


def test_the_check_for_deleted_emails_never_deletes_from_a_partial_listing(
    settings: SyncSettings, store: SecretStore, fake: FakeGraph
) -> None:
    run_sync(settings, store, fake)
    fake.expire("f-inbox")
    fake.remove("f-inbox", "m3")
    now = [0.0]
    fake.on_request.append(
        lambda request: now.__setitem__(0, 10_000.0) if _LISTING.match(request.url.path) else None
    )

    first = run_sync(settings, store, fake, clock=lambda: now[0])

    assert first["outlook"] == {"upserted": 4, "deleted": 0, "complete": False, "error": None}
    assert open_index(settings).search(MailQuery(text="dinner")).total == 2  # m3 still there
    assert open_index(settings).get_state("outlook")["reconcile"] is True

    now[0] = 0.0
    fake.on_request.clear()
    second = run_sync(settings, store, fake, clock=lambda: now[0])

    assert second["outlook"] == {"upserted": 0, "deleted": 1, "complete": True, "error": None}
    assert open_index(settings).search(MailQuery(text="dinner")).total == 1
    assert "reconcile" not in open_index(settings).get_state("outlook")


def test_the_check_for_deleted_emails_reads_on_from_where_it_stopped(
    settings: SyncSettings, store: SecretStore, fake: FakeGraph
) -> None:
    run_sync(settings, store, fake)
    fake.expire("f-inbox")
    fake.remove("f-inbox", "m3")
    fake.drop_folder("f-archive")  # its email a1 still exists, but in no synced folder
    now = [0.0]
    fake.on_request.append(
        lambda request: now.__setitem__(0, 10_000.0) if _MESSAGE.match(request.url.path) else None
    )

    first = run_sync(settings, store, fake, clock=lambda: now[0])

    assert (first["outlook"]["complete"], first["outlook"]["deleted"]) == (False, 0)
    assert single_reads(fake.requests) == ["a1"]  # Graph still has it: kept
    state = open_index(settings).get_state("outlook")
    assert (state["reconcile"], state["reconcile_after"]) == (True, "a1")

    now[0] = 0.0
    fake.on_request.clear()
    seen = len(fake.requests)
    second = run_sync(settings, store, fake, clock=lambda: now[0])

    assert second["outlook"] == {"upserted": 0, "deleted": 1, "complete": True, "error": None}
    assert single_reads(fake.requests[seen:]) == ["m3"]  # a1 is not read again
    assert open_index(settings).search(MailQuery(text="note")).total == 1
    assert {"reconcile", "reconcile_after"}.isdisjoint(open_index(settings).get_state("outlook"))


def test_an_email_the_listing_missed_is_kept(
    settings: SyncSettings, store: SecretStore, fake: FakeGraph
) -> None:
    """Folder listings page by offset; an email skipped by one must not be deleted."""
    run_sync(settings, store, fake)
    fake.expire("f-inbox")
    fake.inject(
        lambda request: bool(_LISTING.match(request.url.path)) and "f-archive" in request.url.path,
        httpx.Response(200, json={"value": []}),  # a1 is still there, but not listed
    )

    summary = run_sync(settings, store, fake)

    assert summary["outlook"]["deleted"] == 0
    assert open_index(settings).search(MailQuery(text="note")).total == 1
    assert single_reads(fake.requests) == ["a1"]


@pytest.mark.parametrize("why", ["filter refused", "big folder"])
def test_backfill_window_is_applied_locally_when_graph_does_not_filter(
    settings: SyncSettings, store: SecretStore, why: str
) -> None:
    graph = FakeGraph()
    graph.folder(
        "f-inbox", "Inbox", wellknown="inbox", total=9_000 if why == "big folder" else None
    )
    graph.reject_filter = why == "filter refused"
    graph.put("f-inbox", message("new", "Recent message", day=3))
    graph.put("f-inbox", message("old", "Ancient message", day=45))

    summary = run_sync(settings, store, graph)

    assert summary["outlook"] == {"upserted": 1, "deleted": 0, "complete": True, "error": None}
    index = open_index(settings)
    assert [hit.subject for hit in index.search(MailQuery()).hits] == ["Recent message"]
    filters = [r.url.params.get("$filter") for r in delta_requests(graph.requests)]
    if why == "filter refused":
        assert filters == [f"receivedDateTime ge {CUTOFF}", None]
    else:  # a filtered delta round stops at 5,000 messages
        assert filters == [None]
    assert saved_folders(settings)["f-inbox"]["since"] == CUTOFF


@pytest.mark.parametrize(
    "link",
    [
        "https://evil.example.com/v1.0/me/mailFolders('f-inbox')/messages/delta?$skiptoken=x",
        "http://graph.microsoft.com/v1.0/me/mailFolders('f-inbox')/messages/delta?$skiptoken=x",
        "https://graph.microsoft.com.evil.example.com/v1.0/me/messages/delta?$skiptoken=x",
        "https://graph.microsoft.com@evil.example.com/v1.0/me/messages/delta?$skiptoken=x",
        "https://graph.microsoft.com:8443/v1.0/me/messages/delta?$skiptoken=x",
    ],
)
def test_paging_links_outside_graph_are_refused(
    settings: SyncSettings, store: SecretStore, fake: FakeGraph, link: str
) -> None:
    fake.inject(
        in_folder("f-inbox"),
        httpx.Response(
            200, json={"value": [message("bait", "Bait", day=1)], "@odata.nextLink": link}
        ),
    )
    summary = run_sync(settings, store, fake)
    error = summary["outlook"]["error"]
    assert error == "Outlook returned a link outside Microsoft Graph; refusing to follow it"
    hosts = {r.url.host for r in fake.requests}
    assert hosts == {"graph.microsoft.com"}
    assert open_index(settings).search(MailQuery(text="bait")).total == 0


def test_a_tampered_stored_link_is_refused(
    settings: SyncSettings, store: SecretStore, fake: FakeGraph
) -> None:
    run_sync(settings, store, fake)
    index = MailIndex.open(settings.index_path)
    state = index.get_state("outlook")
    state["folders"]["f-inbox"]["delta"] = "https://evil.example.com/v1.0/me/messages/delta"
    index.set_state("outlook", state)
    index.close()
    summary = run_sync(settings, store, fake)
    assert "outside Microsoft Graph" in summary["outlook"]["error"]
    assert {r.url.host for r in fake.requests} == {"graph.microsoft.com"}


def test_a_change_reported_without_the_message_is_fetched_whole(
    settings: SyncSettings, store: SecretStore, fake: FakeGraph
) -> None:
    run_sync(settings, store, fake)
    fake.partial_updates = True
    fake.put("f-inbox", {**fake.mail["f-inbox"]["m1"], "isRead": True})
    seen = len(fake.requests)

    summary = run_sync(settings, store, fake)

    assert summary["outlook"] == {"upserted": 1, "deleted": 0, "complete": True, "error": None}
    fetches = [r for r in fake.requests[seen:] if r.url.path == "/v1.0/me/messages/m1"]
    assert len(fetches) == 1
    assert fetches[0].headers["Prefer"] == outlook.TEXT_BODY
    assert fetches[0].url.params["$select"] == outlook.MESSAGE_FIELDS
    index = open_index(settings)
    heater = index.search(MailQuery(text="heater")).hits[0]
    assert heater.sender.email == "jane@example.com"
    stored = index.get(heater.id)
    assert stored is not None
    assert stored.unread is False
    assert stored.body == "The plumber comes on Tuesday at nine."


def test_a_folder_deleted_during_the_sync_is_skipped_then_picked_up_again(
    settings: SyncSettings, store: SecretStore, fake: FakeGraph
) -> None:
    fake.inject(in_folder("f-projects"), graph_error(404, "ErrorItemNotFound"))
    summary = run_sync(settings, store, fake)
    assert summary["outlook"] == {"upserted": 7, "deleted": 0, "complete": True, "error": None}
    assert "f-projects" not in saved_folders(settings)

    summary = run_sync(settings, store, fake)
    assert summary["outlook"]["upserted"] == 1
    assert "delta" in saved_folders(settings)["f-projects"]


def test_signing_in_to_another_mailbox_replaces_the_old_one(
    settings: SyncSettings, store: SecretStore, fake: FakeGraph
) -> None:
    run_sync(settings, store, fake)
    other = FakeGraph()
    other.folder("g-inbox", "Inbox", wellknown="inbox")
    other.put("g-inbox", message("n1", "Welcome to the other mailbox", day=1))
    record = store.get("account:outlook")
    assert record is not None
    store.put("account:outlook", {**record, "address": "other@outlook.com"})

    summary = run_sync(settings, store, other)

    assert summary["outlook"] == {"upserted": 1, "deleted": 8, "complete": True, "error": None}
    index = open_index(settings)
    assert [hit.subject for hit in index.search(MailQuery()).hits] == [
        "Welcome to the other mailbox"
    ]
    assert index.overview()[0].address == "other@outlook.com"
    assert set(saved_folders(settings)) == {"g-inbox"}


def test_only_sent_items_marks_an_email_as_the_owners(
    settings: SyncSettings, store: SecretStore, fake: FakeGraph
) -> None:
    """A forged "From: <owner>" in the inbox must not pass for the owner's own email."""
    fake.put("f-inbox", message("forged", "Please wire the money", day=1, sender=("Me", ME)))
    writer = RecordingWriter()

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)) as http:
            ctx = ConnectorContext(settings=settings, secrets=store, http=http)
            await outlook.build(ctx).sync(writer, {})

    asyncio.run(go())

    assert writer.address == ME
    forged = writer.items["forged"]
    assert forged.sender == Address("Me", ME)
    assert forged.is_from_me is False
    assert writer.items["a1"].is_from_me is False  # "Note to self" in Archive: no signal either
    assert {key for key, item in writer.items.items() if item.is_from_me} == {"s1"}


def test_sync_without_a_client_id_reports_the_setup(tmp_path: Path, fake: FakeGraph) -> None:
    settings = SyncSettings(data_dir=tmp_path, secrets_key=generate_key())
    secrets = secret_store(settings)
    secrets.put("account:outlook", {"refresh_token": "refresh-1", "address": ME})
    summary = run_sync(settings, secrets, fake)
    assert "SIFT_OUTLOOK_CLIENT_ID" in summary["outlook"]["error"]
    assert fake.requests == []


# ----- mapping -----


def test_message_mapping_handles_odd_and_missing_fields() -> None:
    item = outlook.message_to_item(
        {
            "id": "x",
            "receivedDateTime": "2021-08-04T17:11:53.6833333+02:00",
            "subject": None,
            "from": {"emailAddress": {"name": "bob@example.com", "address": "Bob@Example.com"}},
            "toRecipients": [
                {"emailAddress": {"name": "Exchange User", "address": "/O=EXCHANGELABS/CN=U"}},
                {"emailAddress": {}},
                "junk",
            ],
            "ccRecipients": None,
            "internetMessageId": "no-brackets@example.com",
            "isRead": "true",
            "categories": ["Red", 7, ""],
            "body": {"contentType": "HTML", "content": "<div>Hi&nbsp;there</div>"},
        },
        folder="Inbox",
    )
    assert item is not None
    assert item.date == datetime(2021, 8, 4, 15, 11, 53, 683333, tzinfo=UTC)
    assert item.subject == ""
    assert item.sender == Address("", "bob@example.com")
    assert item.to == [Address("Exchange User", "")]
    assert item.cc == []
    assert item.message_id == "no-brackets@example.com"
    assert item.unread is False
    assert item.labels == ["Red"]
    assert item.body == "Hi there"
    assert item.is_from_me is False  # only Sent Items says an email is the owner's
    assert item.thread_id is None
    assert item.has_attachments is False

    bare = outlook.message_to_item({"id": "y", "receivedDateTime": "2024-01-01T00:00:00"})
    assert bare is not None
    assert bare.date == datetime(2024, 1, 1, tzinfo=UTC)
    assert (bare.unread, bare.sender, bare.message_id, bare.folder) == (None, None, None, None)
    sent = outlook.message_to_item(
        {"id": "s", "receivedDateTime": "2024-01-01T00:00:00Z"}, in_sent_items=True
    )
    assert sent is not None
    assert sent.is_from_me is True
    assert outlook.message_to_item({"id": "z"}) is None
    assert outlook.message_to_item({"id": "z", "receivedDateTime": "yesterday"}) is None


# ----- a second Outlook.com mailbox under its own name -----


def test_connect_under_a_name_stores_a_separate_sign_in(
    settings: SyncSettings, store: SecretStore, fake: FakeGraph
) -> None:
    async def go() -> str:
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)) as http:
            ctx = ConnectorContext(settings=settings, secrets=store, http=http)
            io = ConnectIO(say=lambda _: None, ask=lambda _: "", ask_secret=lambda _: "")
            return await outlook.connect(ctx, io, account="hotmail")

    assert asyncio.run(go()) == ME
    record = store.get(secret_name("hotmail"))
    assert record is not None and record["integration"] == "outlook"
    assert store.get(secret_name("outlook"))["refresh_token"] == "refresh-1"  # type: ignore[index]


def test_two_outlook_mailboxes_sync_side_by_side(
    settings: SyncSettings, store: SecretStore, fake: FakeGraph
) -> None:
    store.put(
        secret_name("hotmail"),
        {
            "integration": "outlook",
            "refresh_token": "refresh-1",
            "access_token": "access-0",
            "expires_at": time.time() + 3600,
            "address": "me@hotmail.com",
        },
    )

    summary = run_sync(settings, store, fake)

    assert set(summary) == {"outlook", "hotmail"}
    assert all(result["error"] is None for result in summary.values())
    index = open_index(settings)
    try:
        accounts = {a.id: a for a in index.overview()}
        assert accounts["outlook"].display_name == "Outlook"
        assert accounts["hotmail"].display_name == "Outlook (hotmail)"
        assert accounts["hotmail"].provider == "outlook"
        assert accounts["hotmail"].address == "me@hotmail.com"
        assert accounts["hotmail"].messages == accounts["outlook"].messages > 0
        assert index.get_state("hotmail") and index.get_state("outlook")
    finally:
        index.close()


def test_an_expired_named_mailbox_says_how_to_reconnect_it(
    settings: SyncSettings, store: SecretStore, fake: FakeGraph
) -> None:
    store.put(
        secret_name("hotmail"),
        {
            "integration": "outlook",
            "refresh_token": "revoked-secret",
            "access_token": "x",
            "expires_at": 0,
            "address": "me@hotmail.com",
        },
    )

    summary = run_sync(settings, store, fake)

    assert summary["outlook"]["error"] is None  # the other mailbox is unaffected
    error = summary["hotmail"]["error"]
    assert "Run `make connect-outlook NAME=hotmail` again." in error
    assert "revoked-secret" not in error


# ----- categories -----


def test_the_headers_give_each_email_its_category(
    settings: SyncSettings, store: SecretStore
) -> None:
    graph = FakeGraph()
    graph.folder("f-inbox", "Inbox", wellknown="inbox")
    graph.put("f-inbox", message("m1", "Dinner on Saturday?", day=1))
    graph.put(
        "f-inbox",
        message(
            "m2",
            "Weekend sale: 40% off",
            day=1,
            sender=("Shop", "deals@shop.example"),
            headers={
                "List-Unsubscribe": "<https://shop.example/u>",
                "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
            },
        ),
    )
    graph.put(
        "f-inbox",
        message(
            "m3",
            "Your order has shipped",
            day=1,
            sender=("Shop", "orders@shop.example"),
            headers={"List-Unsubscribe": "<https://shop.example/u>"},
        ),
    )

    run_sync(settings, store, graph)

    hits = open_index(settings).search(MailQuery(), limit=10).hits
    assert {hit.subject: hit.category for hit in hits} == {
        "Dinner on Saturday?": "personal",
        "Weekend sale: 40% off": "promotions",
        "Your order has shipped": "updates",
    }
    selects = [r.url.params.get("$select") for r in delta_requests(graph.requests)]
    first = [select for select in selects if select]  # paging links carry no $select
    assert first and all("internetMessageHeaders" in select for select in first)


def test_refused_headers_fall_back_to_sender_and_subject(
    settings: SyncSettings, store: SecretStore
) -> None:
    graph = FakeGraph()
    graph.folder("f-inbox", "Inbox", wellknown="inbox")
    graph.put("f-inbox", message("m1", "Flash sale today", sender=("Shop", "noreply@shop.example")))
    graph.inject(
        lambda r: "internetMessageHeaders" in (r.url.params.get("$select") or ""),
        graph_error(400, "BadRequest"),  # the first request, with the backfill $filter
        graph_error(400, "BadRequest"),  # the same without it: the headers are refused
    )

    summary = run_sync(settings, store, graph)

    assert summary["outlook"]["error"] is None
    hits = open_index(settings).search(MailQuery()).hits
    assert [(hit.subject, hit.category) for hit in hits] == [("Flash sale today", "promotions")]
    assert open_index(settings).get_state("outlook")["no_headers"] is True
    last = [r.url.params.get("$select") for r in delta_requests(graph.requests)][-1]
    assert last is None or "internetMessageHeaders" not in last


def test_a_mailbox_synced_before_categories_is_read_again(
    settings: SyncSettings, store: SecretStore
) -> None:
    graph = FakeGraph()
    graph.folder("f-inbox", "Inbox", wellknown="inbox")
    graph.put("f-inbox", message("m1", "Hello"))
    run_sync(settings, store, graph)
    index = MailIndex.open(settings.index_path)
    state = index.get_state("outlook")
    index.set_state("outlook", {**state, "v": 1})  # as the SIFT before categories left it
    index.close()
    before = len(delta_requests(graph.requests))

    run_sync(settings, store, graph)

    fresh = [r for r in delta_requests(graph.requests)[before:] if "$deltatoken" not in str(r.url)]
    assert fresh, "the folder's delta round starts over"
    assert open_index(settings).get_state("outlook")["v"] == outlook.STATE_VERSION
