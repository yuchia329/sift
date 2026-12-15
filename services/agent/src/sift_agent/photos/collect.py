"""`make collect-photos`, on the owner's Mac: their photo library (iCloud Photos) to the
server, new and changed items only.

For each photo or video (photokit-helper, helper.py):

- a 1600 px JPEG, which Photos fetches from iCloud at that size when the original is not on
  the Mac (a video's poster frame);
- the text in it (Vision, on the Mac), kept as read;
- for a video: up to 12 key frames (scene changes) and a transcript of its speech
  (whisper.cpp, transcribe.py), from a medium-quality copy read in a temporary folder;
- what Photos knows of it (osxphotos, apple.py): people named, place, labels, albums, caption.

These go to the server's `import-bundle` over SSH as photo records (photos/server.py). The
Mac remembers what the server acknowledged (`photos-state.json`, keyed by hashes of Photos'
ids), so a run can stop at any time and the next goes on. An item whose image is unchanged but
whose details changed (a face named later) sends its details only.

Never read: the Hidden album, Recently Deleted, iCloud Shared Albums from other people. The
shared part of an iCloud Shared Photo Library is read, as it is part of the library.

`ORIGINALS=1` then copies each original to the bucket: the Mac downloads it from iCloud, asks
the server for a presigned upload for that one object, PUTs it straight to S3 and deletes its
copy. No AWS key reaches the Mac.

Nothing here prints or logs names, places or text, except PREVIEW=1, which shows a few items
to the owner and sends nothing. CHECK=1 prints counts and timings only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import queue
import random
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

from ..chats.bundle import write_record
from ..chats.collect import HELLO_TIMEOUT_S, STATE_DIR, load_state, save_state
from .apple import AppleInfo, AppleReport, AppleUnavailable, read_library
from .helper import HelperError, PhotoHelper, build
from .transcribe import TranscribeError, Transcriber, fetch_models

STATE_PATH = STATE_DIR / "photos-state.json"
PIPELINE = 1  # raise to send every image again (a change in how images are made)
IMAGE_PX = 1600
MAX_FRAMES = 12
CLOUD_BATCH = 500
SAVE_EVERY = 50
RECONNECTS = 5
LIST_PART = 5000  # ids per photo-list record: ~200 KB, well under the 1 MB header limit
_MIMES = {
    "public.heic": "image/heic",
    "public.heif": "image/heif",
    "public.jpeg": "image/jpeg",
    "public.png": "image/png",
    "com.compuserve.gif": "image/gif",
    "public.tiff": "image/tiff",
    "com.adobe.raw-image": "image/x-adobe-dng",
    "com.apple.quicktime-movie": "video/quicktime",
    "public.mpeg-4": "video/mp4",
    "com.apple.m4v-video": "video/x-m4v",
}


# ----- the library -----


@dataclass(slots=True)
class LibraryItem:
    uuid: str
    local_id: str
    kind: str  # photo | video | screenshot | screen_recording
    subtypes: tuple[str, ...]
    created: int  # ms
    modified: int  # ms
    width: int
    height: int
    duration: float
    favorite: bool
    apple: AppleInfo | None = None
    cloud_id: str | None = None

    @property
    def video(self) -> bool:
        return self.kind in ("video", "screen_recording")

    def details(self) -> dict[str, Any]:
        """What the server keeps besides the image (the details-only record)."""
        apple = self.apple
        subtypes = list(self.subtypes)
        return {
            "ref": self.uuid,
            "date": self.created or self.modified,
            "kind": self.kind,
            "subtypes": [s for s in subtypes if s not in ("screenshot", "screen_recording")],
            "duration": round(self.duration, 2) if self.video else None,
            "favorite": self.favorite,
            "cloud_id": self.cloud_id,
            "name": apple.name if apple else "",
            "caption": apple.caption if apple else "",
            "people": list(apple.people) if apple else [],
            "place": apple.place if apple else "",
            "labels": list(apple.labels) if apple else [],
            "albums": list(apple.albums) if apple else [],
            "bytes": apple.size if apple else 0,
            "width": self.width,
            "height": self.height,
            "mime": _MIMES.get(apple.uti, "") if apple else "",
        }


def library_items(
    helper: PhotoHelper, apple: dict[str, AppleInfo] | None
) -> tuple[list[LibraryItem], dict[str, int]]:
    """The items to collect, newest first, and how many were left out and why."""
    items: list[LibraryItem] = []
    left_out = {"hidden": 0, "deleted": 0, "shared album": 0, "audio or other": 0}
    for raw in helper.items():
        uuid = str(raw.get("uuid") or "")
        if not uuid:
            continue
        info = apple.get(uuid) if apple is not None else None
        if raw.get("kind") not in ("image", "video"):
            left_out["audio or other"] += 1
            continue
        if info is not None and info.hidden:
            left_out["hidden"] += 1
            continue
        if info is not None and info.in_trash:
            left_out["deleted"] += 1
            continue
        if info is not None and info.shared_album:
            left_out["shared album"] += 1
            continue
        subtypes = tuple(str(s) for s in raw.get("subtypes") or [])
        if raw.get("kind") == "video":
            kind = "screen_recording" if "screen_recording" in subtypes else "video"
        else:
            kind = "screenshot" if "screenshot" in subtypes else "photo"
        if raw.get("burst"):
            subtypes += ("burst",)
        items.append(
            LibraryItem(
                uuid=uuid,
                local_id=str(raw.get("id") or uuid),
                kind=kind,
                subtypes=subtypes,
                created=_ms(raw.get("created")),
                modified=_ms(raw.get("modified")),
                width=int(raw.get("width") or 0),
                height=int(raw.get("height") or 0),
                duration=float(raw.get("duration") or 0),
                favorite=bool(raw.get("favorite")),
                apple=info,
            )
        )
    return items, left_out


def add_cloud_ids(helper: PhotoHelper, items: list[LibraryItem]) -> None:
    """The cloud id of each item, so the iPhone can open the same photo (in batches: Apple
    says the mapping is expensive)."""
    for start in range(0, len(items), CLOUD_BATCH):
        batch = items[start : start + CLOUD_BATCH]
        try:
            found = helper.call("cloud_ids", ids=[i.local_id for i in batch]).get("map") or {}
        except HelperError:
            continue
        for item in batch:
            value = found.get(item.local_id)
            item.cloud_id = value if isinstance(value, str) and value else None


# ----- what to send -----


def state_key(uuid: str) -> str:
    return hashlib.sha256(uuid.encode()).hexdigest()[:32]


def image_signature(item: LibraryItem) -> str:
    raw = f"{PIPELINE}|{item.modified}|{item.width}|{item.height}|{item.kind}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def details_signature(item: LibraryItem) -> str:
    """The details as the server keeps them, without the cloud id: the run looks that up
    only for items it sends, after planning (a missing one is tracked as `cid`)."""
    details = item.details()
    details.pop("cloud_id", None)
    raw = json.dumps(details, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


@dataclass(slots=True)
class Plan:
    full: list[LibraryItem] = field(default_factory=list)  # image and details
    details: list[LibraryItem] = field(default_factory=list)  # details only
    unchanged: int = 0


def plan(items: list[LibraryItem], state: dict[str, Any], *, everything: bool = False) -> Plan:
    known = state.setdefault("photos", {})
    result = Plan()
    for item in items:
        seen = known.get(state_key(item.uuid))
        if everything or not isinstance(seen, dict) or seen.get("img") != image_signature(item):
            result.full.append(item)
        elif seen.get("meta") != details_signature(item) or seen.get("cid") is False:
            result.details.append(item)  # changed, or sent before its cloud id was known
        else:
            result.unchanged += 1
    return result


# ----- making a record -----


@dataclass(slots=True)
class Prepared:
    item: LibraryItem
    header: dict[str, Any]
    blocks: tuple[bytes, ...] = ()
    seconds: float = 0.0
    error: str | None = None


class Maker:
    """Turns library items into photo records; one helper per worker thread."""

    def __init__(
        self,
        binary: Path | Callable[[], PhotoHelper],
        *,
        transcriber: Transcriber | None,
        ocr: bool = True,
        frames: int = MAX_FRAMES,
    ) -> None:
        """`binary`: the helper to start, or a function that gives a helper (tests)."""
        self._new_helper: Callable[[], PhotoHelper] = (
            binary if callable(binary) else (lambda: PhotoHelper(binary))
        )
        self._local = threading.local()
        self._helpers: list[PhotoHelper] = []
        self._lock = threading.Lock()
        self._speech = threading.Lock()  # one transcription at a time (it uses the GPU)
        self.transcriber = transcriber
        self.ocr = ocr
        self.frames = frames

    def _helper(self) -> PhotoHelper:
        helper = getattr(self._local, "helper", None)
        if helper is None:
            helper = self._new_helper()
            self._local.helper = helper
            with self._lock:
                self._helpers.append(helper)
        return helper

    def close(self) -> None:
        with self._lock:
            for helper in self._helpers:
                helper.close()
            self._helpers.clear()

    def details_record(self, item: LibraryItem) -> Prepared:
        return Prepared(item, {"t": "photo_meta", **item.details()})

    def make(self, item: LibraryItem) -> Prepared:
        started = time.monotonic()
        try:
            return self._make(item, started)
        except (HelperError, TranscribeError, OSError) as exc:
            message = str(exc) if isinstance(exc, HelperError | TranscribeError) else "file error"
            return Prepared(item, {}, error=message, seconds=time.monotonic() - started)
        except Exception as exc:  # one item never ends a long run: counted, tried next run
            message = f"unexpected {type(exc).__name__}"
            return Prepared(item, {}, error=message, seconds=time.monotonic() - started)

    def _make(self, item: LibraryItem, started: float) -> Prepared:
        helper = self._helper()
        with tempfile.TemporaryDirectory(prefix="sift-photo-") as tmp:
            folder = Path(tmp)
            image_path = folder / "image.jpg"
            helper.call("render", id=item.local_id, out=str(image_path), size=IMAGE_PX)
            image = image_path.read_bytes()
            text = ""
            frames: list[bytes] = []
            times: list[float] = []
            language: str | None = None
            if item.video:
                video = helper.call(
                    "video", id=item.local_id, dir=str(folder / "video"), frames=self.frames
                )
                seen_lines: dict[str, None] = {}
                for frame in video.get("frames") or []:
                    path = Path(str(frame.get("path")))
                    frames.append(path.read_bytes())
                    times.append(float(frame.get("t") or 0))
                    if self.ocr:
                        for line in self._ocr(helper, path).splitlines():
                            seen_lines.setdefault(line.strip(), None)
                speech = ""
                audio = video.get("audio")
                if isinstance(audio, dict) and self.transcriber is not None:
                    with self._speech:
                        language, speech = self.transcriber.transcribe(
                            Path(str(audio.get("path"))), audio
                        )
                parts = []
                if speech:
                    parts.append("Speech:\n" + speech)
                on_screen = "\n".join(line for line in seen_lines if line)
                if on_screen:
                    parts.append("On screen:\n" + on_screen)
                text = "\n\n".join(parts)
            elif self.ocr:
                text = self._ocr(helper, image_path)
        header = {
            "t": "photo",
            **item.details(),
            "sha256": hashlib.sha256(image).hexdigest(),
            "frames": times,
            "text": text,
            "language": language,
        }
        return Prepared(item, header, (image, *frames), seconds=time.monotonic() - started)

    @staticmethod
    def _ocr(helper: PhotoHelper, path: Path) -> str:
        try:
            return str(helper.call("ocr", path=str(path)).get("text") or "")
        except HelperError:
            return ""


# ----- the server session -----


class ConnectionLost(RuntimeError):
    pass


class Session:
    """One `import-bundle` on the server, over SSH (or any pair of pipes, for tests)."""

    def __init__(
        self,
        stdin: IO[bytes],
        stdout: IO[bytes],
        process: subprocess.Popen[bytes] | None = None,
    ) -> None:
        self._stdin = stdin
        self._process = process
        self.acks: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._reader = threading.Thread(target=self._read, args=(stdout,), daemon=True)
        self._reader.start()
        hello = self._next(HELLO_TIMEOUT_S)
        if hello is None or hello.get("t") != "hello":
            raise ConnectionLost("the server did not answer (see the error above)")
        if not hello.get("photos"):
            raise ConnectionLost("the server is too old for photos: run make deploy first")
        self.store = str(hello.get("store"))
        self.list_parts = hello.get("photo_list_parts") is True

    @classmethod
    def ssh(cls, host: str, command: str) -> Session:
        process = subprocess.Popen(
            ["ssh", "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=6", host, command],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        assert process.stdin is not None and process.stdout is not None
        return cls(process.stdin, process.stdout, process)

    def _read(self, stdout: IO[bytes]) -> None:
        try:
            for line in stdout:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict) and isinstance(message.get("t"), str):
                    self.acks.put(message)
        finally:
            self.acks.put(None)

    def _next(self, timeout: float | None) -> dict[str, Any] | None:
        try:
            return self.acks.get(timeout=timeout)
        except queue.Empty:
            return None

    def send(self, header: dict[str, Any], *blocks: bytes) -> None:
        try:
            write_record(self._stdin, header, *blocks)
            self._stdin.flush()
        except (BrokenPipeError, ConnectionResetError, ValueError, OSError):
            raise ConnectionLost("the connection to the server closed") from None

    def pending(self) -> Iterator[dict[str, Any]]:
        """Answers that have arrived, without waiting."""
        while True:
            try:
                message = self.acks.get_nowait()
            except queue.Empty:
                return
            if message is None:
                self.acks.put(None)
                return
            yield message

    def request(
        self, header: dict[str, Any], answer: str, on_other: Callable[[dict[str, Any]], None]
    ) -> dict[str, Any]:
        """Send a record and wait for its answer; earlier answers go to `on_other`."""
        self.send(header)
        while True:
            message = self._next(600)
            if message is None:
                raise ConnectionLost("the server stopped answering")
            if message.get("t") == answer:
                return message
            if message.get("t") == "error":
                raise ConnectionLost(str(message.get("error")))
            on_other(message)

    def finish(self, on_message: Callable[[dict[str, Any]], None]) -> None:
        try:
            self.send({"t": "end"})
            self._stdin.close()
        except (ConnectionLost, OSError):
            pass
        while (message := self._next(900)) is not None:
            on_message(message)
        if self._process is not None:
            try:
                self._process.wait(timeout=600)
            except subprocess.TimeoutExpired:
                self._process.kill()


# ----- the run -----


@dataclass(slots=True)
class Report:
    sent: int = 0
    photos: int = 0
    videos: int = 0
    details: int = 0
    acked: int = 0
    failed: int = 0
    failures: dict[str, int] = field(default_factory=dict)
    bytes: int = 0
    seconds: float = 0.0
    forgotten: int = 0
    originals: int = 0
    original_bytes: int = 0
    originals_skipped: dict[str, int] = field(default_factory=dict)
    error: str | None = None
    server: dict[str, Any] = field(default_factory=dict)


class Run:
    """Sends prepared records and keeps the state in step with the server's answers."""

    def __init__(
        self,
        connect: Callable[[], Session],
        state: dict[str, Any],
        state_path: Path | None,
        progress: Callable[[str], None],
    ) -> None:
        self._connect = connect
        self.state = state
        self._state_path = state_path
        self.progress = progress
        self.report = Report()
        self._waiting: dict[str, LibraryItem] = {}
        self._since_save = 0
        self.session = self._open()

    def _open(self) -> Session:
        tries = 0
        while True:
            try:
                return self._connect()
            except ConnectionLost:
                tries += 1
                if tries > RECONNECTS:
                    raise
                time.sleep(min(60, 5 * tries))

    def send(self, prepared: Prepared) -> None:
        for attempt in range(RECONNECTS + 1):
            try:
                self.session.send(prepared.header, *prepared.blocks)
                break
            except ConnectionLost:
                if attempt == RECONNECTS:
                    raise
                self.progress("The connection closed; connecting again...")
                self.session = self._open()
        self._waiting[prepared.item.uuid] = prepared.item
        self.report.sent += 1
        self.report.bytes += sum(len(b) for b in prepared.blocks)
        if prepared.header.get("t") == "photo_meta":
            self.report.details += 1
        elif prepared.item.video:
            self.report.videos += 1
        else:
            self.report.photos += 1
        for message in self.session.pending():
            self.apply(message)

    def apply(self, message: dict[str, Any]) -> None:
        kind = message.get("t")
        if kind == "error":
            self.report.error = str(message.get("error"))
            return
        if kind == "done":
            self.report.server = message
            return
        if kind != "ok":
            return
        if "forgotten" in message:
            self.report.forgotten = int(message.get("forgotten") or 0)
            return
        if "listed" in message:  # a part of the photo list was taken
            return
        item = self._waiting.pop(str(message.get("photo")), None)
        if item is None:
            return
        known = self.state.setdefault("photos", {})
        key = state_key(item.uuid)
        if message.get("missing"):  # details for a photo the server does not have
            known.pop(key, None)
            return
        entry = known.setdefault(key, {})
        if "sha256" in message:
            entry["img"] = image_signature(item)
        entry["meta"] = details_signature(item)
        entry["cid"] = item.cloud_id is not None
        self.report.acked += 1
        self._since_save += 1
        if self._since_save >= SAVE_EVERY and self._state_path is not None:
            save_state(self._state_path, self.state)
            self._since_save = 0

    def send_list(self, uuids: list[str], *, prune: bool) -> None:
        """Every photo the library has: the server forgets the others. A record header can
        hold about 20,000 ids, so a bigger list goes in parts."""
        if len(uuids) > LIST_PART and not self.session.list_parts:
            self.progress(
                "The server is too old to take a list of this many photos: photos deleted in"
                " Photos are not removed from SIFT this run (make deploy, then run again)."
            )
            return
        parts = [uuids[i : i + LIST_PART] for i in range(0, len(uuids), LIST_PART)] or [[]]
        for number, part in enumerate(parts, 1):
            header: dict[str, Any] = {"t": "photos", "refs": part, "prune": prune}
            if number < len(parts):
                header["more"] = True
            self.session.send(header)
            for message in self.session.pending():
                self.apply(message)
            if self.report.error:
                return

    def expect(self, ref: str, item: LibraryItem) -> None:
        """An answer about this photo will come (an original's confirmation)."""
        self._waiting[ref] = item

    def finish(self) -> Report:
        self.session.finish(self.apply)
        if self._state_path is not None:
            save_state(self._state_path, self.state)
        return self.report


def send_all(run: Run, maker: Maker, work: Plan, *, workers: int) -> None:
    """Details-only records first (instant), then images, made by `workers` threads and sent
    as each is ready."""
    for item in work.details:
        run.send(maker.details_record(item))
    started = time.monotonic()
    done = 0
    in_flight: list[Future[Prepared]] = []
    items = iter(work.full)
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="photo") as pool:
        try:
            for item in items:
                in_flight.append(pool.submit(maker.make, item))
                if len(in_flight) >= workers * 2:
                    _send_next(run, in_flight.pop(0).result())
                    done += 1
                    _progress(run, done, len(work.full), started)
            while in_flight:
                _send_next(run, in_flight.pop(0).result())
                done += 1
                _progress(run, done, len(work.full), started)
        except BaseException:
            for future in in_flight:
                future.cancel()
            raise


def _send_next(run: Run, prepared: Prepared) -> None:
    if prepared.error:
        run.report.failed += 1
        run.report.failures[prepared.error] = run.report.failures.get(prepared.error, 0) + 1
        return
    run.send(prepared)


def _progress(run: Run, done: int, total: int, started: float) -> None:
    if done == 0 or (done % 25 and done != total):
        return
    each = (time.monotonic() - started) / done
    left = (total - done) * each
    run.progress(
        f"{done:,} of {total:,} made and sent ({run.report.failed} failed);"
        f" {each:.1f} s each; about {_duration(left)} left."
    )


def send_originals(
    run: Run,
    helper: PhotoHelper,
    items: dict[str, LibraryItem],
    *,
    limit: int | None,
    upload: Callable[[Path, str, dict[str, str]], None],
) -> None:
    """Copy originals the bucket does not have yet, newest first."""
    session = run.session
    needed = session.request({"t": "originals_needed"}, "originals", run.apply)
    refs = [r for r in needed.get("refs") or [] if r in items]
    if limit is not None:
        refs = refs[:limit]
    run.progress(f"Originals to copy to the bucket: {len(refs):,}.")
    started = time.monotonic()
    for done, ref in enumerate(refs, start=1):
        item = items[ref]
        with tempfile.TemporaryDirectory(prefix="sift-original-") as tmp:
            try:
                got = helper.call("original", id=item.local_id, dir=tmp)
            except HelperError as exc:
                _skip(run.report, str(exc))
                continue
            path = Path(str(got.get("path")))
            size = path.stat().st_size
            sha = _file_sha(path)
            header = {"t": "original_url", "ref": ref, "sha256": sha, "bytes": size}
            answer = session.request(header, "original_url", run.apply)
            if answer.get("skip"):
                _skip(run.report, str(answer["skip"]))
                continue
            headers = answer.get("headers") if isinstance(answer.get("headers"), dict) else {}
            try:
                upload(path, str(answer.get("url")), {str(k): str(v) for k, v in headers.items()})
            except Exception as exc:  # the upload failed: tried again next run
                _skip(run.report, f"upload failed ({type(exc).__name__})")
                continue
            confirm = {"t": "original_done", "ref": ref, "sha256": sha, "bytes": size}
            run.expect(ref, item)
            session.send(confirm)
            run.report.originals += 1
            run.report.original_bytes += size
        if done % 25 == 0 or done == len(refs):
            each = (time.monotonic() - started) / done
            run.progress(
                f"Originals: {done:,} of {len(refs):,}"
                f" ({run.report.original_bytes / 2**30:.1f} GB);"
                f" about {_duration((len(refs) - done) * each)} left."
            )


def put_file(path: Path, url: str, headers: dict[str, str]) -> None:
    """PUT one file to a presigned S3 URL, streamed from disk."""
    import httpx

    with path.open("rb") as body:
        response = httpx.put(
            url, content=body, headers=headers, timeout=httpx.Timeout(60, write=None)
        )
    if response.status_code >= 300:
        raise RuntimeError(f"S3 answered {response.status_code}")


def _skip(report: Report, reason: str) -> None:
    report.originals_skipped[reason] = report.originals_skipped.get(reason, 0) + 1


def _file_sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


# ----- the command -----


def main(args: argparse.Namespace) -> int:
    say = lambda line: print(line, file=sys.stderr)  # noqa: E731
    try:
        binary = build()
    except HelperError as exc:
        say(f"sift: {exc}")
        return 1
    with PhotoHelper(binary) as helper:
        access = helper.call("auth", request=True).get("status")
        if access not in ("authorized", "limited"):
            say(
                f"sift: Photos access is {access}. Allow it in System Settings → Privacy &"
                " Security → Photos (for your terminal app), then run this again."
            )
            return 1
        apple: dict[str, AppleInfo] | None = None
        apple_report: AppleReport | None = None
        apple_problem: str | None = None
        if not args.no_details:
            try:
                apple, apple_report = read_library(say)
            except AppleUnavailable as exc:
                apple_problem = str(exc)
                say(f"Photos' own details are left out: {exc}.")
        say("Listing the library (PhotoKit)...")
        items, left_out = library_items(helper, apple)
        if args.check:
            return print_check(
                helper,
                items,
                left_out,
                access=str(access),
                apple_report=apple_report,
                apple_problem=apple_problem,
                transcriber=_transcriber(args, fetch=False),
                binary=binary,
            )
        chosen = _choose(items, args)
        if args.preview:
            return print_preview(binary, chosen[: args.limit or 5], args)
        state_path = args.state or STATE_PATH
        state = load_state(state_path)
        state.setdefault("photos", {})
        work = plan(chosen, state, everything=args.all)
        say(
            f"Library: {len(items):,} items ({_counts(items)}); left out:"
            f" {_left_out(left_out)}. To send: {len(work.full):,} with their image,"
            f" {len(work.details):,} with new details only; {work.unchanged:,} unchanged."
        )
        add_cloud_ids(helper, work.full + work.details)
    transcriber = _transcriber(args, fetch=any(i.video for i in work.full) and not args.no_speech)
    if transcriber is not None and transcriber.problem():
        say(f"Speech in videos is left out: {transcriber.problem()}.")
        transcriber = None
    maker = Maker(binary, transcriber=transcriber, ocr=not args.no_ocr)
    full_list = not (args.limit or args.since or args.only)
    connect = lambda: Session.ssh(args.host, args.remote_command)  # noqa: E731
    try:
        run = Run(connect, state, state_path, say)
    except ConnectionLost as exc:
        say(f"sift: {exc}")
        return 1
    interrupted = False
    try:
        send_all(run, maker, work, workers=max(1, args.workers))
        if full_list and not run.report.error:
            run.send_list([i.uuid for i in items], prune=args.prune)
        if args.originals and not run.report.error:
            with PhotoHelper(binary) as helper:
                send_originals(
                    run, helper, {i.uuid: i for i in items}, limit=args.limit, upload=put_file
                )
    except KeyboardInterrupt:
        interrupted = True
        say("Stopping: what was sent is kept; run it again to go on.")
    except ConnectionLost as exc:
        run.report.error = str(exc)
    finally:
        maker.close()
        report = run.finish()
    _print_report(report, say, interrupted=interrupted)
    return 1 if report.error else 0


def _choose(items: list[LibraryItem], args: argparse.Namespace) -> list[LibraryItem]:
    chosen = items
    if args.since:
        since = int(datetime.strptime(args.since, "%Y-%m-%d").replace(tzinfo=UTC).timestamp())
        chosen = [i for i in chosen if (i.created or i.modified) >= since * 1000]
    if args.only == "videos":
        chosen = [i for i in chosen if i.video]
    elif args.only == "photos":
        chosen = [i for i in chosen if not i.video]
    elif args.only == "screenshots":
        chosen = [i for i in chosen if i.kind == "screenshot"]
    if args.limit:
        chosen = chosen[: args.limit]
    return chosen


def _transcriber(args: argparse.Namespace, *, fetch: bool) -> Transcriber | None:
    if args.no_speech:
        return None
    transcriber = Transcriber(language=args.language or "zh")
    if fetch and transcriber.binary is not None and transcriber.problem():
        try:
            fetch_models(progress=lambda line: print(line, file=sys.stderr))
        except (TranscribeError, OSError) as exc:
            print(f"Speech models not downloaded: {exc}", file=sys.stderr)
    return transcriber


# ----- CHECK and PREVIEW -----


def print_check(
    helper: PhotoHelper,
    items: list[LibraryItem],
    left_out: dict[str, int],
    *,
    access: str,
    apple_report: AppleReport | None,
    apple_problem: str | None,
    transcriber: Transcriber | None,
    binary: Path,
    samples: int = 5,
) -> int:
    """Counts and timings only: no names, places, labels or text."""
    out = sys.stdout
    print(f"Photos access: {access}.", file=out)
    print(f"Library: {len(items):,} items to collect ({_counts(items)}).", file=out)
    print(f"Left out: {_left_out(left_out)}.", file=out)
    videos = [i for i in items if i.video]
    minutes = sum(i.duration for i in videos) / 60
    if items:
        years = sorted({_year(i) for i in items if _year(i)})
        if years:
            print(f"Years: {years[0]}–{years[-1]}.", file=out)
    print(f"Videos: {len(videos):,}, {minutes:,.0f} minutes in all.", file=out)
    if apple_report is not None:
        r = apple_report
        print(
            f"Photos' own details (osxphotos): {r.items:,} items; with named people"
            f" {r.with_people:,} ({r.people_named:,} names); with a place {r.with_place:,};"
            f" with labels {r.with_labels:,}; with a caption or keywords {r.with_caption:,};"
            f" albums {r.albums:,}; in the Shared Library {r.shared_library:,}; only in iCloud"
            f" (not on this Mac) {r.missing:,}.",
            file=out,
        )
        matched = sum(1 for i in items if i.apple is not None)
        print(f"Matched with PhotoKit: {matched:,} of {len(items):,}.", file=out)
    else:
        print(f"Photos' own details: not read ({apple_problem}).", file=out)
    photos = [i for i in items if not i.video]
    sample = random.sample(photos, min(samples, len(photos)))
    timings: list[float] = []
    cloud = 0
    by_data = 0
    sizes: list[int] = []
    ocr_ms: list[float] = []
    texts = 0
    with tempfile.TemporaryDirectory(prefix="sift-check-") as tmp:
        for n, item in enumerate(sample):
            path = Path(tmp) / f"{n}.jpg"
            try:
                got = helper.call("render", id=item.local_id, out=str(path), size=IMAGE_PX)
            except HelperError as exc:
                print(f"A sample photo failed: {exc}.", file=out)
                continue
            timings.append(float(got.get("ms") or 0))
            cloud += bool(got.get("in_cloud"))
            by_data += got.get("via") == "data"
            sizes.append(int(got.get("bytes") or 0))
            began = time.monotonic()
            try:
                text = str(helper.call("ocr", path=str(path)).get("text") or "")
            except HelperError:
                text = ""
            ocr_ms.append((time.monotonic() - began) * 1000)
            texts += bool(text.strip())
    if timings:
        print(
            f"Sample of {len(timings)} photos: {sum(timings) / len(timings) / 1000:.1f} s each to"
            f" fetch at {IMAGE_PX} px ({cloud} came from iCloud, {by_data} from the full image"
            f" when Photos rendered nothing), JPEG"
            f" {sum(sizes) / len(sizes) / 1024:.0f} KB each; text found in {texts}, OCR"
            f" {sum(ocr_ms) / len(ocr_ms) / 1000:.1f} s each.",
            file=out,
        )
    video_seconds = None
    if videos:
        item = random.choice([v for v in videos if v.duration <= 300] or videos)
        problem = transcriber.problem() if transcriber else "turned off"
        with tempfile.TemporaryDirectory(prefix="sift-check-") as tmp:
            try:
                got = helper.call("video", id=item.local_id, dir=tmp, frames=MAX_FRAMES)
            except HelperError as exc:
                print(f"The sample video failed: {exc}.", file=out)
                got = None
            if got is not None:
                audio = got.get("audio") if isinstance(got.get("audio"), dict) else None
                line = (
                    f"Sample video: {item.duration:.0f} s long, fetched in"
                    f" {int(got.get('fetch_ms') or 0) / 1000:.1f} s, {len(got.get('frames') or [])}"
                    f" key frames, read in {int(got.get('ms') or 0) / 1000:.1f} s in all"
                )
                video_seconds = int(got.get("ms") or 0) / 1000
                if audio and transcriber is not None and not problem:
                    began = time.monotonic()
                    try:
                        language, speech = transcriber.transcribe(Path(str(audio["path"])), audio)
                        spent = time.monotonic() - began
                        video_seconds += spent
                        line += (
                            f"; speech: {len(speech):,} characters, language"
                            f" {language or 'none (silent)'}, transcribed in {spent:.1f} s"
                        )
                    except TranscribeError as exc:
                        line += f"; speech failed: {exc}"
                elif audio:
                    line += f"; speech not tried: {problem}"
                else:
                    line += "; no sound"
                print(line + ".", file=out)
    if timings:
        each_photo = sum(timings) / len(timings) / 1000 + (
            sum(ocr_ms) / len(ocr_ms) / 1000 if ocr_ms else 0
        )
        total = each_photo * len(photos) + (video_seconds or 20) * len(videos)
        print(
            f"Estimate for a first run with 1 worker: about {_duration(total)}"
            f" (WORKERS=3 is usually 2–3 times faster for photos).",
            file=out,
        )
        server = len(photos) * 220 + len(videos) * 1500
        print(f"Estimated space on the server: about {server / 2**20:,.1f} GB.", file=out)
    print(
        "Nothing was sent. No names, places, labels or text are shown; glance over it before"
        " sharing it.",
        file=out,
    )
    return 0


def print_preview(binary: Path, items: list[LibraryItem], args: argparse.Namespace) -> int:
    """A few items as the server would get them, for the owner's eyes only."""
    transcriber = _transcriber(args, fetch=any(i.video for i in items))
    if transcriber is not None and transcriber.problem():
        transcriber = None
    maker = Maker(binary, transcriber=transcriber, ocr=not args.no_ocr)
    try:
        for item in items:
            prepared = maker.make(item)
            print("-" * 60)
            if prepared.error:
                print(f"{item.kind}: failed ({prepared.error})")
                continue
            h = prepared.header
            when = datetime.fromtimestamp(h["date"] / 1000).strftime("%Y-%m-%d %H:%M")
            print(f"{when}  {h['kind']}  {h['name'] or '(no name)'}  ({prepared.seconds:.1f} s)")
            for label, key in (
                ("Place", "place"),
                ("People", "people"),
                ("Shows", "labels"),
                ("Albums", "albums"),
                ("Caption", "caption"),
            ):
                value = h.get(key)
                if value:
                    print(f"  {label}: {', '.join(value) if isinstance(value, list) else value}")
            if h["frames"]:
                print(f"  Key frames at: {', '.join(f'{t:g}s' for t in h['frames'])}")
            if h["text"]:
                text = h["text"]
                print(
                    "  Text:\n    "
                    + text[:600].replace("\n", "\n    ")
                    + ("…" if len(text) > 600 else "")
                )
            cloud = "yes" if item.cloud_id else "no"
            print(f"  Image: {len(prepared.blocks[0]) // 1024} KB; cloud id: {cloud}")
    finally:
        maker.close()
    print("-" * 60)
    print("Nothing was sent. This is for your eyes only: it shows names, places and text.")
    return 0


# ----- small helpers -----


def _print_report(report: Report, say: Callable[[str], None], *, interrupted: bool) -> None:
    say(
        f"Sent: {report.photos:,} photos, {report.videos:,} videos, {report.details:,} with new"
        f" details ({report.bytes / 2**20:,.0f} MB); acknowledged {report.acked:,};"
        f" failed {report.failed:,}."
    )
    for reason, count in sorted(report.failures.items(), key=lambda kv: -kv[1])[:5]:
        say(f"  {count:,} failed: {reason}")
    if report.forgotten:
        say(f"Forgotten (no longer in Photos): {report.forgotten:,}.")
    if report.originals or report.originals_skipped:
        say(
            f"Originals copied to the bucket: {report.originals:,}"
            f" ({report.original_bytes / 2**30:.1f} GB)."
        )
        for reason, count in sorted(report.originals_skipped.items(), key=lambda kv: -kv[1]):
            say(f"  {count:,} not copied: {reason}")
    if report.error:
        say(f"sift: the server stopped the import: {report.error}")
    elif not interrupted:
        say("Done. Run it again any time: only new and changed items are sent.")


def _counts(items: list[LibraryItem]) -> str:
    kinds: dict[str, int] = {}
    for item in items:
        kinds[item.kind] = kinds.get(item.kind, 0) + 1
    names = {"photo": "photos", "video": "videos", "screenshot": "screenshots",
             "screen_recording": "screen recordings"}  # fmt: skip
    return ", ".join(f"{names[k]} {n:,}" for k, n in sorted(kinds.items(), key=lambda kv: -kv[1]))


def _left_out(left_out: dict[str, int]) -> str:
    return ", ".join(f"{k} {n:,}" for k, n in left_out.items() if n) or "nothing"


def _year(item: LibraryItem) -> int | None:
    stamp = item.created or item.modified
    return datetime.fromtimestamp(stamp / 1000, UTC).year if stamp else None


def _ms(value: Any) -> int:
    return int(value) if isinstance(value, int | float) else 0


def _duration(seconds: float) -> str:
    if seconds < 90:
        return f"{seconds:.0f} s"
    if seconds < 5400:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.1f} hours"
