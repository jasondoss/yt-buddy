#!/usr/bin/env bash
# YT Buddy in a brand-new LXC: run this ON THE PROXMOX HOST (as root). It makes a small Debian container, installs
# YT Buddy from GitHub inside it and starts it as a service that comes back after reboots.
#   curl -fsSL https://raw.githubusercontent.com/jasondoss/yt-buddy/main/deploy/proxmox-install.sh -o proxmox-install.sh
#   bash proxmox-install.sh
#   CTID=130 IP=192.168.1.60/24 GW=192.168.1.1 bash proxmox-install.sh   # or set any of the settings below up front
# Already have a container? Use deploy/install.sh inside it instead.
set -euo pipefail

CTID="${CTID:-}"                     # container id; blank = the next free one
CT_HOSTNAME="${CT_HOSTNAME:-yt-buddy}"
STORAGE="${STORAGE:-local-lvm}"
TPL_STORAGE="${TPL_STORAGE:-local}"
BRIDGE="${BRIDGE:-vmbr0}"
IP="${IP:-dhcp}"                     # dhcp, or 192.168.1.60/24 (then set GW too)
GW="${GW:-}"
VLAN="${VLAN:-}"
DISK="${DISK:-4}"                    # GB
MEMORY="${MEMORY:-512}"              # MB (YT Buddy uses ~80 MB)
CORES="${CORES:-1}"
YTBUDDY_PORT="${YTBUDDY_PORT:-8090}"
REPO="${REPO:-jasondoss/yt-buddy}"
BRANCH="${BRANCH:-main}"

say() { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
die() { printf '\033[1;31mxx\033[0m %s\n' "$*" >&2; exit 1; }
command -v pct >/dev/null || die "Run this on the Proxmox host (pct not found)."
[ "$(id -u)" = 0 ] || die "Run as root."

[ -n "$CTID" ] || CTID="$(pvesh get /cluster/nextid)"
pct status "$CTID" >/dev/null 2>&1 && die "Container $CTID already exists. Pick another: CTID=<id> bash $0"

PVE_MAJOR="$(pveversion | sed -E 's|^pve-manager/([0-9]+).*|\1|')"
DEB="${DEB:-$([ "${PVE_MAJOR:-8}" -ge 9 ] && echo 13 || echo 12)}"
say "Finding a Debian ${DEB} template"
pveam update >/dev/null
ARCH="$(dpkg --print-architecture)"
TPL="$(pveam available --section system | awk '{print $2}' | grep -E "^debian-${DEB}-standard_.*_${ARCH}\.tar" | sort -V | tail -1)"
[ -n "$TPL" ] || die "No Debian template found (pveam available --section system)."
pveam list "$TPL_STORAGE" | grep -q "$TPL" || { say "Downloading $TPL"; pveam download "$TPL_STORAGE" "$TPL"; }

NET="name=eth0,bridge=${BRIDGE},ip=${IP}"
[ "$IP" != dhcp ] && [ -n "$GW" ] && NET="${NET},gw=${GW}"
[ -n "$VLAN" ] && NET="${NET},tag=${VLAN}"
say "Creating container $CTID ($CT_HOSTNAME)"
pct create "$CTID" "${TPL_STORAGE}:vztmpl/${TPL}" \
  --hostname "$CT_HOSTNAME" --cores "$CORES" --memory "$MEMORY" --swap 256 \
  --rootfs "${STORAGE}:${DISK}" --net0 "$NET" \
  --unprivileged 1 --features nesting=1 --onboot 1 --start 1 \
  --description "YT Buddy · http://<ip>:${YTBUDDY_PORT} · update: ⚙ → Updates, or pct exec ${CTID} -- /usr/local/bin/yt-buddy-update"

say "Waiting for its network"
for _ in $(seq 1 60); do pct exec "$CTID" -- getent hosts github.com >/dev/null 2>&1 && break; sleep 2; done
pct exec "$CTID" -- getent hosts github.com >/dev/null 2>&1 || die "Container $CTID has no internet (check the bridge/IP)."

say "Installing YT Buddy inside it"
pct exec "$CTID" -- bash -c "apt-get update -qq && apt-get install -y -qq curl ca-certificates >/dev/null"
pct exec "$CTID" -- env REPO="$REPO" BRANCH="$BRANCH" YTBUDDY_PORT="$YTBUDDY_PORT" bash -c \
  "curl -fsSL https://raw.githubusercontent.com/${REPO}/${BRANCH}/deploy/install.sh | bash"
