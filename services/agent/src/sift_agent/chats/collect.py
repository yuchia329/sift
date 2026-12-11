"""`make collect-whatsapp`, `collect-imessage`, `collect-line`, `collect-meta` and
`collect-google`, on the owner's Mac: send new and changed chats and histories, and their
files, from WhatsApp's or Messages' database, an iPhone backup's LINE data, Meta's data
download or Google Takeout to the server (protocol: bundle.py).

A chat is sent again whole when anything in it changed (the server replaces it); a file is
sent once. The Mac keeps what the server acknowledged in a small state file (chat keys are
hashes, so it holds no names or phone numbers), so an interrupted run resumes where it
stopped.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

from .bundle import MAX_THUMBNAIL_BYTES, write_record
from .exports import payload
from .model import ParsedChat
from .whatsapp_db import WaChat, WaFile

STATE_DIR = Path.home() / "Library" / "Application Support" / "SIFT"
STATE_PATH = STATE_DIR / "whatsapp-state.json"
IMESSAGE_STATE_PATH = STATE_DIR / "imessage-state.json"
LINE_STATE_PATH = STATE_DIR / "line-state.json"
META_STATE_PATH = STATE_DIR / "meta-state.json"
GOOGLE_STATE_PATH = STATE_DIR / "google-state.json"
HELLO_TIMEOUT_S = 180


@dataclass(slots=True)
class Planned:
    chat: WaChat
    send_chat: bool
    files: list[WaFile]


@dataclass(slots=True)
class CollectReport:
    chats: int = 0
    messages: int = 0
    files: int = 0
    file_bytes: int = 0
    skipped_large: int = 0
    unreadable: int = 0
    store: str = ""
    error: str | None = None
    server: dict[str, Any] = field(default_factory=dict)


def load_state(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {"version": 1, "chats": {}}
    if not isinstance(data, dict) or not isinstance(data.get("chats"), dict):
        return {"version": 1, "chats": {}}
    return data


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f)
    tmp.replace(path)


def plan(chats: list[WaChat], state: dict[str, Any], *, everything: bool = False) -> list[Planned]:
    planned = []
    for chat in chats:
        known = state["chats"].get(chat.key, {})
        sent = set(known.get("files", []))
        send_chat = everything or known.get("fp") != chat.fingerprint
        files = [f for f in chat.files if f.ref not in sent]
        if send_chat or files:
            planned.append(Planned(chat, send_chat, files))
    return planned


def chat_payload(chat: WaChat, *, me: str) -> bytes:
    parsed = ParsedChat(
        app=chat.app, title=chat.title, messages=chat.messages, history=chat.history
    )
    parsed.is_group = chat.is_group
    return json.dumps(
        payload(parsed, me=chat.me or me), ensure_ascii=False, separators=(",", ":")
    ).encode()


def send(
    planned: list[Planned],
    state: dict[str, Any],
    *,
    me: str,
    stdin: IO[bytes],
    stdout: IO[bytes],
    media: bool = True,
    progress: Callable[[str], None] = lambda line: None,
) -> CollectReport:
    """Talk to `import-bundle` through its stdin and stdout. Updates `state` with what the
    server acknowledged, even when the run fails part way."""
    report = CollectReport()
    acks: queue.Queue[dict[str, Any] | None] = queue.Queue()

    def reader() -> None:
        try:
            for line in stdout:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict) and isinstance(message.get("t"), str):
                    acks.put(message)
        finally:
            acks.put(None)

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    hello = _next(acks, HELLO_TIMEOUT_S)
    if hello is None or hello.get("t") != "hello":
        report.error = "the server did not answer (see the error above)"
        return report
    report.store = str(hello.get("store"))
    max_bytes = int(hello.get("max_bytes") or 0)
    with_files = media and report.store != "off"
    pending: dict[str, WaChat] = {}
    try:
        for item in planned:
            chat = item.chat
            pending[chat.chat_id] = chat
            if item.send_chat:
                write_record(stdin, {"t": "chat", "chat": chat.chat_id}, chat_payload(chat, me=me))
                report.chats += 1
                report.messages += len(chat.messages)
            if with_files:
                for file in item.files:
                    blocks = _read_file(file, max_bytes, report)
                    if blocks is None:
                        continue
                    data, thumbnail = blocks
                    write_record(
                        stdin,
                        {
                            "t": "file",
                            "chat": chat.chat_id,
                            "ref": file.ref,
                            "sha256": hashlib.sha256(data).hexdigest(),
                            "date": int(file.date.timestamp() * 1000),
                            "sender": file.sender,
                            "name": file.name,
                            "caption": file.caption,
                            "mime": file.mime,
                        },
                        data,
                        thumbnail,
                    )
                    report.files += 1
                    report.file_bytes += len(data)
                    if report.files % 100 == 0:
                        progress(f"sent {report.files} files ({report.file_bytes / 2**20:.0f} MB)")
                write_record(
                    stdin, {"t": "files", "chat": chat.chat_id, "refs": sorted(chat.file_refs)}
                )
            stdin.flush()
        write_record(stdin, {"t": "end"})
        stdin.flush()
    except (BrokenPipeError, ConnectionResetError):
        report.error = "the connection to the server closed"
    finally:
        try:
            stdin.close()
        except OSError:
            pass
    while (message := _next(acks, None)) is not None:
        _apply(message, pending, state, report)
    thread.join(timeout=5)
    if not with_files and media and report.store == "off":
        progress(
            "Files were not sent: media storage is off on the server (docs/media.md)."
            " They will be sent once it is on."
        )
    return report


def _apply(
    message: dict[str, Any],
    pending: dict[str, WaChat],
    state: dict[str, Any],
    report: CollectReport,
) -> None:
    kind = message.get("t")
    if kind == "error":
        report.error = str(message.get("error"))
        return
    if kind == "done":
        report.server = message
        return
    chat = pending.get(str(message.get("chat")))
    if kind != "ok" or chat is None:
        return
    known = state["chats"].setdefault(chat.key, {"files": []})
    if "messages" in message:
        known["fp"] = chat.fingerprint
    if "ref" in message:
        known.setdefault("files", []).append(str(message["ref"]))


def _read_file(file: WaFile, max_bytes: int, report: CollectReport) -> tuple[bytes, bytes] | None:
    if hasattr(file, "read"):  # a file inside an iPhone backup (line_db.LineFile)
        return _read_backup_file(file, max_bytes, report)
    try:
        if file.path.stat().st_size > max_bytes:
            report.skipped_large += 1
            return None
        data = file.path.read_bytes()
    except OSError:
        report.unreadable += 1
        return None
    thumbnail = b""
    if file.thumbnail is not None:
        try:
            if file.thumbnail.stat().st_size <= MAX_THUMBNAIL_BYTES:
                thumbnail = file.thumbnail.read_bytes()
        except OSError:
            thumbnail = b""
    elif file.mime.lower() in MAC_PREVIEW_TYPES:
        thumbnail = mac_preview(file.path)
    return data, thumbnail


def _read_backup_file(
    file: Any, max_bytes: int, report: CollectReport
) -> tuple[bytes, bytes] | None:
    from .ios_backup import BackupCryptoError

    if file.size > max_bytes:
        report.skipped_large += 1
        return None
    try:
        data = file.read()
    except (OSError, BackupCryptoError):
        report.unreadable += 1
        return None
    thumbnail = file.read_thumbnail()
    return data, thumbnail if len(thumbnail) <= MAX_THUMBNAIL_BYTES else b""


# iPhone photos: the server cannot decode HEIC, so the Mac sends a JPEG with them, big enough
# for the server to make both the preview and the large copy (1600 px) from it.
MAC_PREVIEW_TYPES = {"image/heic", "image/heif"}
MAC_PREVIEW_PX = 1600


def mac_preview(path: Path) -> bytes:
    """A JPEG of the photo made by macOS's own `sips`; empty when that fails."""
    if sys.platform != "darwin":
        return b""
    with tempfile.TemporaryDirectory(prefix="sift-preview-") as folder:
        out = Path(folder) / "preview.jpg"
        try:
            subprocess.run(
                [
                    "/usr/bin/sips",
                    "-s",
                    "format",
                    "jpeg",
                    "-Z",
                    str(MAC_PREVIEW_PX),
                    str(path),
                    "--out",
                    str(out),
                ],
                check=True,
                capture_output=True,
                timeout=60,
            )
            data = out.read_bytes()
        except (OSError, subprocess.SubprocessError):
            return b""
    return data if len(data) <= MAX_THUMBNAIL_BYTES else b""


def _next(acks: queue.Queue[dict[str, Any] | None], timeout: float | None) -> dict[str, Any] | None:
    try:
        return acks.get(timeout=timeout)
    except queue.Empty:
        return None


def run_remote(
    host: str,
    command: str,
    planned: list[Planned],
    state: dict[str, Any],
    *,
    me: str,
    media: bool,
    state_path: Path,
) -> CollectReport:
    process = subprocess.Popen(
        ["ssh", "-o", "ServerAliveInterval=30", host, command],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    assert process.stdin is not None and process.stdout is not None
    try:
        return send(
            planned,
            state,
            me=me,
            stdin=process.stdin,
            stdout=process.stdout,
            media=media,
            progress=lambda line: print(line, file=sys.stderr),
        )
    finally:
        save_state(state_path, state)
        try:
            process.wait(timeout=600)
        except subprocess.TimeoutExpired:
            process.kill()
