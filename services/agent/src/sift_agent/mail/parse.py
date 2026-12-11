"""Turn raw email into MailItem fields: RFC 822 bytes, address headers, HTML bodies."""

from __future__ import annotations

import email.utils
import logging
import re
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from email import policy
from email.header import decode_header, make_header
from email.message import EmailMessage, Message
from email.parser import BytesParser
from html.parser import HTMLParser

from .classify import classify
from .model import Address, MailItem

logger = logging.getLogger(__name__)

_MESSAGE_ID = re.compile(r"<([^<>\s]+)>")
_SHORT_PLAIN = 40  # a text/plain part shorter than this is usually "view this email online"
# Longer address headers skip the email package's parser: it is quadratic on some malformed
# values (0.7 s for 10,000 characters). The older splitter is fast and, used on raw text, safe.
_ADDRESS_PARSER_MAX = 4_000
_EPOCH = datetime.fromtimestamp(0, UTC)  # the date of an email that has none
_EARLIEST = datetime(1980, 1, 1, tzinfo=UTC)  # an older Date header comes from a broken clock
_CLOCK_SKEW = timedelta(days=1)  # how far a Date header may run ahead of the server's date


def decode_text_header(value: object) -> str:
    """A header as clean text, tolerant of broken encodings."""
    if value is None:
        return ""
    text = str(value)
    if "=?" in text:
        try:
            text = str(make_header(decode_header(text)))
        except Exception:
            pass
    return " ".join(text.split())


def parse_addresses(values: str | Iterable[str] | None) -> list[Address]:
    """The addresses of From/To/Cc header values, raw (RFC 2047 encoded) or decoded.

    Each address comes from its addr-spec alone and only display names are decoded, so an
    encoded comma or "@" in a name can neither split an address nor pose as one. Never raises.
    """
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    addresses: list[Address] = []
    for value in values:
        unfolded = str(value).replace("\r", "").replace("\n", "")
        for name, addr in _split_addresses(unfolded):
            name = " ".join(name.split()).strip("'\" ")
            addr = addr.strip().lower()
            if name or addr:
                addresses.append(Address(name=name, email=addr))
    return addresses


def _split_addresses(value: str) -> list[tuple[str, str]]:
    """(display name, address) pairs; the address is empty when the header gave none."""
    if len(value) <= _ADDRESS_PARSER_MAX:
        try:
            parsed = policy.default.header_factory("to", value).addresses
        except Exception:  # deep nesting, or a bug of the parser: use the older splitter
            pass
        else:
            pairs = [
                (a.display_name, a.addr_spec) if a.domain else (a.display_name or a.username, "")
                for a in parsed
            ]
            return _with_comment_names(value, pairs)
    return _split_addresses_legacy(value)


def _split_addresses_legacy(value: str) -> list[tuple[str, str]]:
    try:
        pairs = email.utils.getaddresses([value])
    except Exception:  # RecursionError on deeply nested comments, for one
        return []
    return [
        (decode_text_header(name), addr) if "@" in addr else (decode_text_header(name or addr), "")
        for name, addr in pairs
    ]


def _with_comment_names(value: str, pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Names from old-style comments ("jane@x.com (Jane Doe)"), which the parser ignores."""
    if "(" not in value or all(name for name, _ in pairs):
        return pairs
    names = {addr.lower(): name for name, addr in _split_addresses_legacy(value) if name and addr}
    return [(name or names.get(addr.lower(), ""), addr) for name, addr in pairs]


def message_ids(value: str | None) -> list[str]:
    return _MESSAGE_ID.findall(value or "")


def parse_date(value: str | None, fallback: datetime | None = None) -> datetime:
    """The Date header, or `fallback` (the server's received date) when it is missing or wrong.

    A Date header is wrong before 1980, or more than a day after the fallback (after now when
    there is none). The result always lies between 1970 and tomorrow, so it converts safely to
    UTC, to a Unix timestamp and to any time zone.
    """
    now = datetime.now(UTC)
    received = None if fallback is None else _clamp_date(fallback, now)
    header = _header_date(value)
    if header is None or header < _EARLIEST:
        return received or _EPOCH
    if received is None or received < _EARLIEST:  # nothing better to compare with
        return min(header, now)  # no email comes from the future
    if header - received > _CLOCK_SKEW:
        return received
    return _clamp_date(header, now)


def _header_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _clamp_date(value: datetime, now: datetime) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return max(_EPOCH, min(value, now + _CLOCK_SKEW))


def parse_rfc822(
    raw: bytes,
    *,
    provider_id: str,
    fallback_date: datetime | None = None,
    folder: str | None = None,
    labels: Iterable[str] = (),
    unread: bool | None = None,
    is_from_me: bool = False,
) -> MailItem:
    """Parse a whole (or partially fetched) RFC 822 message. Never raises on bad input."""
    message = BytesParser(policy=policy.default).parsebytes(raw)
    subject = decode_text_header(_header(message, "subject"))
    senders = parse_addresses(_header_values(message, "from"))
    references = message_ids(_header(message, "references"))
    in_reply_to = message_ids(_header(message, "in-reply-to"))
    own_ids = message_ids(_header(message, "message-id"))
    own_id = own_ids[0] if own_ids else None
    thread_root = (references or in_reply_to or own_ids or [None])[0]
    body, attachments = extract_body(message)
    sender = senders[0] if senders else None
    return MailItem(
        provider_id=provider_id,
        date=parse_date(_header(message, "date"), fallback_date),
        subject=subject,
        sender=sender,
        to=parse_addresses(_header_values(message, "to")),
        cc=parse_addresses(_header_values(message, "cc")),
        body=body,
        thread_id=thread_root,
        message_id=own_id,
        folder=folder,
        labels=list(labels),
        attachment_names=attachments,
        has_attachments=bool(attachments),
        is_from_me=is_from_me,
        unread=unread,
        category=classify(_headers(message), sender=sender, subject=subject),
    )


def _headers(message: Message) -> dict[str, str]:
    """Lowercase header names to their first raw value (for mail/classify.py)."""
    found: dict[str, str] = {}
    try:
        for key, value in message.raw_items():
            found.setdefault(key.lower(), str(value)[:500])
    except Exception:  # never let one odd header break a sync
        pass
    return found


def _header(message: Message, name: str) -> str | None:
    try:
        value = message.get(name)
    except Exception:  # a malformed header can raise while it is parsed lazily
        return None
    return None if value is None else str(value)


def _header_values(message: Message, name: str) -> list[str]:
    """Every value of a header; the raw text when the email package cannot parse one."""
    try:
        return [str(value) for value in message.get_all(name, [])]
    except Exception:  # e.g. RecursionError on deeply nested comments in an address header
        return [_unescape(str(v)) for key, v in message.raw_items() if key.lower() == name]


def _unescape(text: str) -> str:
    """Raw header text with its undecodable bytes (kept as surrogates) made printable."""
    return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def extract_body(message: Message) -> tuple[str, list[str]]:
    """The best plain-text body, and the attachment file names."""
    plain: list[str] = []
    html: list[str] = []
    attachments: list[str] = []
    for part in message.walk():
        if part.is_multipart():
            continue
        filename = _filename(part)
        disposition = (part.get_content_disposition() or "").lower()
        content_type = part.get_content_type()
        if filename or disposition == "attachment":
            if filename:
                attachments.append(filename)
            continue
        if content_type == "text/plain":
            plain.append(_part_text(part))
        elif content_type == "text/html":
            html.append(_part_text(part))
    plain_text = "\n\n".join(p for p in plain if p.strip())
    if len(plain_text.strip()) >= _SHORT_PLAIN or not html:
        return plain_text, attachments
    return html_to_text("\n".join(html)), attachments


def _filename(part: Message) -> str | None:
    try:
        name = part.get_filename()
    except Exception:
        return None
    return decode_text_header(name) if name else None


def _part_text(part: Message) -> str:
    if isinstance(part, EmailMessage):
        try:
            content = part.get_content()
            if isinstance(content, str):
                return content
        except Exception:  # unknown charset, broken transfer encoding, truncated part
            pass
    payload = part.get_payload(decode=True)
    if isinstance(payload, bytes):
        charset = part.get_content_charset() or "utf-8"
        try:
            return payload.decode(charset, errors="replace")
        except LookupError:
            return payload.decode("utf-8", errors="replace")
    return payload if isinstance(payload, str) else ""


_SKIP_TAGS = frozenset({"script", "style", "head", "title", "noscript", "template", "svg"})
_BLOCK_TAGS = frozenset(
    {
        "address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt",
        "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5",
        "h6", "header", "hr", "li", "main", "nav", "ol", "p", "pre", "section", "table",
        "tbody", "tfoot", "thead", "tr", "ul",
    }
)  # fmt: skip
# The text of these runs to their end tag whatever it holds (HTMLParser reads script and style
# that way, newer Pythons title too): an unclosed one would swallow the rest of the email.
_RAW_TEXT_OPEN = re.compile(r"<(script|style|title)(?=[\t\n\r\f />\x00]|$)", re.IGNORECASE)
_RAW_TEXT_CLOSE = re.compile(r"</\s*(script|style|title)\s*>", re.IGNORECASE)
_RAW_TEXT_STOP = re.compile(r"<|-->")
_SKIPPED_MARKUP = re.compile(
    r"<(/?)(head|noscript|template|svg)(?=[\t\n\r\f />\x00]|$)", re.IGNORECASE
)
_TAG_REST = re.compile(r"[^<>]*>?")


def _drop_unclosed_skips(html: str) -> str:
    """Remove the start tag of each skipped element (style, svg, …) that is never closed.

    A browser hides whatever follows an unclosed <style>; the index keeps it instead. The
    text right after an unclosed script, style or title (code, a page title) goes too.
    """
    last_close: dict[str, int] = {}
    for match in _RAW_TEXT_CLOSE.finditer(html):
        last_close[match.group(1).lower()] = match.start()
    cuts: list[tuple[int, int]] = []
    for match in _RAW_TEXT_OPEN.finditer(html):
        if match.start() > last_close.get(match.group(1).lower(), -1):
            stop = _RAW_TEXT_STOP.search(html, match.end())
            cuts.append((match.start(), stop.start() if stop else len(html)))
    open_starts: dict[str, list[int]] = {}
    for match in _SKIPPED_MARKUP.finditer(html):
        starts = open_starts.setdefault(match.group(2).lower(), [])
        if not match.group(1):
            starts.append(match.start())
        elif starts:
            starts.pop()
    for starts in open_starts.values():
        cuts.extend((start, _TAG_REST.match(html, start + 1).end()) for start in starts)
    if not cuts:
        return html
    kept: list[str] = []
    position = 0
    for start, end in sorted(cuts):
        if start > position:
            kept.append(html[position:start])
        position = max(position, end)
    kept.append(html[position:])
    return "".join(kept)


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "body":
            self._skip_depth = 0  # whatever <head> left open ends here: its end tag is optional
        elif tag in _SKIP_TAGS:
            self._skip_depth += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")
            if tag == "li":
                self.parts.append("- ")
        elif tag == "a":
            href = dict(attrs).get("href") or ""
            if href.lower().startswith("mailto:"):
                self.parts.append(" ")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("br", "hr"):
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    """Readable text from an HTML email. Link targets are dropped; their text is kept."""
    parser = _TextExtractor()
    try:
        parser.feed(_drop_unclosed_skips(html))
        parser.close()
    except Exception:  # HTMLParser is lenient, but never let a body break a sync
        logger.debug("html parse failed", exc_info=True)
    text = "".join(parser.parts)
    lines = (" ".join(line.split()) for line in text.split("\n"))
    return "\n".join(line for line in lines if line)  # compact: no blank lines
