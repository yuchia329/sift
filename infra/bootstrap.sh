#!/usr/bin/env bash
# One-time server setup. Idempotent: safe to run again. Runs as root on the server:
#   make bootstrap   (copies this file over and runs it with sudo)
# Needs: SIFT_DOMAIN, UV_VERSION in the environment, and with SIFT_PROXY=caddy (the default)
# also SIFT_ACME_EMAIL and CADDY_VERSION. With SIFT_PROXY=k3s, Caddy is not installed: the
# server's k3s Traefik already owns ports 80/443 and deploy.sh routes the hostname to SIFT.
# Installs no secrets: you write /etc/sift/sift.env yourself afterwards.
set -euo pipefail

PROXY=${SIFT_PROXY:-caddy}
case "$PROXY" in caddy | k3s) ;; *) echo "SIFT_PROXY must be caddy or k3s"; exit 1 ;; esac
: "${SIFT_DOMAIN:?set SIFT_DOMAIN}"
: "${UV_VERSION:?set UV_VERSION}"
if [ "$PROXY" = caddy ]; then
  : "${SIFT_ACME_EMAIL:?set SIFT_ACME_EMAIL}"
  : "${CADDY_VERSION:?set CADDY_VERSION}"
fi
[ "$(id -u)" -eq 0 ] || { echo "run as root"; exit 1; }

log() { printf '\n== %s\n' "$*"; }

. /etc/os-release
ARCH=$(uname -m)
case "$ARCH" in
  x86_64) UV_TARGET=x86_64-unknown-linux-gnu; CADDY_ARCH=amd64 ;;
  aarch64) UV_TARGET=aarch64-unknown-linux-gnu; CADDY_ARCH=arm64 ;;
  *) echo "unsupported architecture: $ARCH"; exit 1 ;;
esac
NOLOGIN=$(command -v nologin || echo /usr/sbin/nologin)
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

log "Packages"
case "$ID" in
  ubuntu)
    export DEBIAN_FRONTEND=noninteractive
    # List services with outdated libraries instead of restarting them (ssh, networkd...):
    # the server may run other things.
    export NEEDRESTART_MODE=l
    apt-get update -q
    apt-get install -y -q rsync curl sqlite3 ca-certificates tar
    if [ "$PROXY" = caddy ]; then # for Caddy's apt repository
      apt-get install -y -q gnupg debian-keyring debian-archive-keyring apt-transport-https
    fi
    ;;
  amzn)
    dnf install -y -q rsync sqlite tar gzip shadow-utils
    ;;
  *) echo "unsupported OS: $ID"; exit 1 ;;
esac

if [ "$PROXY" = caddy ]; then
log "Caddy"
if ! command -v caddy >/dev/null; then
  if [ "$ID" = ubuntu ]; then
    # Official Caddy apt repository (https://caddyserver.com/docs/install)
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
      | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
      > /etc/apt/sources.list.d/caddy-stable.list
    chmod o+r /usr/share/keyrings/caddy-stable-archive-keyring.gpg \
      /etc/apt/sources.list.d/caddy-stable.list
    apt-get update -q
    apt-get install -y -q caddy
  else
    # Amazon Linux 2023: pinned release tarball, checked against the published SHA-512 list.
    base="https://github.com/caddyserver/caddy/releases/download/v${CADDY_VERSION}"
    tarball="caddy_${CADDY_VERSION}_linux_${CADDY_ARCH}.tar.gz"
    curl -fsSL -o "$WORK/$tarball" "$base/$tarball"
    curl -fsSL -o "$WORK/checksums.txt" "$base/caddy_${CADDY_VERSION}_checksums.txt"
    (cd "$WORK" && grep " $tarball\$" checksums.txt | sha512sum -c -)
    tar -xzf "$WORK/$tarball" -C "$WORK" caddy
    install -m 0755 "$WORK/caddy" /usr/bin/caddy
    getent group caddy >/dev/null || groupadd --system caddy
    id caddy >/dev/null 2>&1 || useradd --system --gid caddy --create-home \
      --home-dir /var/lib/caddy --shell "$NOLOGIN" --comment "Caddy web server" caddy
    mkdir -p /etc/caddy
    [ -f /etc/caddy/Caddyfile ] || printf ':80 {\n\trespond 404\n}\n' > /etc/caddy/Caddyfile
    # Unit file adapted from github.com/caddyserver/dist (init/caddy.service).
    cat > /etc/systemd/system/caddy.service <<'UNIT'
[Unit]
Description=Caddy
Documentation=https://caddyserver.com/docs/
After=network.target network-online.target
Requires=network-online.target

[Service]
Type=notify
User=caddy
Group=caddy
ExecStart=/usr/bin/caddy run --environ --config /etc/caddy/Caddyfile
ExecReload=/usr/bin/caddy reload --config /etc/caddy/Caddyfile --force
TimeoutStopSec=5s
LimitNOFILE=1048576
PrivateTmp=true
ProtectSystem=full
AmbientCapabilities=CAP_NET_ADMIN CAP_NET_BIND_SERVICE

[Install]
WantedBy=multi-user.target
UNIT
  fi
fi
caddy version

log "Caddy settings for SIFT (domain and ACME email)"
mkdir -p /etc/systemd/system/caddy.service.d
cat > /etc/systemd/system/caddy.service.d/sift.conf <<CONF
[Service]
Environment=SIFT_DOMAIN=${SIFT_DOMAIN}
Environment=SIFT_ACME_EMAIL=${SIFT_ACME_EMAIL}
CONF
else
  log "Caddy: skipped (SIFT_PROXY=k3s; k3s Traefik serves HTTPS)"
fi

log "uv ${UV_VERSION}"
if [ "$(uv --version 2>/dev/null | awk '{print $2}')" != "$UV_VERSION" ]; then
  base="https://github.com/astral-sh/uv/releases/download/${UV_VERSION}"
  tarball="uv-${UV_TARGET}.tar.gz"
  curl -fsSL -o "$WORK/$tarball" "$base/$tarball"
  curl -fsSL -o "$WORK/$tarball.sha256" "$base/$tarball.sha256"
  (cd "$WORK" && sha256sum -c "$tarball.sha256")
  tar -xzf "$WORK/$tarball" -C "$WORK"
  install -m 0755 "$WORK/uv-${UV_TARGET}/uv" /usr/local/bin/uv
fi
/usr/local/bin/uv --version

log "User and directories"
# sift runs the web service and Claude; sift-sync runs the mail sync and holds the mailbox
# sign-ins. They share only the mail index, through the sift-mail group.
getent group sift >/dev/null || groupadd --system sift
id sift >/dev/null 2>&1 || useradd --system --gid sift --home-dir /var/lib/sift \
  --no-create-home --shell "$NOLOGIN" --comment "SIFT agent" sift
getent group sift-sync >/dev/null || groupadd --system sift-sync
id sift-sync >/dev/null 2>&1 || useradd --system --gid sift-sync --home-dir /var/lib/sift-sync \
  --no-create-home --shell "$NOLOGIN" --comment "SIFT mail sync" sift-sync
getent group sift-mail >/dev/null || groupadd --system sift-mail
usermod -a -G sift-mail sift
usermod -a -G sift-mail sift-sync
install -d -m 0755 -o root -g root /opt/sift /opt/sift/app /opt/sift/python /opt/sift/infra
install -d -m 0700 -o root -g root /etc/sift
install -d -m 0700 -o sift -g sift /var/lib/sift /var/lib/sift/claude /var/lib/sift/workspace
install -d -m 0700 -o sift-sync -g sift-sync /var/lib/sift-sync /var/lib/sift-sync/sync
# setgid: files made here belong to the sift-mail group. index.db is 0660, and SQLite gives
# its -wal and -shm files the same mode, so the web service can read the index.
install -d -m 2770 -o sift-sync -g sift-mail /var/lib/sift-mail
[ -e /var/lib/sift-mail/index.db ] \
  || install -m 0660 -o sift-sync -g sift-mail /dev/null /var/lib/sift-mail/index.db
if [ ! -f /etc/sift/sift.env ]; then
  install -m 0600 -o root -g root /dev/null /etc/sift/sift.env
  cat > /etc/sift/sift.env <<'ENV'
# Fill in, then: sudo systemctl restart sift. See infra/sift.env.example in the repo.
SIFT_API_TOKEN=
CLAUDE_CODE_OAUTH_TOKEN=
SIFT_MAX_CONCURRENT_TURNS=2
ENV
fi
chmod 0600 /etc/sift/sift.env
chown root:root /etc/sift/sift.env

log "Swap"
MEM_MB=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
SWAP_MB=$(awk '/SwapTotal/ {print int($2/1024)}' /proc/meminfo)
if [ "$MEM_MB" -lt 4000 ] && [ "$SWAP_MB" -lt 1000 ] && [ ! -f /swapfile ]; then
  # dd, not fallocate: swap files must not be sparse (matters on XFS).
  dd if=/dev/zero of=/swapfile bs=1M count=2048 status=none
  chmod 0600 /swapfile
  mkswap /swapfile >/dev/null
  swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
  echo "added a 2 GiB swap file"
else
  echo "swap unchanged (${SWAP_MB} MiB)"
fi

log "systemd"
systemctl daemon-reload
if [ "$PROXY" = caddy ]; then systemctl enable --now caddy; fi

cat <<NEXT

Bootstrap done. Next:
  1. Put the secrets in place (they never leave your Mac except over SSH):
       ssh -t <host> sudoedit /etc/sift/sift.env
  2. From the repo on your Mac: make deploy
NEXT
