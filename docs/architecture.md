# SIFT architecture (Milestones 1 to 5)

SIFT is a single-user personal agent. An iPhone app talks to a FastAPI backend on an EC2 host, and the backend runs Claude through the Claude Agent SDK, authenticated with the owner's Claude subscription.

```
iPhone (SwiftUI) ─HTTPS + Bearer─▶ Caddy :443 (Let's Encrypt, path allowlist, SSE flushed, no compression)
   ▲  SSE turn events (seq-numbered, replayable)     └▶ uvicorn 127.0.0.1:8484 (FastAPI, exactly 1 worker)
   │                                                      ├ TurnManager: each turn is a server-owned asyncio task + in-memory event log
   │                                                      ├ ClaudeRunner: one ClaudeSDKClient per turn ─▶ bundled `claude` CLI ─▶ api.anthropic.com
   └── REST: start turn (202), history, cancel            ├ SQLite: source of truth for conversations/messages
                                                          │ (Agent SDK transcripts on disk are only a resume cache)
                                                          ├ mail tools (mcp__sift__*, in-process) ─read-only─▶ index.db (+ vectors.db, sift-embed)
                                                          ├ chat tools (mcp__sift__*, in-process) ─read-only─▶ chats.db (chats and histories)
                                                          └ media tools (mcp__sift__*, in-process) ─read-only─▶ media.db + previews
Gmail API or IMAP / Microsoft Graph / iCloud IMAP ─▶ sift-sync (systemd timer, every 10 min, no LLM) ─writes─▶ index.db
                                                     ├ attachment pass ─writes─▶ media.db + previews; ─uploads─▶ S3 (originals)
                                                     └ embedding pass ─text─▶ sift-embed (bge-m3, CPU, no network) ─▶ vectors.db
WhatsApp / LINE export ─▶ chat-parse (owner's Mac) ─SSH stdin─▶ import-chat (user sift-sync, no LLM) ─writes─▶ chats.db
WhatsApp for Mac database + media ─▶ collect-whatsapp (owner's Mac) ─SSH, both ways─▶ import-bundle (sift-sync, no LLM) ─▶ chats.db, media.db, S3
Messages' chat.db + attachments ─▶ collect-imessage (owner's Mac) ─SSH, both ways─▶ import-bundle (same)
iPhone Finder backup (LINE) ─▶ collect-line (owner's Mac) ─SSH, both ways─▶ import-bundle (same)
Meta's data download (Instagram, Facebook, Threads) ─▶ collect-meta (owner's Mac) ─SSH, both ways─▶ import-bundle (same)
Google Takeout (Search, YouTube, Maps, Chrome) ─▶ collect-google (owner's Mac) ─SSH, both ways─▶ import-bundle (same)
iCloud Photos (PhotoKit, osxphotos; OCR and whisper.cpp on the Mac) ─▶ collect-photos (owner's Mac) ─SSH, both ways─▶ import-bundle (same: media.db, no originals)
   └ ORIGINALS=1: each original ─presigned PUT (made by sift-sync)─▶ S3, never through the server
```

On a server whose k3s Traefik already owns ports 80/443 (`SIFT_PROXY=k3s`), Traefik takes Caddy's place: Cloudflare (or whatever fronts the other hostnames) → Traefik → an Ingress in the `sift` namespace (`/healthz` and `/v1/*` only, HTTPS entry point only) → uvicorn on the node's private address, port 8484. Traefik flushes `text/event-stream` immediately, and Cloudflare's proxy streams it (its 125-second read timeout is far above the 15-second pings). See README "Behind an existing k3s Traefik".

Mail (M2) is described in [integrations.md](integrations.md): setup, what is indexed, the tools, and how to add a source. Chat imports (M3) are described in [chats.md](chats.md), media (M4: email attachments, previews, originals in a private S3 bucket) in [media.md](media.md), and search by meaning (M5: a local embedding model, `about` on `search_email` and `search_chats`) in [search.md](search.md).

## Subscription constraint (read before changing auth)

The backend authenticates to Claude with `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`), so usage counts against the owner's Claude plan. Anthropic's terms allow this only for **ordinary, individual use by the subscriber**. This deployment must therefore stay single-user:

- One bearer token, no sign-up, no sharing the token with other people.
- The LLM runs only for messages the owner sends (no bulk/background LLM jobs).
- A multi-user version must use API keys instead: set `SIFT_CLAUDE_AUTH=api_key` and `ANTHROPIC_API_KEY` (each user's own key or the operator's paid key), never the subscription.

In subscription mode the service refuses to start (exit code 78) when any credential that outranks the OAuth token is present: `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL`, `ANTHROPIC_PROFILE`, federation variables, or `CLAUDE_CODE_USE_BEDROCK/VERTEX/FOUNDRY`. Without this guard an API key would silently bill the API instead of the plan.

## Turn lifecycle

1. The app generates a conversation UUID locally and a `client_message_id` per message.
2. `POST /v1/conversations/{cid}/turns` stores the user message and an empty assistant placeholder in one transaction, starts a background task, and returns `202` immediately. Re-posting the same `client_message_id` returns `200` with the same ids (safe retries).
3. The app attaches to `GET /v1/turns/{turn_id}/events?after=N` (SSE). The turn task never touches an HTTP connection; subscribers only read the turn's event log. Disconnecting does not affect the turn.
4. When the run finishes, the server first persists the final assistant text, then releases the conversation lock, then emits the terminal `done` or `error` event. A client that sees `done` can immediately reload history or send the next message.
5. Finished turns stay replayable for `SIFT_TURN_RETENTION_S` (default 900 s). After that, or after a server restart, the events endpoint returns `404 turn_not_found` and the app reloads the conversation over REST.

### Memory between turns

- Each conversation stores the Agent SDK `session_id`. If its transcript file still exists under `$CLAUDE_CONFIG_DIR/projects/`, the next turn resumes it.
- Otherwise (Claude Code prunes old transcripts, or the file was lost), the turn starts a new session and prepends a history preamble rebuilt from SQLite. SQLite is always the source of truth.

### Agent lockdown

Four independent layers: `tools=[]` (the CLI gets `--tools=`, which disables every built-in tool), `permission_mode="dontAsk"`, a `PreToolUse` hook that denies every tool whose exact name is not on the allowlist, and an empty dedicated working directory. Settings isolation: `setting_sources=[]`, `strict_mcp_config=True`, a dedicated `CLAUDE_CONFIG_DIR`, auto memory off.

The only tools are SIFT's own, served by an in-process MCP server named `sift`: the five read-only mail tools (`mcp__sift__search_email`, `count_emails`, `find_people`, `get_email`, `mail_accounts`), present while a mail index with at least one mailbox exists; the four read-only chat tools (`search_chats`, `count_chat_messages`, `read_chat`, `list_chats`), present once a chat has been imported (unless `SIFT_CHATS=off`); the three media tools (`search_media`, `view_media`, read-only, and `show_media`, which only lists files under the reply), present once `media.db` holds a file (unless `SIFT_MEDIA=off`); and the action tool `mcp__sift__propose_event`, present unless `SIFT_ACTIONS=off`. With none, the allowlist is empty and the agent is told it has no tools. The live and smoke tests check that the init tool list is empty or contains only `mcp__sift__*` names.

### Actions: the agent proposes, the owner confirms

The agent never changes anything outside SIFT. `propose_event` (`actions.py`) checks the event (local time in the phone's time zone, at most 31 days long, not in the past or more than three years ahead, text cleaned like email text, at most 5 per reply) and adds a `proposal` event to the turn. It changes nothing itself. The app shows the proposal as a card; **Add to Calendar** opens iOS's own event editor, pre-filled, where the owner saves it to the calendar of their choice. The app needs no calendar permission. The proposals are saved with the assistant message (`proposals` in `GET /v1/conversations/{cid}`). Whether the owner added one is known only to the phone.

### Sources: where an answer came from

Each email a mail tool shows the agent is reported to the turn: the hits of `search_email` and the other emails of the thread that `get_email` lists as found, and an email read with `get_email` as opened (reported once the call has succeeded). The turn sends each one to the app as a `source` event, once per email (a found email that is opened later is sent again with `opened` set), at most 20 found and 20 opened per reply. They are saved with the assistant message (`sources`). A source has the email's id, date, sender, subject and mailbox name, never its text. The server also saves each source's mailbox and provider id (`source_keys` in the message's meta; never sent to the app). The app lists them under the reply ("3 emails"); tapping one loads it with `GET …/sources/{id}`, which finds the email by that saved key rather than by its index id: ids start again from 1 when the index is rebuilt, so an old id could name a different email. It returns the cleaned text the index keeps, which is what `get_email` shows the agent (links reduced to their domain, codes masked); for a found email the agent saw only the header and at most a short excerpt, and the app says so. That endpoint serves only the emails a reply lists, so the API is not a way to browse the mailbox, and an email removed from the index (deleted at the provider, or its mailbox disconnected) can no longer be opened.

### Files shown in a reply

When the owner asks to see photos or documents, the agent picks them and calls `show_media` with their ids (`m812`, from `search_media`, `read_chat` or `get_email`). Nothing else puts a file in front of the owner: files the agent only looked at with `view_media` are not shown. The turn sends each chosen file to the app as a `media` event, once per file, at most 20 per reply, in the order the agent chose. They are saved with the assistant message (`media`). The entry has the file's kind, date, sender, name, caption, where it was sent (the chat's name or the email's subject) and its size in pixels or pages, never the file's text. The server also saves each file's SHA-256 (`media_keys` in the message's meta; never sent to the app): the image endpoint finds the file by it, because file ids change when a chat is collected again. The app shows the files as a grid of previews under the reply; tapping one opens it full screen with zoom (swiping moves between the reply's files), and a page stepper shows a PDF's first 10 pages. Images come from `GET …/media/{id}`, which serves only the files a reply lists (the API is not a way to browse the library), from the previews and large copies the sync job keeps on the server. The web service never reads originals: it has no bucket access. A photo or video from the owner's own library (`where: "photos"`, [photos.md](photos.md)) also carries its iCloud `cloud_id`: the app maps it to the photo in the iPhone's own library (PhotoKit) and opens it at full size or plays the video there, falling back to the server's large copy when the phone's library doesn't have it. A library video's `pages` are its key frames, which the viewer steps through like a PDF's pages.

### Places: limiting a message to some mailboxes or chat apps

A place is one connected mailbox (`mail:gmail`), one chat app with imported chats (`chat:line`), or the owner's photo library (`photos:icloud`, once photos are collected). `GET /v1/places` lists them; the app shows them in its message box ("Search in"), and a message may carry `scope: {"places": [...]}` to look only there (`scope.py`). The tools enforce it, not the agent: within a limited message `search_email`, `count_emails` and `find_people` search only the chosen mailboxes, `search_chats`, `count_chat_messages` and `list_chats` only the chosen apps' chats, `search_media` only the files of those mailboxes and chats (and the photo library only when it is one of the places), and a tool asked for anything else (a mailbox or app filter outside the scope, `get_email`, `read_chat`, `view_media` or `show_media` on something from another place) answers that the user limited this message to the chosen places and changes nothing. The tool list and the system prompt stay the same (they stay cacheable); the message's `<context>` block gains one line, `search_only: Gmail (mailbox), LINE (chat app)`, and the tools section of the system prompt says what it means (search only there; if nothing turns up, say so and offer to search everywhere; a question asked again with `search_only` wants a fresh search). The next message without a scope may look everywhere again. The places are saved with the user's message (`scope`).

Every search and count reports the places it covered (a search without a mailbox filter covers every mailbox it may see). The turn sends the running list to the app as a `searched` event, with how many searches each place had, and saves it with the reply (`searched`). The app shows it under the reply ("Searched Gmail, LINE") with **Search again in…**, which sends the same question again limited to the places the owner picks. Reads (`get_email`, `read_chat`, `view_media`) and `list_chats` are not counted.

### Tools per turn (M2, M3)

- `MailToolkitSource` looks for the mail index (opened read-only) and `ChatToolkitSource` for the chat index; each re-checks every 30 seconds, so connecting the first mailbox or importing the first chat needs no restart. Each turn gets a `TurnToolkit`: the mail tools if there are any (reporting the emails they show to the turn, see Sources), the chat tools if any chat is imported (chat passages are not reported as sources yet), the media tools if any file is indexed (`MediaToolkitSource`, same 30-second re-check; `view_media` returns the preview or a large copy as an MCP image block; `show_media` reports the files it is given to the turn, see Files shown in a reply), and the action tool bound to that turn's events. With the media tools present, `read_chat` and `get_email` also list the file ids of the photos and attachments they show.
- With a toolkit, the system prompt gains a tools section (the connected mailboxes, the imported chats per app, how to search, that email and chat content is untrusted). Without one it says the agent has no tools. The system prompt changes only when mailboxes are connected or removed or the number of imported chats changes; per-turn data still goes in the user message's `<context>` block.
- `search_email`, `search_chats` and `search_media` offer `about` (search by meaning, [search.md](search.md)) once `vectors.db` has vectors for their source; the tools section of the system prompt then says when to use it. The query is embedded by `sift-embed` over its Unix socket; if that fails, `about` falls back to keyword search.
- Tool date filters use the phone's time zone from `client_context.tz`.
- While a tool runs, the turn emits `status` events with `phase: "tool"`. The first names the tool ("Searching email"); a second follows once the model has finished writing the tool's input ("Searching email for “water heater”"). Labels come from the toolkit; the query text appears only in this event, never in logs.
- The fake runner's `!mail QUERY` command runs the real `search_email` tool and streams its output, and `!read QUERY` searches and then opens the best match with `get_email` (so the reply has sources), for building the app without quota (`make dev-mail` loads a fictional sample mailbox). `!chats QUERY` runs `search_chats` the same way (`make dev-chats` loads fictional sample chats), and `!show QUERY` searches files and shows the first six with `show_media` (`make dev-chats` also loads a fictional choir chat with photos of sheet music: try `!show carolers`).

## API contract (v1)

All routes except `/healthz` require `Authorization: Bearer <SIFT_API_TOKEN>`.

**Conventions**

- Timestamps: ISO-8601 UTC with milliseconds, e.g. `"2026-12-05T21:04:05.123Z"`.
- Conversation ids are lowercase UUID strings chosen by the client. Turn and message ids are server-generated lowercase UUID strings.
- Error body: `{"error": {"code": "<code>", "message": "<human readable>", "details": {...} | null}}`.
- Clients must ignore unknown JSON fields and unknown SSE event types.

### `GET /healthz` (no auth)

`200 {"status": "ok"}`

### `GET /v1/status`

```json
{
  "version": "0.1.0", "revision": "abc1234",
  "runner": "claude", "model": "claude-opus-5-5", "effort": "medium",
  "claude_auth": "subscription", "cli_version": "2.1.337",
  "active_turns": 0, "max_concurrent_turns": 2,
  "rate_limit": null,
  "last_run": {"observed_at": "<ts>", "tools": [], "api_key_source": "none",
               "model": "claude-opus-5-5", "cli_version": "2.1.337"},
  "mail": {"enabled": true, "accounts": [
    {"id": "gmail", "provider": "gmail", "display_name": "Gmail", "address": "me@gmail.com",
     "messages": 48210, "oldest": "<ts>", "newest": "<ts>",
     "last_sync_at": "<ts>", "last_success_at": "<ts>", "last_error": null}]}
}
```

`revision` and `cli_version` may be `null`. `rate_limit` is `null` or the latest snapshot seen:
`{"status": "allowed" | "allowed_warning" | "rejected", "resets_at": "<ts>" | null, "rate_limit_type": "five_hour" | "seven_day" | "seven_day_opus" | "seven_day_sonnet" | "overage" | null, "utilization": 0.83 | null, "observed_at": "<ts>"}`

`last_run` is `null` until the first turn since startup. It repeats what the Claude CLI reported when that turn started; the smoke test uses it to prove the agent had only SIFT's own tools (`tools` empty or all `mcp__sift__*`) and was billed to the subscription (`api_key_source: "none"`).

`mail` (M2) is `null` when mail is turned off (`SIFT_MAIL=off`). Otherwise `enabled` says whether the agent has the mail tools on its next turn, and `accounts` lists the connected mailboxes (empty before the first `make connect-*`). `id` is the mailbox's name: the integration's (`gmail`, `gmail-imap`, `outlook`, `icloud`) or one the owner gave a second mailbox of that provider (`hotmail`, with `provider: "outlook"` and `display_name: "Outlook (hotmail)"`); clients show `display_name` and `address` and must not assume one mailbox per provider. `address`, `oldest`, `newest` and the sync times may be `null`; `last_error` is a short message such as "Sign-in expired or was revoked (invalid_grant). Run `make connect-gmail` again." and is `null` after a successful sync.

### `GET /v1/places`

```json
{"places": [
  {"id": "mail:gmail", "kind": "mail", "name": "Gmail", "detail": "me@gmail.com", "items": 48211},
  {"id": "chat:line", "kind": "chat", "name": "LINE", "detail": "12 chats", "items": 30544},
  {"id": "photos:icloud", "kind": "photos", "name": "Photos", "detail": "30,412 photos and videos", "items": 30412}
]}
```

The places a message can be limited to (`scope` on `POST …/turns`): the connected mailboxes in the order they were connected, then the chat apps with imported chats or histories, most first, then the photo library. `detail` is the mailbox's address, or what an app holds ("12 chats", "1 history", "2 chats, 1 history": a history is the owner's own activity in an app, see [chats.md](chats.md#histories-your-own-activity-in-an-app)). `items` is the number of emails, of chat messages, or of photos and videos. Clients show a kind they don't know with the chats. Empty while nothing is connected or imported.

### `GET /v1/conversations?limit=50&before=<ts>`

```json
{
  "conversations": [
    {"id": "<uuid>", "title": "Lunch ideas near work", "created_at": "<ts>", "updated_at": "<ts>",
     "preview": "Here are three places…", "active_turn_id": null}
  ],
  "next_before": "<ts>"
}
```

Sorted by `updated_at` descending. `limit` 1–100 (default 50). `next_before` is `null` when there are no more pages. `preview` is the last message's text, at most 120 characters.

### `GET /v1/conversations/{cid}`

```json
{
  "conversation": {"id": "<uuid>", "title": "…", "created_at": "<ts>", "updated_at": "<ts>"},
  "messages": [
    {"id": "<uuid>", "turn_id": "<uuid>", "role": "user", "text": "…", "status": "complete",
     "created_at": "<ts>", "error": null, "proposals": [], "sources": [], "media": [],
     "scope": [{"id": "chat:line", "kind": "chat", "name": "LINE"}], "searched": []},
    {"id": "<uuid>", "turn_id": "<uuid>", "role": "assistant", "text": "…", "status": "error",
     "created_at": "<ts>", "error": {"code": "rate_limited", "message": "…"}, "proposals": [],
     "sources": [], "media": [], "scope": [],
     "searched": [{"id": "chat:line", "kind": "chat", "name": "LINE", "searches": 2}]}
  ],
  "active_turn": {"id": "<uuid>", "last_seq": 12}
}
```

Messages are in chronological order. `status` is one of `streaming`, `complete`, `cancelled`, `error`, `interrupted`. `proposals` lists the actions the agent proposed in that reply, in the `proposal` event's shape, `sources` the emails it was shown, in the `source` event's shape with the last `opened` value, `media` the files it showed, in the `media` event's shape, and `searched` the places its searches covered, as in the last `searched` event (all saved when the turn ends; empty for user messages). `scope` lists the places a user message was limited to, with their names when it was sent (empty for a message that could look everywhere, and for replies). `active_turn` is `null` when no turn is running. `404 conversation_not_found`.

### `GET /v1/conversations/{cid}/messages/{mid}/sources/{id}`

One email listed in a reply's `sources`, as the index keeps it:

```json
{"id": "e123", "date": "<ts>", "sender": {"name": "Leasing Office", "email": "leasing@apts.com"},
 "to": [{"name": "Me", "email": "me@example.com"}], "cc": [], "subject": "Water heater replacement",
 "mailbox": "Gmail", "folder": "INBOX", "attachments": ["notice.pdf"], "body": "…"}
```

`id` is the source's id as the reply lists it. `body` is the cleaned text the index keeps: quoted history cut, links as `[link: domain]`, one-time codes masked. The email is found by the mailbox and provider id saved with the reply, so a rebuilt index still opens the same email. Works while the reply is still being written. `404 source_not_found` when the reply does not list that email, or the email is no longer in the index.

### `GET /v1/conversations/{cid}/messages/{mid}/media/{id}?size=small&page=1`

One image of a file listed in a reply's `media`, as `image/webp` with `Cache-Control: private, max-age=86400`.

- `size=small` (the default): the preview, at most 512 px on its longest side (a PDF's first page, a video's thumbnail).
- `size=large`: the large copy of page `page` (default 1), at most 1600 px. Photos have one page; PDFs keep their first 10. When page 1 has no large copy (the photo is no bigger than its preview, or an older file the sync job has not reached yet), the preview is returned instead.

The file is found by the SHA-256 saved with the reply, so collecting a chat again or rebuilding the index still opens the same file. Works while the reply is still being written. `404 media_not_found` when the reply does not list that file or the file is no longer kept (its email deleted, its chat removed). `404 preview_not_found` when there is no image for it (audio, Office documents, a video without a thumbnail) or for that page. `422` for a `size` other than `small` or `large`, or a `page` below 1.

### `DELETE /v1/conversations/{cid}`

`204`. Deletes the conversation, its messages and its transcript files. `404 conversation_not_found`, `409 conversation_busy`.

### `POST /v1/conversations/{cid}/turns`

Request:

```json
{
  "text": "What should I cook tonight?",
  "client_message_id": "<uuid>",
  "client_context": {"tz": "America/Los_Angeles", "now": "2026-12-05T13:04:05.123-08:00", "locale": "en_US"},
  "scope": {"places": ["mail:gmail", "chat:line"]}
}
```

`text` is 1–32000 characters after trimming. `tz` is an IANA zone name; `now` is the phone's clock with its UTC offset; `locale` is optional. `scope` is optional: leave it out to look everywhere; with it, the agent's tools search and read only these places (1–32 ids from `GET /v1/places`; see Places). Ids of places that no longer exist are dropped; `422 invalid_request` when none is left or an id is malformed.

Response `202` (new turn) or `200` (repeated `client_message_id`):

```json
{"turn_id": "<uuid>", "conversation_id": "<uuid>", "user_message_id": "<uuid>", "assistant_message_id": "<uuid>"}
```

Errors: `409 conversation_busy` with `details: {"active_turn_id": "<uuid>"}`; `429 server_busy` or `429 hourly_limit` (with a `Retry-After` header in seconds); `422 invalid_request` (`details.errors` lists `loc`, `msg` and `type`, never the submitted values); `503 shutting_down`.

### `GET /v1/turns/{tid}/events?after=N`

Server-Sent Events. Replays every event with `seq > N` (default `0`), then streams live events, then closes after the terminal event. The `Last-Event-ID` header is also accepted; the larger of the two wins. `404 turn_not_found` is returned as a normal JSON error before the stream starts.

Wire format (one event):

```
event: delta
data: {"text":"Hello"}
id: 3

```

A `: ping` comment line is sent after 15 s of silence. Event types and `data` payloads:

| event | data |
|---|---|
| `meta` | `{"turn_id", "conversation_id", "user_message_id", "assistant_message_id", "model", "started_at"}` (always seq 1) |
| `status` | `{"phase": "starting" \| "thinking" \| "writing" \| "tool" \| "retrying", "detail": null \| "<text>"}` |
| `delta` | `{"text": "<appended text>"}` |
| `rate_limit` | `{"status": "allowed" \| "allowed_warning" \| "rejected", "resets_at": "<ts>" \| null, "rate_limit_type": "<type>" \| null, "utilization": <0..1> \| null}` |
| `proposal` | `{"id": "<hex>", "kind": "calendar_event", "title", "all_day": <bool>, "start", "end", "time_zone": "<IANA name>", "location": null \| "<text>", "notes": null \| "<text>"}`. All-day: `start`/`end` are dates (`2026-12-20`, end inclusive); otherwise local date-times with offset (`2026-12-08T09:00:00-08:00`). Clients skip kinds they don't know |
| `source` | `{"id": "e123", "opened": <bool>, "date": "<ts>", "sender": {"name": null \| "<text>", "email": null \| "<address>"}, "subject": "<text>", "mailbox": "<mailbox name>"}`: an email the agent was shown, found by a search or (`opened`) read in full. Sent again with `opened: true` when a found email is opened; clients replace the entry with the same `id` |
| `media` | `{"id": "m812", "kind": "image" \| "video" \| "audio" \| "pdf" \| "document" \| "other", "date": "<ts>", "sender": null \| "<text>", "name": null \| "<file name>", "caption": null \| "<text>", "where": "chat" \| "email" \| "photos", "title": null \| "<chat name, email subject, or Photos · albums>", "width": null \| <int>, "height": null \| <int>, "pages": null \| <int>, "preview": <bool>, "cloud_id": null \| "<iCloud id>", "place": null \| "<place name>", "duration": null \| <seconds>}` (the last three are set only for the photo library, `where: "photos"`; the same fields are saved with the reply): a file the agent chose to show (`show_media`). `width`/`height` are the original's pixels (photos) or the first page's size in points (PDFs); `pages` is a PDF's page count, or a library video's number of key frames; `preview: false` means there is no image to fetch. `cloud_id` is `PHCloudIdentifier`'s string, null for a photo not in iCloud. Clients show the files in the order received and ignore a repeated `id` |
| `searched` | `{"places": [{"id": "mail:gmail", "kind": "mail" \| "chat" \| "photos", "name": "Gmail", "searches": 3}]}`: every place the reply's searches and counts covered so far, in the order first searched, with how many each had. Each event carries the whole list; clients replace theirs |
| `done` | `{"status": "complete" \| "cancelled", "assistant_message_id", "text": "<authoritative full text>", "stop_reason": null \| "<str>", "usage": null \| {"input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"}, "cost_usd": null \| <float>, "duration_ms": null \| <int>, "num_turns": null \| <int>}` |
| `error` | `{"code": "<error code>", "message": "<text>", "retryable": <bool>, "resets_at": "<ts>" \| null, "partial_text": "<text so far>"}` |

Terminal events are `done` and `error`; exactly one ends every turn. `seq` values start at 1 and have no gaps.

Turn error codes: `rate_limited`, `auth_failed`, `billing`, `upstream_unavailable`, `invalid_request`, `refused`, `max_turns`, `timeout`, `interrupted`, `internal`. `retryable` is true for `rate_limited` (after `resets_at`), `upstream_unavailable`, `timeout`, `interrupted` and `internal`.

Text from several model messages in one turn (from M2, when tools run in between) is joined with a blank line (`"\n\n"`), both in the deltas and in `done.text`.

Client rules: apply an event only if its `seq` is greater than the last applied seq; on `done` replace the streamed text with `done.text`; never reconnect after a terminal event; on `404` reload the conversation.

### `POST /v1/turns/{tid}/cancel`

`202 {"accepted": true}`. The turn ends with `done` (`status: "cancelled"`), keeping the partial text. `404 turn_not_found`.

## Persistence

SQLite (WAL) at `$SIFT_DATA_DIR/sift.db`:

- `conversations(id, title, sdk_session_id, created_at, updated_at)`
- `messages(id, conversation_id, turn_id, role, text, status, client_message_id, meta, created_at)`, unique on `(conversation_id, client_message_id)`

On startup, any message still marked `streaming` is changed to `interrupted`.

Other files (M2). On the server the web service (user `sift`) owns `/var/lib/sift`, the mail sync (user `sift-sync`) owns `/var/lib/sift-sync`, and they share only `/var/lib/sift-mail` (group `sift-mail`, setgid, files 0660). Locally everything is under `$SIFT_DATA_DIR`:

| Path | Written by | Contents |
|---|---|---|
| `/var/lib/sift-mail/index.db` | sift-sync (the web service opens it read-only, through the `sift-mail` group) | The mail index: accounts, sync state, cleaned emails with their category (personal, updates, promotions, social, forums), two FTS5 tables (words; Chinese and Japanese character pairs). Schema upgrades run in the sync job, each in one transaction with its version number (an interrupted upgrade is redone by the next sync); until then the web service treats an older index as absent. Rebuildable by syncing again |
| `/var/lib/sift-mail/chats.db` | `make import-chat` (as sift-sync; the web service opens it read-only) | Imported chats: one row per chat, every message (cleaned), and stretches of conversation with the same two FTS5 tables. An import replaces the whole chat. Not backed up: rebuildable from the export files |
| `/var/lib/sift-mail/media.db`, `media/previews/` and `media/large/` | sift-sync's attachment pass and chat imports (the web service opens them read-only) | Media: one row per file (deduplicated by SHA-256), one per appearance (email, chat message, or photo in the owner's library, with Photos' details in `photo_meta`), FTS5 over name, caption, subject or chat name, sender and file text; WebP previews of at most 512 px, and large copies of at most 1600 px (photos, and the first 10 pages of PDFs) for the app and for `view_media` with `size: "large"`. Rebuildable by syncing again (after deleting the done list) |
| `/var/lib/sift-mail/vectors.db` | sift-sync's embedding pass (the web service reads it, through the `sift-mail` group) | Search by meaning: one int8 vector per part of each email and stretch of chat, and a hash of the text it came from. The web service holds them in memory. Rebuildable: delete it and the sync job embeds again. See [search.md](search.md) |
| `/opt/sift/models/bge-m3/` | deploy (root, checked by SHA-256) | The embedding model, read by `sift-embed` (its own throwaway user, no network, no access to SIFT's data) |
| `s3://<bucket>/<prefix>o/…` | sift-sync | Media originals as they are (private bucket, S3's own encryption at rest). Only the sync job has bucket access (a key in `/etc/sift/sync.env`); the web service has none. See [media.md](media.md) |
| `/var/lib/sift-sync/sync/credentials.enc` | `make connect-*`, sift-sync (user `sift-sync`) | Mailbox sign-ins, AES-256-GCM with `SIFT_SECRETS_KEY` from `/etc/sift/sync.env`. The web service runs as another user and cannot read them |
| `backups/sift-<time>.db` | sift-backup (nightly) | Online copies of `sift.db`, integrity-checked, newest 14 kept. Same disk: use EBS snapshots against losing the volume |

## Limits

| Setting | Default | Purpose |
|---|---|---|
| `SIFT_MAX_CONCURRENT_TURNS` | 2 | Each turn runs a `claude` subprocess (~1 GiB RAM) |
| `SIFT_MAX_TURNS_PER_HOUR` | 120 | Caps damage from a leaked token |
| `SIFT_MAX_AGENT_STEPS` | 20 | Agent SDK `max_turns` (agent loop steps inside one turn): finding an event in a chat, reading around it and checking a few files takes 6 to 10 |
| `SIFT_TURN_TIMEOUT_S` | 480 | Wall-clock limit per turn |
| `SIFT_TURN_RETENTION_S` | 900 | How long finished turns stay replayable |

Turn state lives in memory, so uvicorn must run exactly one worker.
