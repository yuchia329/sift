# Photos: the owner's iCloud Photos library

The agent can find, look at and show the owner's own photos and videos: by date, place, the people named in Photos, what Photos says they show, the text in them (screenshots, receipts, IDs, signs) and what is said in a video. Photos it shows open at full size from the iPhone's own library. The plan and its decisions are in [plans/photos.md](plans/photos.md).

`make collect-photos` runs on the Mac, like the chat collectors ([chats.md](chats.md)). The Mac does the reading; the server only stores what it is sent. No LLM runs: text is read with Apple's Vision framework and speech with whisper.cpp, both on the Mac, offline.

```
Mac: photokit-helper (Swift: PhotoKit, Vision, AVFoundation) + osxphotos + whisper.cpp
  ─SSH, both ways (the chats' bundle protocol, photo records)─▶ import-bundle (sift-sync) ─▶ media.db, previews, large copies
  ─ORIGINALS=1: presigned PUT, one object each─▶ S3 (the private media bucket)
sync job ─▶ media pass ─▶ vectors.db (search by meaning)
```

## What is read

For each photo or video of the library (`photos/collect.py`):

| | How |
|---|---|
| A 1600 px JPEG | PhotoKit, which fetches that size from iCloud when the Mac keeps only an optimized copy (never the full original). When Photos renders nothing for an item, the helper asks for its full image data instead (downloaded from iCloud if needed, kept only in memory) and shrinks it with ImageIO |
| Text in the image | Vision OCR (Traditional and Simplified Chinese, English, Japanese) |
| Video: up to 12 key frames | A medium-quality copy in a temporary folder (deleted after): one frame per 8 seconds of video, at scene changes, the first frame always |
| Video: speech | 16 kHz audio to whisper.cpp (`large-v3-turbo`, q8, with Silero voice detection), `-l zh` with a Traditional Chinese hint: English stays English, Chinese comes out in Traditional characters. Text on screen in the key frames is read too |
| Photos' own details | osxphotos (read-only): the names the owner gave faces, the place name (not GPS coordinates), Apple's scene labels, albums, caption, favorite |
| Kind | photo, video, screenshot, screen recording; Live Photos as their still, bursts as their key photo |
| The iCloud id | `PHCloudIdentifier`, so the iPhone can find the same photo in its library |

Never read: the Hidden album, Recently Deleted, and iCloud Shared Albums from other people. The iCloud Shared Photo Library (Apple's feature for sharing one library with up to five others) is part of the library, so its photos are included.

Text read in photos is kept as read: one-time codes are **not** masked, because the owner wants IDs, passports, licences and diplomas findable to fill in forms (2026-12-10). Links are reduced to their domain, as everywhere.

## Running it

The owner runs every step; Claude never runs `collect-photos` in any mode and never opens the Photos library.

```sh
make collect-photos CHECK=1      # counts and timings only (safe to paste), sends nothing
make collect-photos PREVIEW=1    # a few items with their read-out text, for your eyes only, sends nothing
make collect-photos LIMIT=200    # a trial: the newest 200
make collect-photos              # everything new or changed; best overnight on power (keeps the Mac awake)
make collect-photos ORIGINALS=1  # then: copy each original to the bucket
make media-status                # on the server: items by kind, originals kept
make embed-status                # search by meaning: files with vectors, backlog
```

Other options: `SINCE=2024-01-01`, `ONLY=photos|videos|screenshots`, `WORKERS=3` (items made at once), `NO_OCR=1`, `NO_SPEECH=1`, `LANGUAGE=en|ja|auto`, `PRUNE=1`.

The first run needs Photos access for the helper (macOS asks once) and Full Disk Access for the terminal (osxphotos reads the Photos database). `make` installs whisper.cpp with Homebrew if needed; the model (about 0.9 GB) is downloaded once into `~/Library/Application Support/SIFT/models` and checked by SHA-256.

A run can stop at any time. The Mac remembers what the server acknowledged (`~/Library/Application Support/SIFT/photos-state.json`, keyed by hashes of Photos' ids) and the next run goes on. An item that fails (Photos cannot give the image, whisper's output cannot be read, any other error) is counted under "failed" at the end, without stopping the run, and is tried again next run. whisper.cpp can cut a Chinese character between two segments, leaving bytes that are not valid UTF-8 in its output: the character is put back together. Later runs send only new items, edited ones (a new image), and items whose details changed (a face named later: details only, no image).

A photo deleted in Photos is removed from SIFT on the next run: its previews, frames, text, vectors and, with its last appearance gone, the original in the bucket. If a run would remove more than a fifth of the stored photos at once, the server refuses and asks for `PRUNE=1` (protects against a library that failed to load). The Mac sends the list of the library's ids in parts of 5,000 (one record header holds at most 1 MB, about 25,000 ids); the server forgets photos only after the last part. A server from before this change cannot take parts: the Mac then skips forgetting for that run and says to `make deploy`.

First-run estimates for ~28,000 photos and ~2,000 videos: photos 3–8 hours, videos 6–15 hours, 20–60 GB of temporary video downloads (each deleted after use). `CHECK=1` measures the real timings on a sample.

## On the server

- **`media.db`**: one item per photo or video (source `photos`, owner `icloud`, ref = Photos' id), keyed by the SHA-256 of its 1600 px JPEG, and a `photo_meta` row (schema v3) with the cloud id, kind, duration, favorite, people, place, labels, albums and key-frame times. The searchable text is the people (as sender), "Photos · albums" (as title), the caption, and a body of place, labels, kind and the read text (`Speech:` and `On screen:` for videos).
- **Previews and large copies** as for other files ([media.md](media.md)); a video's key frames are its large-copy pages 1..n, like a PDF's pages.
- **Originals** (`ORIGINALS=1`): the Mac downloads each original from iCloud and asks the server (sift-sync, which holds the bucket key) for a presigned PUT for that one object, bound to the file's SHA-256 and size; it uploads straight to S3, so nothing passes through the server's disk, and no AWS key reaches the Mac. Storage class Glacier Instant Retrieval: about $0.004 per GB-month, a 90-day minimum (deleting sooner still bills 90 days), $0.03 per GB read. Files over 5 GB are skipped. An edited photo's new item takes over the original kept for the old one.
- **Size**: about 9–10 GB on EBS for the whole library (previews ~0.6 GB, large copies ~5.6 GB, key frames ~3 GB).

## The agent's tools

- `search_media` gains `source: "photos"` and the filters `photo_kind`, `place` and `people`, and `about` for search by meaning ([search.md](search.md)). Results show `<photo id kind date place people albums duration frames favorite pixels>` with the caption, labels and read text.
- `view_media` on a video lists its key frames ("Key frames at 1s, 8s, 16s"); `page=N` shows frame N, and its transcript and on-screen text come in pages.
- `show_media` puts them under the reply. The app opens a library photo at full size from the iPhone's own library (it asks for Photos access the first time) and plays a library video from it; when the iPhone's library doesn't have it, the app shows the server's 1600 px copy and says so.
- The scope has a place for the library, `photos:icloud` ("Photos"), so a message can be limited to it or leave it out.

## Testing

Tests never touch a Photos library: the helper's output is faked (`tests/test_photos_collect.py`), the server side uses made-up images (`tests/test_photos_server.py`), and the Swift helper is tested on files the tests make (`tests/test_photos_helper.py`: an image with printed text, a three-scene video with a tone).
