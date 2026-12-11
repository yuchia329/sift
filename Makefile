# SIFT. Run `make help` for the list. Server targets read infra/deploy.env.
-include infra/deploy.env

AGENT := services/agent
IOS := apps/ios
DEV_TOKEN := sift-local-dev-token-change-me-0123456789
DEV_PORT := 8484
# Keychain items you create yourself (see README): never typed into this Makefile.
KEYCHAIN_CLAUDE := sift-claude-oauth
KEYCHAIN_API := sift-api-token

# Mail commands run on the server as the sift-sync user, in the same sandbox as the
# sift-sync service, with /etc/sift/sync.env loaded by systemd (so the secrets never appear
# on a command line).
CONNECT_PORT ?= 8765
ON_SERVER := sudo systemd-run --quiet --pty --wait --collect --uid=sift-sync --gid=sift-sync \
	-p SupplementaryGroups=sift-mail -p EnvironmentFile=/etc/sift/sync.env \
	-p WorkingDirectory=/var/lib/sift-sync -p UMask=0077 -p NoNewPrivileges=yes \
	-p ProtectSystem=strict -p ReadWritePaths=/var/lib/sift-sync -p ReadWritePaths=/var/lib/sift-mail \
	-p InaccessiblePaths=-/var/lib/sift -p InaccessiblePaths=-/etc/sift/sift.env \
	-p ProtectHome=yes -p PrivateTmp=yes -p PrivateDevices=yes -p ProtectProc=invisible \
	-p ProtectKernelTunables=yes -p ProtectKernelModules=yes -p ProtectControlGroups=yes \
	-p RestrictSUIDSGID=yes -p LockPersonality=yes -p CapabilityBoundingSet= \
	-p 'RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX' \
	-E SIFT_DATA_DIR=/var/lib/sift-sync -E SIFT_MAIL_DIR=/var/lib/sift-mail -E HOME=/var/lib/sift-sync \
	/opt/sift/venv/bin/python -m sift_agent

# Chat imports: the export is parsed on this Mac (times read in its time zone) and only the
# parsed messages go to the server, on stdin (--pipe instead of --pty keeps them byte-exact).
ON_SERVER_PIPE := $(subst --pty,--pipe,$(ON_SERVER))
LOCAL_TZ ?= $(shell readlink /etc/localtime | sed 's|.*/zoneinfo/||')
CHAT_PARSE = uv run --quiet --project $(AGENT) python -m sift_agent chat-parse "$(FILE)" \
	--tz "$(LOCAL_TZ)" $(if $(ME),--me "$(ME)") $(if $(TITLE),--title "$(TITLE)") \
	$(if $(DATES),--date-order $(DATES))
CHECK_FILE = @test -n "$(FILE)" || { echo 'Usage: make $@ FILE="path/to/export.zip or .txt" [ME="your name in the chat"] [CHAT=name] [TITLE=...] [DATES=dmy]'; exit 1; }
CHECK_CHAT = @case "$$CHAT" in *[!a-z0-9-]*) echo "CHAT: lowercase letters, digits and hyphens only"; exit 1;; esac

.PHONY: eval-mail-meaning eval-files eval-files-agent help agent-sync agent-test agent-lint agent-fmt agent-dev agent-dev-claude agent-live \
	agent-smoke-local dev-mail dev-mail-search eval-mail eval-mail-agent eval-mail-server ios-gen ios-sim ios-test ios-integration ios-build ios-device \
	preflight bootstrap deploy deploy-prepare smoke logs logs-caddy status connect-gmail connect-outlook \
	connect-icloud connect-gmail-imap disconnect sync mail-status logs-sync backup \
	dev-chats chat-preview import-chat chat-status chat-note remove-chat media-status embed-status collect-whatsapp collect-imessage collect-line line-backup-check \
	collect-meta collect-google collect-photos photos-helper

help:
	@grep -hE '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | sed 's/:.*## /\t/' | expand -t 22

# ----- backend -----

agent-sync: ## install backend dependencies
	cd $(AGENT) && uv sync

agent-test: ## run backend tests (no Claude usage)
	cd $(AGENT) && uv run pytest

agent-lint: ## lint and format check
	cd $(AGENT) && uv run ruff check . && uv run ruff format --check .

agent-fmt: ## format backend code
	cd $(AGENT) && uv run ruff format . && uv run ruff check --fix .

agent-dev: ## local server with the fake runner (no Claude usage), port 8484
	cd $(AGENT) && SIFT_RUNNER=fake SIFT_API_TOKEN=$(DEV_TOKEN) SIFT_DATA_DIR=.data/dev \
		SIFT_FAKE_WORDS_PER_SECOND=15 \
		uv run uvicorn sift_agent.main:app --reload --host 127.0.0.1 --port $(DEV_PORT)

agent-dev-claude: ## local server with real Claude (dev token from the keychain)
	cd $(AGENT) && CLAUDE_CODE_OAUTH_TOKEN="$$(security find-generic-password -s $(KEYCHAIN_CLAUDE) -w)" \
		SIFT_API_TOKEN=$(DEV_TOKEN) SIFT_DATA_DIR=.data/dev-claude \
		uv run python -m sift_agent serve --port $(DEV_PORT)

agent-live: ## live tests against real Claude (uses a little quota)
	cd $(AGENT) && SIFT_LIVE=1 \
		CLAUDE_CODE_OAUTH_TOKEN="$$(security find-generic-password -s $(KEYCHAIN_CLAUDE) -w)" \
		uv run pytest -m live -v

agent-smoke-local: ## smoke test against the local dev server
	cd $(AGENT) && SIFT_SMOKE_TOKEN=$(DEV_TOKEN) \
		uv run python scripts/e2e_smoke.py http://127.0.0.1:$(DEV_PORT)

dev-mail: ## load the fictional sample mailbox into the local dev server (no credentials)
	cd $(AGENT) && uv run python -m sift_agent dev-mail --data-dir .data/dev

dev-chats: ## load the fictional sample chats into the local dev server (try `!chats dinner`)
	cd $(AGENT) && uv run python -m sift_agent dev-chats --data-dir .data/dev

dev-mail-search: ## search the local mail index: make dev-mail-search Q="water heater"
	cd $(AGENT) && SIFT_DATA_DIR=.data/dev uv run python -m sift_agent mail-search "$(Q)"

eval-mail: ## mail search evals: sample cases on the sample mailbox (no LLM)
	cd $(AGENT) && uv run python scripts/eval_mail.py --fail-under 1.0

EMBED_MODEL_DIR ?= $(HOME)/.cache/sift-models/bge-m3

eval-mail-meaning: ## search by meaning on the sample mailbox and which-chat ranking on sample chats (local model, ~570 MB once; no LLM)
	cd $(AGENT) && uv run python -m sift_agent embed-fetch "$(EMBED_MODEL_DIR)"
	cd $(AGENT) && uv run python scripts/eval_mail.py --meaning --model-dir "$(EMBED_MODEL_DIR)" --fail-under 1.0
	cd $(AGENT) && uv run python scripts/eval_mail.py --meaning --model-dir "$(EMBED_MODEL_DIR)" \
		--cases ../../evals/mail/cases.meaning.jsonl --fail-under 0.95
	cd $(AGENT) && uv run python scripts/eval_chats.py --model-dir "$(EMBED_MODEL_DIR)" --fail-under 0.9

eval-mail-agent: ## mail evals through real agent turns on the sample mailbox (uses quota)
	cd $(AGENT) && CLAUDE_CODE_OAUTH_TOKEN="$$(security find-generic-password -s $(KEYCHAIN_CLAUDE) -w)" \
		uv run python scripts/eval_mail.py --agent --confirm-quota

eval-files: ## files eval: the tools can show the right sheets of a sample choir chat (no LLM)
	cd $(AGENT) && uv run python scripts/eval_files.py
	cd $(AGENT) && uv run python scripts/eval_files.py --agent --runner fake

eval-files-agent: ## files eval through real agent turns: does it show the right files? (uses quota)
	cd $(AGENT) && CLAUDE_CODE_OAUTH_TOKEN="$$(security find-generic-password -s $(KEYCHAIN_CLAUDE) -w)" \
		uv run python scripts/eval_files.py --agent --confirm-quota

# ----- iOS -----

ios-gen: ## generate Sift.xcodeproj from project.yml (needs: brew install xcodegen)
	cd $(IOS) && xcodegen generate

ios-test: ## SiftCore unit tests (parser, models, chat state machine)
	cd $(IOS)/SiftCore && swift test

ios-integration: ## real client code against `make agent-dev` running in another terminal
	cd $(IOS)/SiftCore && SIFT_INTEGRATION_URL=http://127.0.0.1:$(DEV_PORT) \
		SIFT_INTEGRATION_TOKEN=$(DEV_TOKEN) swift test --filter LiveServer

ios-sim: ## build without Xcode project or XcodeGen, install and launch in the Simulator
	$(IOS)/scripts/simulator-build.sh --run --open

ios-device: ## build, sign and install on a connected iPhone (needs Config/Local.xcconfig): make ios-device [DEVICE=<udid|name>]
	$(IOS)/scripts/device-install.sh $(DEVICE)

ios-build: ios-gen ## build the app for the simulator
	xcodebuild -project $(IOS)/Sift.xcodeproj -scheme Sift \
		-destination 'generic/platform=iOS Simulator' -quiet build

# ----- server (asks before anything changes: see README) -----

preflight: ## read-only checks on the server
	ssh $(SIFT_SSH_HOST) "SIFT_PROXY='$(SIFT_PROXY)' bash -s" < infra/preflight.sh

bootstrap: ## one-time server setup (Caddy unless SIFT_PROXY=k3s, uv, users, directories)
	scp infra/bootstrap.sh $(SIFT_SSH_HOST):/tmp/sift-bootstrap.sh
	ssh -t $(SIFT_SSH_HOST) "sudo env SIFT_PROXY='$(SIFT_PROXY)' SIFT_DOMAIN='$(SIFT_DOMAIN)' SIFT_ACME_EMAIL='$(SIFT_ACME_EMAIL)' \
		UV_VERSION='$(UV_VERSION)' CADDY_VERSION='$(CADDY_VERSION)' bash /tmp/sift-bootstrap.sh \
		&& rm -f /tmp/sift-bootstrap.sh"

deploy: agent-test ## test, upload, install and restart
	./infra/deploy.sh

deploy-prepare: agent-test ## upload and install without the secrets; starts nothing
	./infra/deploy.sh --prepare

smoke: ## end-to-end check against https://$(SIFT_DOMAIN) (two short Claude messages)
	cd $(AGENT) && SIFT_SMOKE_TOKEN="$$(security find-generic-password -s $(KEYCHAIN_API) -w)" \
		uv run python scripts/e2e_smoke.py https://$(SIFT_DOMAIN)

logs: ## follow the service log
	ssh -t $(SIFT_SSH_HOST) 'sudo journalctl -u sift -f -o cat'

logs-caddy: ## follow the Caddy log
	ssh -t $(SIFT_SSH_HOST) 'sudo journalctl -u caddy -f -o cat'

status: ## service status on the server
	ssh $(SIFT_SSH_HOST) 'systemctl status sift $(if $(filter k3s,$(SIFT_PROXY)),,caddy) --no-pager -n 5'

# ----- mail on the server (interactive sign-ins; see README "Connect your email") -----

# NAME tells several mailboxes of one provider apart: make connect-outlook NAME=hotmail.
# Checked through the environment (make exports command-line variables), never pasted into
# the shell unchecked; the server checks it again.
CHECK_NAME = @case "$$NAME" in *[!a-z0-9-]*) echo "NAME: lowercase letters, digits and hyphens only"; exit 1;; esac
NAME_ARG = $(if $(NAME), --name $(NAME))

connect-gmail: ## sign in to Gmail (tunnels the sign-in redirect to the server) [NAME=work-gmail]
	$(CHECK_NAME)
	ssh -t -L $(CONNECT_PORT):127.0.0.1:$(CONNECT_PORT) $(SIFT_SSH_HOST) "$(ON_SERVER) connect gmail$(NAME_ARG)"

connect-gmail-imap: ## add Gmail over IMAP (asks for a Google app password; no Cloud project) [NAME=...]
	$(CHECK_NAME)
	ssh -t $(SIFT_SSH_HOST) "$(ON_SERVER) connect gmail-imap$(NAME_ARG)"

connect-outlook: ## sign in to Outlook.com (shows a code to enter at microsoft.com/link) [NAME=hotmail]
	$(CHECK_NAME)
	ssh -t $(SIFT_SSH_HOST) "$(ON_SERVER) connect outlook$(NAME_ARG)"

connect-icloud: ## add iCloud Mail (asks for an app-specific password) [NAME=...]
	$(CHECK_NAME)
	ssh -t $(SIFT_SSH_HOST) "$(ON_SERVER) connect icloud$(NAME_ARG)"

disconnect: ## forget a mailbox and delete its emails: make disconnect NAME=gmail (names: make mail-status)
	@test -n "$(NAME)" || { echo "usage: make disconnect NAME=<mailbox name, see make mail-status>"; exit 1; }
	$(CHECK_NAME)
	ssh -t $(SIFT_SSH_HOST) "$(ON_SERVER) disconnect $(NAME)"

sync: ## run the mail sync now (waits if one is running) and show its result
	ssh $(SIFT_SSH_HOST) 'sudo systemctl start sift-sync; sudo journalctl -u sift-sync -n 20 --no-pager -o cat'

mail-status: ## connected mailboxes, email counts and last sync
	ssh -t $(SIFT_SSH_HOST) "$(ON_SERVER) mail-status"

media-status: ## stored attachments: counts, sizes, store setting (no file names)
	ssh -t $(SIFT_SSH_HOST) "$(ON_SERVER) media-status"

embed-status: ## search by meaning: emails and chats with vectors, backlog, model (counts only)
	ssh -t $(SIFT_SSH_HOST) "$(ON_SERVER) embed-status"

logs-sync: ## recent mail sync runs
	ssh -t $(SIFT_SSH_HOST) 'sudo journalctl -u sift-sync -n 60 -o cat --no-pager'

chat-preview: ## parse a WhatsApp or LINE export on this Mac and show what was found (uploads nothing): make chat-preview FILE=...
	$(CHECK_FILE)
	$(CHAT_PARSE) --preview

import-chat: ## import a WhatsApp or LINE chat export (parsed here; replaces an earlier import of it): make import-chat FILE=... [ME="your name"] [CHAT=name]
	$(CHECK_FILE)
	$(CHECK_CHAT)
	set -o pipefail; $(CHAT_PARSE) | ssh $(SIFT_SSH_HOST) "$(ON_SERVER_PIPE) import-chat$(if $(CHAT), --name $(CHAT))"

collect-whatsapp: ## WhatsApp for Mac's chats and files to the server, new and changed only [PREVIEW=1 counts only] [CHECK=1 layout report] [NO_MEDIA=1] [ME="your name"]
	uv run --quiet --project $(AGENT) python -m sift_agent collect-whatsapp \
		$(if $(PREVIEW),--preview) $(if $(CHECK),--check) $(if $(NO_MEDIA),--no-media) \
		$(if $(ALL),--all) $(if $(ME),--me "$(ME)") \
		--host $(SIFT_SSH_HOST) --remote-command "$(ON_SERVER_PIPE) import-bundle"

collect-imessage: ## Messages' chats (iMessage, SMS) and files to the server, new and changed only; needs Full Disk Access for the terminal [PREVIEW=1] [CHECK=1] [NO_MEDIA=1] [ME="your name"]
	uv run --quiet --project $(AGENT) python -m sift_agent collect-imessage \
		$(if $(PREVIEW),--preview) $(if $(CHECK),--check) $(if $(NO_MEDIA),--no-media) \
		$(if $(ALL),--all) $(if $(ME),--me "$(ME)") \
		--host $(SIFT_SSH_HOST) --remote-command "$(ON_SERVER_PIPE) import-bundle"

collect-line: ## LINE chats and files from the newest Finder backup of the iPhone to the server, new and changed only; needs Full Disk Access [LIST=1 [FIND=word] names the chats, your eyes only] [SKIP=<id>|none] [UNSKIP=<id>] [PREVIEW=1] [SINCE=YYYY-MM-DD files from then on] [NO_MEDIA=1] [OPEN_CHATS=1] [BACKUP=2] [ME="your name"]
	uv run --quiet --project $(AGENT) python -m sift_agent collect-line \
		$(if $(LIST),--list) $(if $(FIND),--find "$(FIND)") \
		$(if $(filter none,$(SKIP)),--skip-none,$(foreach c,$(SKIP),--skip $(c))) \
		$(foreach c,$(UNSKIP),--unskip $(c)) \
		$(if $(PREVIEW),--preview) $(if $(NO_MEDIA),--no-media) $(if $(ALL),--all) \
		$(if $(SINCE),--files-since $(SINCE)) $(if $(OPEN_CHATS),--open-chats) \
		$(if $(BACKUP),--backup $(BACKUP)) $(if $(ME),--me "$(ME)") \
		--host $(SIFT_SSH_HOST) --remote-command "$(ON_SERVER_PIPE) import-bundle"

collect-meta: ## Instagram, Facebook and Threads from Meta's data download (JSON) to the server: messages with their photos as chats; your likes, saves, follows, posts, comments and searches as histories; new and changed only [EXPORT="a.zip b.zip" or a folder (its zips, or downloads unpacked side by side); default: instagram-*/facebook-*/threads-* zips in ~/Downloads] [CHECK=1 counts and layout only, sends nothing] [LIST=1 [FIND=word] names, your eyes only] [SKIP=<id>] [UNSKIP=<id>] [PREVIEW=1] [SINCE=YYYY-MM-DD files from then on] [NO_MEDIA=1] [NO_HISTORY=1] [NO_CHATS=1] [APP=instagram|facebook|threads] [ME="your name in the messages"]
	uv run --quiet --project $(AGENT) python -m sift_agent collect-meta $(EXPORT) \
		$(if $(CHECK),--check) $(if $(LIST),--list) $(if $(FIND),--find "$(FIND)") \
		$(foreach c,$(SKIP),--skip $(c)) $(foreach c,$(UNSKIP),--unskip $(c)) \
		$(if $(PREVIEW),--preview) $(if $(NO_MEDIA),--no-media) $(if $(ALL),--all) \
		$(if $(SINCE),--files-since $(SINCE)) $(if $(NO_HISTORY),--no-history) \
		$(if $(NO_CHATS),--no-chats) $(if $(APP),--app $(APP)) $(if $(ME),--me "$(ME)") \
		--host $(SIFT_SSH_HOST) --remote-command "$(ON_SERVER_PIPE) import-bundle"

collect-google: ## Google Search, YouTube, Maps and Chrome history from Google Takeout (My Activity as JSON) to the server, as histories; new and changed only [TAKEOUT="a.zip" or a folder; default: takeout-* zips in ~/Downloads] [CHECK=1 counts and layout only, sends nothing] [LIST=1] [SKIP=google-chrome] [UNSKIP=<id>] [PREVIEW=1] [ME="your name"]
	uv run --quiet --project $(AGENT) python -m sift_agent collect-google $(TAKEOUT) \
		$(if $(CHECK),--check) $(if $(LIST),--list) $(if $(FIND),--find "$(FIND)") \
		$(foreach c,$(SKIP),--skip $(c)) $(foreach c,$(UNSKIP),--unskip $(c)) \
		$(if $(PREVIEW),--preview) $(if $(ALL),--all) $(if $(ME),--me "$(ME)") \
		--host $(SIFT_SSH_HOST) --remote-command "$(ON_SERVER_PIPE) import-bundle"

collect-photos: ## your photo library (iCloud Photos) to the server: a 1600 px copy of each photo, text read in it, video key frames and speech, Photos' people, places, labels and albums; new and changed only; originals stay in iCloud; needs Photos access and Full Disk Access for the terminal; keeps the Mac awake [CHECK=1 counts and timings only, sends nothing] [PREVIEW=1 [LIMIT=5] a few items, your eyes only] [LIMIT=200] [SINCE=YYYY-MM-DD] [ONLY=photos|videos|screenshots] [WORKERS=3] [ORIGINALS=1 also copy originals to the bucket] [PRUNE=1] [NO_OCR=1] [NO_SPEECH=1] [LANGUAGE=zh|en|ja|auto]
	@command -v whisper-cli >/dev/null || { echo "Installing whisper.cpp (speech in videos)..."; brew install whisper-cpp; }
	caffeinate -i uv run --quiet --project $(AGENT) --group mac python -m sift_agent collect-photos \
		$(if $(CHECK),--check) $(if $(PREVIEW),--preview) $(if $(LIMIT),--limit $(LIMIT)) \
		$(if $(SINCE),--since $(SINCE)) $(if $(ONLY),--only $(ONLY)) $(if $(WORKERS),--workers $(WORKERS)) \
		$(if $(ALL),--all) $(if $(PRUNE),--prune) $(if $(ORIGINALS),--originals) \
		$(if $(NO_OCR),--no-ocr) $(if $(NO_SPEECH),--no-speech) $(if $(LANGUAGE),--language $(LANGUAGE)) \
		--host $(SIFT_SSH_HOST) --remote-command "$(ON_SERVER_PIPE) import-bundle"

photos-helper: ## build the Mac's photo helper (Swift: PhotoKit, Vision, AVFoundation); collect-photos does it when needed
	uv run --quiet --project $(AGENT) python -c "from sift_agent.photos.helper import build; print(build())"

line-backup-check: ## on this Mac only: what the newest Finder backup of the iPhone holds for LINE (masked folders, counts, sizes, table layouts; no names or messages); needs Full Disk Access for the terminal [BACKUP=2 for an older backup; NAMES=1 prints only the top photo chats, with names, for your own eyes; with NAMES=1, LAST=10 also prints chat #1's newest 10 messages, CHAT=2 another chat]
	uv run --quiet --project $(AGENT) python -m sift_agent line-backup-check $(if $(BACKUP),--backup $(BACKUP)) $(if $(NAMES),--names) $(if $(LAST),--last $(LAST)) $(if $(CHAT),--chat $(CHAT))

chat-status: ## imported chats, message counts and dates
	ssh -t $(SIFT_SSH_HOST) "$(ON_SERVER) chat-status"

chat-note: export SIFT_NOTE = $(value NOTE)
chat-note: ## note what a chat is for, used to pick which chats to search: make chat-note CHAT=<id> NOTE="climbing partners" (NOTE="" removes it)
	@test -n "$(CHAT)" || { echo 'Usage: make chat-note CHAT=<id from make chat-status> NOTE="what the chat is for"'; exit 1; }
	@test "$(origin NOTE)" != undefined || { echo 'NOTE is missing: NOTE="what the chat is for", or NOTE="" to remove the note'; exit 1; }
	$(CHECK_CHAT)
	printf '%s' "$$SIFT_NOTE" | ssh $(SIFT_SSH_HOST) "$(ON_SERVER_PIPE) chat-note $(CHAT)"

remove-chat: ## delete an imported chat: make remove-chat CHAT=whatsapp-sam (ids: make chat-status)
	@test -n "$(CHAT)" || { echo "Usage: make remove-chat CHAT=<id from make chat-status>"; exit 1; }
	$(CHECK_CHAT)
	ssh -t $(SIFT_SSH_HOST) "$(ON_SERVER) remove-chat $(CHAT)"

eval-mail-server: ## your private eval cases against the server's index (no LLM)
	@test -f evals/mail/cases.private.jsonl || { echo "Write evals/mail/cases.private.jsonl first (see evals/mail/README.md)"; exit 1; }
	ssh $(SIFT_SSH_HOST) "sudo -u sift-sync /opt/sift/venv/bin/python -I /opt/sift/app/scripts/eval_mail.py \
		--index /var/lib/sift-mail/index.db --cases - \
		$(if $(MEANING),--meaning --vectors /var/lib/sift-mail/vectors.db --socket /run/sift-embed.sock)" \
		< evals/mail/cases.private.jsonl

backup: ## back up the chat database now (also runs nightly)
	ssh $(SIFT_SSH_HOST) 'sudo systemctl start sift-backup; sudo journalctl -u sift-backup -n 3 --no-pager -o cat'
