"""The attachment pass of the sync job: email attachments into the media library.

Runs after the mail passes, in what is left of the run's time, and only when media storage is
configured (SIFT_MEDIA_STORE). For each mailbox whose connector can read attachments:
1. Forget the files of emails no longer in the index (deleted at the provider), and of
   mailboxes no longer connected.
2. Take the emails with attachments that are not promotions or social notifications, newest
   first, that were not looked at yet, and hand each one's wanted attachments to the library
   (mail/attachments.py decides what is wanted).
3. Mark each email done, kept files or not, so it is read once. An upload failure stops the
   pass without marking that email: the next run tries it again.
Finally, files nothing points to any more are deleted from storage.

Never calls an LLM. Logs counts only: no file names, subjects or senders.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from ..integrations.base import AuthExpired, SyncError
from ..logs import log_fields
from ..media.index import MediaRef
from ..media.library import MediaLibrary
from ..media.objects import ObjectStoreError
from .index import MailIndex

logger = logging.getLogger(__name__)

BATCH = 50  # emails handed to a connector at a time


@dataclass(slots=True)
class AttachmentReport:
    emails: int = 0
    files: int = 0
    new_files: int = 0
    forgotten: int = 0
    complete: bool = True
    error: str | None = None
    by_account: dict[str, dict[str, Any]] = field(default_factory=dict)


async def collect_attachments(
    index: MailIndex,
    library: MediaLibrary,
    connectors: dict[str, Any],
    *,
    deadline: float,
    clock: Callable[[], float] = time.monotonic,
    all_accounts: bool = True,
) -> AttachmentReport:
    """`connectors`: account id -> its connector, for every connected mailbox (None for one
    that failed this run). With `all_accounts`, a mailbox missing from it was disconnected
    and its files are forgotten."""
    report = AttachmentReport()
    media = library.index
    if all_accounts:
        for owner in media.owners("mail") - set(connectors):  # disconnected mailboxes
            report.forgotten += media.forget_mail(owner)
    readers = {
        account: connector
        for account, connector in connectors.items()
        if hasattr(connector, "read_attachments")
    }
    for position, (account, connector) in enumerate(readers.items()):
        indexed = index.provider_ids(account)
        gone = (media.refs("mail", account) | media.mail_done(account)) - indexed
        if gone:
            report.forgotten += media.forget_mail(account, gone)
        remaining = deadline - clock()
        if remaining <= 0:
            report.complete = False
            break
        account_deadline = clock() + remaining / (len(readers) - position)
        stats = await _collect_account(
            index, library, account, connector, deadline=account_deadline, clock=clock
        )
        report.by_account[account] = stats
        report.emails += stats["emails"]
        report.files += stats["files"]
        report.new_files += stats["new_files"]
        if stats["error"]:
            report.error = stats["error"]
        if not stats["complete"]:
            report.complete = False
    removed = library.collect_garbage()
    logger.info(
        "attachment pass",
        extra=log_fields(
            emails=report.emails,
            files=report.files,
            new_files=report.new_files,
            forgotten=report.forgotten,
            removed_files=removed,
            complete=report.complete,
        ),
    )
    return report


async def _collect_account(
    index: MailIndex,
    library: MediaLibrary,
    account: str,
    connector: Any,
    *,
    deadline: float,
    clock: Callable[[], float],
) -> dict[str, Any]:
    stats: dict[str, Any] = {
        "emails": 0,
        "files": 0,
        "new_files": 0,
        "complete": True,
        "error": None,
    }
    done = library.index.mail_done(account)
    todo = [c for c in index.attachment_candidates(account) if c.provider_id not in done]
    if not todo:
        return stats
    by_id = {c.provider_id: c for c in todo}

    def out_of_time() -> bool:
        return clock() >= deadline

    try:
        for batch in _batched(todo, BATCH):
            if out_of_time():
                stats["complete"] = False
                break
            finished: list[str] = []
            seen: set[str] = set()
            try:
                async for provider_id, attachments in connector.read_attachments(
                    [c.provider_id for c in batch],
                    max_bytes=library.max_bytes,
                    out_of_time=out_of_time,
                ):
                    seen.add(provider_id)
                    candidate = by_id.get(provider_id)
                    if candidate is None:
                        continue
                    for number, attachment in enumerate(attachments or []):
                        added = library.add(
                            attachment.data,
                            MediaRef(
                                source="mail",
                                owner=account,
                                ref=provider_id,
                                part=str(number),
                                date=candidate.date,
                                sender=candidate.sender,
                                name=attachment.name,
                                title=candidate.subject,
                            ),
                            mime=attachment.mime,
                        )
                        stats["files"] += 1
                        stats["new_files"] += int(added.new)
                    finished.append(provider_id)
                    stats["emails"] += 1
            finally:
                if finished:
                    library.index.mark_mail_done(account, finished)
            if out_of_time():
                stats["complete"] = False
                break
            # The connector went through the batch: an email it did not answer for (an id it
            # cannot read) is done too, or it would be asked for on every run.
            skipped = [c.provider_id for c in batch if c.provider_id not in seen]
            if skipped:
                library.index.mark_mail_done(account, skipped)
    except ObjectStoreError as exc:
        stats["complete"] = False
        stats["error"] = str(exc)
        logger.warning("attachment upload failed", extra=log_fields(account=account))
    except (AuthExpired, SyncError) as exc:
        stats["complete"] = False
        stats["error"] = str(exc)
    except Exception as exc:  # a bug must not stop the mail sync's summary
        logger.exception("attachment pass crashed", extra=log_fields(account=account))
        stats["complete"] = False
        stats["error"] = f"internal error ({type(exc).__name__})"
    return stats


def _batched[T](items: list[T], size: int) -> Iterable[list[T]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]
