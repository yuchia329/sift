#!/usr/bin/env bash
# Runs as root on the server; deploy.sh pipes it over SSH. Idempotent: safe to run again.
# Creates /etc/sift/sync.env (root:root 0600) with a new SIFT_SECRETS_KEY. The key is
# generated here, on the server, so it never crosses the network or shows in a terminal.
# Only sift-sync.service and the connect command load this file; the web service never does.
set -euo pipefail
umask 077

ENV_FILE=/etc/sift/sync.env
SYNC_DIR=/var/lib/sift-sync/sync

new_key() { head -c 32 /dev/urandom | base64 -w0; }

install -d -m 0700 -o root -g root /etc/sift
install -d -m 0700 -o sift-sync -g sift-sync /var/lib/sift-sync "$SYNC_DIR"

if [ ! -f "$ENV_FILE" ]; then
  install -m 0600 -o root -g root /dev/null "$ENV_FILE"
  {
    echo "# Mail sync settings: loaded by sift-sync and \`make connect-*\`, never by the web service."
    echo "# Edit with: sudoedit $ENV_FILE   (see infra/sync.env.example in the repo)"
    echo
    echo "# Encrypts the saved mailbox sign-ins ($SYNC_DIR/credentials.enc). Made on this"
    echo "# server. If it is lost, connect each mailbox again."
    printf 'SIFT_SECRETS_KEY=%s\n' "$(new_key)"
    echo
    echo "# Gmail: OAuth client of type \"Desktop app\" from Google Cloud (README: Connect Gmail)."
    echo "SIFT_GMAIL_CLIENT_ID="
    echo "SIFT_GMAIL_CLIENT_SECRET="
    echo
    echo "# Outlook.com / Hotmail: Azure app (client) id, public client flows on (README)."
    echo "SIFT_OUTLOOK_CLIENT_ID="
  } > "$ENV_FILE"
  echo "created $ENV_FILE with a new SIFT_SECRETS_KEY"
elif ! grep -qE '^SIFT_SECRETS_KEY=[A-Za-z0-9+/]{43}=$' "$ENV_FILE"; then
  if [ -e "$SYNC_DIR/credentials.enc" ]; then
    echo "WARNING: $ENV_FILE has no valid SIFT_SECRETS_KEY, but saved sign-ins exist." >&2
    echo "Not generating a new key (it could not decrypt them). Restore the old key, or" >&2
    echo "delete $SYNC_DIR/credentials.enc and connect the mailboxes again." >&2
  else
    sed -i '/^SIFT_SECRETS_KEY=/d' "$ENV_FILE"
    printf 'SIFT_SECRETS_KEY=%s\n' "$(new_key)" >> "$ENV_FILE"
    echo "added a new SIFT_SECRETS_KEY to $ENV_FILE"
  fi
else
  echo "$ENV_FILE: ok"
fi
# Media originals go to the bucket as they are (no SIFT encryption since 2026-12-08), so the
# old media key has nothing left to do.
if grep -q '^SIFT_MEDIA_KEY=' "$ENV_FILE"; then
  sed -i '/^SIFT_MEDIA_KEY=/d; /^# Encrypts media originals before/d; /^# server. Keep a copy with your other secrets: without it the originals/d' "$ENV_FILE"
  echo "removed the unused SIFT_MEDIA_KEY from $ENV_FILE"
fi
if ! grep -q '^SIFT_MEDIA_STORE=' "$ENV_FILE"; then
  {
    echo
    echo "# Media originals (docs/media.md). Off until the bucket exists:"
    echo "# SIFT_MEDIA_STORE=s3 and SIFT_MEDIA_BUCKET=<name>"
    echo "SIFT_MEDIA_STORE=off"
    echo "SIFT_MEDIA_BUCKET="
  } >> "$ENV_FILE"
  echo "added the media settings (off) to $ENV_FILE"
fi
chown root:root "$ENV_FILE"
chmod 0600 "$ENV_FILE"
