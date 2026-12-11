"""Gmail connector against a fake Gmail API (httpx.MockTransport). No network."""

from __future__ import annotations

import asyncio
import base64
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from sift_agent.config import SyncSettings
from sift_agent.integrations import ConnectorContext, gmail
from sift_agent.integrations.base import AuthExpired, ConnectIO, SyncError, SyncReport
from sift_agent.integrations.secrets import SecretStore, generate_key, parse_key
from sift_agent.mail.index import MailIndex, MailQuery
from sift_agent.sync import IndexWriter, sync_all

T0 = int(datetime(2025, 3, 1, tzinfo=UTC).timestamp() * 1000)


def b64(text: str | bytes) -> str:
    raw = text.encode() if isinstance(text, str) else text
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def message(
    mid: str,
    subject: str,
    *,
    body: str = "Plain text body that is long enough to be used as is.",
    html: str | None = None,
    sender: str = "Jane Doe <jane@example.com>",
    labels: tuple[str, ...] = ("INBOX",),
    day: int = 0,
    attachments: tuple[str, ...] = (),
    charset: str = "utf-8",
) -> dict[str, Any]:
    headers = [
        {"name": "From", "value": sender},
        {"name": "To", "value": "Me <me@gmail.com>"},
        {"name": "Subject", "value": subject},
        {"name": "Message-ID", "value": f"<{mid}@mail.example.com>"},
    ]
    text_part = {
        "mimeType": "text/plain",
        "headers": [{"name": "Content-Type", "value": f'text/plain; charset="{charset}"'}],
        "body": {"data": b64(body.encode(charset))},
    }
    parts: list[dict[str, Any]] = [text_part]
    if html is not None:
        text_part["body"] = {"data": b64("View online")}
        parts.append(
            {
                "mimeType": "text/html",
                "headers": [{"name": "Content-Type", "value": "text/html; charset=utf-8"}],
                "body": {"data": b64(html)},
            }
        )
    for name in attachments:
        parts.append(
            {"mimeType": "application/pdf", "filename": name, "body": {"attachmentId": "a1"}}
        )
    return {
        "id": mid,
        "threadId": f"thread-{mid}",
        "labelIds": list(labels),
        "internalDate": str(T0 + day * 86_400_000),
        "payload": {"mimeType": "multipart/mixed", "headers": headers, "parts": parts},
    }


def google_error(status: int, reason: str, text: str = "Details for a human") -> dict[str, Any]:
    """An error body as Google APIs send it."""
    return {
        "error": {
            "code": status,
            "message": text,
            "errors": [{"domain": "global", "reason": reason, "message": text}],
        }
    }


class FakeGmail:
    """A mailbox behind the Gmail API. Page tokens are offsets tagged with a generation:
    `expire_page_tokens()` makes every token handed out so far fail with HTTP 400."""

    def __init__(self) -> None:
        self.messages: dict[str, dict[str, Any]] = {}
        self.history: list[dict[str, Any]] = []
        self.history_id = 100
        self.history_expired = False
        self.token_requests: list[dict[str, list[str]]] = []
        self.fail_next: list[httpx.Response] = []
        self.always: httpx.Response | None = None  # the answer to every Gmail API request
        self.seen_tokens: list[str] = []
        self.on_list_page: list[Any] = []
        self.on_fetch: list[Any] = []
        self.fetched: list[str] = []  # message ids read with messages.get, in order
        self.list_queries: list[dict[str, list[str]]] = []
        self.expire_token_once = False
        self.page_generation = 0

    def add(self, data: dict[str, Any]) -> None:
        self.messages[data["id"]] = data

    def expire_page_tokens(self) -> None:
        self.page_generation += 1

    def record(self, *changes: tuple[str, str], label: str = "UNREAD") -> None:
        """Append history records: ("added" | "deleted" | "label_added" | "label_removed", id)."""
        keys = {
            "added": "messagesAdded",
            "deleted": "messagesDeleted",
            "label_added": "labelsAdded",
            "label_removed": "labelsRemoved",
        }
        for kind, mid in changes:
            self.history_id += 1
            entry: dict[str, Any] = {"message": {"id": mid}}
            if kind.startswith("label"):
                entry["labelIds"] = [label]
            self.history.append({"id": str(self.history_id), keys[kind]: [entry]})

    def _offset(self, token: str | None) -> int | None:
        """The offset a page token stands for; None for a token that expired."""
        if not token:
            return 0
        offset, _, generation = token.partition(".")
        return int(offset) if generation == str(self.page_generation) else None

    def _token(self, offset: int) -> str:
        return f"{offset}.{self.page_generation}"

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = urlsplit(str(request.url))
        if url.netloc == "oauth2.googleapis.com":
            form = parse_qs(request.content.decode())
            self.token_requests.append(form)
            if form.get("refresh_token") == ["revoked"]:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(
                200, json={"access_token": f"access-{len(self.token_requests)}", "expires_in": 3600}
            )
        assert url.netloc == "gmail.googleapis.com", url.netloc
        token = request.headers["Authorization"].removeprefix("Bearer ")
        self.seen_tokens.append(token)
        if self.expire_token_once:
            self.expire_token_once = False
            return httpx.Response(401, json={"error": {"code": 401}})
        if self.always is not None:
            return self.always
        if self.fail_next:
            return self.fail_next.pop(0)
        path = url.path.removeprefix("/gmail/v1/users/me")
        query = parse_qs(url.query)
        if path == "/profile":
            return httpx.Response(
                200, json={"emailAddress": "Me@Gmail.com", "historyId": str(self.history_id)}
            )
        if path == "/labels":
            return httpx.Response(
                200,
                json={
                    "labels": [
                        {"id": "INBOX", "name": "INBOX", "type": "system"},
                        {"id": "Label_7", "name": "Apartment", "type": "user"},
                    ]
                },
            )
        if path == "/messages":
            self.list_queries.append(query)
            start = self._offset(query.get("pageToken", [""])[0])
            if start is None:
                return httpx.Response(400, json=google_error(400, "invalid", "Invalid pageToken"))
            after = re.search(r"after:(\d+)/(\d+)/(\d+)", query["q"][0])
            assert after is not None, query["q"]
            year, month, day = (int(part) for part in after.groups())
            since = datetime(year, month, day, tzinfo=UTC).timestamp() * 1000
            ids = sorted(
                (
                    m
                    for m in self.messages.values()
                    if not {"SPAM", "TRASH"} & set(m["labelIds"])
                    and int(m["internalDate"]) >= since
                ),
                key=lambda m: -int(m["internalDate"]),
            )
            size = int(query["maxResults"][0])
            page = ids[start : start + size]
            body: dict[str, Any] = {
                "messages": [{"id": m["id"], "threadId": m["threadId"]} for m in page]
            }
            if start + size < len(ids):
                body["nextPageToken"] = self._token(start + size)
            for callback in self.on_list_page:
                callback(start)
            return httpx.Response(200, json=body)
        if path.startswith("/messages/"):
            mid = path.rsplit("/", 1)[1]
            assert query.get("format") == ["full"]
            self.fetched.append(mid)
            for callback in self.on_fetch:
                callback(mid)
            if mid not in self.messages:
                return httpx.Response(404, json={"error": {"code": 404}})
            return httpx.Response(200, json=self.messages[mid])
        if path == "/history":
            if self.history_expired:
                return httpx.Response(404, json={"error": {"code": 404}})
            start = int(query["startHistoryId"][0])
            records = sorted(
                (h for h in self.history if int(h["id"]) > start), key=lambda h: int(h["id"])
            )
            offset = self._offset(query.get("pageToken", [""])[0]) or 0
            size = int(query["maxResults"][0])
            history: dict[str, Any] = {
                "history": records[offset : offset + size],
                "historyId": str(self.history_id),
            }
            if offset + size < len(records):
                history["nextPageToken"] = self._token(offset + size)
            return httpx.Response(200, json=history)
        return httpx.Response(500)


@pytest.fixture
def fake() -> FakeGmail:
    return FakeGmail()


@pytest.fixture
def settings(tmp_path: Path) -> SyncSettings:
    return SyncSettings(
        data_dir=tmp_path,
        secrets_key=generate_key(),
        gmail_client_id="client-id",
        gmail_client_secret="client-secret",
        mail_backfill_days=36500,
    )


@pytest.fixture
def store(settings: SyncSettings) -> SecretStore:
    assert settings.secrets_key is not None
    secrets = SecretStore(
        settings.credentials_path, parse_key(settings.secrets_key.get_secret_value())
    )
    secrets.put("account:gmail", {"refresh_token": "refresh-1", "address": "me@gmail.com"})
    return secrets


def run_sync(
    settings: SyncSettings, store: SecretStore, fake: FakeGmail, clock: Any = None
) -> dict[str, Any]:
    async def go() -> dict[str, Any]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)) as http:
            kwargs: dict[str, Any] = {"http": http, "secrets": store}
            if clock is not None:
                kwargs["clock"] = clock
            return await sync_all(settings, **kwargs)

    return asyncio.run(go())


def open_index(settings: SyncSettings) -> MailIndex:
    index = MailIndex.open_readonly(settings.index_path)
    assert index is not None
    return index


def saved_state(settings: SyncSettings) -> dict[str, Any]:
    return open_index(settings).get_state("gmail")


def connector_sync(
    settings: SyncSettings, store: SecretStore, fake: FakeGmail, state: dict[str, Any] | None = None
) -> SyncReport:
    """Run the connector itself rather than sync_all, so its exceptions reach the test."""

    async def go() -> SyncReport:
        index = MailIndex.open(settings.index_path)
        index.ensure_account("gmail", "gmail", "Gmail")
        writer = IndexWriter(index, "gmail", deadline=float("inf"), body_max_chars=20_000)
        try:
            async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)) as http:
                ctx = ConnectorContext(settings=settings, secrets=store, http=http)
                return await gmail.build(ctx).sync(writer, state or {})
        finally:
            index.close()

    return asyncio.run(go())


@pytest.fixture(autouse=True)
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []

    async def no_sleep(seconds: float) -> None:
        recorded.append(seconds)

    monkeypatch.setattr(gmail, "_pause", no_sleep)
    return recorded


def test_backfill_indexes_messages_with_text_labels_and_attachments(
    settings: SyncSettings, store: SecretStore, fake: FakeGmail, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gmail, "LIST_PAGE_SIZE", 2)
    fake.add(message("m1", "Water heater repair", labels=("INBOX", "Label_7"), day=1))
    fake.add(
        message(
            "m2",
            "Lease renewal",
            html="<p>Your <b>lease</b> renews on <i>June 1</i>.</p><script>x()</script>",
            day=2,
            attachments=("lease.pdf",),
        )
    )
    fake.add(message("m3", "Sent by me", sender="Me <me@gmail.com>", labels=("SENT",), day=3))
    fake.add(
        message("m4", "Café menu", body="Crème brûlée is back on the menu!", charset="iso-8859-1")
    )
    fake.add(message("spam", "You won", labels=("SPAM",)))

    summary = run_sync(settings, store, fake)

    assert summary["gmail"] == {"upserted": 4, "deleted": 0, "complete": True, "error": None}
    index = open_index(settings)
    assert index.search(MailQuery()).total == 4
    hit = index.search(MailQuery(text="lease renews")).hits[0]
    assert hit.subject == "Lease renewal"
    assert hit.attachment_names == ["lease.pdf"]
    stored = index.get(hit.id)
    assert stored is not None
    assert stored.body == "Your lease renews on June 1."
    heater = index.search(MailQuery(text="heater")).hits[0]
    assert heater.labels == ["INBOX", "Apartment"]
    assert heater.folder == "Inbox"
    assert index.search(MailQuery(from_me=True)).hits[0].subject == "Sent by me"
    cafe = index.search(MailQuery(text="brulee")).hits[0]  # diacritics folded
    assert "Crème brûlée" in (index.get(cafe.id) or stored).body
    accounts = index.overview()
    assert accounts[0].address == "me@gmail.com"
    assert accounts[0].last_error is None


def test_backfill_resumes_after_the_time_budget(
    settings: SyncSettings, store: SecretStore, fake: FakeGmail, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gmail, "LIST_PAGE_SIZE", 2)
    for n in range(5):
        fake.add(message(f"m{n}", f"Message {n}", day=n))
    now = [0.0]
    fake.on_list_page.append(lambda start: now.__setitem__(0, 10_000.0) if start == 2 else None)

    first = run_sync(settings, store, fake, clock=lambda: now[0])
    assert first["gmail"]["complete"] is False
    assert open_index(settings).search(MailQuery()).total == 4

    now[0] = 0.0
    fake.on_list_page.clear()
    second = run_sync(settings, store, fake, clock=lambda: now[0])
    assert second["gmail"]["complete"] is True
    assert open_index(settings).search(MailQuery()).total == 5


def test_incremental_applies_adds_deletes_and_trash(
    settings: SyncSettings, store: SecretStore, fake: FakeGmail
) -> None:
    fake.add(message("m1", "Keep me", day=1))
    fake.add(message("m2", "Delete me", day=2))
    fake.add(message("m3", "Trash me", day=3))
    run_sync(settings, store, fake)
    assert open_index(settings).search(MailQuery()).total == 3

    fake.add(message("m4", "Brand new", day=4))
    del fake.messages["m2"]
    fake.messages["m3"]["labelIds"] = ["TRASH"]
    fake.history = [
        {"id": "101", "messagesAdded": [{"message": {"id": "m4"}}]},
        {"id": "102", "messagesDeleted": [{"message": {"id": "m2"}}]},
        {"id": "103", "labelsAdded": [{"message": {"id": "m3"}, "labelIds": ["TRASH"]}]},
    ]
    fake.history_id = 103
    summary = run_sync(settings, store, fake)

    assert summary["gmail"]["error"] is None
    subjects = {h.subject for h in open_index(settings).search(MailQuery()).hits}
    assert subjects == {"Keep me", "Brand new"}
    state = saved_state(settings)
    assert state == {"phase": "incremental", "history_id": "103", "after": state["after"]}
    assert re.fullmatch(r"\d{4}/\d{2}/\d{2}", state["after"])  # the backfill's window, kept


def test_a_change_set_bigger_than_one_run_is_finished_over_several_runs(
    settings: SyncSettings, store: SecretStore, fake: FakeGmail, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gmail, "CHANGES_CHUNK", 2)
    for n in range(10):
        fake.add(message(f"m{n}", f"Old message {n}", day=n))
    run_sync(settings, store, fake)
    # "Mark all as read" touches every email, then a new one arrives.
    fake.record(*(("label_removed", f"m{n}") for n in range(10)))
    fake.add(message("new1", "Brand new email", day=20))
    fake.record(("added", "new1"))
    listed_to = str(fake.history_id)
    fake.fetched.clear()
    now = [0.0]
    # The budget runs out after two chunks: 4 of the 11 changed emails.
    fake.on_fetch.append(lambda _: now.__setitem__(0, 10_000.0) if len(fake.fetched) == 4 else None)

    first = run_sync(settings, store, fake, clock=lambda: now[0])

    assert first["gmail"] == {"upserted": 4, "deleted": 0, "complete": False, "error": None}
    assert "new1" in fake.fetched[:2]  # new mail is fetched before label changes
    assert open_index(settings).search(MailQuery(text="brand new")).total == 1
    state = saved_state(settings)
    assert state["history_id"] == listed_to  # the cursor moved past the whole change set
    assert state["pending"] == [f"m{n}" for n in range(3, 10)]

    # Before the next run: a queued email is deleted at Gmail and another one arrives.
    del fake.messages["m5"]
    fake.add(message("new2", "Second new email", day=21))
    fake.record(("deleted", "m5"), ("added", "new2"))
    fake.on_fetch.clear()
    fake.fetched.clear()
    now[0] = 0.0

    second = run_sync(settings, store, fake, clock=lambda: now[0])

    assert second["gmail"] == {"upserted": 7, "deleted": 1, "complete": True, "error": None}
    # Nothing fetched twice, the deleted one not at all, the new one first.
    assert fake.fetched[0] == "new2"
    assert sorted(fake.fetched) == ["m3", "m4", "m6", "m7", "m8", "m9", "new2"]
    index = open_index(settings)
    assert index.search(MailQuery()).total == 11
    assert index.search(MailQuery(text="second new")).total == 1
    state = saved_state(settings)
    assert state["history_id"] == str(fake.history_id)
    assert "pending" not in state


def test_after_the_history_expires_emails_deleted_or_trashed_meanwhile_are_removed(
    settings: SyncSettings, store: SecretStore, fake: FakeGmail
) -> None:
    fake.add(message("k1", "Keep", day=1))
    fake.add(message("d1", "Deleted at Gmail", day=2))
    fake.add(message("t1", "Trashed at Gmail", day=3))
    run_sync(settings, store, fake)
    after = saved_state(settings)["after"]
    del fake.messages["d1"]
    fake.messages["t1"]["labelIds"] = ["TRASH"]
    fake.add(message("n1", "New while the history was gone", day=4))
    fake.history_expired = True  # Gmail answers HTTP 404 for the saved history id
    fake.history_id = 500
    fake.fetched.clear()

    summary = run_sync(settings, store, fake)

    assert summary["gmail"] == {"upserted": 1, "deleted": 2, "complete": True, "error": None}
    subjects = {h.subject for h in open_index(settings).search(MailQuery()).hits}
    assert subjects == {"Keep", "New while the history was gone"}
    # Listed and indexed: not read again. Not listed: read to confirm it is gone.
    assert sorted(fake.fetched) == ["d1", "n1", "t1"]
    assert saved_state(settings) == {"phase": "incremental", "history_id": "500", "after": after}
    fake.history_expired = False
    again = run_sync(settings, store, fake)
    assert again["gmail"] == {"upserted": 0, "deleted": 0, "complete": True, "error": None}


def test_the_reconcile_keeps_the_window_of_the_first_backfill(
    settings: SyncSettings, store: SecretStore, fake: FakeGmail
) -> None:
    fake.add(message("old", "From long ago", day=0))  # March 2025
    run_sync(settings, store, fake)
    after = saved_state(settings)["after"]
    later = settings.model_copy(update={"mail_backfill_days": 30})  # the cutoff moved past it
    fake.history_expired = True
    fake.list_queries.clear()
    fake.fetched.clear()

    assert run_sync(later, store, fake)["gmail"]["error"] is None

    assert [q["q"] for q in fake.list_queries] == [[f"after:{after} -in:chats"]]
    assert fake.fetched == []  # every indexed email was listed: nothing to check
    assert open_index(settings).search(MailQuery()).total == 1

    # A state saved before the window was kept falls back to the current cutoff; the old
    # email is then not listed, so it is read once to check it, and kept.
    index = MailIndex.open(settings.index_path)
    index.set_state("gmail", {"phase": "incremental", "history_id": "100"})
    index.close()
    fake.list_queries.clear()

    assert run_sync(later, store, fake)["gmail"]["error"] is None

    cutoff = saved_state(settings)["after"]
    assert cutoff > after
    assert [q["q"] for q in fake.list_queries] == [[f"after:{cutoff} -in:chats"]]
    assert fake.fetched == ["old"]
    assert open_index(settings).search(MailQuery()).total == 1


@pytest.mark.parametrize("token_expires", [False, True])
def test_a_reconcile_cut_short_deletes_nothing_and_resumes(
    settings: SyncSettings,
    store: SecretStore,
    fake: FakeGmail,
    monkeypatch: pytest.MonkeyPatch,
    token_expires: bool,
) -> None:
    monkeypatch.setattr(gmail, "LIST_PAGE_SIZE", 2)
    for n in range(5):
        fake.add(message(f"k{n}", f"Keep {n}", day=n))
    fake.add(message("d1", "Deleted at Gmail", day=10))
    run_sync(settings, store, fake)
    del fake.messages["d1"]
    fake.history_expired = True
    now = [0.0]
    fake.on_list_page.append(lambda start: now.__setitem__(0, 10_000.0) if start == 0 else None)

    first = run_sync(settings, store, fake, clock=lambda: now[0])

    assert first["gmail"] == {"upserted": 0, "deleted": 0, "complete": False, "error": None}
    assert open_index(settings).search(MailQuery()).total == 6  # never from a partial listing
    state = saved_state(settings)
    assert state["phase"] == "reconcile"
    assert (state["listed"], state["page_token"]) == (["k4", "k3"], "2.0")

    now[0] = 0.0
    fake.on_list_page.clear()
    fake.list_queries.clear()
    if token_expires:
        fake.expire_page_tokens()

    second = run_sync(settings, store, fake, clock=lambda: now[0])

    assert second["gmail"] == {"upserted": 0, "deleted": 1, "complete": True, "error": None}
    assert open_index(settings).search(MailQuery(text="deleted")).total == 0
    assert open_index(settings).search(MailQuery()).total == 5
    tokens = [q.get("pageToken") for q in fake.list_queries]
    if token_expires:  # refused with HTTP 400: listed again from the top
        assert tokens == [["2.0"], None, ["2.1"], ["4.1"]]
    else:
        assert tokens == [["2.0"], ["4.0"]]
    assert saved_state(settings)["phase"] == "incremental"


def test_a_refused_page_token_restarts_the_backfill_listing(
    settings: SyncSettings, store: SecretStore, fake: FakeGmail, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gmail, "LIST_PAGE_SIZE", 2)
    for n in range(5):
        fake.add(message(f"m{n}", f"Message {n}", day=n))
    now = [0.0]
    fake.on_list_page.append(lambda start: now.__setitem__(0, 10_000.0) if start == 0 else None)
    first = run_sync(settings, store, fake, clock=lambda: now[0])
    assert first["gmail"]["complete"] is False
    assert saved_state(settings)["page_token"] == "2.0"

    now[0] = 0.0
    fake.on_list_page.clear()
    fake.expire_page_tokens()  # for example, it expired between two runs
    fake.list_queries.clear()
    fake.fetched.clear()

    second = run_sync(settings, store, fake, clock=lambda: now[0])

    assert second["gmail"] == {"upserted": 3, "deleted": 0, "complete": True, "error": None}
    assert open_index(settings).search(MailQuery()).total == 5
    assert [q.get("pageToken") for q in fake.list_queries] == [["2.0"], None, ["2.1"], ["4.1"]]
    assert sorted(fake.fetched) == ["m0", "m1", "m2"]  # indexed emails are not read again
    assert saved_state(settings)["phase"] == "incremental"


def test_a_page_token_refused_again_after_the_restart_is_reported(
    settings: SyncSettings, store: SecretStore, fake: FakeGmail, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gmail, "LIST_PAGE_SIZE", 2)
    for n in range(5):
        fake.add(message(f"m{n}", f"Message {n}", day=n))
    fake.on_list_page.append(lambda _: fake.expire_page_tokens())  # every token fails
    summary = run_sync(settings, store, fake)
    assert summary["gmail"]["error"] == "Gmail API error: HTTP 400 (invalid)"
    tokens = [q.get("pageToken") for q in fake.list_queries]
    assert tokens == [None, ["2.0"], None, ["2.1"]]  # one restart per run, then it stops


def test_expired_history_falls_back_to_a_backfill(
    settings: SyncSettings, store: SecretStore, fake: FakeGmail
) -> None:
    fake.add(message("m1", "First", day=1))
    run_sync(settings, store, fake)
    fake.add(message("m2", "Second", day=2))
    fake.history_expired = True
    summary = run_sync(settings, store, fake)
    assert summary["gmail"]["error"] is None
    assert open_index(settings).search(MailQuery()).total == 2


def test_expired_access_token_is_refreshed_once(
    settings: SyncSettings, store: SecretStore, fake: FakeGmail
) -> None:
    fake.add(message("m1", "Hello", day=1))
    store.put(
        "account:gmail",
        {
            "refresh_token": "refresh-1",
            "access_token": "stale",
            "expires_at": 4e9,
            "address": "me@gmail.com",
        },
    )
    fake.expire_token_once = True
    summary = run_sync(settings, store, fake)
    assert summary["gmail"]["error"] is None
    assert fake.seen_tokens[0] == "stale"
    assert fake.seen_tokens[1].startswith("access-")
    assert len(fake.token_requests) == 1
    assert fake.token_requests[0]["client_secret"] == ["client-secret"]


def test_rate_limits_are_retried(
    settings: SyncSettings, store: SecretStore, fake: FakeGmail, sleeps: list[float]
) -> None:
    fake.add(message("m1", "Hello", day=1))
    fake.fail_next = [
        httpx.Response(429, headers={"Retry-After": "2"}),
        httpx.Response(403, json={"error": {"errors": [{"reason": "userRateLimitExceeded"}]}}),
        httpx.Response(503),
    ]
    summary = run_sync(settings, store, fake)
    assert summary["gmail"]["error"] is None
    assert open_index(settings).search(MailQuery()).total == 1
    assert sleeps == [2.0, 2.0, 4.0]  # Retry-After, then exponential backoff


def test_revoked_sign_in_is_reported_and_other_errors_do_not_crash(
    settings: SyncSettings, store: SecretStore, fake: FakeGmail
) -> None:
    store.put("account:gmail", {"refresh_token": "revoked", "address": "me@gmail.com"})
    summary = run_sync(settings, store, fake)
    assert summary["gmail"]["complete"] is False
    assert "invalid_grant" in summary["gmail"]["error"]
    assert "make connect-gmail" in summary["gmail"]["error"]
    assert open_index(settings).overview()[0].last_error == summary["gmail"]["error"]


def forbidden(reason: str) -> httpx.Response:
    return httpx.Response(403, json=google_error(403, reason, "Text meant for project 1234"))


@pytest.mark.parametrize(
    ("response", "expected", "auth"),
    [
        (
            forbidden("accessNotConfigured"),
            "Gmail refused the request (HTTP 403, accessNotConfigured): enable the Gmail API",
            False,
        ),
        (
            forbidden("SERVICE_DISABLED"),
            "(HTTP 403, SERVICE_DISABLED): enable the Gmail API",
            False,
        ),
        (
            forbidden("dailyLimitExceeded"),
            "(HTTP 403, dailyLimitExceeded): the Google Cloud",
            False,
        ),
        (forbidden("domainPolicy"), "(HTTP 403, domainPolicy): the Google Workspace admin", False),
        (forbidden("insufficientPermissions"), "Run `make connect-gmail` again", False),
        (forbidden("<b>Lunch on Friday?</b>"), "(HTTP 403): check that the Gmail API", False),
        (httpx.Response(403, text="Forbidden"), "(HTTP 403): check that the Gmail API", False),
        (
            httpx.Response(401, json=google_error(401, "authError")),
            "Gmail refused access (HTTP 401). Run `make connect-gmail` again.",
            True,
        ),
    ],
)
def test_refused_requests_say_what_to_check(
    settings: SyncSettings,
    store: SecretStore,
    fake: FakeGmail,
    response: httpx.Response,
    expected: str,
    auth: bool,
) -> None:
    fake.always = response  # every Gmail API request, also after a token refresh

    with pytest.raises(SyncError) as caught:
        connector_sync(settings, store, fake)

    error = str(caught.value)
    assert isinstance(caught.value, AuthExpired) is auth  # only a refused sign-in is "expired"
    assert expected in error
    # Reconnecting helps only when the sign-in itself is refused or lacks read access.
    assert ("make connect-gmail" in error) is (auth or "insufficientPermissions" in error)
    assert "1234" not in error and "Lunch" not in error  # only Gmail's reason code is shown
    assert run_sync(settings, store, fake)["gmail"]["error"] == error


def test_missing_client_configuration_is_explained(tmp_path: Path, store: SecretStore) -> None:
    settings = SyncSettings(data_dir=tmp_path, secrets_key=generate_key())
    with pytest.raises(gmail.SyncError, match="SIFT_GMAIL_CLIENT_ID"):
        gmail.oauth_app(settings)


def test_connect_runs_the_loopback_sign_in(
    settings: SyncSettings, fake: FakeGmail, unused_tcp_port: int
) -> None:
    settings = settings.model_copy(update={"connect_port": unused_tcp_port})
    assert settings.secrets_key is not None
    secrets = SecretStore(
        settings.credentials_path, parse_key(settings.secrets_key.get_secret_value())
    )
    said: list[str] = []
    exchanged: list[dict[str, list[str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            form = parse_qs(request.content.decode())
            exchanged.append(form)
            return httpx.Response(
                200,
                json={
                    "access_token": "access-0",
                    "refresh_token": "refresh-new",
                    "expires_in": 3599,
                    "scope": gmail.SCOPE,
                },
            )
        return fake.handler(request)

    async def browser() -> None:
        for _ in range(500):  # wait until connect() prints the sign-in link
            urls = [line for line in _lines(said) if line.startswith(gmail.AUTH_URL)]
            if urls:
                break
            await asyncio.sleep(0.01)
        url = urls[0]
        params = parse_qs(urlsplit(url.strip()).query)
        assert params["access_type"] == ["offline"]
        assert params["code_challenge_method"] == ["S256"]
        assert params["scope"] == [gmail.SCOPE]
        reader, writer = await asyncio.open_connection("127.0.0.1", settings.connect_port)
        writer.write(
            f"GET /?code=the-code&state={params['state'][0]} HTTP/1.1\r\nHost: x\r\n\r\n".encode()
        )
        await writer.drain()
        response = await reader.read()
        writer.close()
        assert b"SIFT is connected" in response

    async def go() -> str:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            ctx = ConnectorContext(settings=settings, secrets=secrets, http=http)
            io = ConnectIO(say=said.append, ask=lambda _: "", ask_secret=lambda _: "")
            address, _ = await asyncio.gather(gmail.connect(ctx, io), browser())
            return address

    assert asyncio.run(go()) == "me@gmail.com"
    record = secrets.get("account:gmail")
    assert record is not None
    assert record["refresh_token"] == "refresh-new"
    assert exchanged[0]["code"] == ["the-code"]
    assert "code_verifier" in exchanged[0]
    assert not any("refresh-new" in line for line in said)


def _lines(lines: list[str]) -> list[str]:
    return [part.strip() for line in lines for part in line.split("\n")]


@pytest.fixture
def unused_tcp_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_message_mapping_handles_missing_fields() -> None:
    item = gmail.message_to_item({"id": "x", "payload": {}}, {})
    assert item.provider_id == "x"
    assert item.subject == ""
    assert item.sender is None
    assert json.dumps(item.labels) == "[]"
