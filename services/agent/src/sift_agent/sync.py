"""The mail sync job: `python -m sift_agent sync`, run by the sift-sync systemd timer.

Pulls new email from every connected mailbox (several per provider are fine) into the mail
index. Never calls an LLM.
One run at a time (a lock file); each run has a time budget, and connectors checkpoint
their cursor so a long first backfill continues on the next run.

The budget is shared in two passes: first every mailbox gets a short turn (so new mail
keeps arriving everywhere while one mailbox is in the middle of a long first backfill),
then what is left goes to the mailboxes that did not finish.
"""

from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import httpx

from .config import SyncSettings
from .integrations import (
    ConnectorContext,
    account_module,
    build_connector,
    connector_names,
    display_name,
)
from .integrations.base import AuthExpired, SyncError, SyncReport
from .integrations.secrets import SecretStore, parse_key
from .logs import log_fields
from .mail.index import MailIndex
from .mail.model import MailItem

logger = logging.getLogger(__name__)

OPTIMIZE_AFTER = 2_000  # merge FTS segments after a run that changed this many emails
FIRST_PASS_MAX_S = 120.0  # the most any one mailbox gets before every mailbox had a turn
LARGE_CATCH_UP_MAX_S = 300.0  # per run, for large copies of files stored before they existed
USER_AGENT = "sift-agent-sync"


class SyncBusy(Exception):
    """Another sync (or a connect command) holds the lock."""


@contextmanager
def sync_lock(settings: SyncSettings, *, wait: bool = False) -> Iterator[None]:
    """One sync or connect at a time (they both write the index and the credentials)."""
    settings.sync_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(settings.sync_lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if not wait:
                raise SyncBusy("another sync is running") from None
            print("A mail sync is running; waiting for it to finish…", file=sys.stderr)
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def open_secrets(settings: SyncSettings) -> SecretStore:
    key = parse_key(settings.secrets_key.get_secret_value() if settings.secrets_key else None)
    return SecretStore(settings.credentials_path, key)


def new_http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        headers={"User-Agent": USER_AGENT},
        timeout=httpx.Timeout(60.0, connect=15.0),
        follow_redirects=False,
    )


class IndexWriter:
    """The MailWriter handed to a connector: one account, one run, one time budget."""

    def __init__(
        self,
        index: MailIndex,
        account_id: str,
        *,
        deadline: float,
        body_max_chars: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._index = index
        self._account_id = account_id
        self._deadline = deadline
        self._body_max = body_max_chars
        self._clock = clock
        self.upserted = 0
        self.deleted = 0

    def upsert(self, items: list[MailItem]) -> None:
        self.upserted += self._index.upsert(self._account_id, items, body_max_chars=self._body_max)

    def delete(self, provider_ids: list[str]) -> None:
        self.deleted += self._index.delete(self._account_id, provider_ids)

    def provider_ids(self, prefix: str = "") -> set[str]:
        return self._index.provider_ids(self._account_id, prefix)

    def set_categories(self, categories: dict[str, str]) -> None:
        self._index.set_categories(self._account_id, categories)

    def checkpoint(self, state: dict[str, Any]) -> None:
        self._index.set_state(self._account_id, state)

    def set_address(self, address: str) -> None:
        self._index.set_address(self._account_id, address)

    def out_of_time(self) -> bool:
        return self._clock() >= self._deadline


async def sync_all(
    settings: SyncSettings,
    *,
    only: str | None = None,
    http: httpx.AsyncClient | None = None,
    secrets: SecretStore | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, dict[str, Any]]:
    """Sync every connected account (or just `only`). Returns a summary per account."""
    secrets = secrets or open_secrets(settings)
    index = MailIndex.open(settings.index_path)
    own_client = http is None
    client = http or new_http_client()
    summary: dict[str, dict[str, Any]] = {}
    try:
        ctx = ConnectorContext(settings=settings, secrets=secrets, http=client)
        run_deadline = clock() + settings.sync_max_seconds
        runs = [_AccountRun(name) for name in connector_names(secrets, only)]
        # Pass 1: a short turn each. Pass 2: the rest of the budget for unfinished mailboxes.
        for first_pass in (True, False):
            todo = runs if first_pass else [r for r in runs if r.unfinished]
            for position, run in enumerate(todo):
                remaining = run_deadline - clock()
                if remaining <= 0 and not first_pass:
                    break
                share = max(remaining, 0) / (len(todo) - position)
                if first_pass:
                    share = min(share, FIRST_PASS_MAX_S)
                await _sync_account(ctx, index, run, deadline=clock() + share, clock=clock)
        embed = settings.embed != "off" and not only
        if settings.media_store != "off":
            # Half of what is left when meaning search has a backlog too; all of it otherwise.
            share = max(run_deadline - clock(), 0) * (0.5 if embed else 1.0)
            await _attachments(
                settings, index, runs, deadline=clock() + share, clock=clock, all_accounts=not only
            )
        if embed:
            await asyncio.to_thread(_embeddings, settings, index, run_deadline, clock)
        changed = sum(run.upserted + run.deleted for run in runs)
        if changed >= OPTIMIZE_AFTER and not any(run.unfinished for run in runs):
            index.optimize()  # rewrites the whole full-text index: not after every backfill run
        index.checkpoint_wal()
        summary = {run.account: run.summary() for run in runs if run.account}
    finally:
        if own_client:
            await client.aclose()
        index.close()
    return summary


def _embeddings(
    settings: SyncSettings, index: MailIndex, deadline: float, clock: Callable[[], float]
) -> None:
    """The embedding passes (semantic/chat_pass.py, semantic/mail_pass.py, then
    semantic/media_pass.py for files and photos). Skipped quietly where there is no
    embedding service (development); the next run continues a backlog. Chats go first:
    there are far fewer of them, and a new import is then searchable by meaning within a
    run or two even while email is still catching up. Files come last: a photo library's
    first backlog takes many runs, and new email should not wait behind it."""
    from .chats.index import ChatIndex
    from .media.index import MediaIndex
    from .semantic.chat_pass import embed_chats
    from .semantic.client import EmbedClient, EmbedUnavailable
    from .semantic.mail_pass import embed_mail
    from .semantic.media_pass import embed_media
    from .semantic.model import MODEL_ID
    from .semantic.store import VectorWriter

    if not settings.embed_socket.exists():
        logger.info("embedding pass skipped: no embedding service")
        return
    client = EmbedClient(settings.embed_socket)
    try:
        client.embed(["ping"], "query")  # starts the service; learns its model
    except EmbedUnavailable as exc:
        logger.warning("embedding pass skipped", extra=log_fields(error=str(exc)))
        return
    store = VectorWriter.open(settings.vectors_path, client.model_id or MODEL_ID)
    try:
        chats = None
        try:
            chats = ChatIndex.open_readonly(settings.chat_index_path)
        except Exception as exc:
            logger.warning("chat embedding skipped", extra=log_fields(error=type(exc).__name__))
        if chats is not None:
            try:
                embed_chats(chats, store, client, deadline=deadline, clock=clock)
            finally:
                chats.close()
        embed_mail(index, store, client, deadline=deadline, clock=clock)
        media = None
        try:
            media = MediaIndex.open_readonly(settings.media_index_path)
        except Exception as exc:
            logger.warning("media embedding skipped", extra=log_fields(error=type(exc).__name__))
        if media is not None:
            try:
                embed_media(media, store, client, deadline=deadline, clock=clock)
            finally:
                media.close()
    finally:
        store.close()


async def _attachments(
    settings: SyncSettings,
    index: MailIndex,
    runs: list[_AccountRun],
    *,
    deadline: float,
    clock: Callable[[], float],
    all_accounts: bool,
) -> None:
    """The attachment pass (mail/attachment_sync.py), for mailboxes that synced cleanly, then
    the large copies of files stored before they existed (media/library.py)."""
    from .mail.attachment_sync import collect_attachments
    from .media.library import MediaConfigError, open_library

    try:
        library = open_library(settings)
    except MediaConfigError as exc:
        logger.warning("attachment pass skipped", extra=log_fields(error=str(exc)))
        return
    try:
        connectors = {
            run.account: run.connector
            for run in runs
            if run.account and run.connector is not None and run.error is None
        }
        # Mailboxes that failed this run keep their files: only disconnected ones lose them.
        connected = {run.name for run in runs}
        failed = {name: None for name in connected - set(connectors)}
        await collect_attachments(
            index,
            library,
            {**failed, **connectors},
            deadline=deadline,
            clock=clock,
            all_accounts=all_accounts,
        )
        # Files kept before large copies existed: a few minutes a run until none are left.
        await asyncio.to_thread(
            library.catch_up_large,
            deadline=min(deadline, clock() + LARGE_CATCH_UP_MAX_S),
            clock=clock,
        )
        library.index.optimize()
    finally:
        library.index.close()


class _AccountRun:
    """One mailbox across the passes of a sync run."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.account = ""
        self.connector: Any = None
        self.upserted = 0
        self.deleted = 0
        self.complete = False
        self.error: str | None = None

    @property
    def unfinished(self) -> bool:
        return self.connector is not None and not self.complete and self.error is None

    def summary(self) -> dict[str, Any]:
        return {
            "upserted": self.upserted,
            "deleted": self.deleted,
            "complete": self.complete and self.error is None,
            "error": self.error,
        }


async def _sync_account(
    ctx: ConnectorContext,
    index: MailIndex,
    run: _AccountRun,
    *,
    deadline: float,
    clock: Callable[[], float],
) -> None:
    run.account = run.name
    if run.connector is None:
        module = account_module(ctx.secrets, run.name)
        index.ensure_account(
            run.account,
            getattr(module, "PROVIDER", module.ACCOUNT_ID),
            display_name(module.DISPLAY_NAME, module.ACCOUNT_ID, run.name),
        )
    writer = IndexWriter(
        index,
        run.account,
        deadline=deadline,
        body_max_chars=ctx.settings.mail_body_max_chars,
        clock=clock,
    )
    started = clock()
    error: str | None = None
    report = SyncReport(complete=False)
    try:
        # Built inside the try: one misconfigured mailbox must not stop the others.
        if run.connector is None:
            run.connector = build_connector(ctx, run.name)
        report = await run.connector.sync(writer, index.get_state(run.account))
    except AuthExpired as exc:
        error = str(exc)
    except SyncError as exc:
        error = str(exc)
    except Exception as exc:  # a bug in one connector must not stop the others
        logger.exception("sync crashed", extra=log_fields(account=run.account))
        error = f"internal error ({type(exc).__name__})"
    index.record_sync(run.account, error=error)
    run.upserted += writer.upserted
    run.deleted += writer.deleted
    run.complete = report.complete
    run.error = error
    logger.info(
        "sync finished" if error is None else "sync failed",
        extra=log_fields(
            account=run.account,
            upserted=writer.upserted,
            deleted=writer.deleted,
            complete=report.complete,
            duration_ms=int((clock() - started) * 1000),
            error=error,
        ),
    )
