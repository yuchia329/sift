"""Email attachments: which are kept, reading them over IMAP and Graph, and the sync's pass."""

from __future__ import annotations

import asyncio
import io
import time
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from sift_agent.config import SyncSettings
from sift_agent.integrations import ConnectorContext, gmail_imap
from sift_agent.integrations.secrets import SecretStore, generate_key, parse_key
from sift_agent.mail.attachment_sync import collect_attachments
from sift_agent.mail.attachments import Attachment, AttachmentInfo, extract, wanted
from sift_agent.mail.index import MailIndex
from sift_agent.mail.model import Address, MailItem
from sift_agent.media.index import MediaIndex, MediaQuery
from sift_agent.media.library import MediaLibrary
from sift_agent.media.objects import LocalObjectStore, ObjectStoreError

from .media_samples import PDF
from .test_integration_gmail_imap import ALL_MAIL, GmailServer
from .test_integration_gmail_imap import connect as connect_gmail
from .test_integration_gmail_imap import run_sync as sync_gmail
from .test_integration_outlook import FakeGraph, message, secret_store
from .test_integration_outlook import run_sync as sync_outlook

MB = 1024 * 1024


def photo(seed: int = 0, size: int = 900) -> bytes:
    """A JPEG of noise: large enough (well over 50 KB) not to look like a logo."""
    image = Image.effect_noise((size, size), 60 + seed).convert("RGB")
    out = io.BytesIO()
    image.save(out, "JPEG", quality=95)
    return out.getvalue()


def logo() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (40, 40), "blue").save(out, "PNG")
    return out.getvalue()


def email_with(subject: str, *files: tuple[str, str, bytes, bool]) -> bytes:
    """An email with files: (name, mime, data, inline)."""
    message = EmailMessage()
    message["From"] = "Dana <dana@maplegrove.example>"
    message["To"] = "me@gmail.com"
    message["Subject"] = subject
    message["Date"] = "Mon, 10 Mar 2025 10:00:00 +0000"
    message["Message-ID"] = f"<{abs(hash(subject))}@maplegrove.example>"
    message.set_content("Please see the attached.")
    for name, mime, data, inline in files:
        maintype, subtype = mime.split("/")
        message.add_attachment(
            data,
            maintype=maintype,
            subtype=subtype,
            filename=name,
            disposition="inline" if inline else "attachment",
        )
    return message.as_bytes()


def library_at(path: Path) -> MediaLibrary:
    return MediaLibrary(
        MediaIndex.open(path / "media.db"),
        previews=path / "media" / "previews",
        objects=LocalObjectStore(path / "objects"),
    )


def names(library: MediaLibrary) -> list[str]:
    return sorted(h.name for h in library.index.search(MediaQuery(), limit=50).hits)


def objects(path: Path) -> int:
    return len([p for p in (path / "objects").rglob("*") if p.is_file()])


# ----- what is kept -----


def test_extract_keeps_documents_and_photos_and_skips_the_rest() -> None:
    raw = email_with(
        "Lease",
        ("lease.pdf", "application/pdf", PDF, False),
        ("IMG_1.jpg", "image/jpeg", photo(), False),
        ("logo.png", "image/png", logo(), True),
        ("invite.ics", "text/calendar", b"BEGIN:VCALENDAR", False),
        ("smime.p7s", "application/pkcs7-signature", b"x" * 2000, False),
        ("archive.zip", "application/zip", b"PK" + b"x" * 5000, False),
    )

    found = extract(raw, max_bytes=100 * MB)

    assert [(a.name, a.mime) for a in found] == [
        ("lease.pdf", "application/pdf"),
        ("IMG_1.jpg", "image/jpeg"),
    ]
    assert found[0].data == PDF


@pytest.mark.parametrize(
    ("info", "expected"),
    [
        (AttachmentInfo("a.pdf", "application/octet-stream", 2_000), True),
        (AttachmentInfo("scan.jpg", "image/jpeg", 300_000, inline=True), True),  # a pasted photo
        (AttachmentInfo("sig.png", "image/png", 30_000, inline=True), False),  # signature logo
        (AttachmentInfo("pixel.gif", "image/gif", 43), False),
        (AttachmentInfo("big.pdf", "application/pdf", 200 * MB), False),
        (AttachmentInfo("notes.docx", "", 40_000), True),
        (AttachmentInfo("clip.mp4", "video/mp4", 5 * MB), False),
        (AttachmentInfo("winmail.dat", "application/ms-tnef", 9_000), False),
    ],
)
def test_wanted(info: AttachmentInfo, expected: bool) -> None:
    assert wanted(info, max_bytes=100 * MB) is expected


def test_extract_survives_garbage() -> None:
    assert extract(b"\x00\xff not an email", max_bytes=MB) == []


# ----- Gmail over IMAP -----


@pytest.fixture
def gmail(tmp_path: Path) -> tuple[SyncSettings, SecretStore, GmailServer, MailIndex]:
    settings = SyncSettings(data_dir=tmp_path, secrets_key=generate_key(), mail_backfill_days=365)
    assert settings.secrets_key is not None
    store = SecretStore(
        settings.credentials_path, parse_key(settings.secrets_key.get_secret_value())
    )
    server = GmailServer()
    server.folder("INBOX")
    server.folder(ALL_MAIL, "\\All", "\\HasNoChildren")
    index = MailIndex.open(settings.index_path)
    index.ensure_account("gmail-imap", "imap", "Gmail")
    connect_gmail(settings, store, server)
    return settings, store, server, index


def collect(
    settings: SyncSettings,
    store: SecretStore,
    server: GmailServer,
    index: MailIndex,
    library: MediaLibrary,
) -> Any:
    async def go() -> Any:
        async with httpx.AsyncClient() as http:
            ctx = ConnectorContext(settings=settings, secrets=store, http=http)
            connector = gmail_imap.build(ctx, session_factory=server.open)
            return await collect_attachments(
                index,
                library,
                {"gmail-imap": connector},
                deadline=float("inf"),
                clock=time.monotonic,
            )

    return asyncio.run(go())


def test_gmail_attachments_are_kept_once_and_forgotten_with_their_email(
    gmail: tuple[SyncSettings, SecretStore, GmailServer, MailIndex], tmp_path: Path
) -> None:
    settings, store, server, index = gmail
    lease = server.add(
        email_with(
            "Your lease",
            ("lease.pdf", "application/pdf", PDF, False),
            ("logo.png", "image/png", logo(), True),
        ),
        "\\Inbox",
        tab="updates",
    )
    server.add(
        email_with("Spring sale", ("lookbook.jpg", "image/jpeg", photo(1), False)),
        "\\Inbox",
        tab="promotions",
    )
    server.add(email_with("Hike", ("IMG_9.jpg", "image/jpeg", photo(2), False)), "\\Inbox")
    sync_gmail(index, settings, store, server)
    library = library_at(tmp_path)

    report = collect(settings, store, server, index, library)

    assert names(library) == ["IMG_9.jpg", "lease.pdf"]  # not the promotion, not the logo
    assert (report.emails, report.files, report.complete) == (2, 2, True)
    hit = library.index.search(MediaQuery(text="renewal")).hits[0]
    assert (hit.title, hit.sender) == ("Your lease", "Dana <dana@maplegrove.example>")
    assert objects(tmp_path) == 2

    server.commands.clear()
    collect(settings, store, server, index, library)
    assert not [c for c in server.commands if c.startswith("FETCH WHOLE")]  # read once

    del server.folders[ALL_MAIL].messages[lease]
    sync_gmail(index, settings, store, server)
    report = collect(settings, store, server, index, library)

    assert names(library) == ["IMG_9.jpg"]
    assert report.forgotten == 1 and objects(tmp_path) == 1


# ----- Outlook, end to end through the sync job -----


@pytest.fixture
def outlook_settings(tmp_path: Path) -> SyncSettings:
    return SyncSettings(
        data_dir=tmp_path,
        secrets_key=generate_key(),
        outlook_client_id="client-id",
        mail_backfill_days=30,
        media_store="local",
    )


@pytest.fixture
def outlook_store(outlook_settings: SyncSettings) -> SecretStore:
    secrets = secret_store(outlook_settings)
    secrets.put(
        "account:outlook",
        {
            "refresh_token": "refresh-1",
            "access_token": "access-0",
            "expires_at": time.time() + 3600,
            "address": "me@outlook.com",
        },
    )
    return secrets


def attachment(
    aid: str, name: str, mime: str, data: bytes, *, inline: bool = False
) -> tuple[dict[str, Any], bytes]:
    return (
        {
            "@odata.type": "#microsoft.graph.fileAttachment",
            "id": aid,
            "name": name,
            "contentType": mime,
            "size": len(data),
            "isInline": inline,
        },
        data,
    )


def test_outlook_attachments_reach_media_through_the_sync(
    outlook_settings: SyncSettings, outlook_store: SecretStore
) -> None:
    graph = FakeGraph()
    graph.folder("f-inbox", "Inbox", wellknown="inbox")
    graph.put("f-inbox", message("m1", "Your lease", day=1, attachments=True))
    graph.attachments["m1"] = [
        attachment("a1", "lease.pdf", "application/pdf", PDF),
        attachment("a2", "logo.png", "image/png", logo(), inline=True),
        attachment("a3", "invite.ics", "text/calendar", b"BEGIN:VCALENDAR"),
    ]
    graph.put(
        "f-inbox",
        message(
            "m2",
            "50% off everything",
            day=1,
            attachments=True,
            sender=("Shop", "deals@shop.example"),
            headers={"List-Unsubscribe-Post": "List-Unsubscribe=One-Click"},
        ),
    )
    graph.attachments["m2"] = [attachment("b1", "lookbook.jpg", "image/jpeg", photo(3))]

    summary = sync_outlook(outlook_settings, outlook_store, graph)

    assert summary["outlook"]["error"] is None
    media = MediaIndex.open_readonly(outlook_settings.media_index_path)
    assert media is not None
    hits = media.search(MediaQuery(), limit=10).hits
    assert [(h.name, h.kind, h.stored) for h in hits] == [("lease.pdf", "pdf", True)]
    downloads = [r.url.path for r in graph.requests if r.url.path.endswith("$value")]
    assert downloads == ["/v1.0/me/messages/m1/attachments/a1/$value"]  # only the wanted one
    stored = [p for p in outlook_settings.media_objects_dir.rglob("*") if p.is_file()]
    assert len(stored) == 1 and stored[0].read_bytes() == PDF

    graph.requests.clear()
    sync_outlook(outlook_settings, outlook_store, graph)
    assert not [r for r in graph.requests if "/attachments" in r.url.path]  # each email once


# ----- the pass -----


class FakeReader:
    """A connector that hands out prepared attachments."""

    def __init__(self, files: dict[str, list[Attachment]]) -> None:
        self.files = files
        self.asked: list[str] = []

    async def read_attachments(
        self, provider_ids: Sequence[str], *, max_bytes: int, out_of_time: Any
    ) -> AsyncIterator[tuple[str, list[Attachment] | None]]:
        for provider_id in provider_ids:
            if out_of_time():
                return
            self.asked.append(provider_id)
            yield provider_id, self.files.get(provider_id, [])


def mail_index(tmp_path: Path, *accounts: str) -> MailIndex:
    index = MailIndex.open(tmp_path / "index.db")
    now = datetime(2025, 3, 10, tzinfo=UTC)
    for account in accounts:
        index.ensure_account(account, "imap", account)
        index.upsert(
            account,
            [
                MailItem(
                    provider_id=f"{account}-{n}",
                    date=now - timedelta(days=n),
                    subject=f"Email {n}",
                    sender=Address("Dana", "dana@example.com"),
                    has_attachments=True,
                    category="personal",
                )
                for n in range(3)
            ],
        )
    return index


def run(index: MailIndex, library: MediaLibrary, connectors: dict[str, Any], **kw: Any) -> Any:
    kw.setdefault("deadline", float("inf"))
    kw.setdefault("clock", time.monotonic)
    return asyncio.run(collect_attachments(index, library, connectors, **kw))


def test_a_failed_upload_is_retried_on_the_next_run(tmp_path: Path) -> None:
    index = mail_index(tmp_path, "gmail")
    library = library_at(tmp_path)
    files = {"gmail-0": [Attachment("a.pdf", "application/pdf", PDF)]}
    real_put = library.objects.put  # type: ignore[union-attr]

    def fail(key: str, data: bytes) -> None:
        raise ObjectStoreError("S3 upload failed (EndpointConnectionError)")

    library.objects.put = fail  # type: ignore[method-assign,union-attr]
    report = run(index, library, {"gmail": FakeReader(files)})
    assert report.error and not report.complete
    assert "gmail-0" not in library.index.mail_done("gmail")

    library.objects.put = real_put  # type: ignore[method-assign,union-attr]
    report = run(index, library, {"gmail": FakeReader(files)})
    assert report.complete and names(library) == ["a.pdf"]


def test_a_disconnected_mailbox_loses_its_files_but_a_failing_one_keeps_them(
    tmp_path: Path,
) -> None:
    index = mail_index(tmp_path, "gmail", "outlook")
    library = library_at(tmp_path)
    run(
        index,
        library,
        {
            "gmail": FakeReader({"gmail-0": [Attachment("g.pdf", "application/pdf", PDF)]}),
            "outlook": FakeReader({"outlook-0": [Attachment("o.jpg", "image/jpeg", photo())]}),
        },
    )
    assert names(library) == ["g.pdf", "o.jpg"]

    run(index, library, {"gmail": FakeReader({}), "outlook": None})  # outlook failed this run
    assert names(library) == ["g.pdf", "o.jpg"]

    report = run(index, library, {"gmail": FakeReader({})})  # outlook disconnected
    assert names(library) == ["g.pdf"] and report.forgotten == 1
    assert objects(tmp_path) == 1

    report = run(index, library, {}, all_accounts=False)  # `sync ACCOUNT=…` forgets nothing
    assert names(library) == ["g.pdf"]


def test_out_of_time_stops_and_the_next_run_continues(tmp_path: Path) -> None:
    index = mail_index(tmp_path, "gmail")
    library = library_at(tmp_path)
    reader = FakeReader({})

    def clock() -> float:  # the time runs out once the first email has been read
        return 5.0 if reader.asked else 0.0

    report = run(index, library, {"gmail": reader}, deadline=1.0, clock=clock)

    assert not report.complete and reader.asked == ["gmail-0"]
    report = run(index, library, {"gmail": reader})
    assert report.complete and reader.asked == ["gmail-0", "gmail-1", "gmail-2"]
