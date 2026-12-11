"""Which email attachments are worth keeping, and reading them out of a raw email.

Kept: photos, PDFs, Office documents and text files up to the media size limit, from emails
that are not promotions or social notifications (mail/classify.py). Skipped:
- logos, signature images, tracking pixels and other small inline images (an inline image
  under 50 KB, or any image under 10 KB);
- calendar invites, contact cards, signatures (.p7s), winmail.dat, archives and executables:
  nothing to look at or search, or nothing safe to open.

The bytes go to the media library (media/library.py), which uploads them.
"""

from __future__ import annotations

from dataclasses import dataclass
from email import policy
from email.message import Message
from email.parser import BytesParser

from ..media.derive import guess_mime, kind_of

SKIPPED_CATEGORIES = frozenset({"promotions", "social"})
INLINE_IMAGE_MIN_BYTES = 50 * 1024
IMAGE_MIN_BYTES = 10 * 1024
_SKIPPED_TYPES = {
    "text/calendar",
    "application/ics",
    "text/vcard",
    "text/x-vcard",
    "application/pkcs7-signature",
    "application/x-pkcs7-signature",
    "application/pgp-signature",
    "application/ms-tnef",
    "application/vnd.ms-tnef",
    "message/delivery-status",
    "message/rfc822",
}
_SKIPPED_NAMES = (".ics", ".vcf", ".p7s", ".asc", ".sig", "winmail.dat")
_WANTED_KINDS = {"image", "pdf", "document"}


@dataclass(frozen=True, slots=True)
class Attachment:
    name: str
    mime: str
    data: bytes
    inline: bool = False


@dataclass(frozen=True, slots=True)
class AttachmentInfo:
    """What a provider says about an attachment before it is downloaded."""

    name: str
    mime: str
    size: int
    inline: bool = False


def wants_email(category: str | None) -> bool:
    return category not in SKIPPED_CATEGORIES


def wanted(info: AttachmentInfo, *, max_bytes: int) -> bool:
    name = (info.name or "").lower()
    mime = guess_mime(name, info.mime)
    if mime in _SKIPPED_TYPES or name.endswith(_SKIPPED_NAMES):
        return False
    if kind_of(mime) not in _WANTED_KINDS:
        return False
    if info.size <= 0 or info.size > max_bytes:
        return False
    if kind_of(mime) == "image":
        if info.size < IMAGE_MIN_BYTES:
            return False
        if info.inline and info.size < INLINE_IMAGE_MIN_BYTES:
            return False
    return True


def extract(raw: bytes, *, max_bytes: int) -> list[Attachment]:
    """The wanted attachments of a whole RFC 822 message. Never raises on bad input."""
    try:
        message = BytesParser(policy=policy.default).parsebytes(raw)
    except Exception:
        return []
    found: list[Attachment] = []
    for part in _parts(message):
        if part.is_multipart():
            continue
        try:
            disposition = (part.get_content_disposition() or "").lower()
            name = part.get_filename() or ""
            mime = part.get_content_type().lower()
        except Exception:
            continue
        if disposition != "attachment" and not name and not mime.startswith("image/"):
            continue  # a body part, not a file
        if disposition != "attachment" and mime in ("text/plain", "text/html"):
            continue
        try:
            data = part.get_payload(decode=True) or b""
        except Exception:
            continue
        if not isinstance(data, bytes):
            continue
        inline = disposition == "inline" or (
            disposition != "attachment" and bool(part["content-id"])
        )
        info = AttachmentInfo(name, mime, len(data), inline)
        if wanted(info, max_bytes=max_bytes):
            found.append(
                Attachment(name or _default_name(mime), guess_mime(name, mime), data, inline)
            )
    return found


def _parts(message: Message) -> list[Message]:
    try:
        return list(message.walk())
    except Exception:  # deeply nested or broken MIME
        return []


def _default_name(mime: str) -> str:
    return {
        "application/pdf": "document.pdf",
        "image/jpeg": "image.jpg",
        "image/png": "image.png",
    }.get(mime, "attachment")
