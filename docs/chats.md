# Chat imports (Milestone 3)

SIFT can search chat history you export from WhatsApp and LINE, and read WhatsApp and Messages (iMessage, SMS) straight from their databases on your Mac. It also reads Instagram and Messenger messages from Meta's data download, and, as [histories](#histories-your-own-activity-in-an-app), what you liked, saved, followed, posted, searched and watched on Instagram, Facebook, Threads, Google, YouTube, Maps and Chrome. To use an export, you export a chat on your phone, copy the file to your Mac, and run one command. The Mac reads the file and sends only the parsed messages to the server. The agent then reads them with four read-only tools. Like email, chats are indexed without any LLM, and SIFT never sends a message.

```
phone: Export chat ─▶ file on the Mac ─▶ chat-parse (on the Mac) ─JSON over SSH─▶ import-chat (sift-sync) ─▶ chats.db
                                                                          web service ─read-only─▶ chats.db ◀─ chat tools
```

## WhatsApp for Mac: every chat and its files at once

If WhatsApp for Mac is installed and linked to your phone, SIFT can read its database instead of exports. You get every chat at once, which messages are yours, and the photos, videos, voice notes and documents the Mac has downloaded.

```
WhatsApp for Mac's ChatStorage.sqlite + Message/Media ─▶ collect-whatsapp (on the Mac) ─one SSH session─▶ import-bundle (sift-sync)
                                                                           ├▶ chats.db
                                                                           └▶ media library (previews, originals in S3)
```

```bash
make collect-whatsapp CHECK=1     # can this version read your WhatsApp database? Counts only, no names
make collect-whatsapp PREVIEW=1   # what would be sent: chats, messages, files and their size
make collect-whatsapp             # send new and changed chats and new files
make collect-whatsapp NO_MEDIA=1  # chats only
```

- **macOS asks first.** The first run asks to let your terminal access data from other apps. Allow it, or add the terminal under System Settings → Privacy & Security → Full Disk Access.
- **Nothing is written to WhatsApp's folder.** The database is copied with SQLite's backup API into a private temporary folder, read there, and deleted.
- **Only changes are sent.** A chat with any new or removed message is sent again whole, and the server replaces it. A file is sent once. The Mac remembers what the server confirmed, in `~/Library/Application Support/SIFT/whatsapp-state.json`. That file holds hashes, not names or phone numbers. An interrupted run sends the rest next time.
- **Files** go to the media library ([media.md](media.md)): previews and text on the server, originals in a private S3 bucket. While media storage is off on the server, only the chats are sent, and the files follow once it is on. Files over the size limit (100 MB) are skipped. A file whose message was deleted in WhatsApp is deleted from SIFT on the next run.
- **Only what the Mac has.** A linked Mac gets the history WhatsApp synced to it when it was linked, plus everything after. Media the Mac never downloaded is counted (`not downloaded`) but cannot be sent.
- **Ids and names.** Chats get ids like `whatsapp-3fa9c01d2e`, a hash of the WhatsApp id, so renaming a chat keeps its id. Your messages are sent as "Me" (change it with `ME="Alex"`). Others show their contact name, the name they set in WhatsApp (shown as `~Name`), or their number. If you imported the same chat from an export before, remove that copy with `make remove-chat` to avoid duplicates.
- **Unknown layout.** WhatsApp's database is private and changes between versions. If `CHECK=1` reports missing columns, the collector refuses to guess. The report lists only table and column names and counts, so it is safe to share.

LINE for Mac keeps its history encrypted, so SIFT reads LINE from a Finder backup of the iPhone instead: see [LINE from a Finder backup of the iPhone](#line-from-a-finder-backup-of-the-iphone).

To see what a backup holds without sending anything, `make line-backup-check` (on the Mac, from a terminal with Full Disk Access) reports what the newest backup holds for LINE: folders with every id- or name-like part masked, file counts, sizes and kinds (sniffed from the first bytes), and each database's tables, row counts and column names. It never prints a file name, chat name or message, and never writes to the backup. For an encrypted backup it asks for the backup password on the terminal (never stored or printed), decrypts Manifest.db and LINE's databases into a private temporary folder that is deleted at the end, and decrypts only the first 16 bytes of every other file, in memory (`chats/ios_backup.py`). Its `links` part (`chats/line_links.py`) counts how many files under `Message Attachments` and `Message Thumbnails` tie to a message (folder = the chat's LINE id, file name starting with the message's server id `ZMESSAGE.ZID`), how many photo, video, voice and file messages have a full-size file, only a thumbnail or nothing, and the same for the five chats with the most photo messages (ranked, never named); file names appear only as shapes such as `N18.thumb`. `make line-backup-check NAMES=1` prints only that top-five list, with each chat's type (one-to-one, group, multi-person chat), name (your nickname for a contact first) and size, for the owner's own terminal; adding `LAST=10` (and `CHAT=2` for another rank) also prints that chat's newest messages, with the sender (`you` when LINE records no sender) and whether each photo's file is in the backup. Glance over the output before sharing it: a folder name made only of plain Latin letters is shown as it is.

## LINE from a Finder backup of the iPhone

A Finder backup of the iPhone holds the LINE app's messages and the photos, videos, voice messages and files LINE kept on the phone. `make collect-line` reads the newest backup on the Mac, ties each file to its message (the file is named by the message's server id, in a folder named by the chat's LINE id) and sends chats and files with the same protocol and server side as WhatsApp (`import-bundle`).

```
iPhone ─Finder "Back Up Now"─▶ backup on the Mac ─▶ collect-line (on the Mac) ─one SSH session─▶ import-bundle (sift-sync)
```

```bash
make collect-line LIST=1               # every chat: id, messages, photos, newest date, type and name (your terminal only)
make collect-line LIST=1 FIND=fruit    # only chats whose name contains "fruit"
make collect-line SKIP=line-3fa9c01d2e # never send this chat (SKIP=none: send every chat)
make collect-line PREVIEW=1            # what would be sent: chats, messages, files and their size
make collect-line SINCE=2026-11-01     # send chats, but only the files of messages from that date on
make collect-line                      # send new and changed chats and new files
```

- **Back up first.** Only what is in the backup is sent: for this week's photos, back up the iPhone in Finder (iPhone → Back Up Now, "Encrypt local backup" can stay on), then run the command. An encrypted backup asks for its password on the terminal; it is never stored or printed.
- **Full Disk Access.** macOS guards the backup folder: give your terminal Full Disk Access, as for Messages.
- **The skip list comes first.** Nothing is sent until the skip list exists. `LIST=1` shows every chat with its SIFT id (`line-` and a hash of the LINE id, so renaming a chat keeps its id); `SKIP=<id>` (several ids separated by spaces) adds chats that must never leave the Mac, `UNSKIP=<id>` takes one off, `SKIP=none` starts an empty list. The list is `~/Library/Application Support/SIFT/line-skip.json` and holds SIFT ids only. A chat sent before it was skipped stays on the server until `make remove-chat CHAT=<id>`; the command says so.
- **Open chats** (LINE's communities of strangers) are left out; `OPEN_CHATS=1` sends them too.
- **Messages.** Your own messages are those LINE stores without a sender, sent as "Me" (`ME="Alex"`). Others show your nickname for them, else their LINE name. Calls are left out; stickers become `[sticker]`; photos, videos, voice messages and files become `[photo]`, `[video]`, `[voice message]` and `[file: name.pdf]` with their caption. The newest messages may still be in the database's write-ahead log: it is read too.
- **Files.** LINE keeps the full-size file only when it was opened or downloaded on the phone. Otherwise the backup may have LINE's small copy: it is sent as `photo (small copy).jpg` (`video (preview).jpg` for a video). When a later backup has the full-size file, the next run sends it and the server forgets the small copy. Files LINE kept nothing of are counted but cannot be sent.
- **Size.** Most photos also get a large copy on the server (about 100–300 KB each), so all of LINE's photos can take several GB of the server's disk. `PREVIEW=1` shows the total of the originals; `SINCE=` sends recent files first and older ones on a later run without it.
- **Only changes are sent**, as for WhatsApp: the Mac remembers what the server confirmed in `~/Library/Application Support/SIFT/line-state.json` (hashes only). If you imported a LINE chat from an export before, remove that copy with `make remove-chat` to avoid duplicates.
- **Nothing is written to the backup.** LINE's databases are decrypted into a private temporary folder that is deleted at the end; photos and files are decrypted in memory, one at a time, when they are sent.

## Histories: your own activity in an app

A history is stored like a chat, one message per thing you did, so search, counts, search by meaning and "Search in" work on it unchanged. Its sender is the account, channel, page, site or place the entry is about, or you for your own searches, posts and comments. A history is a chat row with `history = 1`; `list_chats` calls it "history of the user's own activity", the places list counts it apart ("2 chats, 1 history"), and the agent's instructions say what histories are and that `count_chat_messages` grouped by sender ranks the channels, accounts or sites. They are there for questions about your tastes, interests and habits.

| History (SIFT id) | From | Holds |
|---|---|---|
| Instagram activity (`instagram-activity`) | Meta's download | posts, comments and stories you liked, posts you saved, accounts you follow and accounts that follow you, your close friends list, your posts and stories (with their photos and videos) and comments, stories you viewed and the story polls, quizzes, questions and sliders you answered (sender: the story's account), your searches, videos and posts Instagram says you watched or viewed (it keeps only recent weeks), links you opened, topics Instagram links to you |
| Facebook activity (`facebook-activity`) | Meta's download | reactions, comments, posts, stories and uploaded photos and videos (with the files), saved links and your saved collections, searches, pages you like or follow, friends, friend requests you sent and received, profiles you visited, apps and sites you use with Facebook, groups, groups and events you visited, events (answers and invitation links, dated by the event's start), places you were tagged at and cities you checked into, Marketplace items you looked at or reacted to and sellers you messaged (sender: the seller), topics Facebook links to you |
| Threads activity (`threads-activity`) | Meta's download (Threads' own, or a `threads` folder in Instagram's) | your posts and replies (with their photos), posts you liked, saved or reposted (sender: the account, from the post's link when the file names none), posts Threads says you saw, accounts you follow and accounts that follow you, your searches |
| Google Search history (`google-search`) | Takeout | searches (also image and video searches) and the pages you opened from them (title and site) |
| YouTube history (`youtube-history`, app YouTube) | Takeout | videos watched (sender: the channel), searches, subscriptions |
| Google Maps history (`google-maps`) | Takeout | searches and directions, saved places, your reviews |
| Chrome history (`google-chrome`) | Takeout | pages visited: title and site, never the address |
| Google activity (`google-activity`) | Takeout | everything else My Activity holds: Discover, Play, Shopping, News, Lens… (and Gemini entries without a conversation: cleared, created) |

Gemini conversations from Takeout are not a history: each becomes a chat of its own (app Google, `gemini-…`, titled "Gemini: " and its first prompt), with your prompts (and the names of files you attached; the files are not sent) and Gemini's answers, which Takeout gives as HTML and SIFT keeps as plain text (lists, tables as `| a | b`, code as it is). A prompt is cut at 8,000 characters and an answer at 16,000.

Each entry starts with a tag when SIFT writes the text (`[you liked a post]`, `[you saved a place]`, `[your comment] …`); Google's own titles ("Searched for …", "Watched …", in your account's language) are kept as they are.

## Instagram, Facebook and Threads from Meta's data download

Meta has no API for your own messages, likes or saves, but its data download has them. In the Instagram or Facebook app: Accounts Center → Your information and permissions → Download your information → choose Instagram, Facebook and/or Threads, **format JSON**, date range All time, media quality Medium. Meta emails a link when it is ready (hours to a few days); download every part. Threads comes as a download of its own (`threads-…`).

```
Meta's .zip files ─▶ collect-meta (on the Mac) ─one SSH session─▶ import-bundle (sift-sync)
```

```
make collect-meta CHECK=1               # what the download holds: counts, and the layout of files not read (no content)
make collect-meta LIST=1 [FIND=amy]     # every chat and history: id, messages, files, newest date, type and name (your terminal only)
make collect-meta SKIP=instagram-3fa9c01d2e   # never send this chat (UNSKIP= takes it off)
make collect-meta PREVIEW=1             # what would be sent
make collect-meta [SINCE=2026-01-01]    # send new and changed chats and histories, and files (from SINCE on)
```

- **Where it reads.** By default every `instagram-*`, `facebook-*`, `threads-*`, `meta-*` and `messenger-*` .zip in `~/Downloads` (a download in several parts is read as one); `EXPORT="a.zip b.zip"` chooses others. A folder given there is read as its matching .zip files; when it holds none, as the downloads unpacked in it side by side (subfolders named `instagram-…`, `facebook-…`, `threads-…`, as Finder unzips them: each is read as a download of its own, and other folders beside them are counted, not read); otherwise as one unpacked download. Nothing is extracted to disk: JSON is read from the zip in memory, and a file only when it is sent. Whose download each is comes from its name, or else its layout; `APP=instagram`, `APP=facebook` or `APP=threads` when neither says. Keep unpacked downloads outside the repository (`/data/` is git-ignored in case).
- **Messages.** Each thread in `messages/inbox`, `archived_threads` and `e2ee_cutover` becomes a chat (app Instagram, Messenger, or Threads when Threads' download holds messages) with its photos, videos, voice messages and files. A shared post becomes `[shared a post by NAME] caption (instagram.com/p/CODE)`: Meta's download has the caption (when the post still had one) and the link, never a picture of the post. Links to an Instagram post or reel, or a Threads post, are kept as `instagram.com/p/CODE` or `threads.com/@name/post/CODE`, without `https://` (the server would reduce it to the domain) and without the query, whose `igsh=` says who shared it; liked, saved and viewed posts in the histories keep theirs the same way. Any other link keeps only its site, when it leads off Meta. `CHECK=1` counts shared posts per app, with how many came with a caption and how many with a post link. Unsent messages and calls are left out; so are message requests and filtered threads (mostly strangers and spam). Your name in the messages is found from the download's profile, or as the one person in every thread; `ME="Alex Chen"` sets it.
- **Encrypted Messenger chats** (the default since late 2023) are not in this download. Messenger.com → profile photo → Privacy & safety → End-to-end encrypted chats → Message storage → Download secure storage data gives them (on a computer, with secure storage on). Add that file to `EXPORT=` and check it with `CHECK=1` first: when it has the same layout it is read the same way.
- **Activity** becomes the Instagram, Facebook and Threads histories (above). Your stories (Instagram's and Facebook's archive) come with their photos and videos, as posts do. Blocked, restricted and unfollowed accounts, follow requests, people Meta suggests, contacts, ads you were shown, notifications, location, payments, games, login and device data, Instagram's insights (your posts' reach) and your profile are not read. Fields that say nothing (a poll's colors and font sizes, whether a link is still valid) are dropped. Facebook in another language labels its fields in that language (`名稱`, `賣家`); the reader knows the common ones. An entry found in two downloads (Threads' posts can be in both Instagram's and Threads' own) is kept once.
- **Threads' layout** differs between guides and years (a `threads/` folder with `threads_and_replies.json`, `liked_threads.json`, `saved_threads.json`, or `your_activity_across_threads/` with `likes.json`, `saved.json`, `reposts.json`); all of these are read. Run `CHECK=1` on a new Threads download first: anything else shows up under "Files not read".
- **Meta's text encoding.** Meta writes UTF-8 as if each byte were a Latin-1 character; it is fixed on the way in, so Chinese and emoji arrive intact.
- **A format Meta changed.** Files are recognized by their folder and file names, or, for a file whose name is new, by the words of its JSON's top-level key (`friends_v2`, `installed_apps_v2`, `ig_stories`, `posts_seen`), which Meta tends to keep when it renames a file; entries by their shape, including Meta's newer `label_values` records (one record per file or per list item, names listed in a `vec`). `CHECK=1` lists files that were not read, and known files where nothing was read, with their layout only (keys and value types). Meta's own folder and file names (lowercase words) are shown; a download's folder, a message thread's folder and any name with capitals, digits or dashes are masked. Files whose every entry was already read from another download are counted, not listed. Safe to share for fixing the reader.
- **Only changes are sent**, as for WhatsApp (`~/Library/Application Support/SIFT/meta-state.json`, hashes only). The skip list is `meta-skip.json` next to it, SIFT ids only; unlike LINE's it is optional.

## Google, YouTube, Maps, Chrome and Gemini from Google Takeout

Google has no API for your own search history outside Europe, but Takeout has it. At takeout.google.com: deselect all, then select My Activity (**Multiple formats → JSON**: its default, HTML, cannot be read), YouTube and YouTube Music (**Multiple formats → history: JSON**; under "All YouTube data included" keep history and subscriptions and untick videos, your uploads, which can run to many GB and are not read), Maps (your places), and Chrome if you want browsing history. Then: send download link via email (the files land on the Mac, where `collect-google` looks, and no other cloud gets a copy), export once, .zip (other file types are not read), any size (a Takeout split into parts is read as one; keep older `takeout-*` .zip files out of `~/Downloads`). Takeout can also repeat the export, but each import replaces the histories sent before: with Google's auto-delete on, a later export holds less, and the older entries would go.

```
make collect-google CHECK=1             # what Takeout holds: entries per history, files not read (layout only)
make collect-google LIST=1              # the histories
make collect-google SKIP=google-chrome  # never send this history (SKIP=gemini: no Gemini conversations)
make collect-google PREVIEW=1           # what would be sent
make collect-google                     # send new and changed histories
```

- **Where it reads.** Every `takeout-*` .zip in `~/Downloads`, or `TAKEOUT="a.zip"` (a folder is read as its `takeout-*` .zip files, or, when it holds none, as an extracted Takeout). Several exports can be read as one, for example a later My Activity export beside an earlier one with Chrome and YouTube, unzipped by Finder as `Takeout`, `Takeout 2`…: `TAKEOUT='"data/Takeout 4" "data/Takeout 7"'` (quote each folder; records in two files are counted once). Takeout's HTML is not read; `CHECK=1` says when My Activity came as HTML. Takeout names folders in your account's language, so files are recognized by what is in them.
- **Left out:** ads Google showed you (My Activity records "From Google Ads"), where you were when you searched (location info), labeled places (home, work), full page addresses (Chrome visits keep title and site), and records that appear in two files (YouTube's history repeats My Activity's).
- **Your name.** Your own searches are sent as "Me" (`ME="Alex"`).
- **Only changes are sent** (`google-state.json`, hashes only; skip list `google-skip.json`).

## Messages (iMessage and SMS) on the Mac

If your Mac is signed in to Messages with Messages in iCloud turned on, it holds your iMessage and SMS history, and SIFT can read it the same way as WhatsApp. It uses the same protocol and server side (`import-bundle`), so chats land in `chats.db` and files in the media library.

```
~/Library/Messages/chat.db + Attachments ─▶ collect-imessage (on the Mac) ─one SSH session─▶ import-bundle (sift-sync)
```

```bash
make collect-imessage CHECK=1     # can this version read your Messages database? Counts only, no names
make collect-imessage PREVIEW=1   # what would be sent
make collect-imessage             # send new and changed chats and new files
make collect-imessage NO_MEDIA=1  # chats only
```

- **Full Disk Access first.** macOS protects Messages' folder. Add your terminal app under System Settings → Privacy & Security → Full Disk Access, then open a new terminal window. Without it the command says so and stops. Anything else that runs in that terminal gets the same access, so you can remove it again after a run.
- **One chat per conversation.** A person's iMessage and SMS threads (same number or address) become one chat. Reactions (tapbacks) and group events (renames, people added) are left out. Text that newer macOS stores only in its rich-text form is read from there.
- **Names** come from the Mac's Contacts database (also covered by Full Disk Access). People not in Contacts show as their number or address, as in Messages. A group without a name is titled with its first members' names. Your own messages are sent as "Me" (`ME="Alex"` to change it).
- **Ids** look like `imessage-3fa9c01d2e`, a hash of the conversation's number, address or group id. The state file (`~/Library/Application Support/SIFT/imessage-state.json`) holds hashes only.
- **Files**: photos, videos, voice messages and documents that are on the Mac (with Messages in iCloud, older ones may be only in iCloud: counted as not on disk). iPhone photos are HEIC, which the server cannot decode, so the Mac makes a JPEG preview with macOS's own `sips` and sends it with the original. Stickers and link previews are not sent as files.
- **Unknown layout.** Messages' database is Apple's private format. `CHECK=1` reports missing columns as table and column names and counts only.

## Exporting a chat

**WhatsApp (iPhone):**
1. Open the chat and tap its name at the top.
2. Choose **Export Chat**, then **Without Media**.
3. AirDrop the `.zip` to your Mac or save it to Files. SIFT reads the `_chat.txt` inside the zip and ignores any media.

**WhatsApp (Android):** open the chat, then ⋮ → More → **Export chat** → Without media. This gives a `.txt` file.

**LINE:** open the chat, then ≡ (the menu at the top right) → Settings → **Export chat history**. This gives a `.txt` file.

Each export holds one chat, and both apps can only export them one at a time. WhatsApp exports at most the newest 40,000 messages without media.

## Importing

```bash
make chat-preview FILE="~/Downloads/WhatsApp Chat - Sam Rivera.zip"   # parses on the Mac and uploads nothing
make import-chat FILE="~/Downloads/WhatsApp Chat - Sam Rivera.zip"
make import-chat FILE=~/Downloads/line-family.txt ME="Alex" CHAT=line-family
make chat-status                                                    # imported chats, counts, dates, notes
make chat-note CHAT=line-531af853 NOTE="climbing partners, Taipei gym"   # what the chat is for
make remove-chat CHAT=whatsapp-sam-rivera                          # also forgets the chat's files
```

**Times.** Export files record local times without a time zone. They are read in your Mac's time zone (`LOCAL_TZ`, taken from `/etc/localtime`), so messages sent while travelling keep the clock time of wherever you were.

**Dates.** Some exports write dates as numbers, such as `3/4/24`. SIFT works out from the file whether the day or the month comes first: a number above 12 can only be a day. If no date in the file shows which, it assumes month first; pass `DATES=dmy` to read day first.

**Which sender is you** decides "messages I sent" questions:
- In a one-to-one chat, the export is named after the other person (the WhatsApp file name, or LINE's first line), so you are the other sender.
- For a group, give `ME="your name as the chat shows it"`.
- If you leave `ME` out, the server uses your name from earlier imports from the same app.
- The preview shows what it decided.

**Chat id.** Each chat gets an id such as `whatsapp-sam-rivera`. A name with no Latin letters gets a short hash, such as `line-531af853`. Use `CHAT=line-mom` to choose your own.

**Notes.** A chat's name often says what it is about ("攀岩小隊", "Fresh Picks"), but not always ("A班", an emoji). `make chat-note CHAT=<id> NOTE="badminton club"` stores a line of your own on what the chat is for, up to 300 characters; `NOTE=""` removes it. The note:
- shows in `list_chats` and `make chat-status`, so the agent can pick which chats to search;
- is embedded with the chat's name at the head of every stretch of the chat, so search by meaning leans toward that chat for its topic. The sync job embeds the chat's stretches again after a note changes (`make embed-status` counts the chats waiting as `chats_to_embed_again`); the old vectors serve until then;
- is kept when the chat is imported or collected again, and removed with the chat.

The note is read from stdin on the server, so quotes and `$` in it arrive as typed. It is never logged. Keyword search does not look at notes: keywords match what people wrote.

**Importing again.** Importing the same chat again (same app and name, or the same `CHAT=`) replaces the earlier import entirely, because exports have no message ids to match on. To update a chat, export it again and re-import it.

**Formats.** WhatsApp files from iPhone and Android are supported in US, UK and European date styles, plus the Chinese and Japanese ones (`[2023/12/25 下午9:41:05]`). LINE files are supported in English, Chinese and Japanese. Lines the parser doesn't understand are reported by their shape only, with digits shown as 9 and letters as a, so you can report a new format without sharing the chat.

**Not supported:**
- **WeChat:** it has no export. Its device-to-device migration and backups are encrypted, and the only tools that read its database extract the key from the running app, which breaks WeChat's terms.

## Storage

`chats.db` sits next to the mail index (`/var/lib/sift-mail/chats.db` on the server). It is written by the `sift-sync` user through `make import-chat` and read by the web service through the `sift-mail` group.

It has these tables:
- `chats`: one row per chat, holding the app, name, whether it's a group or a history (`history`, added in version 3: the web service also reads an index from before it, whose chats are then all conversations), and your name in it.
- `chat_notes`: your note on a chat, if any. No foreign key, so a re-import (which stores the chat row again) keeps it; `remove-chat` deletes it. The web service also reads an index from before this table existed (it then has no notes); the next `import-chat`, collect or `chat-note` adds it.
- `chat_messages`: every message, with its date, sender, kind (`text`, `media` or `system`) and cleaned text.
- `chat_chunks`: stretches of conversation used for search. A stretch ends at a pause of more than 45 minutes, or at 40 messages or 2,500 characters. It has two FTS5 indexes, one for words and one for Chinese and Japanese character pairs, built the same way as the mail index.

Message text is cleaned on the way in, as email text is: links are reduced to their domain and one-time codes are masked.

`chats.db` is not in the nightly backup. Keep your export files, because re-importing them rebuilds it.

## The agent's tools

| Tool | Does |
|---|---|
| `search_chats` | Keyword search over stretches of conversation, with filters for chat, app, sender and dates; `about` searches by meaning once the sync job has embedded the chats ([search.md](search.md)). Returns ids like `c42`, with snippets |
| `read_chat` | One stretch in full, every message with its time and sender (yours are marked "(the user)"), plus the ids of the stretches before and after. A photo or file kept in the media library shows its file id (`[photo m812]`), for `view_media` and `show_media`; one that was not kept says `file not kept`. A message and its files are matched by their exact time, which both get from the app's own record of the message |
| `count_chat_messages` | Exact counts, optionally of messages containing some words, from a sender, or sent by you. Can be grouped by period, sender or chat |
| `list_chats` | The imported chats: app, name, group, one-to-one or history, message count, dates, the import date, and your note. With `about` (once chats have vectors), only the chats whose conversations come closest to a topic, best first, each with its closest conversation's id ([search.md](search.md#which-chats-are-about-a-topic)) |

Each tool result that contains chat text starts with the untrusted-data note, and the chat text can't form a tag. The agent is told that each chat is a snapshot up to its import date, and that names and notes say which chats to search first but are not limits: when those chats have nothing, it searches all of them. Once a history is imported, it is also told what histories are and how to rank what is in them (count by sender). Histories hold text other people wrote too (video titles, post captions, page titles): it is untrusted data like any chat.

When you limit a message to some apps in the app's "Search in" row, the tools see only those apps' chats and refuse the others ([architecture.md](architecture.md#places-limiting-a-message-to-some-mailboxes-or-chat-apps)); the reply lists the apps it searched.

Unlike emails, chat passages are not yet listed as sources under a reply.
