# SIFT

SIFT (Sync, Index, Find, Take action) is a personal agent: an iPhone app that chats with Claude through a small backend on your own server. Milestone 1 is the core: streaming chat with memory between messages, served over HTTPS from your EC2 host, using your Claude subscription. Milestone 2 adds email: SIFT keeps a searchable copy of your Gmail, Outlook and iCloud mail on the server, and Claude answers questions about it with read-only tools. Under an answer that used your email, the app lists the emails Claude was shown; tap one to read it as SIFT keeps it (quoted replies cut, links reduced to their site, one-time codes hidden). It can also propose calendar events (from an email, or when you ask): the app shows a card, and **Add to Calendar** opens iOS's own event editor, pre-filled, so nothing is added until you save it there. Milestone 3 adds chat history: import WhatsApp and LINE chat exports, or collect WhatsApp and iMessage straight from your Mac, and Claude searches and counts them the same way. Milestone 4 adds media: photos and documents attached to your email (not promotions) and sent in your chats, with previews, large copies and their text on the server and the originals in a private S3 bucket, so Claude can find a file, look at it, and show it to you: ask to see photos or documents and they appear as a grid under the reply, which opens them full screen. Milestone 5 adds search by meaning: a small local model (no LLM, nothing leaves the server) lets Claude find an email or a chat conversation from a vague description or a question in another language ([docs/search.md](docs/search.md)).

- What SIFT can do, keeping it current, what it runs on and what to watch: [docs/guide.md](docs/guide.md)
- How it works, the API contract and the subscription rule: [docs/architecture.md](docs/architecture.md)
- Connecting mailboxes, what is indexed, adding a source: [docs/integrations.md](docs/integrations.md)
- Importing WhatsApp, LINE and iMessage chats: [docs/chats.md](docs/chats.md)
- Email attachments and other media, S3 setup: [docs/media.md](docs/media.md)
- Search by meaning (the local embedding model): [docs/search.md](docs/search.md)
- Threats and mitigations: [docs/threat-model.md](docs/threat-model.md)

> **Personal use only.** The backend signs in to Claude with your subscription token. Anthropic allows that for your own, individual use. Don't share the server or its token with anyone. A multi-user version must use API keys (`SIFT_CLAUDE_AUTH=api_key`).

## Layout

```
services/agent/   FastAPI backend (Python 3.12, uv): runs Claude through the Agent SDK
apps/ios/         SwiftUI app (XcodeGen project) and SiftCore, its testable core package
infra/            preflight, bootstrap and deploy scripts; Caddyfile or a k3s Ingress; systemd units and timers
docs/             architecture, API contract, integrations, threat model
evals/            search-quality eval cases (your private ones stay gitignored)
```

## Local development

Needs: [uv](https://docs.astral.sh/uv/) and Xcode. XcodeGen (`brew install xcodegen`) is only needed to build for a real iPhone.

```sh
make agent-sync      # install backend dependencies
make agent-test      # backend tests: no Claude usage
make agent-dev       # backend on http://127.0.0.1:8484 with the fake runner
make ios-test        # SiftCore tests
make ios-integration # the app's networking and chat logic against `make agent-dev` (after `make dev-mail`, email too)
make ios-sim         # build and launch the app in the Simulator (no Xcode project, no XcodeGen)
make ios-gen         # generate apps/ios/Sift.xcodeproj, then open it in Xcode
make ios-device      # build, sign and install on your connected iPhone (needs apps/ios/Config/Local.xcconfig)
```

In the Simulator, open Settings in the app and enter `http://localhost:8484` and the dev token `sift-local-dev-token-change-me-0123456789` (only valid for the local fake server).

The fake runner echoes your message. These commands test the app without spending quota:

| Message | What happens |
|---|---|
| `!slow 60` | streams numbers for 60 seconds (test going to the Home screen and back) |
| `!think 5` | shows "Thinking…" for 5 seconds first |
| `!long` | a long Markdown reply |
| `!ratelimit` | shows a rate-limit warning banner |
| `!error rate_limited` | fails with that error (also `auth_failed`, `upstream_unavailable`, …) |
| `!crash` | the server's safety net turns a crash into an error |
| `!recall` | repeats your previous message (tests memory) |
| `!mail water heater` | runs the real email search tool on the local mail index and shows its output, with the "Searching email…" status |
| `!read water heater` | searches the local mail index and opens the best match, like Claude would; the emails appear under the reply ("3 emails") |

Email without real mailboxes: `make dev-mail` loads a fictional sample mailbox (35 emails) into the local dev server's index; the app's Settings then show it under Mail, and `!mail` searches it. `!event Dentist` makes the fake server propose a calendar event, to try the card. `make dev-mail-search Q="skillet"` searches it from the terminal, and `make eval-mail` runs the search evals on it ([evals/mail/README.md](evals/mail/README.md)). `make dev-chats` loads sample chats, including a choir chat with photos of sheet music: `!show carolers` shows them under the reply, and `make eval-files` checks the tools can pick the version the chat settled on ([evals/files/README.md](evals/files/README.md)).

### With real Claude on your Mac

1. Create a token for development: run `claude setup-token` and copy the token it prints.
2. Store it in your keychain (you'll be asked to paste it; it never appears on screen or in shell history):
   ```sh
   security add-generic-password -a "$USER" -s sift-claude-oauth -w
   ```
3. `make agent-live` runs the opt-in live tests (a few tiny messages). They check that the agent has no tools, that usage is billed to your subscription, that memory works, and that Stop works.
4. `make agent-dev-claude` runs the backend locally against real Claude.

Claude Code's files for these runs go to `services/agent/.data/`, never to `~/.claude`.

## Deploying to your EC2

You need: an SSH host alias for the server, a domain or subdomain, and an email for Let's Encrypt. Nothing below touches the server until you run it.

1. `cp infra/deploy.env.example infra/deploy.env` and fill it in (no secrets go there).
2. **Preflight:** `make preflight` runs read-only checks: OS, architecture, RAM, disk, free ports 80/443 (or, with `SIFT_PROXY=k3s`, k3s Traefik on them), stray `ANTHROPIC_*` variables. It suggests `SIFT_MAX_CONCURRENT_TURNS` for your RAM.
3. **AWS:** an Elastic IP; a security group with 80 and 443 open to everyone and 22 open only to your IP (or use SSM); a DNS A record for your domain pointing at the Elastic IP. Check it with `dig +short sift.example.com` before the next step.
4. **Bootstrap:** `make bootstrap` installs Caddy (unless `SIFT_PROXY=k3s`, below), a pinned uv, the `sift` system user, and the directories. Safe to run again.
5. **Secrets.** On your Mac, generate the app's API token:
   ```sh
   python3 -c 'import secrets; print(secrets.token_urlsafe(48))'
   ```
   Run `claude setup-token` again to get a separate token for the server. Then on the server:
   ```sh
   ssh -t <host> sudoedit /etc/sift/sift.env
   ```
   Set `SIFT_API_TOKEN`, `CLAUDE_CODE_OAUTH_TOKEN` and `SIFT_MAX_CONCURRENT_TURNS` (see [infra/sift.env.example](infra/sift.env.example)). Also store the API token in your Mac's keychain for `make smoke`:
   ```sh
   security add-generic-password -a "$USER" -s sift-api-token -w
   ```
   Set a reminder to renew the Claude token after 11 months.
6. **Deploy:** `make deploy` runs the tests, uploads the backend, installs Python and the packages under `/opt/sift`, creates `/etc/sift/sync.env` with a mail-credential key generated on the server (first deploy only), installs the systemd units (the service, the 10-minute mail sync timer, the nightly backup timer) and the Caddyfile, restarts, and checks `/healthz` locally and over HTTPS.
7. **Smoke test:** `make smoke` sends two short messages over HTTPS. It checks streaming (deltas spread over time), memory, that the agent had only SIFT's own read-only tools, that usage went to your subscription, and delete.
8. **Phone:** add your Apple ID in Xcode > Settings > Accounts, copy `apps/ios/Config/Local.xcconfig.example` to `Local.xcconfig` and fill in your team ID and bundle ID, connect the iPhone with Developer Mode on, and run `make ios-device`. The first time, trust your Apple ID on the phone (Settings > General > VPN & Device Management). A free Personal Team signs for 7 days: run `make ios-device` again to reinstall. In the app's Settings, enter `https://<your domain>` and the API token, then tap Test Connection.
   Open the app once after installing, then "Hey Siri, ask SIFT" works; the Shortcuts app lists **Ask SIFT**, which you can put on the Action button. It opens a new chat and sends what you say.

### Behind an existing k3s Traefik (for example with Cloudflare)

If the server already runs k3s, its Traefik owns ports 80 and 443, and preflight stops with "port 80 answers but no process listens on it". Then set `SIFT_PROXY=k3s` and `SIFT_NODE_IP` (the node's private IP, from `kubectl get nodes -o wide`) in `infra/deploy.env`:

- `make bootstrap` skips Caddy and leaves other services running (it only lists those `needrestart` would restart).
- `make deploy` makes SIFT listen on `SIFT_NODE_IP:8484` instead of loopback and applies [infra/k3s/sift.yaml](infra/k3s/sift.yaml): a `sift` namespace with a Service whose one endpoint is that host address, a headers middleware, and an Ingress for `SIFT_DOMAIN` that serves only `/healthz` and `/v1/*`. No other app's routes and none of Traefik's settings change.
- Keep port 8484 closed in the security group: only Traefik's pod should reach it.
- DNS and the certificate come from whatever already serves your other hostnames, for example a proxied Cloudflare record.
- The route accepts HTTPS only. If Cloudflare's SSL mode is "Flexible", it reaches the server over plain HTTP and the route answers 404. Use "Full", or better "Full (strict)" with a Cloudflare Origin Certificate in Traefik.
- **Cloudflare decrypts the traffic** at its edge: your API token, questions, and replies that quote your email pass through it in the clear. Use a DNS-only (grey cloud) record with `SIFT_PROXY=caddy` on a server without k3s if that matters to you.

Check on [claude.ai](https://claude.ai/settings/usage) that your usage went up after a few messages, and whether **extra usage** is turned on: if it is, heavy use beyond your plan's limits can be charged.

## Connect your email

Step-by-step setup for each provider: [docs/integrations.md](docs/integrations.md).

1. Create the OAuth apps you need: an Azure app registration with public client flows (Outlook), and for Gmail either a Google app password (simplest: `connect-gmail-imap`, no Google Cloud project) or a Google Cloud "Desktop app" client (`connect-gmail`, needs a published consent screen with a home page and privacy policy). iCloud only needs an app-specific password.
2. Put the client ids in the server's sync settings (`SIFT_GMAIL_CLIENT_ID`, `SIFT_GMAIL_CLIENT_SECRET`, `SIFT_OUTLOOK_CLIENT_ID`; see [infra/sync.env.example](infra/sync.env.example)):
   ```sh
   ssh -t <host> sudoedit /etc/sift/sync.env
   ```
3. Sign in, one mailbox at a time. The sign-in runs on the server; tokens never come to your Mac.
   ```sh
   make connect-gmail-imap # asks for your Gmail address and a Google app password
   make connect-gmail      # or the Gmail API: prints a Google link to open on this Mac (an SSH tunnel carries the redirect)
   make connect-outlook    # shows a code to enter at microsoft.com/link
   make connect-icloud     # asks for your iCloud address and an app-specific password
   ```
   For a second mailbox of the same provider, give it a name: `make connect-outlook NAME=hotmail`, `make connect-gmail NAME=work-gmail`. Without `NAME`, connecting again replaces that provider's default mailbox.
4. `make mail-status` (or Settings → Mail in the app) shows each mailbox's email count and last sync. The first backfill of 10 years of mail can take a few hours of 10-minute runs; recent mail is searchable first.

Then ask the app things like "when did the leasing office replace my water heater?" or "how many times did I order from Hearth & Home this year?".

## Import your chats

Export a chat on your phone (WhatsApp: chat name → Export Chat → Without Media; LINE: ≡ → Settings → Export chat history), copy the file to this Mac, then:

```sh
make chat-preview FILE="~/Downloads/WhatsApp Chat - Sam.zip"    # what was found; uploads nothing
make import-chat FILE="~/Downloads/WhatsApp Chat - Sam.zip"     # parsed here, only the messages go to the server
make import-chat FILE=~/Downloads/family.txt ME="Alex"          # a group: say which sender is you
make chat-status                                                 # imported chats
make chat-note CHAT=<id> NOTE="climbing partners"                # what a chat is for (helps pick chats to search)
```

Importing the same chat again replaces it. Details, formats and limits: [docs/chats.md](docs/chats.md).

With WhatsApp for Mac installed, `make collect-whatsapp` sends every chat and its photos and files straight from the Mac's WhatsApp database, only what changed since the last run (`PREVIEW=1` to see what it would send first). See [docs/chats.md](docs/chats.md#whatsapp-for-mac-every-chat-and-its-files-at-once).

`make collect-imessage` does the same for Messages (iMessage and SMS) from `~/Library/Messages`; give your terminal Full Disk Access first. See [docs/chats.md](docs/chats.md#messages-imessage-and-sms-on-the-mac).

`make collect-line` does the same for LINE, with photos and files, from the newest Finder backup of the iPhone. Choose the chats that must never be sent first (`LIST=1`, then `SKIP=<id>`). See [docs/chats.md](docs/chats.md#line-from-a-finder-backup-of-the-iphone).

`make collect-meta` reads Meta's data download (Instagram, Facebook and Threads, format JSON, from `~/Downloads`, or unpacked side by side in a folder given as `EXPORT=`): direct messages and Messenger chats with their photos, and, as histories, what you liked, saved, reposted, followed, posted, commented and searched. `make collect-google` reads Google Takeout (My Activity as JSON): your Google searches, YouTube, Maps and Chrome history. Start each with `CHECK=1`, which shows counts only. See [docs/chats.md](docs/chats.md#histories-your-own-activity-in-an-app).

`make collect-photos` sends your photo library (iCloud Photos): a 1600 px copy of each photo, the text in it, video key frames and speech, and the people, places, labels and albums Photos knows. Text and speech are read on the Mac. Start with `CHECK=1` (counts and timings only), then `PREVIEW=1` and `LIMIT=200`; the full first run takes a night. `ORIGINALS=1` then copies the originals to the bucket. The app opens the photos the agent shows from the iPhone's own library at full size. See [docs/photos.md](docs/photos.md).

### Security checks after the first deploy

```sh
curl -s -o /dev/null -w '%{http_code}\n' https://<domain>/v1/status      # 401
curl -s -o /dev/null -w '%{http_code}\n' https://<domain>/docs           # 404
curl -s -o /dev/null -w '%{http_code}\n' http://<domain>/healthz         # 308 (to HTTPS)
ssh <host> 'sudo ss -ltnp | grep 8484'                                   # 127.0.0.1 only
ssh <host> "sudo journalctl -u sift | grep -ciE 'bearer|sk-ant|oauth'"   # 0
ssh <host> 'sudo stat -c "%a %U" /etc/sift/sift.env'                     # 600 root
ssh <host> 'systemd-analyze security sift | tail -1'                     # exposure score
ssh <host> 'sudo stat -c "%a %U" /etc/sift/sync.env'                     # 600 root
ssh <host> 'sudo stat -c "%a %U:%G" /var/lib/sift-sync /var/lib/sift-mail' # 700 sift-sync:sift-sync, 2770 sift-sync:sift-mail
ssh <host> 'systemctl list-timers sift-sync.timer sift-backup.timer'     # both scheduled
```

To prove the startup guard works, add a line `ANTHROPIC_API_KEY=x` to `sift.env` and restart: the service exits with code 78, logs which variable is set, and does not restart in a loop. Remove the line and restart again.

## Operations

| Task | How |
|---|---|
| Update | `make deploy` |
| Logs | `make logs` (Caddy: `make logs-caddy`) |
| Status | `make status`, or `GET /v1/status` with the token |
| Agent SDK upgrade | `cd services/agent && uv lock --upgrade-package claude-agent-sdk`, then `make agent-test agent-live`, then `make deploy` |
| Rotate the Claude token | `claude setup-token`, `sudoedit /etc/sift/sift.env`, `sudo systemctl restart sift` |
| Rotate the API token | same file; then update the phone's Settings and the `sift-api-token` keychain item |
| Roll back | `git checkout <sha> && make deploy` |
| Mail: status, sync now, sync log | `make mail-status`, `make sync`, `make logs-sync` |
| Remove a mailbox | `make disconnect NAME=gmail` (or `outlook`, `icloud`, `gmail-imap`, or a name you gave, such as `hotmail`; `make mail-status` lists them), then revoke access at the provider |
| Media: counts and sizes, photo library | `make media-status` (setup: [docs/media.md](docs/media.md), [docs/photos.md](docs/photos.md)) |
| Search by meaning: progress | `make embed-status` ([docs/search.md](docs/search.md)) |
| Chats: list, import, note, remove | `make chat-status`, `make import-chat FILE=…`, `make chat-note CHAT=<id> NOTE="…"`, `make remove-chat CHAT=<id>` |
| Back up the chat database now | `make backup` (it also runs nightly; copies are in `/var/lib/sift/backups`) |
| Restore a backup | `sudo systemctl stop sift`; move any `sift.db-wal` and `sift.db-shm` out of `/var/lib/sift` (an old WAL file would be replayed into the restored copy); copy a `backups/sift-<time>.db` to `/var/lib/sift/sift.db` (owner `sift`, mode 600); `sudo systemctl start sift` |

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Service stops right away with exit code 78 | A configuration error. `make logs` names it: a missing token, or a variable such as `ANTHROPIC_API_KEY` that would bill another account. |
| App shows "The server's Claude login failed" | The OAuth token expired or was revoked. Run `claude setup-token`, update `sift.env`, restart. |
| App shows "Claude usage limit reached" | The plan's limit is shared with your own Claude Code use. The banner shows when it resets. |
| Replies arrive all at once instead of streaming | Something between Caddy and the phone buffers. `make smoke` measures this. Check that no `encode` directive was added to the Caddyfile. |
| `make deploy` says the server is not bootstrapped | Run `make bootstrap` first. |
| Mail status shows "Sign-in expired or was revoked" | The provider ended the sign-in (password change, revoked access, Google app still in *Testing*). Run the matching `make connect-*` again; the index is kept. |
| `make sync` fails with exit code 78 | `/etc/sift/sync.env` has no valid `SIFT_SECRETS_KEY`. `make deploy` adds one if no sign-ins are saved yet; otherwise restore the old key. |
| Gmail sign-in page says the redirect failed | The SSH tunnel for port 8765 is not open (another program uses the port on your Mac?). Run `make connect-gmail CONNECT_PORT=8766` and set `SIFT_CONNECT_PORT=8766` in `sync.env`. |
