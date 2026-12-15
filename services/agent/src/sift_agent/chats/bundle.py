"""Moving chats and their files from the owner's Mac to the server in one SSH session.

The Mac (`collect-whatsapp`) runs `import-bundle` on the server over SSH and talks to it
through the pipe. First the server says hello:

    {"t": "hello", "store": "s3" | "local" | "off", "max_bytes": N}

Then the Mac sends records: one JSON line, then the byte blocks its "sizes" announce.

- {"t": "chat", "chat": ID, "sizes": [n]}: n bytes of a sift-chat/1 payload.
- {"t": "file", "chat": ID, "ref", "sha256", "date" (ms), "sender", "name", "caption",
  "mime", "sizes": [n, m]}: the file, then its thumbnail (m may be 0).
- {"t": "files", "chat": ID, "refs": [...]}: every file the chat still has.
- {"t": "end"}

The server answers each stored record with an {"t": "ok", ...} line, and ends with
{"t": "done", ...}.

The Mac remembers only what the server acknowledged, so a broken connection loses nothing:
the next run sends the rest. Everything the Mac sends is checked as untrusted input: sizes,
ids, hashes and types. No LLM is involved, and nothing here logs names, text or file names.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import IO, Any

from ..logs import log_fields

logger = logging.getLogger(__name__)

FORMAT = "sift-bundle/1"
MAX_HEADER_BYTES = 1024 * 1024
MAX_CHAT_BYTES = 256 * 1024 * 1024
MAX_THUMBNAIL_BYTES = 5 * 1024 * 1024
MAX_REFS = 1_000_000
_SHA = re.compile(r"[0-9a-f]{64}")
_REF = re.compile(r"[\x21-\x7e]{1,200}")  # printable ASCII: stanza ids, "pk123"


class BundleError(ValueError):
    """The stream is not a valid bundle. The message never contains content."""


# ----- framing -----


def write_record(out: IO[bytes], header: dict[str, Any], *blocks: bytes) -> None:
    header = {**header, "sizes": [len(b) for b in blocks]} if blocks else header
    line = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode()
    out.write(line + b"\n")
    for block in blocks:
        out.write(block)


def read_record(
    src: IO[bytes], limits: Callable[[dict[str, Any]], list[int]]
) -> tuple[dict[str, Any], list[bytes]] | None:
    """The next record, or None at the end of the stream. `limits` gives the largest size
    allowed for each block of that kind of record."""
    line = src.readline(MAX_HEADER_BYTES + 1)
    if not line:
        return None
    if len(line) > MAX_HEADER_BYTES or not line.endswith(b"\n"):
        raise BundleError("record header too long or cut off")
    try:
        header = json.loads(line)
    except ValueError:
        raise BundleError("record header is not JSON") from None
    if not isinstance(header, dict) or not isinstance(header.get("t"), str):
        raise BundleError("record header has no type")
    sizes = header.get("sizes", [])
    allowed = limits(header)
    if (
        not isinstance(sizes, list)
        or len(sizes) > len(allowed)
        or not all(
            isinstance(n, int) and 0 <= n <= cap for n, cap in zip(sizes, allowed, strict=False)
        )
    ):
        raise BundleError(f"bad block sizes in a {header['t']!r} record")
    blocks = []
    for size in sizes:
        block = src.read(size)
        if len(block) != size:
            raise BundleError("the stream ended inside a record")
        blocks.append(block)
    return header, blocks


def send_line(out: IO[bytes], message: dict[str, Any]) -> None:
    out.write(json.dumps(message, separators=(",", ":")).encode() + b"\n")
    out.flush()


# ----- on the server -----


def import_bundle(settings: Any, src: IO[bytes], out: IO[bytes]) -> int:
    """`make collect-whatsapp`'s server side, as sift-sync. Returns the exit code."""
    from ..chatcli import CHAT_ID, parse_payload
    from ..media.index import MediaIndex, MediaRef
    from ..media.library import MediaConfigError, MediaLibrary, open_library
    from ..media.objects import ObjectStoreError
    from ..photos import server as photos
    from .index import ChatIndex

    store = settings.media_store
    try:
        library = open_library(settings)
    except MediaConfigError:
        logger.warning("media storage misconfigured; files are not accepted")
        library = MediaLibrary(
            MediaIndex.open(settings.media_index_path), previews=settings.media_previews_dir
        )
        store = "off"
    chats = ChatIndex.open(settings.chat_index_path)
    stats = {"chats": 0, "messages": 0, "files": 0, "new_files": 0, "forgotten": 0}
    photo_stats = photos.PhotoStats()
    titles = chats.chat_names()
    max_bytes = library.max_bytes

    def limits(header: dict[str, Any]) -> list[int]:
        photo_limits = photos.limits(header)
        if photo_limits is not None:
            return photo_limits
        kind = header.get("t")
        if kind == "chat":
            return [MAX_CHAT_BYTES]
        if kind == "file":
            return [max_bytes, MAX_THUMBNAIL_BYTES]
        return []

    def chat_of(header: dict[str, Any]) -> str:
        chat_id = header.get("chat")
        if not isinstance(chat_id, str) or not CHAT_ID.fullmatch(chat_id):
            raise BundleError("bad chat id")
        return chat_id

    code = 0
    removed = 0
    try:
        send_line(
            out,
            {
                "t": "hello",
                "format": FORMAT,
                "store": store,
                "max_bytes": max_bytes,
                "photos": True,
                "photo_list_parts": True,
            },
        )
        while True:
            record = read_record(src, limits)
            if record is None:
                raise BundleError("the stream ended without an end record")
            header, blocks = record
            kind = header["t"]
            if kind == "end":
                break
            if photos.limits(header) is not None:
                try:
                    send_line(out, photos.handle(header, blocks, library, photo_stats, store=store))
                except photos.PhotoRecordError as exc:
                    raise BundleError(str(exc)) from None
                continue
            if kind == "chat":
                chat_id = chat_of(header)
                if len(blocks) != 1:
                    raise BundleError("a chat record carries one block")
                try:
                    chat = parse_payload(json.loads(blocks[0]))
                except (ValueError, TypeError, KeyError) as exc:
                    raise BundleError(f"not a parsed chat ({type(exc).__name__})") from None
                result = chats.replace_chat(
                    chat_id,
                    app=chat["app"],
                    title=chat["title"],
                    is_group=chat["is_group"],
                    me=chat["me"],
                    messages=chat["messages"],
                    history=chat["history"],
                )
                titles[chat_id] = chat["title"]
                stats["chats"] += 1
                stats["messages"] += result.messages
                send_line(out, {"t": "ok", "chat": chat_id, "messages": result.messages})
            elif kind == "file":
                chat_id = chat_of(header)
                if store == "off":
                    raise BundleError("media storage is off on the server; files not accepted")
                if chat_id not in titles:
                    raise BundleError("a file for a chat that was never imported")
                ref = header.get("ref")
                sha = header.get("sha256")
                if not isinstance(ref, str) or not _REF.fullmatch(ref):
                    raise BundleError("bad message ref")
                if not isinstance(sha, str) or not _SHA.fullmatch(sha) or not blocks:
                    raise BundleError("bad file hash")
                data = blocks[0]
                if hashlib.sha256(data).hexdigest() != sha:
                    raise BundleError("a file does not match its hash")
                date = header.get("date")
                if not isinstance(date, int):
                    raise BundleError("bad file date")
                added = library.add(
                    data,
                    MediaRef(
                        source="chat",
                        owner=chat_id,
                        ref=ref,
                        part="0",
                        date=datetime.fromtimestamp(date / 1000, UTC),
                        sender=_text(header.get("sender")),
                        name=_text(header.get("name")),
                        caption=_text(header.get("caption"), 1000),
                        title=titles[chat_id],
                    ),
                    mime=_text(header.get("mime"), 100) or None,
                    thumbnail=blocks[1] if len(blocks) > 1 and blocks[1] else None,
                )
                stats["files"] += 1
                stats["new_files"] += int(added.new)
                send_line(out, {"t": "ok", "chat": chat_id, "ref": ref})
            elif kind == "files":
                chat_id = chat_of(header)
                refs = header.get("refs")
                if not isinstance(refs, list) or len(refs) > MAX_REFS:
                    raise BundleError("bad file list")
                keep = {r for r in refs if isinstance(r, str)}
                gone = library.index.refs("chat", chat_id) - keep
                if gone:
                    stats["forgotten"] += library.index.remove_refs("chat", chat_id, gone)
                send_line(out, {"t": "ok", "chat": chat_id, "files": len(keep)})
            else:
                raise BundleError(f"unknown record type {kind!r}")
    except BundleError as exc:
        send_line(out, {"t": "error", "error": str(exc)})
        code = 1
    except ObjectStoreError:
        logger.warning("media upload failed during a chat import")
        send_line(out, {"t": "error", "error": "uploading a file to media storage failed"})
        code = 1
    finally:
        try:
            removed = library.collect_garbage() if store != "off" else 0
            library.index.optimize()
            chats.optimize()
        finally:
            library.index.close()
            chats.close()
    photo_counts = {f"photo_{k}": v for k, v in photo_stats.counts().items() if v}
    logger.info(
        "chat bundle imported", extra=log_fields(removed_files=removed, **stats, **photo_counts)
    )
    send_line(out, {"t": "done", **stats, **photo_counts, "removed_files": removed})
    return code


def _text(value: Any, limit: int = 300) -> str:
    return value[:limit] if isinstance(value, str) else ""
