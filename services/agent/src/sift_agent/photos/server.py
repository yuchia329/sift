"""The server side of `make collect-photos`: the bundle's photo records (chats/bundle.py).

Records, after the server's hello (which says `"photos": true`):

- {"t": "photo", "ref", "sha256", "date", "kind", ..., "sizes": [jpeg, frame1, ...]}: a photo
  or video of the library, as a 1600 px JPEG (a video's poster frame) and a video's key frames.
- {"t": "photo_meta", "ref", "date", "kind", ...}: new details of a photo already stored
  (people named, albums, a caption), with no image.
- {"t": "photos", "refs": [...], "prune": bool}: every photo the library still has; the others
  are forgotten. Refused when it would forget more than a fifth of the stored photos, unless
  `prune` says the owner asked for it. A big library sends its list in parts: each part but the
  last has `"more": true` and is only remembered (the hello says `"photo_list_parts": true`).
- {"t": "originals_needed", "limit"}: which photos have no original in the bucket yet.
- {"t": "original_url", "ref", "sha256", "bytes"} and {"t": "original_done", "ref", "sha256"}:
  copying an original to the bucket with a presigned PUT (`ORIGINALS=1`).

Every header is untrusted input: sizes, ids, lists and lengths are checked, and nothing here
logs names, places or text.
"""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime
from typing import Any

from ..media.index import PHOTO_KINDS, PHOTOS_OWNER, PHOTOS_SOURCE, MediaRef, PhotoMeta
from ..media.library import MediaLibrary

MAX_IMAGE_BYTES = 30 * 1024 * 1024
MAX_FRAME_BYTES = 10 * 1024 * 1024
MAX_FRAMES = 24
MAX_TEXT_CHARS = 200_000
MAX_LIST = 200
MAX_REFS = 2_000_000
PRUNE_SHARE = 0.2  # a list may forget at most this share of the stored photos without prune
ORIGINAL_MAX_BYTES = 5 * 1024**3  # one presigned PUT
ORIGINAL_URL_TTL_S = 3600
SUBTYPES = ("live", "panorama", "portrait", "hdr", "slomo", "timelapse", "burst")
PHOTO_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{7,63}")
_SHA = re.compile(r"[0-9a-f]{64}")
_CLOUD_ID = re.compile(r"[\x21-\x7e]{1,400}")
_LANGUAGE = re.compile(r"[a-z]{2,3}(?:-[A-Za-z]{2,4})?")
_MIMES = {
    "image/jpeg",
    "image/heic",
    "image/heif",
    "image/png",
    "image/gif",
    "image/tiff",
    "image/webp",
    "image/x-adobe-dng",
    "video/quicktime",
    "video/mp4",
    "video/x-m4v",
}


class PhotoRecordError(ValueError):
    """A photo record is not valid. The message never contains content."""


def limits(header: dict[str, Any]) -> list[int] | None:
    """The block size limits of a photo record, or None for another record type."""
    kind = header.get("t")
    if kind == "photo":
        return [MAX_IMAGE_BYTES] + [MAX_FRAME_BYTES] * MAX_FRAMES
    if kind in ("photo_meta", "photos", "originals_needed", "original_url", "original_done"):
        return []
    return None


@dataclass
class PhotoStats:
    photos: int = 0
    new_photos: int = 0
    updated: int = 0
    forgotten: int = 0
    originals: int = 0
    listed: set[str] = field(default_factory=set)  # the parts of a photo list so far

    def counts(self) -> dict[str, int]:
        """The counts for the log and the done line (never the refs)."""
        return {f.name: v for f in fields(self) if isinstance(v := getattr(self, f.name), int)}


def handle(
    header: dict[str, Any],
    blocks: list[bytes],
    library: MediaLibrary,
    stats: PhotoStats,
    *,
    store: str,
) -> dict[str, Any]:
    """Apply one photo record; returns the answer line."""
    kind = header["t"]
    if kind == "photo":
        ref = _ref(header)
        if not blocks or not blocks[0]:
            raise PhotoRecordError("a photo record carries its image")
        sha = header.get("sha256")
        if not isinstance(sha, str) or not _SHA.fullmatch(sha):
            raise PhotoRecordError("bad photo hash")
        if hashlib.sha256(blocks[0]).hexdigest() != sha:
            raise PhotoRecordError("a photo does not match its hash")
        meta = _meta(header)
        frames = tuple(b for b in blocks[1:] if b)
        if len(frames) != len(meta.frames):
            raise PhotoRecordError("frame times do not match the frames")
        text = _text(header.get("text"), MAX_TEXT_CHARS)
        added = library.add_photo(
            blocks[0],
            _media_ref(header, ref, meta),
            meta,
            frames=frames,
            text=text,
            size=_count(header.get("bytes")),
            width=_count(header.get("width")) or None,
            height=_count(header.get("height")) or None,
            mime=_mime(header.get("mime"), meta.kind),
        )
        stats.photos += 1
        stats.new_photos += int(added.new)
        return {"t": "ok", "photo": ref, "sha256": sha, "original": added.stored}
    if kind == "photo_meta":
        ref = _ref(header)
        meta = _meta(header, frames_from=library, ref=ref)
        updated = library.update_photo(_media_ref(header, ref, meta), meta)
        if updated is None:
            return {"t": "ok", "photo": ref, "missing": True}
        stats.updated += 1
        return {"t": "ok", "photo": ref, "updated": True}
    if kind == "photos":
        refs = header.get("refs")
        if not isinstance(refs, list) or len(refs) + len(stats.listed) > MAX_REFS:
            raise PhotoRecordError("bad photo list")
        listed = {r for r in refs if isinstance(r, str) and PHOTO_REF.fullmatch(r)}
        if header.get("more") is True:
            stats.listed |= listed
            return {"t": "ok", "listed": len(stats.listed)}
        keep, stats.listed = stats.listed | listed, set()
        stored = library.index.refs(PHOTOS_SOURCE, PHOTOS_OWNER)
        gone = stored - keep
        if gone and len(gone) > len(stored) * PRUNE_SHARE and header.get("prune") is not True:
            raise PhotoRecordError(
                f"the list would forget {len(gone)} of {len(stored)} stored photos;"
                " run again with PRUNE=1 if they were deleted in Photos"
            )
        if gone:
            stats.forgotten += library.index.remove_refs(PHOTOS_SOURCE, PHOTOS_OWNER, gone)
        return {"t": "ok", "photos": len(keep), "forgotten": len(gone)}
    if kind == "originals_needed":
        limit = min(max(_count(header.get("limit")) or MAX_REFS, 1), MAX_REFS)
        needed = library.index.photos_without_original(limit)
        return {"t": "originals", "refs": [ref for ref, _ in needed]}
    if kind == "original_url":
        return _original_url(header, library, store)
    if kind == "original_done":
        return _original_done(header, library, stats)
    raise PhotoRecordError("unknown photo record")


# ----- originals -----


def _original_key(sha: str) -> str:
    return f"o/{sha[:2]}/{sha}"


def _original_url(header: dict[str, Any], library: MediaLibrary, store: str) -> dict[str, Any]:
    ref = _ref(header)
    sha = header.get("sha256")
    size = _count(header.get("bytes"))
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        raise PhotoRecordError("bad original hash")
    if store != "s3" or library.objects is None:
        return {"t": "original_url", "photo": ref, "skip": "the bucket is not set up"}
    if not 0 < size <= ORIGINAL_MAX_BYTES:
        return {"t": "original_url", "photo": ref, "skip": "larger than 5 GB"}
    stored = library.index.photo(ref)
    if stored is None:
        return {"t": "original_url", "photo": ref, "skip": "not stored yet"}
    if stored.object_key:
        return {"t": "original_url", "photo": ref, "skip": "already kept"}
    presign = getattr(library.objects, "presign_put", None)
    if presign is None:
        return {"t": "original_url", "photo": ref, "skip": "storage cannot take direct uploads"}
    url, headers = presign(_original_key(sha), sha, size, ORIGINAL_URL_TTL_S)
    return {"t": "original_url", "photo": ref, "url": url, "headers": headers}


def _original_done(header: dict[str, Any], library: MediaLibrary, stats: PhotoStats) -> dict:
    ref = _ref(header)
    sha = header.get("sha256")
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        raise PhotoRecordError("bad original hash")
    stored = library.index.photo(ref)
    if stored is None or library.objects is None:
        return {"t": "ok", "photo": ref, "original": False}
    key = _original_key(sha)
    size = library.objects.size(key) if hasattr(library.objects, "size") else None
    expected = _count(header.get("bytes"))
    if size is None or (expected and size != expected):
        return {"t": "ok", "photo": ref, "original": False}
    library.index.set_object_key(stored.item_id, key)
    stats.originals += 1
    return {"t": "ok", "photo": ref, "original": True}


# ----- checking a header -----


def _ref(header: dict[str, Any]) -> str:
    ref = header.get("ref")
    if not isinstance(ref, str) or not PHOTO_REF.fullmatch(ref):
        raise PhotoRecordError("bad photo id")
    return ref


def _meta(
    header: dict[str, Any], *, frames_from: MediaLibrary | None = None, ref: str = ""
) -> PhotoMeta:
    kind = header.get("kind")
    if kind not in PHOTO_KINDS:
        raise PhotoRecordError("bad photo kind")
    cloud = header.get("cloud_id")
    if cloud is not None and (not isinstance(cloud, str) or not _CLOUD_ID.fullmatch(cloud)):
        raise PhotoRecordError("bad cloud id")
    language = header.get("language")
    if language is not None and (
        not isinstance(language, str) or not _LANGUAGE.fullmatch(language)
    ):
        language = None
    duration = header.get("duration")
    if not isinstance(duration, int | float) or not math.isfinite(duration) or duration < 0:
        duration = None
    frames: tuple[float, ...] = ()
    if frames_from is not None:
        # A details-only update keeps the frames and language already stored.
        stored = frames_from.index.photo(ref)
        if stored is not None:
            old = frames_from.index.photo_metas([stored.media_id]).get(stored.media_id)
            if old is not None:
                frames, language = old.frames, old.language or language
    else:
        times = header.get("frames", [])
        if not isinstance(times, list) or len(times) > MAX_FRAMES:
            raise PhotoRecordError("bad frame list")
        if not all(isinstance(t, int | float) and math.isfinite(t) and t >= 0 for t in times):
            raise PhotoRecordError("bad frame time")
        frames = tuple(round(float(t), 1) for t in times)
    subtypes = tuple(s for s in _list(header.get("subtypes"), 20) if s in SUBTYPES)
    return PhotoMeta(
        kind=kind,
        cloud_id=cloud,
        subtypes=subtypes,
        duration=round(float(duration), 2) if duration is not None else None,
        favorite=header.get("favorite") is True,
        people=_list(header.get("people"), 100),
        place=_text(header.get("place"), 300),
        labels=_list(header.get("labels"), 60),
        albums=_list(header.get("albums"), 200),
        frames=frames,
        language=language,
    )


def _media_ref(header: dict[str, Any], ref: str, meta: PhotoMeta) -> MediaRef:
    date = header.get("date")
    if not isinstance(date, int) or not 0 <= date < 32_503_680_000_000:  # before year 3000
        raise PhotoRecordError("bad photo date")
    lines = []
    if meta.place:
        lines.append(f"Place: {meta.place}")
    if meta.labels:
        lines.append(f"Shows: {', '.join(meta.labels)}")
    if meta.kind != "photo" or meta.subtypes:
        lines.append(f"Kind: {' '.join((meta.kind.replace('_', ' '), *meta.subtypes))}")
    title = "Photos" + (f" · {', '.join(meta.albums)}" if meta.albums else "")
    return MediaRef(
        source=PHOTOS_SOURCE,
        owner=PHOTOS_OWNER,
        ref=ref,
        part="0",
        date=datetime.fromtimestamp(date / 1000, UTC),
        sender=", ".join(meta.people),
        name=_text(header.get("name"), 200),
        caption=_text(header.get("caption"), 1000),
        title=title[:300],
        body="\n".join(lines),
    )


def _mime(value: Any, kind: str) -> str:
    if isinstance(value, str) and value.lower() in _MIMES:
        return value.lower()
    return "video/quicktime" if kind in ("video", "screen_recording") else "image/heic"


def _text(value: Any, limit: int) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def _list(value: Any, item_limit: int) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    items = (
        v.replace(",", " ").strip()[:item_limit] for v in value[:MAX_LIST] if isinstance(v, str)
    )
    return tuple(dict.fromkeys(item for item in items if item))


def _count(value: Any) -> int:
    return value if isinstance(value, int) and value >= 0 else 0
