#!/usr/bin/env bash
# Deploy the backend from this Mac to the server. Run from the repo root: make deploy
# Reads infra/deploy.env. Never reads or sends secrets: they live in /etc/sift/sift.env.
#   --prepare  everything that doesn't need the secrets (upload, packages, units), then check
#              that the bundled Claude CLI runs as the sift user. Starts nothing.
set -euo pipefail
PREPARE=0
[ "${1:-}" = --prepare ] && PREPARE=1

ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$ROOT"
[ -f infra/deploy.env ] || { echo "Copy infra/deploy.env.example to infra/deploy.env first."; exit 1; }
# shellcheck disable=SC1091
. infra/deploy.env
: "${SIFT_SSH_HOST:?}" "${SIFT_DOMAIN:?}" "${UV_VERSION:?}"
HOST=$SIFT_SSH_HOST
PROXY=${SIFT_PROXY:-caddy}
[[ "$SIFT_DOMAIN" =~ ^[A-Za-z0-9.-]+$ ]] || { echo "SIFT_DOMAIN is not a hostname"; exit 1; }
case "$PROXY" in
  caddy) LISTEN=127.0.0.1 ;;
  k3s)
    [[ "${SIFT_NODE_IP:-}" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] \
      || { echo "SIFT_PROXY=k3s needs SIFT_NODE_IP (kubectl get nodes -o wide)"; exit 1; }
    LISTEN=$SIFT_NODE_IP
    ;;
  *) echo "SIFT_PROXY must be caddy or k3s"; exit 1 ;;
esac

step() { printf '\n== %s\n' "$*"; }
remote() { ssh "$HOST" "$@"; }

step "Checks on this Mac"
LOCAL_UV=$(uv --version | awk '{print $2}')
[ "$LOCAL_UV" = "$UV_VERSION" ] || echo "note: local uv $LOCAL_UV, server pinned to $UV_VERSION"
(cd services/agent && uv lock --check)
REVISION=$(git rev-parse --short HEAD 2>/dev/null || echo "uncommitted")
if [ "$REVISION" != "uncommitted" ] && [ -n "$(git status --porcelain -- services/agent infra)" ]; then
  REVISION="$REVISION-dirty"
fi
echo "revision: $REVISION"

step "Checks on the server"
remote "command -v uv >/dev/null && test -d /opt/sift/app" \
  || { echo "Server not bootstrapped. Run: make bootstrap"; exit 1; }
remote "id sift-sync >/dev/null 2>&1 && getent group sift-mail >/dev/null && test -d /var/lib/sift-mail" \
  || { echo "The mail sync user (sift-sync) is missing. Run: make bootstrap (safe to run again)"; exit 1; }
if [ "$PREPARE" = 0 ] && ! remote "sudo grep -qE '^SIFT_API_TOKEN=.{32,}' /etc/sift/sift.env \
    && sudo grep -qE '^CLAUDE_CODE_OAUTH_TOKEN=.+' /etc/sift/sift.env"; then
  echo "/etc/sift/sift.env is missing SIFT_API_TOKEN or CLAUDE_CODE_OAUTH_TOKEN."
  echo "Fill it in with: ssh -t $HOST sudoedit /etc/sift/sift.env"
  exit 1
fi

step "Upload code"
# -rlt (no owner/permission copy) so the files end up root-owned on the server.
rsync -rlt --delete --exclude-from=infra/rsync-exclude.txt --rsync-path="sudo rsync" \
  services/agent/ "$HOST:/opt/sift/app/"
rsync -rlt --delete --rsync-path="sudo rsync" \
  infra/caddy infra/systemd "$HOST:/opt/sift/infra/"
printf 'SIFT_REVISION=%s\n' "$REVISION" | remote "sudo tee /opt/sift/revision.env >/dev/null"

step "Pause the sync job while the code changes (a run stopped part way resumes next time)"
# A run that starts mid-install could import a mix of old and new modules (imports are lazy).
if [ "$(remote "systemctl is-active sift-sync.timer" 2>/dev/null || true)" = active ]; then
  remote "sudo systemctl stop sift-sync.timer sift-sync.service"
  # Started again however this script ends (the full deploy also enables it below).
  trap 'remote "sudo systemctl start sift-sync.timer" || true' EXIT
fi

step "Install dependencies (Python and packages under /opt/sift)"
remote "cd /opt/sift/app && sudo chown -R root:root /opt/sift/app /opt/sift/infra \
  && sudo chmod -R go-w /opt/sift/app /opt/sift/infra \
  && sudo env UV_PYTHON_INSTALL_DIR=/opt/sift/python UV_PROJECT_ENVIRONMENT=/opt/sift/venv \
     UV_PYTHON_PREFERENCE=only-managed UV_CACHE_DIR=/opt/sift/.uv-cache \
     uv sync --frozen --no-dev --no-editable --compile-bytecode"

step "Embedding model for search by meaning (/opt/sift/models; checked by SHA-256)"
remote "sudo install -d -m 0755 -o root -g root /opt/sift/models \
  && sudo /opt/sift/venv/bin/python -I -m sift_agent embed-fetch /opt/sift/models/bge-m3"

step "Mail sync settings (/etc/sift/sync.env; its key is generated on the server)"
remote "sudo bash -s" < infra/sync-env.sh
# The media previews, readable by the web service through the sift-mail group. The sync job
# cannot set the setgid bit itself (RestrictSUIDSGID), so its folders are made here.
remote "sudo install -d -m 2750 -o sift-sync -g sift-mail /var/lib/sift-mail/media \
    /var/lib/sift-mail/media/previews \
  && sudo find /var/lib/sift-mail/media/previews -mindepth 1 -type d ! -perm 2750 \
    -exec chmod 2750 {} +"

step "Install the services and timers ($PROXY in front)"
UNITS=""
for unit in sift.service sift-sync.service sift-sync.timer sift-backup.service sift-backup.timer \
  sift-embed.socket sift-embed.service; do
  UNITS="$UNITS /opt/sift/infra/systemd/$unit"
done
DROPIN=/etc/systemd/system/sift.service.d/listen.conf
if [ "$PROXY" = caddy ]; then
  PROXY_SETUP="sudo rm -f $DROPIN \
  && sudo env SIFT_DOMAIN='$SIFT_DOMAIN' SIFT_ACME_EMAIL='${SIFT_ACME_EMAIL:-}' \
     caddy validate --config /opt/sift/infra/caddy/Caddyfile --adapter caddyfile >/dev/null \
  && sudo install -m 0644 /opt/sift/infra/caddy/Caddyfile /etc/caddy/Caddyfile"
  PROXY_RELOAD="sudo systemctl reload-or-restart caddy"
else
  # Listen on the node's private address so Traefik's pod can reach SIFT.
  PROXY_SETUP="sudo install -d -m 0755 /etc/systemd/system/sift.service.d \
  && printf '[Service]\nEnvironment=SIFT_LISTEN_HOST=%s\n' '$LISTEN' | sudo tee $DROPIN >/dev/null"
  PROXY_RELOAD="true"
fi
remote "sudo systemd-analyze verify $UNITS \
  && sudo install -m 0644 -t /etc/systemd/system $UNITS \
  && $PROXY_SETUP \
  && sudo systemctl daemon-reload"
if [ "$PREPARE" = 1 ]; then
  step "Check the bundled Claude CLI as the sift user (no sign-in, no quota)"
  remote "CLI=\$(sudo find /opt/sift/venv -path '*claude_agent_sdk/_bundled/claude' -type f | head -1) \
    && test -n \"\$CLI\" && sudo -u sift env HOME=/var/lib/sift \"\$CLI\" --version"
  echo
  echo "Prepared. Nothing was started. Next: put the secrets in /etc/sift/sift.env, then make deploy"
  exit 0
fi
remote "sudo systemctl enable sift >/dev/null 2>&1 \
  && sudo systemctl enable --now sift-sync.timer sift-backup.timer sift-embed.socket >/dev/null 2>&1 \
  && sudo systemctl try-restart sift-embed.service \
  && $PROXY_RELOAD \
  && sudo systemctl restart sift"

step "Wait for the service"
for _ in $(seq 1 30); do
  if remote "curl -fsS --max-time 2 http://$LISTEN:8484/healthz >/dev/null 2>&1"; then
    echo "local health check: ok"
    break
  fi
  sleep 1
done
if ! remote "curl -fsS --max-time 2 http://$LISTEN:8484/healthz >/dev/null 2>&1"; then
  echo "The service did not become healthy. Recent log lines:"
  remote "sudo journalctl -u sift -n 40 --no-pager -o cat"
  exit 1
fi
if [ "$PROXY" = k3s ]; then
  step "Route $SIFT_DOMAIN through k3s Traefik (namespace sift)"
  sed -e "s/__SIFT_DOMAIN__/$SIFT_DOMAIN/g" -e "s/__SIFT_NODE_IP__/$SIFT_NODE_IP/g" infra/k3s/sift.yaml \
    | remote "sudo k3s kubectl apply -f -"
  sleep 3 # Traefik picks up the route within a second or two
fi
CODE=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 15 "https://$SIFT_DOMAIN/healthz" || true)
if [ "$CODE" = 200 ]; then
  echo "public health check: ok (https://$SIFT_DOMAIN/healthz)"
elif [ "$PROXY" = k3s ]; then
  echo "public health check: HTTP $CODE from https://$SIFT_DOMAIN/healthz"
  echo "  404: Cloudflare may reach the server over plain HTTP (SSL mode \"Flexible\"); the"
  echo "       route only accepts HTTPS. Set the zone (or a rule for this host) to \"Full\"."
  echo "  502: Traefik can't reach $LISTEN:8484 (check: sudo k3s kubectl -n sift get endpointslices)"
  exit 1
else
  echo "public health check failed (HTTP $CODE): check DNS, the security group (80/443) and: make logs-caddy"
  exit 1
fi
remote "systemctl list-timers sift-sync.timer sift-backup.timer --no-pager" || true
echo
echo "Deployed $REVISION. Next: make smoke"
echo "Mail: add the OAuth client ids with: ssh -t $HOST sudoedit /etc/sift/sync.env"
echo "      then: make connect-gmail (or connect-outlook, connect-icloud)"
