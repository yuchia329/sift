"""Credentials, OAuth tokens, the sync runner, the mail commands and the sample mailbox."""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import logging
import os
import sqlite3
import stat
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from sift_agent import integrations, mailcli, sync
from sift_agent.config import EXIT_CONFIG, SyncSettings
from sift_agent.integrations.base import AuthExpired, ConnectIO, SyncError, SyncReport
from sift_agent.integrations.oauth import OAuthApp, TokenSource, device_code_authorize
from sift_agent.integrations.secrets import (
    SecretStore,
    SecretsUnavailable,
    generate_key,
    parse_key,
)
from sift_agent.logs import JsonFormatter, RedactingFilter
from sift_agent.mail.demo import load_demo_mailbox
from sift_agent.mail.index import MailIndex, MailQuery
from sift_agent.mail.model import Address, MailItem

TOKEN_URL = "https://login.example/token"


def run(coro: Any) -> Any:
    return asyncio.run(coro)


# ----- credentials -----


def test_secret_store_round_trip_is_encrypted_and_private(tmp_path: Path) -> None:
    path = tmp_path / "sync" / "credentials.enc"
    store = SecretStore(path, parse_key(generate_key()))
    assert store.get("account:gmail") is None and store.names() == []
    store.put("account:gmail", {"refresh_token": "very-secret-refresh-token"})
    store.put("account:icloud", {"password": "abcd-efgh-ijkl-mnop"})
    assert store.get("account:gmail") == {"refresh_token": "very-secret-refresh-token"}
    assert store.names() == ["account:gmail", "account:icloud"]
    raw = path.read_text()
    assert "very-secret" not in raw and "abcd-efgh" not in raw
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert store.delete("account:gmail") is True
    assert store.delete("account:gmail") is False
    assert store.names() == ["account:icloud"]
    assert not list(path.parent.glob(".credentials-*"))  # no temp files left behind


def test_secret_store_with_the_wrong_key_refuses(tmp_path: Path) -> None:
    path = tmp_path / "credentials.enc"
    SecretStore(path, parse_key(generate_key())).put("account:gmail", {"refresh_token": "x"})
    with pytest.raises(SecretsUnavailable, match="wrong key"):
        SecretStore(path, parse_key(generate_key())).get("account:gmail")


@pytest.mark.parametrize("value", [None, "", "   ", "not base64!", "c2hvcnQ="])
def test_parse_key_explains_what_is_wrong(value: str | None) -> None:
    with pytest.raises(SecretsUnavailable, match="SIFT_SECRETS_KEY"):
        parse_key(value)


# ----- OAuth access tokens -----


class FakeTokenEndpoint:
    def __init__(self, *responses: tuple[int, dict[str, Any]]) -> None:
        self.responses = list(responses)
        self.forms: list[dict[str, str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == TOKEN_URL
        self.forms.append(dict(httpx.QueryParams(request.content.decode())))
        status, body = self.responses.pop(0)
        return httpx.Response(status, json=body)


def token_source(
    tmp_path: Path, record: dict[str, Any] | None, now: float = 1_000_000.0
) -> tuple[TokenSource, SecretStore]:
    store = SecretStore(tmp_path / "credentials.enc", parse_key(generate_key()))
    if record is not None:
        store.put("account:outlook", record)
    app = OAuthApp(token_url=TOKEN_URL, client_id="client", scope="Mail.Read offline_access")
    source = TokenSource(
        app, store, "account:outlook", reconnect_hint="Run make connect-outlook.", clock=lambda: now
    )
    return source, store


async def get_token(source: TokenSource, fake: FakeTokenEndpoint, **kwargs: Any) -> str:
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)) as http:
        return await source.get(http, **kwargs)


def test_a_fresh_access_token_is_reused_without_a_request(tmp_path: Path) -> None:
    source, _ = token_source(
        tmp_path, {"refresh_token": "r1", "access_token": "a1", "expires_at": 1_000_000 + 3600}
    )
    fake = FakeTokenEndpoint()
    assert run(get_token(source, fake)) == "a1"
    assert fake.forms == []


def test_an_expiring_token_is_refreshed_and_a_rotated_refresh_token_saved(tmp_path: Path) -> None:
    source, store = token_source(
        tmp_path, {"refresh_token": "r1", "access_token": "a1", "expires_at": 1_000_000 + 60}
    )
    fake = FakeTokenEndpoint(
        (200, {"access_token": "a2", "expires_in": 3600, "refresh_token": "r2"})
    )
    assert run(get_token(source, fake)) == "a2"
    form = fake.forms[0]
    assert form["grant_type"] == "refresh_token" and form["refresh_token"] == "r1"
    assert form["scope"] == "Mail.Read offline_access" and "client_secret" not in form
    saved = store.get("account:outlook")
    assert saved is not None
    assert saved["refresh_token"] == "r2" and saved["access_token"] == "a2"
    assert saved["expires_at"] == 1_000_000 + 3600


def test_force_refresh_keeps_the_refresh_token_when_none_is_returned(tmp_path: Path) -> None:
    source, store = token_source(
        tmp_path, {"refresh_token": "r1", "access_token": "a1", "expires_at": 1_000_000 + 3600}
    )
    fake = FakeTokenEndpoint((200, {"access_token": "a2", "expires_in": 3600}))
    assert run(get_token(source, fake, force_refresh=True)) == "a2"
    saved = store.get("account:outlook")
    assert saved is not None and saved["refresh_token"] == "r1"


@pytest.mark.parametrize(
    ("response", "error"),
    [
        ((400, {"error": "invalid_grant"}), AuthExpired),
        ((401, {"error": "invalid_client"}), AuthExpired),
        ((500, {"error": "server_error"}), SyncError),
        ((200, {"token_type": "Bearer"}), SyncError),
    ],
)
def test_refresh_failures(
    tmp_path: Path, response: tuple[int, dict[str, Any]], error: type[Exception]
) -> None:
    source, _ = token_source(tmp_path, {"refresh_token": "r1"})
    with pytest.raises(error) as caught:
        run(get_token(source, FakeTokenEndpoint(response)))
    if error is AuthExpired:
        assert "make connect-outlook" in str(caught.value)


def test_no_stored_sign_in_asks_to_connect(tmp_path: Path) -> None:
    source, _ = token_source(tmp_path, None)
    with pytest.raises(AuthExpired, match="Not connected"):
        run(get_token(source, FakeTokenEndpoint()))


def test_device_code_flow_polls_until_approved(tmp_path: Path) -> None:
    said: list[str] = []
    sleeps: list[float] = []
    responses = [
        (200, {"device_code": "dev", "user_code": "ABCD-1234", "interval": 5,
               "expires_in": 900, "message": "Go to https://microsoft.com/link, enter ABCD-1234"}),
        (400, {"error": "authorization_pending"}),
        (400, {"error": "slow_down"}),
        (200, {"access_token": "a1", "refresh_token": "r1", "expires_in": 3600}),
    ]  # fmt: skip
    forms: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        forms.append(dict(httpx.QueryParams(request.content.decode())))
        status, body = responses.pop(0)
        return httpx.Response(status, json=body)

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    async def go() -> dict[str, Any]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            return await device_code_authorize(
                http,
                device_code_url="https://login.example/devicecode",
                app=OAuthApp(token_url=TOKEN_URL, client_id="client"),
                scope="Mail.Read offline_access",
                io=ConnectIO(say=said.append, ask=input, ask_secret=input),
                sleep=fake_sleep,
            )

    tokens = run(go())
    assert tokens["refresh_token"] == "r1"
    assert said == ["Go to https://microsoft.com/link, enter ABCD-1234"]
    assert sleeps == [5.0, 5.0, 10.0]  # slow_down adds 5 seconds
    assert forms[0] == {"client_id": "client", "scope": "Mail.Read offline_access"}
    assert forms[-1]["device_code"] == "dev"


def test_device_code_flow_reports_a_refusal() -> None:
    responses = [
        (200, {"device_code": "dev", "user_code": "X", "interval": 1, "expires_in": 60}),
        (400, {"error": "authorization_declined"}),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        status, body = responses.pop(0)
        return httpx.Response(status, json=body)

    async def no_sleep(seconds: float) -> None:
        pass

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            await device_code_authorize(
                http,
                device_code_url="https://login.example/devicecode",
                app=OAuthApp(token_url=TOKEN_URL, client_id="client"),
                scope="Mail.Read",
                io=ConnectIO(say=lambda _: None, ask=input, ask_secret=input),
                sleep=no_sleep,
            )

    with pytest.raises(SyncError, match="authorization_declined"):
        run(go())


# ----- the sync runner -----


def sync_settings(tmp_path: Path, **overrides: Any) -> SyncSettings:
    values: dict[str, Any] = {"data_dir": tmp_path, "secrets_key": generate_key()}
    values.update(overrides)
    return SyncSettings(**values)


class FakeConnector:
    def __init__(self, account_id: str, behaviour: str) -> None:
        self.account_id = account_id
        self.provider = account_id
        self.display_name = account_id.title()
        self.behaviour = behaviour

    async def sync(self, writer: Any, state: dict[str, Any]) -> SyncReport:
        if self.behaviour == "crash":
            raise RuntimeError("bug with private details: subject line here")
        if self.behaviour == "expired":
            raise AuthExpired("Sign-in expired. Run make connect-outlook.")
        writer.upsert(
            [
                MailItem(
                    provider_id="m1",
                    date=datetime(2025, 1, 2, tzinfo=UTC),
                    subject="Hello",
                    sender=Address("A", "a@example.com"),
                    body="Body text",
                )
            ]
        )
        writer.checkpoint({"cursor": "c1"})
        return SyncReport(upserted=1, complete=True)


def test_one_failing_connector_does_not_stop_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    behaviours = {"icloud": "crash", "outlook": "expired", "gmail": "ok"}
    monkeypatch.setattr(sync, "connector_names", lambda secrets, only=None: list(behaviours))
    monkeypatch.setattr(
        sync, "build_connector", lambda ctx, name: FakeConnector(name, behaviours[name])
    )
    settings = sync_settings(tmp_path)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(RedactingFilter())
    logging.getLogger("sift_agent.sync").addHandler(handler)
    try:
        summary = run(sync.sync_all(settings, http=httpx.AsyncClient()))
    finally:
        logging.getLogger("sift_agent.sync").removeHandler(handler)
    logged = [json.loads(line) for line in stream.getvalue().splitlines()]
    crash = next(line for line in logged if line["msg"] == "sync crashed")
    assert crash["account"] == "icloud"
    assert str(crash["exc"]).startswith("RuntimeError: (message withheld)")
    assert summary["gmail"] == {"upserted": 1, "deleted": 0, "complete": True, "error": None}
    assert summary["icloud"]["error"] == "internal error (RuntimeError)"
    assert "expired" in summary["outlook"]["error"]
    assert "subject line here" not in stream.getvalue()  # exception text is not logged
    index = MailIndex.open_readonly(settings.index_path)
    assert index is not None
    try:
        accounts = {a.id: a for a in index.overview()}
        assert accounts["gmail"].messages == 1 and accounts["gmail"].last_error is None
        assert accounts["icloud"].last_error == "internal error (RuntimeError)"
        assert index.get_state("gmail") == {"cursor": "c1"}
    finally:
        index.close()


def test_a_misconfigured_mailbox_does_not_stop_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = sync_settings(tmp_path)  # no Gmail client id configured
    assert settings.secrets_key is not None
    store = SecretStore(
        settings.credentials_path, parse_key(settings.secrets_key.get_secret_value())
    )
    store.put("account:gmail", {"refresh_token": "r"})
    store.put("account:outlook", {"refresh_token": "r"})
    real_build = sync.build_connector

    def build(ctx: Any, name: str) -> Any:
        return real_build(ctx, name) if name == "gmail" else FakeConnector(name, "ok")

    monkeypatch.setattr(sync, "build_connector", build)
    summary = run(sync.sync_all(settings, http=httpx.AsyncClient(), secrets=store))
    assert summary["gmail"]["error"] and "SIFT_GMAIL_CLIENT_ID" in summary["gmail"]["error"]
    assert summary["outlook"] == {"upserted": 1, "deleted": 0, "complete": True, "error": None}


def test_sync_lock_allows_one_run_at_a_time(tmp_path: Path) -> None:
    settings = sync_settings(tmp_path)
    with sync.sync_lock(settings):
        with pytest.raises(sync.SyncBusy):
            with sync.sync_lock(settings):
                pass
    with sync.sync_lock(settings):  # released
        pass
    assert settings.sync_lock_path.parent == tmp_path / "sync"
    assert stat.S_IMODE(settings.sync_dir.stat().st_mode) == 0o700


# ----- commands -----


@pytest.fixture
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in list(os.environ):
        if name.startswith("SIFT_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("SIFT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(mailcli, "_setup_logging", lambda settings: None)
    return tmp_path


def command(command_name: str, **kwargs: Any) -> int:
    return mailcli.run(argparse.Namespace(command=command_name, **kwargs))


def test_sync_without_a_key_is_a_configuration_error(
    cli_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert command("sync", only=None) == EXIT_CONFIG
    assert "SIFT_SECRETS_KEY is not set" in capsys.readouterr().err


def test_sync_with_no_mailbox_connected_succeeds(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SIFT_SECRETS_KEY", generate_key())
    assert command("sync", only=None) == 0
    assert "No mailbox is connected" in capsys.readouterr().out


def test_sync_exits_1_when_an_account_fails(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SIFT_SECRETS_KEY", generate_key())
    monkeypatch.setattr(sync, "connector_names", lambda secrets, only=None: ["outlook"])
    monkeypatch.setattr(sync, "build_connector", lambda ctx, name: FakeConnector(name, "expired"))
    assert command("sync", only=None) == 1
    assert json.loads(capsys.readouterr().out)["outlook"]["error"].startswith("Sign-in expired")


def test_disconnect_forgets_the_sign_in_and_the_emails(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    key = generate_key()
    monkeypatch.setenv("SIFT_SECRETS_KEY", key)
    settings = SyncSettings()
    store = SecretStore(settings.credentials_path, parse_key(key))
    store.put("account:gmail", {"refresh_token": "r"})
    store.put("account:icloud", {"password": "p"})
    index = MailIndex.open(settings.index_path)
    index.ensure_account("gmail", "gmail", "Gmail")
    index.upsert(
        "gmail",
        [
            MailItem(
                provider_id=str(n),
                date=datetime(2025, 1, n, tzinfo=UTC),
                subject=f"Mail {n}",
                body="text",
            )
            for n in range(1, 4)
        ],
    )
    index.close()

    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    assert command("disconnect", name="gmail", yes=False) == 1
    assert store.get("account:gmail") is not None

    assert command("disconnect", name="gmail", yes=True) == 0
    out = capsys.readouterr().out
    assert "3 emails removed" in out and "myaccount.google.com/permissions" in out
    assert store.names() == ["account:icloud"]
    reader = MailIndex.open_readonly(settings.index_path)
    assert reader is not None
    try:
        assert reader.overview() == []
    finally:
        reader.close()


def test_mail_status_and_search_read_the_index(
    cli_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert command("mail-status") == 0
    assert json.loads(capsys.readouterr().out) == []
    assert command("mail-search", text="lease", sender=None, limit=5) == 1  # no index yet
    capsys.readouterr()
    assert command("dev-mail", data_dir=cli_env) == 0
    assert "Loaded 43 sample emails" in capsys.readouterr().out
    assert command("mail-status") == 0
    status = json.loads(capsys.readouterr().out)
    assert status[0]["id"] == "demo" and status[0]["messages"] == 43
    assert command("mail-search", text="water heater", sender=None, limit=5) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "3 matches" and len(lines) == 4


def fake_provider(monkeypatch: pytest.MonkeyPatch, connect: Any) -> None:
    module = SimpleNamespace(
        ACCOUNT_ID="gmail",
        DISPLAY_NAME="Gmail",
        PROVIDER="gmail",
        connect=connect,
        build=lambda ctx, account="gmail": FakeConnector(account, "ok"),
    )
    monkeypatch.setattr(integrations, "provider_module", lambda name: module)
    monkeypatch.setattr(sync, "account_module", lambda secrets, name: module)
    monkeypatch.setattr(sync, "build_connector", lambda ctx, name: module.build(ctx, name))


def test_connect_saves_the_sign_in_and_runs_a_first_sync(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SIFT_SECRETS_KEY", generate_key())

    async def connect(ctx: Any, io: Any, account: str = "gmail") -> str:
        ctx.secrets.put("account:gmail", {"refresh_token": "r"})
        return "me@gmail.com"

    fake_provider(monkeypatch, connect)
    assert command("connect", provider="gmail", name=None) == 0
    out = capsys.readouterr().out
    assert "Connected Gmail (me@gmail.com)." in out and "Indexed 1 emails so far." in out
    index = MailIndex.open_readonly(SyncSettings().index_path)
    assert index is not None
    try:
        (account,) = index.overview()
        assert account.address == "me@gmail.com" and account.messages == 1
    finally:
        index.close()


def test_a_failed_connect_changes_nothing(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SIFT_SECRETS_KEY", generate_key())

    async def refused(ctx: Any, io: Any, account: str = "gmail") -> str:
        raise SyncError("Gmail is not configured: set SIFT_GMAIL_CLIENT_ID")

    async def cancelled(ctx: Any, io: Any, account: str = "gmail") -> str:
        raise KeyboardInterrupt

    for connect, message in ((refused, "not configured"), (cancelled, "cancelled")):
        fake_provider(monkeypatch, connect)
        assert command("connect", provider="gmail", name=None) == 1
        assert message in capsys.readouterr().err
    assert MailIndex.open_readonly(SyncSettings().index_path) is None


def test_gen_key_prints_a_usable_key(capsys: pytest.CaptureFixture[str]) -> None:
    assert command("gen-key") == 0
    assert len(parse_key(capsys.readouterr().out.strip())) == 32


# ----- backup -----


def make_chat_db(data_dir: Path) -> None:
    db = sqlite3.connect(data_dir / "sift.db")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, text TEXT)")
    db.executemany("INSERT INTO messages (text) VALUES (?)", [("hello",), ("world",)])
    db.commit()
    db.close()


def test_backup_copies_checks_and_prunes(tmp_path: Path) -> None:
    make_chat_db(tmp_path)
    for day in range(1, 5):
        now = datetime(2025, 6, day, 3, 40, tzinfo=UTC)
        assert mailcli.backup(tmp_path, keep=3, now=now) == 0
    backups = sorted((tmp_path / "backups").glob("sift-*.db"))
    assert [b.name for b in backups] == [
        "sift-20250602-034000.db",
        "sift-20250603-034000.db",
        "sift-20250604-034000.db",
    ]
    assert stat.S_IMODE(backups[-1].stat().st_mode) == 0o600
    copy = sqlite3.connect(backups[-1])
    assert copy.execute("SELECT count(*) FROM messages").fetchone() == (2,)
    copy.close()
    assert not list((tmp_path / "backups").glob(".*partial"))


def test_backup_without_a_database_is_a_no_op(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert mailcli.backup(tmp_path) == 0
    assert "nothing to back up" in capsys.readouterr().err
    assert not (tmp_path / "backups").exists()


# ----- the sample mailbox -----


def test_sample_mailbox_supports_the_eval_queries(tmp_path: Path) -> None:
    assert load_demo_mailbox(tmp_path / "index.db") == 43
    assert load_demo_mailbox(tmp_path / "index.db") == 43  # loading twice replaces
    index = MailIndex.open_readonly(tmp_path / "index.db")
    assert index is not None
    try:
        result = index.search(MailQuery(text="water heater"))
        assert result.total == 3
        assert index.count(MailQuery(text="rent reminder")).total == 6
        skybridge = index.search(MailQuery(text="Tokyo flight")).hits[0]
        assert skybridge.subject.startswith("Your trip confirmation")
        code = index.search(MailQuery(text="verification code")).hits[0]
        stored = index.get(code.id)
        assert stored is not None
        assert "482910" not in stored.body and "[code removed]" in stored.body
        booking = index.get(skybridge.id)
        assert booking is not None and "QX7RZP" in booking.body  # booking numbers are kept
        assert "https://" not in booking.body
    finally:
        index.close()


class BudgetConnector:
    """Works in 10-second steps until its budget runs out (like a long first backfill)."""

    def __init__(self, account_id: str, now: list[float], steps: int | None = None) -> None:
        self.account_id = account_id
        self.now = now
        self.steps = steps  # None: never finishes within the run
        self.calls: list[float] = []

    async def sync(self, writer: Any, state: dict[str, Any]) -> SyncReport:
        self.calls.append(self.now[0])
        done = 0
        while self.steps is None or done < self.steps:
            if writer.out_of_time():
                return SyncReport(complete=False)
            self.now[0] += 10
            done += 1
        return SyncReport(complete=True)


def test_a_long_backfill_does_not_starve_the_other_mailboxes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [0.0]
    connectors = {
        "gmail": BudgetConnector("gmail", now),  # first in line, never finishes
        "outlook": BudgetConnector("outlook", now, steps=3),
        "icloud": BudgetConnector("icloud", now, steps=1),
    }
    monkeypatch.setattr(sync, "connector_names", lambda secrets, only=None: list(connectors))
    monkeypatch.setattr(sync, "build_connector", lambda ctx, name: connectors[name])
    settings = sync_settings(tmp_path, sync_max_seconds=1500)
    summary = run(sync.sync_all(settings, http=httpx.AsyncClient(), clock=lambda: now[0]))
    assert summary["outlook"]["complete"] and summary["icloud"]["complete"]
    assert summary["gmail"]["complete"] is False and summary["gmail"]["error"] is None
    gmail = connectors["gmail"]
    assert len(gmail.calls) == 2  # a short first turn, then the rest of the budget
    assert gmail.calls[1] - gmail.calls[0] <= sync.FIRST_PASS_MAX_S + 10 + 40
    assert 1500 <= now[0] <= 1500 + 10  # the whole budget is used, and no more


def test_connecting_a_different_mailbox_replaces_the_old_ones_emails(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SIFT_SECRETS_KEY", generate_key())
    addresses = iter(["me@gmail.com", "Me@Gmail.com", "other@gmail.com"])

    async def connect(ctx: Any, io: Any, account: str = "gmail") -> str:
        ctx.secrets.put("account:gmail", {"refresh_token": "r"})
        return next(addresses)

    fake_provider(monkeypatch, connect)
    settings = SyncSettings()
    assert command("connect", provider="gmail", name=None) == 0
    index = MailIndex.open(settings.index_path)
    index.set_state("gmail", {"cursor": "old"})
    index.upsert(
        "gmail",
        [MailItem(provider_id="old1", date=datetime(2024, 1, 1, tzinfo=UTC), subject="Old")],
    )
    index.close()
    assert (
        command("connect", provider="gmail", name=None) == 0
    )  # the same mailbox again: nothing removed
    assert "Replaced" not in capsys.readouterr().out
    reader = MailIndex.open_readonly(settings.index_path)
    assert reader is not None and reader.search(MailQuery(text="old")).total == 1
    reader.close()
    assert (
        command("connect", provider="gmail", name=None) == 0
    )  # a different mailbox under the same name
    assert "Replaced me@gmail.com: its 2 emails were removed" in capsys.readouterr().out
    reader = MailIndex.open_readonly(settings.index_path)
    assert reader is not None
    try:
        assert reader.search(MailQuery(text="old")).total == 0
        (account,) = reader.overview()
        assert account.address == "other@gmail.com" and account.messages == 1
        assert reader.get_state("gmail") == {"cursor": "c1"}  # a fresh cursor from the new sync
    finally:
        reader.close()


def test_a_failed_backup_leaves_no_partial_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_chat_db(tmp_path)
    real_connect = sqlite3.connect

    class Exploding:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.real = real_connect(*args, **kwargs)

        def backup(self, target: Any) -> None:
            raise sqlite3.OperationalError("disk I/O error")

        def close(self) -> None:
            self.real.close()

    monkeypatch.setattr(
        mailcli.sqlite3,
        "connect",
        lambda path, *a, **k: (
            Exploding(path, *a, **k) if "mode=ro" in str(path) else real_connect(path, *a, **k)
        ),
    )
    with pytest.raises(sqlite3.OperationalError):
        mailcli.backup(tmp_path)
    assert not list((tmp_path / "backups").glob(".*partial"))


# ----- several mailboxes of one provider -----


def test_mailbox_names_are_checked() -> None:
    for good in ("gmail", "hotmail", "work-gmail", "a1"):
        assert integrations.check_account_name(good, "gmail") == good
    for bad in ("", "Hotmail", "1mail", "my mail", "a;rm", "x" * 25, "work_gmail", "a:b"):
        with pytest.raises(ValueError, match="not a valid mailbox name"):
            integrations.check_account_name(bad, "gmail")
    with pytest.raises(ValueError, match="reserved for the icloud integration"):
        integrations.check_account_name("icloud", "outlook")
    assert integrations.reconnect_hint("outlook", "outlook") == (
        "Run `make connect-outlook` again."
    )
    assert integrations.reconnect_hint("outlook", "hotmail") == (
        "Run `make connect-outlook NAME=hotmail` again."
    )
    assert integrations.display_name("Outlook", "outlook", "outlook") == "Outlook"
    assert integrations.display_name("Outlook", "outlook", "hotmail") == "Outlook (hotmail)"


def test_connected_mailboxes_include_named_and_older_sign_ins(tmp_path: Path) -> None:
    store = SecretStore(tmp_path / "credentials.enc", parse_key(generate_key()))
    store.put("account:outlook", {"refresh_token": "r"})  # stored before names existed
    store.put("account:hotmail", {"integration": "outlook", "refresh_token": "r"})
    store.put("account:work", {"integration": "gmail", "refresh_token": "r"})
    store.put("account:gmail", {"integration": "gmail", "refresh_token": "r"})
    store.put("account:stray", {"refresh_token": "r"})  # no integration and not a provider name
    store.put("account:bogus", {"integration": "nope"})
    store.put("other", {"x": 1})

    assert integrations.connected(store) == ["gmail", "outlook", "hotmail", "work"]
    assert integrations.integration_of(store, "hotmail") == "outlook"
    assert integrations.integration_of(store, "outlook") == "outlook"
    assert integrations.integration_of(store, "missing") is None
    assert integrations.connector_names(store, only="work") == ["work"]
    assert integrations.connector_names(store, only="stray") == []
    assert integrations.account_module(store, "hotmail").ACCOUNT_ID == "outlook"
    with pytest.raises(KeyError):
        integrations.account_module(store, "stray")


def named_provider(monkeypatch: pytest.MonkeyPatch, addresses: dict[str, str]) -> None:
    """A fake Gmail whose connect stores the sign-in like the real modules do."""

    async def connect(ctx: Any, io: Any, account: str = "gmail") -> str:
        ctx.secrets.put(f"account:{account}", {"integration": "gmail", "refresh_token": "r"})
        return addresses[account]

    def build(ctx: Any, account: str = "gmail") -> FakeConnector:
        connector = FakeConnector(account, "ok")
        connector.provider = "gmail"
        connector.display_name = integrations.display_name("Gmail", "gmail", account)
        return connector

    module = SimpleNamespace(
        ACCOUNT_ID="gmail", DISPLAY_NAME="Gmail", PROVIDER="gmail", connect=connect, build=build
    )
    real_provider_module = integrations.provider_module
    monkeypatch.setattr(
        integrations,
        "provider_module",
        lambda name: module if name == "gmail" else real_provider_module(name),
    )


def test_two_mailboxes_of_one_provider_are_kept_apart(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SIFT_SECRETS_KEY", generate_key())
    named_provider(monkeypatch, {"gmail": "me@gmail.com", "work": "me@work.example"})

    assert command("connect", provider="gmail", name=None) == 0
    assert command("connect", provider="gmail", name="work") == 0
    out = capsys.readouterr().out
    assert "Connected Gmail (me@gmail.com)." in out
    assert "Connected Gmail (work) (me@work.example)." in out
    assert "Replaced" not in out  # the second mailbox did not replace the first

    settings = SyncSettings()
    reader = MailIndex.open_readonly(settings.index_path)
    assert reader is not None
    try:
        accounts = {
            a.id: (a.provider, a.display_name, a.address, a.messages) for a in reader.overview()
        }
    finally:
        reader.close()
    assert accounts == {
        "gmail": ("gmail", "Gmail", "me@gmail.com", 1),
        "work": ("gmail", "Gmail (work)", "me@work.example", 1),
    }

    # The sync job syncs both, each under its own name.
    summary = run(sync.sync_all(settings, http=httpx.AsyncClient()))
    assert set(summary) == {"gmail", "work"}
    assert command("sync", only="work") == 0
    assert set(json.loads(capsys.readouterr().out)) == {"work"}
    assert command("sync", only="nobody") == 1
    assert "No mailbox named 'nobody'" in capsys.readouterr().out

    # Removing one leaves the other.
    assert command("disconnect", name="work", yes=True) == 0
    assert "Disconnected work: credentials deleted, 1 emails" in capsys.readouterr().out
    reader = MailIndex.open_readonly(settings.index_path)
    assert reader is not None
    try:
        assert [a.id for a in reader.overview()] == ["gmail"]
    finally:
        reader.close()
    assert command("disconnect", name="work", yes=True) == 1
    assert "no mailbox named 'work'" in capsys.readouterr().err


def test_a_mailbox_name_cannot_switch_provider(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SIFT_SECRETS_KEY", generate_key())
    named_provider(monkeypatch, {"work": "me@work.example"})
    assert command("connect", provider="gmail", name="work") == 0
    capsys.readouterr()

    assert command("connect", provider="outlook", name="work") == 1
    assert "already a gmail mailbox" in capsys.readouterr().err
    assert command("connect", provider="outlook", name="gmail") == 1
    assert "reserved for the gmail integration" in capsys.readouterr().err
    assert command("connect", provider="gmail", name="Bad Name") == 1
    assert "not a valid mailbox name" in capsys.readouterr().err
    assert command("disconnect", name="../x", yes=True) == 1
    assert "not a mailbox name" in capsys.readouterr().err
