"""Mail and maintenance commands of `python -m sift_agent`.

These run without the web service's settings (no SIFT_API_TOKEN, no Claude token): on the
server they get /etc/sift/sync.env, which holds the credential key and the OAuth clients.

  connect PROVIDER [--name NAME]
                     one-time interactive sign-in (gmail, gmail-imap, outlook, icloud), then a first
                     sync; NAME (default: the provider) tells mailboxes of one provider apart
  disconnect NAME    forget the credentials and remove that mailbox from the index
  sync [--only NAME] pull new email into the index (the sift-sync timer runs this)
  mail-status        connected mailboxes as JSON
  mail-search TEXT   search the index from the terminal (for writing eval cases)
  dev-mail           load the sample mailbox into a local index (no credentials needed)
  backup             copy the chat database (sift.db) with SQLite's online backup
  gen-key            print a new SIFT_SECRETS_KEY
  media-status       stored email attachments, chat files and photos, as JSON (counts, sizes)
  embed-status       search by meaning: how many emails, chats and files have vectors, as JSON
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .config import EXIT_CONFIG, SyncSettings

COMMANDS = (
    "connect",
    "disconnect",
    "sync",
    "mail-status",
    "mail-search",
    "dev-mail",
    "backup",
    "gen-key",
    "media-status",
    "embed-status",
)
FIRST_SYNC_SECONDS = 120
# The index's provider column (iCloud is plain IMAP) back to the integration's name.
_PROVIDER_INTEGRATION = {"gmail": "gmail", "outlook": "outlook", "imap": "icloud"}
REVOKE_HINTS = {
    "gmail": "https://myaccount.google.com/permissions",
    "outlook": "https://account.live.com/consent/Manage",
    "icloud": "account.apple.com > Sign-In and Security > App-Specific Passwords",
    "gmail-imap": "https://myaccount.google.com/apppasswords (delete the SIFT app password)",
}


def add_commands(commands: Any) -> None:
    from .integrations import PROVIDERS

    connect = commands.add_parser("connect", help="sign in to a mailbox (interactive)")
    connect.add_argument("provider", choices=PROVIDERS)
    connect.add_argument(
        "--name", help="the mailbox's name, to connect several of one provider (default: provider)"
    )
    disconnect = commands.add_parser("disconnect", help="remove a mailbox and its emails")
    disconnect.add_argument("name", help="the mailbox's name (see mail-status)")
    disconnect.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    sync = commands.add_parser("sync", help="pull new email into the index (no LLM)")
    sync.add_argument("--only", metavar="NAME", help="only this mailbox")
    commands.add_parser("mail-status", help="connected mailboxes as JSON")
    search = commands.add_parser("mail-search", help="search the mail index from the terminal")
    search.add_argument("text", nargs="?", default="")
    search.add_argument("--sender")
    search.add_argument("--limit", type=int, default=10)
    dev = commands.add_parser("dev-mail", help="load the sample mailbox into a local index")
    dev.add_argument("--data-dir", type=Path, required=True)
    backup = commands.add_parser("backup", help="back up sift.db into <data_dir>/backups")
    backup.add_argument("--keep", type=int, default=14, help="backups to keep (default 14)")
    commands.add_parser("gen-key", help="print a new SIFT_SECRETS_KEY")
    commands.add_parser("media-status", help="stored attachments and chat files as JSON")
    commands.add_parser("embed-status", help="search by meaning: progress as JSON")


def run(args: argparse.Namespace) -> int:
    command = args.command
    if command == "gen-key":
        from .integrations.secrets import generate_key

        print(generate_key())
        return 0
    if command == "dev-mail":
        return _dev_mail(args.data_dir)
    try:
        settings = SyncSettings()
    except ValidationError as exc:
        problems = "; ".join(
            f"SIFT_{'_'.join(str(p) for p in e['loc']).upper()}: {e['msg']}"
            for e in exc.errors(include_input=False, include_url=False)
        )
        print(f"sift: configuration error: {problems}", file=sys.stderr)
        return EXIT_CONFIG
    _setup_logging(settings)
    if command == "sync":
        return _sync(settings, args.only)
    if command == "connect":
        return asyncio.run(_connect(settings, args.provider, args.name or args.provider))
    if command == "disconnect":
        return _disconnect(settings, args.name, assume_yes=args.yes)
    if command == "mail-status":
        return _mail_status(settings)
    if command == "media-status":
        return _media_status(settings)
    if command == "embed-status":
        return _embed_status(settings)
    if command == "mail-search":
        return _mail_search(settings, args.text, args.sender, args.limit)
    if command == "backup":
        return backup(settings.data_dir, keep=args.keep)
    raise AssertionError(command)


def _setup_logging(settings: SyncSettings) -> None:
    from .logs import setup_logging

    secrets = [
        settings.secrets_key.get_secret_value() if settings.secrets_key else "",
        settings.gmail_client_secret.get_secret_value() if settings.gmail_client_secret else "",
        os.environ.get("AWS_SECRET_ACCESS_KEY", ""),  # S3 access, when it uses a key
    ]
    setup_logging(secrets=[s for s in secrets if s])


def _sync(settings: SyncSettings, only: str | None) -> int:
    from .integrations.secrets import SecretsUnavailable
    from .sync import SyncBusy, sync_all, sync_lock

    try:
        with sync_lock(settings):
            summary = asyncio.run(sync_all(settings, only=only))
    except SyncBusy:
        print("sift: another sync is running; skipping this one", file=sys.stderr)
        return 0
    except SecretsUnavailable as exc:
        print(f"sift: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    if not summary:
        if only:
            print(f"No mailbox named {only!r} is connected (see `make mail-status`).")
            return 1
        print("No mailbox is connected. Run `make connect-gmail-imap` (or gmail, outlook, icloud).")
        return 0
    print(json.dumps(summary, indent=2))
    return 1 if any(result["error"] for result in summary.values()) else 0


async def _connect(settings: SyncSettings, provider: str, name: str) -> int:
    from .integrations import (
        ConnectorContext,
        check_account_name,
        integration_of,
        provider_module,
    )
    from .integrations.base import ConnectIO, SyncError
    from .integrations.secrets import SecretsUnavailable
    from .mail.index import MailIndex
    from .sync import new_http_client, open_secrets, sync_all, sync_lock

    try:
        check_account_name(name, provider)
    except ValueError as exc:
        print(f"sift: {exc}", file=sys.stderr)
        return 1
    module = provider_module(provider)
    io = ConnectIO(say=print, ask=input, ask_secret=getpass.getpass)
    try:
        secrets = open_secrets(settings)
        with sync_lock(settings, wait=True):
            existing = integration_of(secrets, name)
            if existing is not None and existing != provider:
                print(
                    f"sift: the mailbox {name!r} is already a {existing} mailbox. Pick another"
                    f" NAME, or remove it first with `make disconnect NAME={name}`.",
                    file=sys.stderr,
                )
                return 1
            async with new_http_client() as http:
                ctx = ConnectorContext(settings=settings, secrets=secrets, http=http)
                address = await module.connect(ctx, io, account=name)
                connector = module.build(ctx, account=name)
            index = MailIndex.open(settings.index_path)
            try:
                previous = next((a for a in index.overview() if a.id == connector.account_id), None)
                if (
                    previous is not None
                    and previous.address
                    and address
                    and previous.address.lower() != address.lower()
                ):
                    # A different mailbox under the same name: its emails and cursor must go,
                    # or the old mailbox's emails stay and the new one is never backfilled.
                    removed = index.remove_account(connector.account_id)
                    print(
                        f"Replaced {previous.address}: its {removed} emails were removed from"
                        " the index."
                    )
                index.ensure_account(
                    connector.account_id, connector.provider, connector.display_name
                )
                if address:
                    index.set_address(connector.account_id, address)
            finally:
                index.close()
    except (SyncError, SecretsUnavailable) as exc:
        print(f"sift: {exc}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nsift: cancelled", file=sys.stderr)
        return 1
    print(f"\nConnected {connector.display_name}{f' ({address})' if address else ''}.")
    print(
        f"Fetching the newest emails now (up to {FIRST_SYNC_SECONDS // 60} minutes). The"
        " sift-sync timer continues every 10 minutes until the backfill is done."
    )
    first = settings.model_copy(update={"sync_max_seconds": FIRST_SYNC_SECONDS})
    with sync_lock(settings, wait=True):
        summary = await sync_all(first, only=name, secrets=secrets)
    result = summary.get(name, {})
    print(
        f"Indexed {result.get('upserted', 0)} emails so far."
        + (f" Sync error: {result['error']}" if result.get("error") else "")
    )
    return 0


def _disconnect(settings: SyncSettings, name: str, *, assume_yes: bool) -> int:
    from .integrations import ACCOUNT_NAME, integration_of, secret_name
    from .integrations.secrets import SecretsUnavailable
    from .mail.index import MailIndex
    from .sync import open_secrets, sync_lock

    if not ACCOUNT_NAME.fullmatch(name):
        print(f"sift: {name!r} is not a mailbox name (see `make mail-status`)", file=sys.stderr)
        return 1
    if not assume_yes:
        answer = input(f"Forget the {name} sign-in and delete its emails from the index? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("Nothing changed.")
            return 1
    try:
        secrets = open_secrets(settings)
        with sync_lock(settings, wait=True):
            integration = integration_of(secrets, name)
            had_secret = secrets.delete(secret_name(name))
            index = MailIndex.open(settings.index_path)
            try:
                if integration is None:  # no sign-in left: the index still knows the provider
                    provider = next((a.provider for a in index.overview() if a.id == name), None)
                    integration = _PROVIDER_INTEGRATION.get(provider or "", None)
                removed = index.remove_account(name)
            finally:
                index.close()
    except SecretsUnavailable as exc:
        print(f"sift: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    if not had_secret and not removed and integration is None:
        print(f"sift: no mailbox named {name!r} (see `make mail-status`)", file=sys.stderr)
        return 1
    revoke = REVOKE_HINTS.get(integration or "")
    print(
        f"Disconnected {name}: {'credentials deleted, ' if had_secret else ''}{removed} emails"
        " removed from the index." + (f" Also revoke SIFT's access at {revoke}." if revoke else "")
    )
    return 0


def _mail_status(settings: SyncSettings) -> int:
    from .mail.index import MailIndex

    index = MailIndex.open_readonly(settings.index_path)
    if index is None:
        print("[]")
        return 0
    try:
        accounts = index.overview()
    finally:
        index.close()

    def iso(value: datetime | None) -> str | None:
        return value.isoformat() if value else None

    print(
        json.dumps(
            [
                {
                    "id": a.id,
                    "display_name": a.display_name,
                    "address": a.address,
                    "messages": a.messages,
                    "oldest": iso(a.oldest),
                    "newest": iso(a.newest),
                    "last_success_at": iso(a.last_success_at),
                    "last_error": a.last_error,
                }
                for a in accounts
            ],
            indent=2,
        )
    )
    return 0


def _embed_status(settings: SyncSettings) -> int:
    """Counts only: emails, stretches of chat and files, how many have vectors, the model,
    whether the service runs."""
    from .chats.index import ChatIndex
    from .mail.index import MailIndex
    from .media.index import MediaIndex
    from .semantic.chat_pass import HEAD_MARK
    from .semantic.mail_pass import digest
    from .semantic.media_pass import SOURCE as MEDIA_SOURCE
    from .semantic.store import VectorReader

    index = MailIndex.open_readonly(settings.index_path)
    emails = 0
    if index is not None:
        try:
            emails = index.message_count()
        finally:
            index.close()
    chat_index = ChatIndex.open_readonly(settings.chat_index_path)
    chunks = 0
    heads: dict[str, str] = {}
    if chat_index is not None:
        try:
            chunks = chat_index.chunk_count()
            heads = {chat: digest([head]) for chat, head in chat_index.chat_heads().items()}
        finally:
            chat_index.close()
    media_index = MediaIndex.open_readonly(settings.media_index_path)
    files = 0
    if media_index is not None:
        try:
            files = media_index.row_count()
        finally:
            media_index.close()
    reader = VectorReader(settings.vectors_path)
    try:
        embedded = reader.count("mail")
        chats_embedded = reader.count("chat")
        files_embedded = reader.count(MEDIA_SOURCE)
        marks = reader.marks(HEAD_MARK)
        model = reader.model_id
    finally:
        reader.close()
    # Chats whose name or note changed since their stretches were embedded (a new note).
    # Before the first pass with notes no chat has a mark: nothing to report then.
    renamed = sum(1 for chat, mark in heads.items() if chat in marks and marks[chat] != mark)
    print(
        json.dumps(
            {
                "enabled": settings.embed != "off",
                "socket": settings.embed_socket.exists(),
                "model": model,
                "emails": emails,
                "emails_with_vectors": embedded,
                "pending": max(emails - embedded, 0),
                "chat_conversations": chunks,
                "chat_conversations_with_vectors": chats_embedded,
                "chat_pending": max(chunks - chats_embedded, 0),
                "chats_to_embed_again": renamed,
                "files": files,  # each appearance: a photo, an attachment, a file in a chat
                "files_with_vectors": files_embedded,
                "files_pending": max(files - files_embedded, 0),
                "vectors_bytes": _file_bytes(settings.vectors_path),
            },
            indent=2,
        )
    )
    return 0


def _media_status(settings: SyncSettings) -> int:
    from .media.index import MediaIndex

    status: dict[str, Any] = {
        "store": settings.media_store,
        "bucket": settings.media_bucket or None,
        "files": 0,
        "original_bytes": 0,
        "preview_bytes": _tree_bytes(settings.media_previews_dir),
        "large_bytes": _tree_bytes(settings.media_large_dir),
        "large_pending": 0,  # files stored before large copies existed, not caught up yet
        "index_bytes": _file_bytes(settings.media_index_path),
        "by_kind": [],
        "photos": {},  # the photo library: items and originals kept, by kind
    }
    index = MediaIndex.open_readonly(settings.media_index_path)
    if index is not None:
        try:
            rows = index.overview()
            status["large_pending"] = index.large_pending()
            photos = index.photo_counts()
        finally:
            index.close()
        status["photos"] = {
            kind: {"items": items, "originals_kept": kept}
            for kind, (items, kept) in sorted(photos.items())
        }
        status["files"] = sum(r.files for r in rows)
        status["original_bytes"] = sum(r.bytes for r in rows)
        status["by_kind"] = [
            {
                "source": r.source,
                "kind": r.kind,
                "files": r.files,
                "appearances": r.appearances,
                "bytes": r.bytes,
            }
            for r in rows
        ]
    print(json.dumps(status, indent=2))
    return 0


def _file_bytes(path: Path) -> int:
    total = 0
    for suffix in ("", "-wal", "-shm"):
        try:
            total += path.with_name(path.name + suffix).stat().st_size
        except OSError:
            pass
    return total


def _tree_bytes(root: Path) -> int:
    total = 0
    for folder, _dirs, files in os.walk(root):
        for name in files:
            try:
                total += os.stat(os.path.join(folder, name)).st_size
            except OSError:
                pass
    return total


def _mail_search(settings: SyncSettings, text: str, sender: str | None, limit: int) -> int:
    from .mail.index import MailIndex, MailQuery

    index = MailIndex.open_readonly(settings.index_path)
    if index is None:
        print("sift: no mail index yet", file=sys.stderr)
        return 1
    try:
        result = index.search(MailQuery(text=text or None, sender=sender), limit=limit)
    finally:
        index.close()
    print(f"{result.total} match{'es' if result.total != 1 else ''}")
    for hit in result.hits:
        print(f"{hit.key}\t{hit.date:%Y-%m-%d}\t{hit.sender.display()}\t{hit.subject}")
    return 0


def _dev_mail(data_dir: Path) -> int:
    from .mail.demo import load_demo_mailbox

    count = load_demo_mailbox(data_dir / "index.db")
    print(f"Loaded {count} sample emails into {data_dir / 'index.db'} (account 'demo').")
    return 0


def backup(data_dir: Path, *, keep: int = 14, now: datetime | None = None) -> int:
    """Online backup of sift.db (safe while the service runs), checked, then old ones pruned."""
    source_path = data_dir / "sift.db"
    if not source_path.exists():
        print(f"sift: {source_path} does not exist; nothing to back up", file=sys.stderr)
        return 0
    target_dir = data_dir / "backups"
    target_dir.mkdir(mode=0o700, exist_ok=True)
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%d-%H%M%S")
    final = target_dir / f"sift-{stamp}.db"
    partial = target_dir / f".sift-{stamp}.db.partial"
    source = sqlite3.connect(f"file:{source_path}?mode=ro", uri=True)
    target = sqlite3.connect(partial)
    try:
        try:
            source.backup(target)
            verdict = target.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            target.close()
            source.close()
    except BaseException:
        partial.unlink(missing_ok=True)  # no half-written copy left behind
        raise
    if verdict != "ok":
        partial.unlink(missing_ok=True)
        print(f"sift: backup failed the integrity check: {verdict}", file=sys.stderr)
        return 1
    os.chmod(partial, 0o600)
    os.replace(partial, final)
    backups = sorted(target_dir.glob("sift-*.db"))
    for old in backups[: max(0, len(backups) - max(1, keep))]:
        old.unlink(missing_ok=True)
    print(
        f"Backed up to {final} ({final.stat().st_size} bytes); keeping {min(len(backups), keep)}."
    )
    return 0
