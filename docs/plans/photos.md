# Plan: iCloud Photos in SIFT (`make collect-photos`)

Status: approved 2026-12-10; built 2026-12-10 (steps 2–5 and 7), deployed 2026-12-10. How it works now: [../photos.md](../photos.md).

## Goal

The agent can find, look at and show any of the owner's ~30,000 photos and ~2,000 videos in iCloud Photos, by date, place, people, what they show, the text in them (screenshots, receipts, signs) and what is said in a video. It can also go from a reply to the full-size photo on the iPhone.

## Decisions already made (2026-12-10)

- Originals stay in iCloud, and a full copy of each goes to S3 (not EBS): `collect-photos ORIGINALS=1`, a separate run after the first pass (see "Originals to S3").
- On the server's EBS: a preview and a 1600 px large copy of every photo, video key frames, the searchable text and the embeddings. The EBS was grown from 40 to 60 GB for this (29 GB free).
- Screenshots are included, and their text is not masked: the owner wants IDs, passports, licences and diplomas findable to fill in forms (2026-12-10). Links are still reduced to their domain; one-time codes are not masked in photo text.
- Key frames at 1600 px. Shared albums from other people are skipped. The shared part of an iCloud Shared Photo Library is included.
- Text in images is read on the Mac (OCR, Apple's Vision framework).
- Videos are understood through key frames, a transcript and OCR, not one frame.
- No LLM before a question is asked (subscription rule). Claude looks at frames and previews only inside the owner's own turn.

## How it fits

```
Mac (owner runs make collect-photos)
  photokit-helper (Swift, PhotoKit + Vision + AVFoundation)
    1600 px JPEG of each photo, fetched from iCloud at that size (never the full original)
    videos: medium-quality copy to a temp folder → up to 12 key frames + audio → deleted after
    OCR of photos and key frames
  osxphotos (reads the Photos database, read-only): people you named, place names, Apple's scene labels, albums, captions, hidden flag
  whisper.cpp (local, Metal): transcript of each video's speech, any language
        │ one SSH session, the existing bundle protocol (new "photo" records)
        ▼
Server (sift-sync, import-bundle)
  media.db: one item per photo or video, no original stored (object_key NULL), cloud id kept
  previews/ and large/ (key frames stored as pages 1..n, like a PDF's pages)
  semantic media pass → vectors.db (search by meaning)
        ▼
Agent tools: search_media (source photos, people, place, about), view_media (frames as pages, transcript), show_media
        ▼
iPhone app: shows previews and large copies as now; "Open full photo" maps the cloud id to the photo in the iPhone's own library (PhotoKit) and opens it at full size, video included
```

## Size and time

| | Per item | 28,000 photos + 2,000 videos |
|---|---|---|
| Preview (512 px WebP) | ~20 KB | ~0.6 GB |
| Large copy (1600 px WebP) | ~200 KB | ~5.6 GB |
| Video key frames (up to 12, 1600 px) | ~1–2 MB a video | ~3 GB |
| Text in `media.db` (labels, OCR, transcripts) | ~1–5 KB | ~0.1 GB |
| Vectors (1 KB a part, 1–3 parts) | ~2 KB | ~0.1 GB |
| **Total on EBS** | | **~9–10 GB** of the 29 GB free |

If 3 GB of video frames is more than wanted, frames can be kept at 800 px (about a quarter of the size).

First run on the Mac (estimates; the check run measures them):

- Photos: 0.3–1 s each to fetch the 1600 px version from iCloud and run OCR, so about 3–8 hours.
- Videos: download a medium-quality copy, find frames and transcribe. About 10–30 s a video, so about 6–15 hours.
- The run can stop and resume at any time; the Mac remembers what the server acknowledged. Best left overnight on power. Later runs send only new and changed items and take minutes.
- Download traffic: the videos' medium-quality copies, probably 20–60 GB in total, each deleted after use.

Server side: the embedding backlog (~45,000 parts) runs in the sync job's spare time at one CPU core. That's roughly a day of sync runs, as when chats and email were first embedded. Search by meaning covers photos as the backlog fills; keyword and filter search work right away.

## What is read and what is skipped

Read, for each photo or video:

- Date and time, size, duration (videos), favorite flag
- Kind: photo, video, screenshot, Live Photo (the still), the key photo of a burst
- People: only the names you gave faces in Photos
- Place: Photos' place names (neighborhood, city, country). Not the raw GPS coordinates.
- Apple's scene labels ("beach", "dog", "food", "guitar"…)
- Albums the photo is in, its caption or title, keywords
- Text in the image (OCR), and for videos the transcript and text in the key frames
- The cloud identifier, so the iPhone can open the original

Never read or sent:

- The Hidden album and Recently Deleted
- Shared albums from other people (an option to include them later)
- The full-size originals (phase 2)

## Privacy and security

- Photos of IDs, passports, licences and diplomas are meant to be found: their text is stored as read, with no code masking, and the agent can read it (the owner's decision, 2026-12-10). Links are reduced to their domain, as in chats.
- No LLM runs before a question. OCR (Vision) and speech (whisper.cpp) run on the Mac, offline. The whisper model is downloaded once from Hugging Face at a pinned revision and checked by SHA-256; no personal data is sent.
- The web service still has no bucket access. Nothing in this plan adds an AWS key anywhere.
- Logs keep counts and timings only: no names, places, labels, text or file names.
- I (Claude) never run `collect-photos` in any mode and never open the Photos library: the owner runs it, as with the other collectors. The `CHECK=1` report shows counts only and is safe to paste.
- A photo deleted in Photos is removed from SIFT on the next run (preview, large copy, frames, text and vectors).

## Work, in order

### 1. Check run first (`make collect-photos CHECK=1`)

The risky parts are on the Mac, so they get tested first, on the owner's own library, with a counts-only report:

- Can a command-line tool get Photos access? PhotoKit wants an app's usage description. The helper embeds an Info.plist in its binary (`-sectcreate __TEXT __info_plist`); the first run shows macOS's permission prompt.
- How many items are on the Mac at full size and how many only in iCloud. Time and size to fetch a 1600 px version for 5 random items.
- How much of Apple's metadata is there: items with labels, people, place names; how many named people (a count, never the names).
- Video: time to fetch one medium-quality copy, find frames and transcribe it. It reports the language detected and the timing, never the text.
- The cloud identifier mapping works for a sample.
- Totals: photos, videos, screenshots, total video length, hidden items skipped.

The owner runs it and pastes the output; it decides the remaining choices (frame size, whisper model size, batch size).

### 2. Server (Python, `services/agent`)

- `media.db` schema v3:
  - a `photo_meta` table keyed by media row: cloud id, local id, kind (photo, video, screenshot, live), duration, favorite, people, place, labels, albums;
  - frames stored as large-copy pages `<sha>-<n>.webp`, reusing the PDF page mechanism.
- Bundle protocol (`chats/bundle.py`, format `sift-bundle/1` stays, new record types):
  - `{"t": "photo", "ref", "sha256", "date", "kind", "width", "height", "duration", "people", "place", "labels", "albums", "caption", "text", "transcript", "cloud_id", "sizes": [jpeg, frame1…frameN]}`. Everything is checked as untrusted input, as today. The 1600 px JPEG is the preview's and large copy's source; no original is uploaded.
  - `{"t": "photos", "refs": [...]}`: every item the library still has; others are forgotten.
- `media/library.py`: add an item without an original, with frames as pages.
- `media/tools.py`:
  - `search_media` gains `source: "photos"`, `people`, `place`, kinds `screenshot` and `video` from the library, and `about` (search by meaning). Results show place, people and duration.
  - `view_media` on a video gives frame N with `page`, and the transcript in pages.
  - The prompt section explains the photo library. For a video: look at several frames and read the transcript before describing it. For a trip or event: filter by date and place first.
- Scope (`scope.py`): a new place, `photos:icloud` ("Photos"), so a message can be limited to the photo library or exclude it.
- Semantic (`semantic/media_pass.py`): embeds each item's text (date, place, people, labels, caption, then OCR and transcript, in at most 3 parts of about 400 tokens), newest first, after the chat and mail passes. This also covers the existing "file text is next" item for PDFs at little extra cost; I'd include PDFs.
- `make media-status`: photo, video and screenshot counts, frames, backlog.

### 3. Mac collector

- `apps/mac/photokit-helper/`: a small Swift command-line tool, built by `make` with `swiftc` (Xcode is installed). Commands:
  - `list`: JSON lines of items (ids, dates, kind, size, hidden, cloud id)
  - `render ID`: 1600 px JPEG via `PHImageManager`, network allowed
  - `video ID`: temp medium-quality file, key frames by scene change (at most 12, at least the first and middle), audio as 16 kHz WAV
  - `ocr FILE`: Vision text, languages zh-Hant, zh-Hans, en, ja
- `chats/photos.py` (Mac-side Python):
  - joins the helper's list with osxphotos metadata by Photos' uuid;
  - plans new and changed items against `~/Library/Application Support/SIFT/photos-state.json` (hashed ids only);
  - runs whisper.cpp on each video's audio;
  - sends through the bundle.
- osxphotos goes in an optional `mac` dependency group, so the server never installs it.
- whisper.cpp from Homebrew plus a pinned model. The check run compares `large-v3-turbo` with a smaller model for speed; mixed Chinese and English is the deciding test. Apple's SpeechTranscriber is the fallback, but it needs the language chosen in advance, which suits mixed speech poorly.
- Make targets: `collect-photos [CHECK=1] [PREVIEW=1] [LIMIT=n] [SINCE=YYYY-MM-DD] [NO_VIDEO=1]`. `PREVIEW=1` shows a few items' read-out text to the owner only and sends nothing.

### 4. iPhone app

- `NSPhotoLibraryUsageDescription` in `project.yml`. The app asks for Photos access only the first time the owner taps "Open full photo".
- The media endpoint gives `cloud_id` for photo-library items (a new optional field; `docs/architecture.md` updated, and older clients ignore it).
- `MediaViewer`:
  1. map the cloud id to the local photo with `PHPhotoLibrary.localIdentifierMappings(for:)`;
  2. load it at full size, from iCloud if needed, or play the video;
  3. if mapping fails, fall back to the large copy and say so.
- SiftCore tests for the new field.

### 5. Docs, tests, evals

- New `docs/photos.md`. Update `docs/media.md`, `docs/search.md`, `docs/architecture.md`, and CLAUDE.md:
  - add `collect-photos` to the server commands;
  - add it to the "never run on the owner's data" list.
- Unit tests with fictional fixtures: the helper's output is faked, so tests never touch a Photos library.
- `make eval-files` gains a fictional photo library: a receipt screenshot from a ramen shop, a birthday video where people sing, a trip by place and date, a person by name. It checks that the tools surface the right items, with no LLM. `make eval-files-agent` runs only when asked.
- `make agent-test`, `agent-lint`, `ios-test`, `eval-files`, `eval-mail-meaning`.

### 6. Deploy and first run

1. `make deploy` (asks first).
2. The owner runs `make collect-photos CHECK=1`, then `PREVIEW=1`, then `LIMIT=200` as a trial, then the full run overnight.
3. `make media-status` and `make embed-status` to follow the backlog.

## Originals to S3 (step 7, after the first pass works)

`collect-photos ORIGINALS=1`: the Mac downloads each original from iCloud (one at a time, deleted after), and uploads it straight to the private bucket with a **presigned URL** the server makes for that one object:

1. The Mac sends the original's SHA-256 and size.
2. The server (sift-sync, which holds the bucket key) answers with a presigned PUT for `o/<sha[:2]>/<sha>`, valid 1 hour, bound to that SHA-256 (S3 rejects any other content).
3. The Mac PUTs the file; the server checks it with a HEAD and records `object_key`.

So gigabytes of video never pass through the EC2 disk or memory, and no AWS key goes to the Mac or the web service. Storage class Glacier Instant Retrieval: about $0.004 per GB-month (roughly $0.60 a month for 150 GB), a 90-day minimum, and $0.03 per GB read. That fits a copy that is rarely read, because the iPhone opens originals from iCloud. Files over 5 GB (one PUT's limit) are skipped and counted.

## Later (separate decisions)

- **Photos by what they look like** (an image embedding model, for "photos that look like this"). Apple's labels and OCR cover most questions; decide after using phase 1.
- **People across sources:** link a person named in Photos to their chats and email (the cross-source people lookup discussed 2026-12-10).

