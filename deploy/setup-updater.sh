#!/usr/bin/env bash
# Installs (or refreshes) what lets YT Buddy update itself: yt-buddy-update, yt-buddy-updater, the systemd units that
# run it when the app asks and once a day, and the YT Buddy service. Run once as root inside the container:
#   bash /opt/yt-buddy-src/deploy/setup-updater.sh
# (yt-buddy-update runs it on every update after that, so it stays current.)
set -euo pipefail
D="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# New copies moved into place, not rewritten: bash may still be reading the running ones
for f in yt-buddy-update yt-buddy-updater; do
  install -m 755 "$D/$f" "/usr/local/bin/$f.new" && mv -f "/usr/local/bin/$f.new" "/usr/local/bin/$f"
done
install -d -m 755 -o ytbuddy -g ytbuddy /opt/yt-buddy/update
cp "$D/yt-buddy.service" /etc/systemd/system/yt-buddy.service
cat > /etc/systemd/system/yt-buddy-updater.service <<'UNIT'
[Unit]
Description=YT Buddy updater (checks GitHub; updates when the app asks)
After=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/yt-buddy-updater
TimeoutStartSec=15min
UNIT
cat > /etc/systemd/system/yt-buddy-updater.path <<'UNIT'
[Unit]
Description=YT Buddy asks for an update check or an update

[Path]
PathExists=/opt/yt-buddy/update/request
Unit=yt-buddy-updater.service

[Install]
WantedBy=multi-user.target
UNIT
cat > /etc/systemd/system/yt-buddy-updater.timer <<'UNIT'
[Unit]
Description=Check for a newer YT Buddy once a day

[Timer]
OnBootSec=10min
OnUnitActiveSec=1d
RandomizedDelaySec=1h

[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable --now yt-buddy-updater.path yt-buddy-updater.timer >/dev/null 2>&1
if [ "${1-}" != --from-update ]; then
  systemctl try-restart yt-buddy
  echo check > /opt/yt-buddy/update/request   # a first check, so the card has something to show
  echo "==> In-app updates are on: ⚙ → Updates in YT Buddy"
fi
