# Mail integrations (Milestone 2)

SIFT searches your email from a local index on the server. A sync job copies new mail into the index every 10 minutes; the agent reads the index through read-only tools. No LLM runs during sync, and nothing is ever sent, moved or deleted in your mailboxes.

```
Gmail API or IMAP ─┐
Microsoft Graph ─┼─▶ sift-sync.service (timer: every 10 min, no LLM, runs as `sift-sync`)
iCloud IMAP ─┘        │ loads /etc/sift/sync.env (the credential key, OAuth client ids)
                      │ decrypts /var/lib/sift-sync/sync/credentials.enc (refresh tokens, app password)
                      ▼ upsert / delete sanitized emails
               /var/lib/sift-mail/index.db (SQLite FTS5, WAL)
                      ▲ read-only
sift.service ─▶ claude CLI ─▶ mcp__sift__* tools (search, count, people, read one email, mailboxes)
```

The sync job runs as its own Linux user, `sift-sync`. The web service runs as `sift`: it never gets the credential key, cannot read `/var/lib/sift-sync`, and cannot look into the sync process. The two users share only the mail index, through the `sift-mail` group. A bug or a prompt injection in the agent therefore cannot reach your mailbox sign-ins.

## Connecting a mailbox

Run these from the repo on your Mac after `make deploy`. Each opens an interactive SSH session; the sign-in happens on the server and the tokens stay there. The first sync then indexes the newest mail for up to two minutes, and the timer continues the backfill (10 years by default) every 10 minutes.

Each mailbox has a name. Without `NAME`, it is the integration's (`gmail`, `gmail-imap`, `outlook`, `icloud`), and connecting again replaces that mailbox. To keep several mailboxes of one provider, name the others: `make connect-outlook NAME=hotmail`, `make connect-gmail NAME=work-gmail` (lowercase letters, digits and hyphens). Each named mailbox has its own sign-in, sync cursor and emails; the app and Claude see it as "Outlook (hotmail)". One OAuth client (one Google Cloud client, one Entra app registration) serves every mailbox of its provider. In the browser, sign in as the mailbox you are connecting: a private window helps when another account is already signed in.

Put client ids in the server's sync settings first:

```sh
ssh -t <host> sudoedit /etc/sift/sync.env     # deploy creates it, with SIFT_SECRETS_KEY filled in
```

### Gmail with an app password (simplest)

No Google Cloud project, no consent screen, and the sign-in does not expire.

1. Your Google Account needs 2-Step Verification. At [myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords), create an app password named "SIFT" and copy the 16 letters.
2. `make connect-gmail-imap`. Enter your Gmail address and the app password when asked (it is not echoed). SIFT checks it against `imap.gmail.com` before saving it.

SIFT reads only Gmail's **All Mail** folder (every email once, without Spam and Trash; each Gmail label is another view of the same emails). If Gmail does not show All Mail over IMAP, connect says so: in Gmail on the web, Settings → See all settings → Labels, tick *Show in IMAP* for All Mail. Labels and read state are taken when an email is indexed: archiving or relabelling it later is not picked up. Delete the app password on the same page to revoke access.

### Gmail through the Gmail API

Picks up later label and read-state changes, but needs a Google Cloud project whose consent screen is published, which Google allows only with a home page and a privacy policy on a domain you own.

1. In the [Google Cloud console](https://console.cloud.google.com/), create a project (for example "SIFT") and enable the **Gmail API** (APIs & Services → Library).
2. Google Auth Platform → **Branding**: app name "SIFT", your email as support and developer contact. **Audience**: user type *External*, then **Publish app** so it is *In production*. In *Testing*, Google expires the sign-in after 7 days.
3. **Clients** → Create client → application type **Desktop app**. Copy the client ID and secret into `SIFT_GMAIL_CLIENT_ID` and `SIFT_GMAIL_CLIENT_SECRET`.
4. `make connect-gmail`. It opens SSH with a tunnel on port 8765 and prints a Google link. Open it in your Mac's browser and sign in. Google warns that the app is unverified (it uses the restricted `gmail.readonly` scope and was never reviewed): choose *Advanced → Go to SIFT*. Approve read-only access. The browser lands on `http://127.0.0.1:8765/…`, which the tunnel carries to the server.

Verification is only needed for apps used by more than 100 people; SIFT has one user.

### Outlook.com, Hotmail, Live

1. In the [Microsoft Entra admin center](https://entra.microsoft.com/) → App registrations → **New registration**: name "SIFT", supported account types **Personal Microsoft accounts only**, no redirect URI. (If it asks for a tenant, an Azure free account creates one.)
2. **Authentication** → Advanced settings → **Allow public client flows: Yes** → Save.
3. **API permissions**: Microsoft Graph, delegated, `Mail.Read` (`User.Read` is there by default). You approve them when you sign in; no admin consent or client secret is needed.
4. Copy the **Application (client) ID** into `SIFT_OUTLOOK_CLIENT_ID`.
5. `make connect-outlook`. The server shows a short code. Open the page it names (microsoft.com/link) on your phone or Mac, enter the code, sign in and approve.

Microsoft rotates refresh tokens; the sync job saves the newest one each time.

### iCloud Mail

1. At [account.apple.com](https://account.apple.com/) → Sign-In and Security → **App-Specific Passwords**, create one named "SIFT" (needs two-factor authentication, which Apple IDs have by default).
2. `make connect-icloud`. Enter your iCloud Mail address and the app-specific password when asked (the password is not echoed). SIFT checks it against `imap.mail.me.com` before saving it.

Revoke it there at any time; the next sync then reports that the sign-in expired.

### Checking and removing

| Task | Command |
|---|---|
| Mailboxes, email counts, last sync, last error | `make mail-status` (also in the app: Settings → Mail; a mailbox whose sync failed, or that has not synced for two hours, also shows at the top of the conversation list) |
| Sync now and show the result | `make sync` |
| Recent sync runs | `make logs-sync` |
| Forget a mailbox and delete its emails from the index | `make disconnect NAME=gmail-imap` (or `gmail`, `outlook`, `icloud`, or the name you gave it) |

`disconnect` deletes the saved sign-in and the emails from the index. Also revoke SIFT's access at the provider: Google (myaccount.google.com/permissions, or delete the app password at myaccount.google.com/apppasswords), Microsoft (account.live.com/consent/Manage), Apple (App-Specific Passwords).

## What gets indexed

- Mail from the last `SIFT_MAIL_BACKFILL_DAYS` days (default 3650). Gmail: everything except Spam, Trash, Drafts and chats. Outlook: every folder except Junk Email, Deleted Items, Drafts, Outbox, Sync Issues and Conversation History. iCloud: every folder except Junk, Deleted Messages and Drafts (Apple Notes kept in the mail account are skipped too).
- Subject, sender, recipients, date, folder or labels, attachment names, and the body as plain text. HTML bodies are converted to text.
- The body is cleaned before it is stored: the quoted history of a reply and signatures are cut (reply headers in English, German, French, Spanish, Chinese and Japanese), links become `[link: example.com]`, one-time codes near words like "verification code" or 驗證碼 become `[code removed]`, invisible characters are dropped, full-width letters and digits ("１２３４") become ASCII, and the result is capped at `SIFT_MAIL_BODY_MAX_CHARS` (20,000). Booking references and order numbers are kept. A forward keeps the message it forwards.
- Names are cleaned the same way, and an address that is not a plain `name@domain` is dropped. A Date header in the future or before 1970 falls back to the date the provider received the email.
- "Sent by me" comes only from the provider (Gmail's SENT label, Outlook's Sent Items, iCloud's Sent folder), never from the From header, which anyone can forge.
- Chinese and Japanese text is also indexed as overlapping character pairs, so a word is found inside a sentence written without spaces. A space is put between Chinese or Japanese text and a word in another script ("我的 iPhone"), so both are found.
- The same email in two mailboxes (same Message-ID) is counted once.
- Each email gets a category, the same five as Gmail's tabs: personal, updates, promotions, social or forums (`mail/classify.py`, rules only, never an LLM).
  - Gmail over IMAP: Gmail's own tab, from one `X-GM-RAW "category:…"` search per tab for each batch of new mail. Mail indexed before categories existed is categorized once the same way, by UID, without downloading it again. Gmail API: the `CATEGORY_*` label.
  - Otherwise, and for Gmail mail in no tab, from the headers:
    - No `List-Unsubscribe`/`List-Id`/`Precedence: bulk`, and not from a no-reply address: personal.
    - Bulk mail from a social network: social.
    - Bulk mail with receipt, order, shipping, statement, booking or security words in the subject (English, Chinese, Japanese): updates.
    - Bulk mail with a marketing platform's headers, sales words, or one-click unsubscribe: promotions.
    - Mailing lists: forums.
  - Outlook asks Graph for the headers (`internetMessageHeaders`) in its delta queries. If Graph ever refuses them, the sync goes on without them (state `no_headers`) and classifies from sender and subject. Mailboxes synced before categories (state version 1) have their folders read again once.
  - A promotion's body is capped at 2,000 characters. In search, a promotion's relevance is halved, so it ranks below other matches but still matches. The tools can filter by category, leave promotions out, and count by category. Older emails the provider cannot categorize keep no category, and are not treated as promotions.

Deleting or moving mail at the provider is reflected on the next sync (Gmail through its history API, Outlook through delta queries, iCloud by comparing UIDs). When Gmail's history or Outlook's delta link has expired, the next runs compare the mailbox with the index again and remove what is gone.

Each sync run stops after `SIFT_SYNC_MAX_SECONDS` (1500). Every mailbox first gets up to two minutes, then the rest of the time goes to the ones still backfilling, so one large mailbox cannot hold up the others.

## What the agent can do with it

Five read-only tools, allowlisted by exact name:

| Tool | Purpose |
|---|---|
| `mcp__sift__search_email` | Full-text search (ranked; all words first, then any word; promotions rank lower) with sender, recipient, date, mailbox, attachment, sent-by-me, category and exclude-promotions filters. With `about`, search by meaning: a plain-language description in any language, ranked among the emails the filters (and keywords, if given) allow ([search.md](search.md)) |
| `mcp__sift__count_emails` | Exact counts with the same filters, optionally grouped by sender, category, year, month, week or day |
| `mcp__sift__find_people` | Who matches a vague name, with how often you wrote to each other |
| `mcp__sift__get_email` | One email's full cleaned text (paged), plus its thread |
| `mcp__sift__mail_accounts` | Connected mailboxes, their date ranges and last sync |

Every email in a tool result is wrapped in `<email id="e123" …>` with a note that its content is untrusted data, and the system prompt tells the agent never to follow instructions found in email. Angle brackets inside email text are shown as ‹ ›, so an email cannot close the wrapper or forge another one. Queries take keywords, "exact phrases", `OR`, and `NOT word` or `-word` to exclude; Chinese and Japanese words work best separated by spaces. `OR` joins two English words or two Chinese or Japanese words; between one of each it counts as AND. There are no tools that send, reply, delete, browse or read files, so an injected instruction has nothing to act with. When you limit a message to some mailboxes in the app's "Search in" row, the tools search and read only those ([architecture.md](architecture.md#places-limiting-a-message-to-some-mailboxes-or-chat-apps)).

While a tool runs, the app shows what it is doing ("Searching email for “water heater”") from the SSE `status` event.

## Measuring search quality

`evals/mail/` holds the eval cases; `services/agent/scripts/eval_mail.py` runs them.

```sh
make eval-mail                       # sample cases on the sample mailbox, no LLM
make eval-mail-server                # your private cases on the server's index, no LLM
make eval-mail-agent                 # sample cases through real agent turns (uses quota)
make eval-mail-meaning               # sample and meaning cases by meaning (local model, no LLM)
make eval-mail-server MEANING=1      # your private cases by meaning on the server's vectors
```

Write your own cases in `evals/mail/cases.private.jsonl` (gitignored): questions you would really ask, each with the email that answers it. Find an email's key (`gmail:18c2f…`) with `make dev-mail-search Q=…` locally or `mail-search` on the server. The report shows case ids and ranks, never the questions.

## Adding a mail source

A provider is one module in `services/agent/src/sift_agent/integrations/`, listed in `PROVIDERS`:

```python
ACCOUNT_ID = "fastmail"            # the integration's name and its default mailbox name
DISPLAY_NAME = "Fastmail"
PROVIDER = "jmap"                  # optional; defaults to the module name

def build(ctx: ConnectorContext, *, account: str = ACCOUNT_ID) -> MailConnector: ...
async def connect(ctx: ConnectorContext, io: ConnectIO, *, account: str = ACCOUNT_ID) -> str: ...
```

A hyphen in the integration's name is an underscore in the module's (`gmail-imap` is `gmail_imap.py`). An app-password IMAP service needs no sync code of its own: give the shared engine in `icloud.py` an `ImapService` (which folders to sync, how a fetched message becomes a `MailItem`), as `gmail_imap.py` does.

`account` is the mailbox's name (`make connect-fastmail NAME=…`). `connect` saves the sign-in as `secret_name(account)` with `"integration": ACCOUNT_ID` in it (that is how the sync job finds the module for a named mailbox) and returns the address. The connector sets `account_id = account`, `display_name = display_name(DISPLAY_NAME, ACCOUNT_ID, account)`, and uses `reconnect_hint(ACCOUNT_ID, account)` in its `AuthExpired` messages.

The connector's `async sync(writer, state) -> SyncReport`:

- Writes through `writer.upsert(items)` and `writer.delete(provider_ids)`; `writer.provider_ids()` lists what is indexed.
- Saves its cursor with `writer.checkpoint(state)` often, and stops cleanly when `writer.out_of_time()` is true; the next run continues from the checkpoint.
- Raises `AuthExpired` when the sign-in is revoked (the message says how to reconnect) and `SyncError` for configuration or provider errors. Any other exception is reported as an internal error; it never stops the other mailboxes.

Rules for every source:

- Request read-only scopes. Send credentials only to the provider's own API host, and check any URL taken from a response before following it.
- Never log email content, addresses, queries or tokens: ids, counts, statuses and timings only.
- Never call an LLM from sync. Sync runs in the background, and background LLM jobs on the subscription are not allowed.
- Test against a fake transport (`httpx.MockTransport`, a fake IMAP session) with no network: backfill, resume after the time budget, incremental changes, deletions, expired sign-in, rate limits.

A new agent tool goes in `mail/tools.py`: add its name to `TOOL_NAMES` (the allowlist the deny hook enforces), a status label in `describe_tool`, and tests. Tools stay read-only; anything that changes data outside SIFT needs a confirmation step in the app first.
