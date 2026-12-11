"""Adding media: dedupe by hash, make the preview, large copies and text, upload the original.

Used by the writers only (the sync job and the import commands, as sift-sync). The web
service reads media.db, the previews and the large copies directly.
"""

from __future__ import annotations

import hashlib
import logging
import os
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from ..config import SyncSettings
from ..logs import log_fields
from ..mail.sanitize import sanitize_text
from .derive import TEXT_MAX_CHARS, derive, large_copies
from .index import (
    PHOTOS_SOURCE,
    MediaIndex,
    MediaRef,
    PhotoMeta,
    large_name,
)
from .objects import LocalObjectStore, ObjectStore, ObjectStoreError, S3ObjectStore

logger = logging.getLogger(__name__)

MAX_BYTES = 100 * 1024 * 1024  # larger originals are described but not stored


class MediaConfigError(Exception):
    """The media settings cannot work (for example s3 without a bucket)."""


@dataclass(frozen=True, slots=True)
class LargeReport:
    files: int = 0  # files looked at
    copies: int = 0  # large images written
    failed: int = 0  # originals that could not be fetched (tried again next time)
    remaining: int = 0
    seconds: float = 0.0


@dataclass(frozen=True, slots=True)
class Added:
    media_id: int  # this appearance
    item_id: int  # the file
    new: bool  # the file was not known before
    stored: bool  # its original is in object storage


class MediaLibrary:
    def __init__(
        self,
        index: MediaIndex,
        *,
        previews: Path,
        large: Path | None = None,
        objects: ObjectStore | None = None,
        max_bytes: int = MAX_BYTES,
    ) -> None:
        self.index = index
        self.previews = previews
        self.large = large if large is not None else previews.parent / "large"
        self.objects = objects
        self.max_bytes = max_bytes

    def add(
        self,
        data: bytes,
        ref: MediaRef,
        *,
        mime: str | None = None,
        thumbnail: bytes | None = None,
    ) -> Added:
        """Record a file where it appears. Raises ObjectStoreError when the upload fails, and
        then records nothing, so the caller can try the same file again later. `thumbnail`
        (an image the app made, such as a video's first frame, or a photo the server cannot
        decode, converted on the Mac) becomes the preview, and the large copy when it is big
        enough, of a file that cannot be previewed itself."""
        sha = hashlib.sha256(data).hexdigest()
        known = self.index.item(sha)
        new = known is None
        if known is None:
            derived = derive(data, name=ref.name, mime=mime)
            if derived.preview is None and thumbnail:
                made = derive(thumbnail, name="thumbnail.jpg", mime=None)
                derived = replace(
                    derived,
                    preview=made.preview,
                    large=made.large if derived.kind == "image" else (),
                )
            # The preview first: a local failure then leaves nothing in the bucket.
            preview = self._save_preview(sha, derived.preview) if derived.preview else None
            large = self._save_large(sha, derived.large)
            object_key = None
            if self.objects is not None and len(data) <= self.max_bytes:
                object_key = f"o/{sha[:2]}/{sha}"
                try:
                    self.objects.put(object_key, data, derived.mime)
                except ObjectStoreError:
                    if preview:
                        (self.previews / preview).unlink(missing_ok=True)
                    self._delete_large(sha)
                    raise
            item_id = self.index.add_item(
                sha256=sha,
                kind=derived.kind,
                mime=derived.mime,
                size=len(data),
                width=derived.width,
                height=derived.height,
                pages=derived.pages,
                object_key=object_key,
                preview=preview,
                text=derived.text,
                large=large,
            )
            stored = object_key is not None
        else:
            item_id, stored = known.id, known.object_key is not None
        media_id = self.index.add_ref(item_id, ref)
        return Added(media_id, item_id, new, stored)

    def add_photo(
        self,
        image: bytes,
        ref: MediaRef,
        meta: PhotoMeta,
        *,
        frames: tuple[bytes, ...] = (),
        text: str = "",
        size: int = 0,
        width: int | None = None,
        height: int | None = None,
        mime: str = "image/jpeg",
    ) -> Added:
        """Record a photo or video of the owner's library from the 1600 px JPEG the Mac made
        (a video's poster frame) and, for a video, its key frames. No original is uploaded
        here. `text` (read in the photo, or the video's speech and on-screen text) is kept as
        read: links become their domain, codes are kept, as the owner wants their IDs found.
        `size`, `width` and `height` describe the original in Photos."""
        sha = hashlib.sha256(image).hexdigest()
        before = self.index.photo(ref.ref) if ref.source == PHOTOS_SOURCE else None
        known = self.index.item(sha)
        new = known is None
        if known is None:
            derived = derive(image, name="photo.jpg", mime="image/jpeg")
            preview = self._save_preview(sha, derived.preview) if derived.preview else None
            pages: tuple[bytes, ...] = derived.large
            if meta.kind in ("video", "screen_recording"):
                pages = tuple(page for page in map(_frame_copy, frames) if page)
            large = self._save_large(sha, pages)
            item_id = self.index.add_item(
                sha256=sha,
                kind="video" if meta.kind in ("video", "screen_recording") else "image",
                mime=mime,
                size=size or len(image),
                width=width or derived.width,
                height=height or derived.height,
                pages=len(pages) if meta.kind in ("video", "screen_recording") else None,
                object_key=None,
                preview=preview,
                text=sanitize_text(text, TEXT_MAX_CHARS * 5, history=False, codes=False),
                large=large,
            )
        else:
            item_id = known.id
        media_id = self.index.add_ref(item_id, ref)
        self.index.set_photo_meta(media_id, meta)
        if before is not None and before.item_id != item_id:
            self.index.move_object_key(before.item_id, item_id)
        stored = self.index.photo(ref.ref)
        return Added(media_id, item_id, new, bool(stored and stored.object_key))

    def update_photo(self, ref: MediaRef, meta: PhotoMeta) -> Added | None:
        """New details (people named, albums, a caption) for a photo whose image is
        unchanged. None when the photo is not stored."""
        before = self.index.photo(ref.ref)
        if before is None:
            return None
        media_id = self.index.add_ref(before.item_id, ref)
        self.index.set_photo_meta(media_id, meta)
        return Added(media_id, before.item_id, False, before.object_key is not None)

    def original(self, item_object_key: str) -> bytes:
        if self.objects is None:
            raise ObjectStoreError("media storage is not configured")
        return self.objects.get(item_object_key)

    def catch_up_large(
        self,
        *,
        deadline: float,
        clock: Callable[[], float] = time.monotonic,
        batch: int = 50,
    ) -> LargeReport:
        """Make the large copies of files stored before they existed, newest first, from the
        originals in storage, until `deadline` (on `clock`). A file whose original cannot be
        fetched is left for next time; one that cannot be decoded gets none."""
        started = clock()
        files = copies = failed = 0
        skipped: set[int] = set()
        while clock() < deadline and self.objects is not None:
            todo = [t for t in self.index.large_todo(batch + len(skipped)) if t.id not in skipped]
            if not todo:
                break
            for item in todo[:batch]:
                if clock() >= deadline:
                    break
                try:
                    data = self.objects.get(item.object_key)
                except ObjectStoreError:
                    failed += 1
                    skipped.add(item.id)
                    continue
                if hashlib.sha256(data).hexdigest() != item.sha256:
                    logger.warning("media original does not match its hash; no large copy")
                    self.index.set_large(item.id, 0)
                    continue
                made = self._save_large(item.sha256, large_copies(data, mime=item.mime))
                self.index.set_large(item.id, made)
                files += 1
                copies += made
        report = LargeReport(
            files=files,
            copies=copies,
            failed=failed,
            remaining=self.index.large_pending(),
            seconds=round(clock() - started, 1),
        )
        if files or failed:
            logger.info(
                "media large copies made",
                extra=log_fields(
                    files=files,
                    copies=copies,
                    failed=failed,
                    remaining=report.remaining,
                    seconds=report.seconds,
                ),
            )
        return report

    def collect_garbage(self) -> int:
        """Delete the files nothing points to any more (originals, previews, rows)."""
        gone: list[int] = []
        for item in self.index.orphans():
            try:
                if item.object_key and self.objects is not None:
                    self.objects.delete(item.object_key)
            except ObjectStoreError:
                logger.warning("media original not deleted; retried next time")
                continue
            if item.preview:
                (self.previews / item.preview).unlink(missing_ok=True)
            self._delete_large(item.sha256)
            gone.append(item.id)
        if gone:
            self.index.delete_items(gone)
            logger.info("media removed", extra=log_fields(files=len(gone)))
        return len(gone)

    def _save_preview(self, sha: str, data: bytes) -> str:
        name = f"{sha[:2]}/{sha}.webp"
        _write_shared(self.previews / name, data)
        return name

    def _save_large(self, sha: str, pages: tuple[bytes, ...]) -> int:
        """Write the large copies; the count is what media.db records."""
        for number, data in enumerate(pages, start=1):
            _write_shared(self.large / large_name(sha, number), data)
        return len(pages)

    def _delete_large(self, sha: str) -> None:
        folder = self.large / sha[:2]
        try:
            names = [p for p in folder.iterdir() if p.name.startswith(f"{sha}-")]
        except OSError:
            return
        for path in names:
            path.unlink(missing_ok=True)


def _frame_copy(frame: bytes) -> bytes | None:
    """A video's key frame as a large copy (WebP, at most 1600 px)."""
    made = derive(frame, name="frame.jpg", mime="image/jpeg")
    return made.large[0] if made.large else made.preview


def _write_shared(path: Path, data: bytes) -> None:
    _shared_dir(path.parent)
    tmp = path.with_suffix(".part")
    tmp.write_bytes(data)
    _shared_file(tmp)
    tmp.replace(path)


def _group_shared(path: Path) -> bool:
    """Inside /var/lib/sift-mail (setgid): the web service reads through the group. The
    nearest existing folder or any above it counts (Linux copies the setgid bit to new
    folders; macOS does not)."""
    for folder in [path, *path.parents]:
        try:
            if folder.stat().st_mode & stat.S_ISGID:
                return True
        except OSError:
            continue
    return False


def _shared_dir(path: Path) -> None:
    """Create the directory and any missing parents, group-readable inside the shared one.

    The group bits come from a relaxed umask rather than chmod: the sync job runs with
    RestrictSUIDSGID=yes, which refuses any chmod that names the setgid bit, and a chmod
    without it would clear the setgid bit the kernel copies from the parent."""
    missing = [p for p in [path, *path.parents] if not p.exists()]
    for directory in reversed(missing):
        if _group_shared(directory.parent):
            previous = os.umask(0o027)
            try:
                directory.mkdir(mode=0o750, exist_ok=True)
            finally:
                os.umask(previous)
        else:
            directory.mkdir(mode=0o700, exist_ok=True)


def _shared_file(path: Path) -> None:
    if _group_shared(path.parent):
        os.chmod(path, 0o640)


def open_library(settings: SyncSettings) -> MediaLibrary:
    """The writer's library from the sync settings. Originals are kept only when a store is
    configured; otherwise files get previews and text only."""
    index = MediaIndex.open(settings.media_index_path)
    objects: ObjectStore | None = None
    if settings.media_store != "off":
        if settings.media_store == "local":
            objects = LocalObjectStore(settings.media_objects_dir)
        else:
            if not settings.media_bucket:
                index.close()
                raise MediaConfigError("SIFT_MEDIA_STORE=s3 needs SIFT_MEDIA_BUCKET")
            objects = S3ObjectStore(
                settings.media_bucket,
                prefix=settings.media_prefix,
                region=settings.media_region or None,
            )
    return MediaLibrary(
        index,
        previews=settings.media_previews_dir,
        large=settings.media_large_dir,
        objects=objects,
        max_bytes=settings.media_max_bytes,
    )
