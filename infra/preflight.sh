#!/usr/bin/env bash
# Read-only checks on the server. Changes nothing; needs no sudo.
#   make preflight      (runs: ssh <host> 'bash -s' < infra/preflight.sh)
set -uo pipefail
# SIFT_PROXY (from deploy.env through make): caddy (default) or k3s.
PROXY=${SIFT_PROXY:-caddy}

ok() { printf '  ok    %s\n' "$*"; }
warn() { printf '  WARN  %s\n' "$*"; }
bad() { printf '  STOP  %s\n' "$*"; STOP=1; }
STOP=0

echo "== System"
if [ -r /etc/os-release ]; then
  . /etc/os-release
  case "${ID:-}:${VERSION_ID:-}" in
    ubuntu:22.04 | ubuntu:24.04 | amzn:2023) ok "OS: ${PRETTY_NAME}" ;;
    *) bad "OS: ${PRETTY_NAME:-unknown} (supported: Ubuntu 22.04/24.04, Amazon Linux 2023)" ;;
  esac
else
  bad "no /etc/os-release"
fi
ARCH=$(uname -m)
case "$ARCH" in
  x86_64 | aarch64) ok "architecture: $ARCH" ;;
  *) bad "architecture: $ARCH (need x86_64 or aarch64)" ;;
esac
GLIBC=$(ldd --version 2>/dev/null | head -1 | grep -oE '[0-9]+\.[0-9]+$' || true)
[ -n "$GLIBC" ] && ok "glibc $GLIBC" || warn "could not read the glibc version"
command -v systemctl >/dev/null && ok "systemd $(systemctl --version | head -1 | awk '{print $2}')" \
  || bad "systemd not found"
if command -v getenforce >/dev/null; then
  MODE=$(getenforce)
  [ "$MODE" = "Enforcing" ] && warn "SELinux is Enforcing (may need policy for /opt/sift)" \
    || ok "SELinux: $MODE"
fi
if command -v timedatectl >/dev/null; then
  SYNCED=$(timedatectl show -p NTPSynchronized --value 2>/dev/null || echo unknown)
  [ "$SYNCED" = "yes" ] && ok "clock is NTP-synchronized" || warn "NTP sync: $SYNCED"
fi

echo "== Memory and disk"
MEM_MB=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
SWAP_MB=$(awk '/SwapTotal/ {print int($2/1024)}' /proc/meminfo)
ok "RAM ${MEM_MB} MiB, swap ${SWAP_MB} MiB"
if [ "$MEM_MB" -le 2200 ]; then
  TURNS=1
elif [ "$MEM_MB" -lt 7500 ]; then
  TURNS=2
else
  TURNS=3
fi
echo "        suggested SIFT_MAX_CONCURRENT_TURNS=$TURNS"
if [ "$MEM_MB" -lt 4000 ] && [ "$SWAP_MB" -lt 1000 ]; then
  warn "under 4 GiB RAM and no swap: bootstrap will add a 2 GiB swap file"
fi
for dir in / /var /opt; do
  AVAIL_MB=$(df -Pm "$dir" | awk 'NR==2 {print $4}')
  [ "$AVAIL_MB" -ge 3000 ] && ok "free on $dir: ${AVAIL_MB} MiB" \
    || warn "free on $dir: ${AVAIL_MB} MiB (want 3 GiB+)"
done

# Does anything answer a TCP connection on this port, on loopback or the main address?
answers() {
  local addr
  for addr in 127.0.0.1 $(hostname -I 2>/dev/null | awk '{print $1}'); do
    timeout 3 bash -c "exec 3<>/dev/tcp/$addr/$1" 2>/dev/null && return 0
  done
  return 1
}

echo "== Network"
if command -v ss >/dev/null; then
  for port in 80 443 8484; do
    if ss -Hltn "sport = :$port" | grep -q .; then
      if [ "$port" = 8484 ]; then
        warn "port 8484 already in use (a previous SIFT install?)"
      elif [ "$PROXY" = k3s ]; then
        bad "port $port has a listening process, but SIFT_PROXY=k3s expects k3s Traefik to forward it"
      elif systemctl is-active --quiet caddy 2>/dev/null; then
        warn "port $port is used by Caddy (fine if it is ours from an earlier bootstrap)"
      else
        bad "port $port is in use by another program; plan to go through the existing proxy"
      fi
    elif [ "$port" != 8484 ] && answers "$port"; then
      # Docker and Kubernetes (k3s, Traefik) forward ports with firewall rules, so no
      # process shows as listening, yet the port is taken.
      if [ "$PROXY" = k3s ]; then
        ok "port $port is forwarded by k3s (SIFT_PROXY=k3s: SIFT goes behind its Traefik)"
      else
        bad "port $port answers but no process listens on it: Docker or Kubernetes forwards it to a container. If it is k3s Traefik, set SIFT_PROXY=k3s in infra/deploy.env"
      fi
    elif [ "$PROXY" = k3s ] && [ "$port" != 8484 ]; then
      bad "port $port is free, but SIFT_PROXY=k3s expects k3s Traefik on it"
    else
      ok "port $port is free"
    fi
  done
else
  warn "ss not found; cannot check ports"
fi
for name in nginx apache2 httpd traefik; do
  command -v "$name" >/dev/null && warn "$name is installed"
done
for unit in k3s k3s-agent docker cloudflared; do
  systemctl is-active --quiet "$unit" 2>/dev/null && warn "$unit is running"
done
if [ "$PROXY" = k3s ]; then
  if sudo -n k3s kubectl -n kube-system get deploy traefik >/dev/null 2>&1; then
    ok "k3s Traefik found; node address: $(sudo -n k3s kubectl get nodes \
      -o jsonpath='{.items[0].status.addresses[?(@.type=="InternalIP")].address}' 2>/dev/null)"
  else
    bad "SIFT_PROXY=k3s but no Traefik in k3s (or no passwordless sudo to ask k3s)"
  fi
fi

echo "== Credentials that would override the subscription token (names only)"
FOUND=$(env | cut -d= -f1 | grep -E '^(ANTHROPIC_|CLAUDE_CODE_USE_)' || true)
[ -z "$FOUND" ] && ok "none in this SSH session's environment" || bad "set in your shell: $FOUND"
for file in /etc/environment /etc/profile /etc/profile.d/*.sh; do
  [ -r "$file" ] || continue
  if grep -qE '^[^#]*(ANTHROPIC_|CLAUDE_CODE_USE_)' "$file"; then
    bad "$file mentions ANTHROPIC_/CLAUDE_CODE_USE_ variables"
  fi
done
for file in /etc/claude-code/managed-settings.json; do
  [ -e "$file" ] && warn "$file exists (managed settings can inject credentials)"
done

echo "== Tools"
for tool in rsync curl tar sudo; do
  command -v "$tool" >/dev/null && ok "$tool" || warn "$tool missing (bootstrap installs rsync/curl)"
done
if sudo -n true 2>/dev/null; then ok "passwordless sudo"; else warn "sudo will ask for a password"; fi
command -v caddy >/dev/null && ok "caddy already installed: $(caddy version 2>/dev/null | awk '{print $1}')"
command -v uv >/dev/null && ok "uv already installed: $(uv --version 2>/dev/null)"
id sift >/dev/null 2>&1 && ok "user sift exists (earlier bootstrap)"

echo
if [ "$STOP" -ne 0 ]; then
  echo "Preflight found blockers (STOP lines above)."
  exit 1
fi
echo "Preflight passed."
