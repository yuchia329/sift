# Using SIFT

What SIFT can do today, how to use it and keep it current, what it runs on, and what to watch. Setup and internals are in the [README](../README.md) and the other docs; this page is for day-to-day use.

## What it is

An iPhone app where you ask Claude about your own life: your email, your chats, your activity in Google and Meta's apps, and your photo library. A small backend on your own server keeps a searchable copy of that data and gives Claude read-only tools to search it. Claude runs on your personal Claude subscription. Nothing is shared with anyone else, and nothing in your data is sent to an LLM in the background: Claude only sees what its tools return while it answers you.

## What it can do now

### Sources

| Source | What SIFT keeps | How it gets there |
|---|---|---|
| Email: Gmail, Outlook, iCloud | Every email (promotions too), cleaned: quoted replies cut, links reduced to their site, one-time codes masked. Attachments that are photos or documents | Automatic: the server syncs every 10 minutes |
| WhatsApp | Every chat, with photos and files | `make collect-whatsapp` on the Mac |
| Messages (iMessage, SMS) | Every chat, with photos and files | `make collect-imessage` on the Mac |
| LINE | Chats you allow, with photos and files, from a Finder backup of the iPhone | Back up the iPhone in Finder, then `make collect-line` |
| Instagram, Messenger, Facebook, Threads | Direct messages with their photos; as "histories": what you liked, saved, followed, posted, commented and searched | Request Meta's data download (JSON), then `make collect-meta` |
| Google | As histories: Search, YouTube, Maps, Chrome and other My Activity. Gemini conversations as chats, with Gemini's answers | Request Google Takeout (My Activity as JSON), then `make collect-google` |
| Photo library (iCloud Photos) | A 1600 px copy of each photo, the text in it, video key frames, speech in videos, and Photos' people, places, labels and albums. Full-size originals in a private S3 bucket | `make collect-photos` on the Mac; `ORIGINALS=1` for the originals |

### What you can ask

- **Find things by what you remember, in any language.** "When did the leasing office replace my water heater?", "that restaurant my sister recommended last spring", or a Chinese question about an English email. Search by meaning uses a local model on the server, not an LLM.
- **Count and summarise.** "How many times did I order from that bakery this year?", "What did the climbing group decide about Saturday?"
- **See photos and documents.** "Show me the photo of my passport", "the receipts from the Japan trip". They appear as a grid under the reply; tap to open full screen. Photos from your library open from the iPhone's own library at full size, and videos play there.
- **Check what it read.** Under a reply that used your email, the app lists those emails ("3 emails"); tap one to read it as SIFT keeps it.
- **Limit where it looks.** In the message box, **Search in** picks mailboxes, chat apps or the photo library. Under a reply, **Search again in…** asks the same question somewhere else.
- **Add calendar events.** Ask, or let it suggest one from an email. The app shows a card; **Add to Calendar** opens iOS's own event editor, and nothing is added until you save it there.
- **Ask with your voice.** "Hey Siri, ask SIFT …", or put **Ask SIFT** from the Shortcuts app on the Action button.

### What it can't do

- Change anything outside SIFT: it cannot send, delete or reply to email or messages. The only action is proposing calendar events, which you confirm.
- Read data you haven't collected. Chats, Meta, Google and photos are only as fresh as your last collect run.
- Notify you or work in the background. It answers when you ask.

## Keeping it current

Email updates itself. Everything else is updated when you run its command on the Mac. Each run sends only what is new or changed, and can be stopped (Ctrl-C) and run again at any time.

| What | Command | Suggested |
|---|---|---|
| WhatsApp, Messages | `make collect-whatsapp`, `make collect-imessage` | Weekly, or before you need recent chats |
| LINE | Back up the iPhone in Finder, then `make collect-line` | Monthly |
| Photos | `make collect-photos`, then `make collect-photos ORIGINALS=1` | Monthly. Photos you deleted in Photos are removed from SIFT on the next run |
| Meta, Google | Request a new download or Takeout, then `make collect-meta` / `make collect-google` (`CHECK=1` first) | Every few months |

Useful checks (run from the repo on the Mac; they only read):

| Command | Shows |
|---|---|
| `make mail-status` | Connected mailboxes, email counts, last sync |
| `make chat-status` | Collected chats and their dates |
| `make media-status` | Files and photos stored, sizes, originals in the bucket |
| `make embed-status` | Search by meaning: how much is ready and what is still waiting |

After a large collect (a whole photo library), search by meaning takes a while to catch up: the server embeds about one file a second, and new email always goes first. Keyword search works straight away.

## What it runs on

| Part | Needs |
|---|---|
| **iPhone** | iOS 17 or later, with the Sift app installed from Xcode (`make ios-device`) |
| **Mac** | macOS with Xcode, uv and Homebrew; Apple Silicon recommended (speech in videos runs on the Mac). Full Disk Access for the terminal (Messages, LINE backup, the Photos database) and Photos access for the photo helper. About 1 GB for the speech model. For the photo library, run collect-photos in your own terminal, not from an editor that lacks Photos access |
| **Server** | A Linux host you control (Ubuntu 22.04/24.04 or Amazon Linux 2023, ARM or x86). It works on 2 vCPUs and 8 GB RAM shared with other apps: the web service, a mail sync job every 10 minutes, and the embedding service (about 1 GB while in use, stopped when idle) |
| **Server disk** | Email and chats take a few GB. Photos add about 0.4 MB per item for the 1600 px copies (about 12 GB for 30,000 photos and videos), plus about 1 KB per vector for search by meaning. Keep at least 10 GB free |
| **S3** | A private bucket for originals of attachments, chat files and the photo library. Photo originals use Glacier Instant Retrieval |
| **Accounts** | A Claude subscription (Pro or Max), an AWS account for the bucket, a domain, and an Apple ID for signing the app |

### What it costs

- **Claude:** your subscription. SIFT's use shares its limits with your own Claude use; the app shows a banner when a limit is reached and when it resets.
- **Server:** whatever the host already costs. SIFT adds disk, not a new machine.
- **S3:** photo originals in Glacier Instant Retrieval cost about $0.004 per GB a month (about $0.45 a month for 110 GB). Downloading originals again costs about $0.03 per GB, and objects are billed for at least 90 days. Attachments and chat files are small.

## What to watch

- **Personal use only.** The server signs in to Claude with your subscription. Don't give the app's token or the server to anyone else.
- **Renew the Claude token yearly.** `claude setup-token` makes a token that lasts one year. When it expires the app says "The server's Claude login failed": make a new token, put it in `/etc/sift/sift.env` (`ssh -t <host> sudoedit /etc/sift/sift.env`) and restart the service.
- **Check for extra usage** in your claude.ai settings. If it is on, heavy use beyond the plan's limits can be charged.
- **Free Apple signing lasts 7 days.** With a free Personal Team, run `make ios-device` again each week. The paid Apple Developer Program removes this.
- **Mailbox sign-ins can end** (password change, revoked access). `make mail-status` shows it; run the matching `make connect-*` again and nothing is lost.
- **Server disk.** Check free space after big collects (`df -h /` on the server). The photo library is the largest part.
- **Cloudflare in front.** If the domain goes through a proxied Cloudflare record, Cloudflare decrypts the traffic at its edge, so your questions and the replies pass through it in the clear.
- **Your exports stay on the Mac.** Meta downloads and Takeouts are read on the Mac; only the parsed messages and files go to the server. Delete the downloads when you no longer need them. If you keep them inside the repo, keep them in `data/`, which git ignores (the repo is public).
- **Chats you never want in SIFT.** LINE has a skip list (`make collect-line LIST=1`, then `SKIP=<id>`); Meta and Google have `SKIP=` too. `make remove-chat CHAT=<id>` deletes a chat already sent.
- **Backups.** The chat database is backed up nightly on the server. Email can always be synced again from the providers, and photo originals are in S3 as well as iCloud.

## When something goes wrong

| Symptom | What to do |
|---|---|
| The app can't connect | Check `https://<your domain>/healthz` in a browser. `make status` and `make logs` show the service |
| "Claude usage limit reached" | Wait for the reset time in the banner; it's shared with your other Claude use |
| A collect run stops part way | Run the same command again: it continues where it stopped |
| collect-photos: "Photos access is denied" | Allow your terminal app in System Settings → Privacy & Security → Photos, and run it from that terminal |
| A few items "failed" in collect-photos | Photos couldn't hand them over (often an item not fully in iCloud). The next run tries them again |
| An answer misses something recent | Collect that source again; for email, `make sync` runs the sync now |

More in the README's [Troubleshooting](../README.md#troubleshooting) and [Operations](../README.md#operations) tables.
