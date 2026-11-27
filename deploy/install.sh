#!/usr/bin/env bash
# Install YT Buddy inside an existing Debian/Ubuntu container or box (as root). One line from the Proxmox host:
#   pct exec <ctid> -- bash -c "apt-get update -qq && apt-get install -y -qq curl && curl -fsSL https://raw.githubusercontent.com/jasondoss/yt-buddy/main/deploy/install.sh | bash"
# Or inside the container:  curl -fsSL https://raw.githubusercontent.com/jasondoss/yt-buddy/main/deploy/install.sh | bash
#
# Safe to run again. If the older tarball version ("ytremote" in /opt/ytremote) is there, it moves its pairing,
# saved channels and history over and turns the old service off.
# Optional settings (environment variables): YTBUDDY_PORT (default 8090), YTBUDDY_NAME (what the TV shows), BRANCH.
set -euo pipefail
REPO="${REPO:-jasondoss/yt-buddy}"
BRANCH="${BRANCH:-main}"
SRC=/opt/yt-buddy-src
APP=/opt/yt-buddy
OLD=/opt/ytremote

say() { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
[ "$(id -u)" = 0 ] || { echo "Run as root."; exit 1; }
export DEBIAN_FRONTEND=noninteractive

say "Installing git and Python"
apt-get update -qq
apt-get install -y -qq git curl ca-certificates python3 python3-venv >/dev/null

say "Getting YT Buddy from GitHub"
if [ -d "$SRC/.git" ]; then
  git -C "$SRC" fetch -q origin "$BRANCH"
  git -C "$SRC" checkout -q "$BRANCH"
  git -C "$SRC" merge -q --ff-only "origin/$BRANCH"
else
  git clone -q --branch "$BRANCH" "https://github.com/${REPO}.git" "$SRC"
fi

useradd --system --home "$APP" --shell /usr/sbin/nologin ytbuddy 2>/dev/null || true
mkdir -p "$APP/data"

# Settings that survive updates (the service reads this file)
if [ ! -f "$APP/env" ]; then
  port="${YTBUDDY_PORT:-}"
  [ -z "$port" ] && [ -f /etc/systemd/system/ytremote.service ] && \
    port="$(sed -n 's/.*--port \([0-9]*\).*/\1/p' /etc/systemd/system/ytremote.service | head -1)"
  {
    echo "YTBUDDY_PORT=${port:-8090}"
    if [ -n "${YTBUDDY_NAME:-}" ]; then echo "YTBUDDY_NAME=\"${YTBUDDY_NAME}\""; fi
  } > "$APP/env"
fi

# Moving over from the tarball version
if [ -d "$OLD" ]; then
  say "Found the older ytremote install: moving its data over"
  systemctl disable --now ytremote 2>/dev/null || true
  if [ -d "$OLD/data" ]; then
    for f in "$OLD"/data/*.json; do
      [ -e "$f" ] || continue
      [ -e "$APP/data/$(basename "$f")" ] || cp -p "$f" "$APP/data/"
    done
  fi
  rm -f /etc/systemd/system/ytremote.service
  systemctl daemon-reload
  mv "$OLD" "${OLD}.old"   # kept just in case; delete it whenever you like
  echo "    Old copy kept at ${OLD}.old"
fi
chown -R ytbuddy:ytbuddy "$APP/data"

say "Installing Python packages and starting it"
install -m 755 "$SRC/deploy/yt-buddy-update" /usr/local/bin/yt-buddy-update
id ytbuddy >/dev/null
# setup-updater installs the service the update script restarts
bash "$SRC/deploy/setup-updater.sh" --from-update
systemctl enable yt-buddy >/dev/null 2>&1
/usr/local/bin/yt-buddy-update
echo check > "$APP/update/request"

port="$(sed -n 's/^YTBUDDY_PORT=//p' "$APP/env" | tr -dc '0-9')"
say "YT Buddy is running: http://$(hostname -I | awk '{print $1}'):${port:-8090}"
cat <<DONE
   Update:    ⚙ → Updates in the app, or:  /usr/local/bin/yt-buddy-update
   Settings:  $APP/env (port, the name the TV shows), then: systemctl restart yt-buddy
   Logs:      journalctl -u yt-buddy -f
   Data:      $APP/data (pairing, saved channels, history)
DONE
