"""What the server keeps of a media file: its kind, a small preview and the text in it.

Images: the preview is the photo turned upright (EXIF) and shrunk to at most 512 px, as WebP,
and a large copy of at most 1600 px (when the photo is bigger than its preview) for the app's
full-screen view and for the agent to read small print. PDFs: the preview is page 1, large
copies are the first 10 pages, and the text is the text layer of the first pages (no OCR here:
a scanned PDF has none). Plain text files: the text. Anything else (video, audio, Office
files) is stored with its details only for now.

Files are untrusted input: every decoder runs inside try/except, images over 80 megapixels
are refused (decompression bombs), and a file that cannot be read is still stored, with no
preview.
"""

from __future__ import annotations

import io
import logging
import mimetypes
from dataclasses import dataclass
from typing import Any, Literal

from ..logs import log_fields
from ..mail.sanitize import sanitize_text

logger = logging.getLogger(__name__)

MediaKind = Literal["image", "video", "audio", "pdf", "document", "other"]
PREVIEW_PX = 512
PREVIEW_QUALITY = 70
LARGE_PX = 1600
LARGE_QUALITY = 80
LARGE_PDF_PAGES = 10
MAX_PIXELS = 80_000_000
TEXT_MAX_CHARS = 20_000
PDF_TEXT_PAGES = 20

_DOCUMENT_TYPES = {
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.ms-powerpoint",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/rtf",
    "text/plain",
    "text/csv",
    "text/markdown",
}
_TEXT_TYPES = {"text/plain", "text/csv", "text/markdown"}


@dataclass(frozen=True, slots=True)
class Derived:
    kind: MediaKind
    mime: str
    width: int | None = None
    height: int | None = None
    pages: int | None = None
    preview: bytes | None = None  # WebP
    text: str = ""
    large: tuple[bytes, ...] = ()  # WebP, one per page (a photo has one); empty: none needed


def guess_mime(name: str, mime: str | None = None) -> str:
    """The declared type when it is specific, otherwise a guess from the file name."""
    declared = (mime or "").split(";")[0].strip().lower()
    if declared and declared != "application/octet-stream":
        return declared
    guessed, _ = mimetypes.guess_type(name or "")
    return (guessed or declared or "application/octet-stream").lower()


def kind_of(mime: str) -> MediaKind:
    if mime == "application/pdf":
        return "pdf"
    if mime.startswith("image/"):
        return "image"
    if mime.startswith("video/"):
        return "video"
    if mime.startswith("audio/"):
        return "audio"
    if mime in _DOCUMENT_TYPES:
        return "document"
    return "other"


def derive(data: bytes, *, name: str = "", mime: str | None = None, large: bool = True) -> Derived:
    """Never raises: a file that cannot be decoded keeps its kind and gets no preview.
    `large=False` skips the large copies (a thumbnail only needs its preview)."""
    found = guess_mime(name, mime)
    kind = kind_of(found)
    try:
        if kind == "image":
            return _image(data, found, large=large)
        if kind == "pdf":
            return _pdf(data, found, large=large)
        if found in _TEXT_TYPES:
            text = data[: TEXT_MAX_CHARS * 4].decode("utf-8", "replace")
            return Derived(kind, found, text=_clean(text))
    except Exception as exc:  # a broken or hostile file: keep the original, skip the rest
        logger.info("media not decoded", extra=log_fields(kind=kind, error=type(exc).__name__))
    return Derived(kind, found)


def large_copies(data: bytes, *, name: str = "", mime: str | None = None) -> tuple[bytes, ...]:
    """Only the large copies of a file already stored (the sync job's catch-up for files kept
    before large copies existed). Never raises: empty when there is nothing to make."""
    return derive(data, name=name, mime=mime).large


def _image(data: bytes, mime: str, *, large: bool = True) -> Derived:
    from PIL import Image, ImageOps

    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    side = LARGE_PX if large else PREVIEW_PX * 2
    with Image.open(io.BytesIO(data)) as image:
        width, height = image.size
        image.draft("RGB", (side, side))  # JPEG: decode smaller, faster
        upright = ImageOps.exif_transpose(image)
        if upright.mode not in ("RGB", "RGBA"):
            upright = upright.convert("RGBA" if "A" in upright.getbands() else "RGB")
        copies: tuple[bytes, ...] = ()
        if large and max(upright.size) > PREVIEW_PX:
            upright.thumbnail((LARGE_PX, LARGE_PX))
            copies = (_webp(upright, LARGE_QUALITY),)
        upright.thumbnail((PREVIEW_PX, PREVIEW_PX))
        preview = _webp(upright, PREVIEW_QUALITY)
    if (width, height) != (0, 0) and _turned(data):
        width, height = height, width
    return Derived("image", mime, width=width, height=height, preview=preview, large=copies)


def _webp(image: Any, quality: int) -> bytes:
    out = io.BytesIO()
    image.save(out, "WEBP", quality=quality)
    return out.getvalue()


def _turned(data: bytes) -> bool:
    """True when the photo's EXIF orientation turns it a quarter (the stored size is swapped)."""
    from PIL import Image

    try:
        with Image.open(io.BytesIO(data)) as image:
            return image.getexif().get(0x0112) in (5, 6, 7, 8)
    except Exception:
        return False


def _pdf(data: bytes, mime: str, *, large: bool = True) -> Derived:
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(data)
    try:
        pages = len(pdf)
        preview = None
        width = height = None
        copies: list[bytes] = []
        if pages:
            page = pdf[0]
            try:
                w, h = page.get_size()
                width, height = round(w), round(h)
                scale = PREVIEW_PX / max(w, h, 1)
                image = page.render(scale=scale).to_pil()
                preview = _webp(image.convert("RGB"), PREVIEW_QUALITY)
            finally:
                page.close()
        for number in range(min(pages, LARGE_PDF_PAGES) if large else 0):
            page = pdf[number]
            try:
                w, h = page.get_size()
                scale = LARGE_PX / max(w, h, 1)
                if max(w, h) * scale * min(w, h) * scale > MAX_PIXELS:
                    break  # an absurd page shape: keep the pages before it
                image = page.render(scale=scale).to_pil()
                copies.append(_webp(image.convert("RGB"), LARGE_QUALITY))
            finally:
                page.close()
        parts: list[str] = []
        size = 0
        for number in range(min(pages, PDF_TEXT_PAGES)):
            page = pdf[number]
            try:
                textpage = page.get_textpage()
                try:
                    text = textpage.get_text_range()
                finally:
                    textpage.close()
            finally:
                page.close()
            parts.append(text)
            size += len(text)
            if size >= TEXT_MAX_CHARS:
                break
    finally:
        pdf.close()
    return Derived(
        "pdf",
        mime,
        width=width,
        height=height,
        pages=pages,
        preview=preview,
        text=_clean("\n\n".join(parts)),
        large=tuple(copies),
    )


def _clean(text: str) -> str:
    """The same cleaning as email text: links to their domain, one-time codes masked."""
    return sanitize_text(text.replace("\x00", ""), TEXT_MAX_CHARS, history=False)
