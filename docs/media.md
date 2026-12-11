# Media: email attachments, chat files and photos (M4)

SIFT keeps the photos and documents people send you so the agent can find them, look at them and show them to you. The server keeps a small preview of each file, a large copy of photos and of a PDF's first pages, its text and its details. The original is stored as it is in a private S3 bucket.

Sources: email attachments (the sync job), the photos, videos, voice notes and documents in WhatsApp, Messages, LINE, Instagram and Messenger chats (`make collect-whatsapp`, `make collect-imessage`, `make collect-line` and `make collect-meta` on the Mac, see [chats.md](chats.md)), and the photos and videos of the owner's own Instagram and Facebook posts (`collect-meta`, filed under the "Instagram activity" and "Facebook activity" histories). For chats, every file type is kept (videos and voice notes too, with WhatsApp's thumbnail as a video's preview), except stickers. iPhone photos (HEIC) cannot be decoded on the server, so the Mac sends a JPEG of each (1600 px, made with macOS's `sips`) for the preview and large copy. The owner's own photo library (iCloud Photos, `make collect-photos`) is kept the same way, with Photos' details, the text read in each photo and video key frames: see [photos.md](photos.md).

## What is kept

| | Kept | Skipped |
|---|---|---|
| Emails | All categories except promotions and social notifications ([integrations.md](integrations.md), categories) | Promotions and social notifications |
| Files | Photos, PDFs, Office documents, text files, up to `SIFT_MEDIA_MAX_BYTES` (100 MB) | Logos and signature images (inline images under 50 KB, any image under 10 KB), calendar invites, contact cards, signatures, `winmail.dat`, archives, executables, video |

For each file, the sync job (`mail/attachment_sync.py`, `media/library.py`):

1. Reads it from the provider: the whole message over IMAP, or the attachment over Microsoft Graph. Gmail over the API has no attachment reader yet.
2. Hashes it with SHA-256. A file already stored, for example the same PDF in three emails, is stored once and gets one more appearance.
3. Makes a WebP preview at most 512 px on its longest side: the photo itself, or the first page of a PDF. A photo bigger than that also gets a large copy of at most 1600 px, and a PDF gets large copies of its first 10 pages: the app shows these full screen, and the agent reads small print in them (`view_media` with `size: "large"`). It also extracts the text of up to 20 PDF pages, or of a text file. Links are reduced to their domain and one-time codes are masked, as for email.
4. Uploads the original as it is, with its content type, to `s3://<bucket>/<prefix>o/<sha[:2]>/<sha>`. The preview is saved first, so a local failure leaves nothing in the bucket.
5. Records the file and its appearance in `media.db`: the email's mailbox, date, sender and subject, plus the file name.

With `SIFT_MEDIA_STORE=off`, nothing is uploaded: the library then keeps previews and text only.

**No encryption by SIFT.** The owner decided (2026-12-08) that originals go to the bucket unencrypted: the AWS account is theirs alone, the bucket blocks public access, and S3 encrypts at rest (SSE-S3). The accepted risk: anyone holding a credential that can read the bucket (the sync job's key, the owner's own AWS keys, the instance role) can read every file. If a key leaks, deactivate it in IAM at once.

The pass runs after the mail passes, in what is left of the run's 25 minutes, newest emails first. A large backlog is spread over several runs. An upload failure stops the pass without marking the email done, so the next run tries it again. When an email is deleted at the provider, or its mailbox is disconnected, its appearances are forgotten. A file nothing points to any more is deleted from the bucket and from the preview folder.

Files stored before large copies existed get them from a catch-up step after the attachment pass: at most 5 minutes a run, newest first, it downloads each photo's or PDF's original from the bucket and makes the copies. A file whose original cannot be fetched is tried again next run; one that cannot be decoded (a HEIC original, a broken file) gets none, and the app and agent use its preview. `make media-status` shows `large_pending`.

No LLM is involved: previews and text come from Pillow and pdfium. The agent looks at a preview only inside the owner's own turn, when it calls `view_media`.

## Files on the server

| Path | Written by | Contents |
|---|---|---|
| `/var/lib/sift-mail/media.db` | sift-sync (the web service opens it read-only) | One row per file, one per appearance, two FTS5 tables (words; Chinese and Japanese character pairs), and which emails were read |
| `/var/lib/sift-mail/media/previews/` | sift-sync | WebP previews, group `sift-mail`, files 0640 |
| `/var/lib/sift-mail/media/large/` | sift-sync | Large copies, `<sha>-<page>.webp` (a photo has page 1), group `sift-mail`, files 0640 |
| `s3://<bucket>/<prefix>o/…` | sift-sync | Originals |

Size on disk is about 20–60 KB per preview plus the text, and about 100–300 KB per large copy. Ten thousand files take roughly 0.5 GB of previews; a mailbox and chats with about 3,000 photos and 1,300 PDFs come to about 1.2 GB of large copies.

## Agent tools

- `mcp__sift__search_media`: keywords (file name, the email's subject or the chat's name, caption, text in the file) and filters (kind, source, sender, dates; for the photo library also `photo_kind`, `place`, `people`), and `about` for search by meaning once files have vectors ([search.md](search.md)). It returns `<file id="m12" kind=… date=… from=… name=… email=… size=…>` blocks, and `<photo …>` blocks for the photo library.
- `mcp__sift__view_media`: one file's preview as an image block, its details, and its text in pages of 6,000 characters. `size: "large"` gives the large copy instead (to read sheet music, a receipt, a scanned page), and `page` one of a PDF's first 10 pages; without a large copy it says so and gives the preview.
- `mcp__sift__show_media`: shows files to the owner. The ids it is given (in order, at most 20) appear as a grid of previews under the reply in the app, which opens them full screen. The agent uses it when the owner asks to see files, after checking they are the right ones; only those files are shown, never the ones it merely looked at. It changes nothing: the turn reports each file to the app (`media` events, [architecture.md](architecture.md) "Files shown in a reply").

`read_chat` and `get_email` also give the ids of the files in a conversation or email (`[photo m812]`, `Kept as files: m813 score.pdf`), so the agent can go from a discussion to its files without searching again.

All three tools are read-only and start every result with the untrusted-data note (`show_media` returns only ids and details). They appear once `media.db` has at least one file; set `SIFT_MEDIA=off` in `sift.env` to hide them. The originals are never read by the web service: it has no bucket access, and it drops any AWS key from its environment. The app gets its images from the web service (`GET …/media/{id}`), which serves only the previews and large copies of files a reply showed.

`make eval-files` checks, without an LLM, that the tools let an agent pick the right files from a fictional choir chat (sheet music revised once, one version settled on); `make eval-files-agent` asks a real agent (uses quota). See [evals/files/README.md](../evals/files/README.md).

## Setup

### 1. Bucket

In the AWS console, S3 → Create bucket, in the server's region:

- Name: anything unique, such as `sift-media-<random>`.
- Block all public access: on (the default).
- Bucket versioning: off. A deleted file should be gone, and versions would keep paying for it.
- Default encryption: SSE-S3 (the default). S3 encrypts the stored files; SIFT does not.
- Object Ownership: bucket owner enforced (ACLs disabled, the default).

### 2. Access for the sync job

Grant only these actions, on the prefix only (replace `BUCKET`):

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"],
      "Resource": "arn:aws:s3:::BUCKET/sift/*"
    }
  ]
}
```

There are two ways to give the sync job this policy. Pick one:

- **An access key for the sync job only (recommended on a host shared with other apps).**
  1. Create an IAM user with only this policy, and an access key for it.
  2. Add `AWS_ACCESS_KEY_ID=…` and `AWS_SECRET_ACCESS_KEY=…` to `/etc/sift/sync.env` (`ssh -t <host> sudoedit /etc/sift/sync.env`). Paste them in your own terminal, never into a chat.

  Only root and the sync job can read that file, so other apps on the server (k3s pods, other users) cannot use the key. The sync job redacts the secret from its logs.

- **An instance role.** Attach the policy to the instance's IAM role (EC2 → instance → Actions → Security → Modify IAM role). boto3 finds the role's credentials through the instance metadata service with no settings.

  Every process on the instance can use the role, including other apps' containers if the metadata hop limit is 2 or more. Keep IMDSv2 required with hop limit 1, so pods cannot reach it. If the instance still accepts IMDSv1, use the access key.

### 3. Turn it on

Edit `/etc/sift/sync.env` (`ssh -t <host> sudoedit /etc/sift/sync.env`):

```
SIFT_MEDIA_STORE=s3
SIFT_MEDIA_BUCKET=<bucket name>
SIFT_MEDIA_REGION=us-east-1
```

The next sync (every 10 minutes, or `make sync`) starts the attachment pass. `make media-status` shows counts and sizes, with no file names.

For development, `SIFT_MEDIA_STORE=local` keeps the originals under `<data_dir>/media-objects`.

### Settings (`/etc/sift/sync.env`)

| Setting | Default | |
|---|---|---|
| `SIFT_MEDIA_STORE` | `off` | `off`, `s3` or `local` |
| `SIFT_MEDIA_BUCKET` | | Required for `s3` |
| `SIFT_MEDIA_PREFIX` | `sift/` | Key prefix inside the bucket |
| `SIFT_MEDIA_REGION` | boto3's default | The bucket's region |
| `SIFT_MEDIA_MAX_BYTES` | 104857600 | Larger files are skipped |

## Cost

S3 Standard in us-east-1 costs about $0.023 per GB-month. Uploads cost $0.005 per 1,000 and reads $0.0004 per 1,000. Traffic between EC2 and S3 in the same region is free. 50 GB of originals is a little over $1 a month.

A lifecycle rule moving objects older than 30 days to Standard-IA would halve storage cost. Leave it off unless the bucket grows large: Standard-IA bills a 128 KB minimum per object and charges per GB read.

## Not yet

- Gmail API (not IMAP) attachments.
- Photos by what they look like (an image embedding model): files are found by their text, names, Photos' labels and details.
