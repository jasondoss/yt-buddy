#!/usr/bin/env bash
# YT Buddy: let the media center be put to sleep and woken up again. Run once ON the media center (Linux), with sudo:
#   curl -fsSL https://raw.githubusercontent.com/jasondoss/yt-buddy/main/agent/enable-sleep.sh | sudo bash
# What it does (safe to run again; `... | sudo bash -s -- --undo` takes it all back out):
#   1. lets your user suspend this machine without a password, and nothing else (a polkit rule)
#   2. turns on Wake-on-LAN for the wired network card, at every boot and right before every sleep (a small service)
set -euo pipefail
RULE=/etc/polkit-1/rules.d/49-ytbuddy-sleep.rules
UNIT=/etc/systemd/system/ytbuddy-wake.service
TOOL=/usr/local/sbin/ytbuddy-wake-on

say()  { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
ok()   { printf '\033[1;32m    ✓ %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m    ! %s\033[0m\n' "$*"; }
[ "$(id -u)" = 0 ] || { echo "This one needs sudo in front of bash: ... | sudo bash"; exit 1; }

if [ "${1:-}" = "--undo" ]; then
  systemctl disable ytbuddy-wake.service >/dev/null 2>&1 || true
  rm -f "$RULE" "$UNIT" "$TOOL"
  systemctl daemon-reload
  ok "Gone. Sleep and wake are back to how they were (Wake-on-LAN itself resets at the next boot)."
  exit 0
fi

# The person at the TV: whoever ran sudo, or YTB_USER
who="${YTB_USER:-${SUDO_USER:-}}"
if [ -z "$who" ] || [ "$who" = root ] || ! id "$who" >/dev/null 2>&1; then
  echo "Run it with sudo as the user who's logged in on the TV (or set YTB_USER=<that user>)."; exit 1
fi
case "$who" in *[!A-Za-z0-9._-]*) echo "Unexpected user name: $who"; exit 1;; esac

# --- 1. sleep without a password
say "Letting $who put $(hostname) to sleep"
mkdir -p "$(dirname "$RULE")"
cat > "$RULE" <<RULES
// YT Buddy: $who may suspend this machine without a password. Nothing else changes.
polkit.addRule(function(action, subject) {
  if (subject.user == "$who" &&
      (action.id == "org.freedesktop.login1.suspend" ||
       action.id == "org.freedesktop.login1.suspend-multiple-sessions")) {
    return polkit.Result.YES;
  }
});
RULES
chmod 644 "$RULE"
systemctl try-restart polkit.service >/dev/null 2>&1 || true
if grep -qw mem /sys/power/state 2>/dev/null; then ok "This machine can suspend ($(cat /sys/power/mem_sleep 2>/dev/null || echo mem))"
else warn "The kernel doesn't offer suspend here, so the Sleep button won't work"; fi

# --- 2. listen for the wake-up packet
say "Turning on Wake-on-LAN"
command -v ethtool >/dev/null || { apt-get update -qq; DEBIAN_FRONTEND=noninteractive apt-get install -y -qq ethtool >/dev/null; }
cat > "$TOOL" <<'TOOLEOF'
#!/bin/sh
# YT Buddy: every wired card that can listen for a Wake-on-LAN packet should.
for n in /sys/class/net/*; do
  d=$(basename "$n")
  [ -e "$n/device" ] && [ ! -e "$n/wireless" ] || continue
  ethtool "$d" 2>/dev/null | grep -q 'Supports Wake-on:.*g' || continue
  ethtool -s "$d" wol g && echo "$d: listening for wake-up packets"
done
exit 0
TOOLEOF
chmod 755 "$TOOL"
cat > "$UNIT" <<UNITEOF
[Unit]
Description=YT Buddy: listen for Wake-on-LAN (at boot and before every sleep)
After=network.target
Before=sleep.target

[Service]
Type=oneshot
ExecStart=$TOOL

[Install]
WantedBy=multi-user.target sleep.target
UNITEOF
systemctl daemon-reload
systemctl enable ytbuddy-wake.service >/dev/null 2>&1 || warn "Couldn't enable ytbuddy-wake.service"
heard="$("$TOOL")"
if [ -n "$heard" ]; then
  while read -r line; do ok "$line"; done <<<"$heard"
  for n in /sys/class/net/*; do
    d=$(basename "$n"); [ -e "$n/device" ] && [ ! -e "$n/wireless" ] || continue
    printf '      %s  MAC %s\n' "$d" "$(cat "$n/address")"
  done
else
  warn "No wired network card here says it can do Wake-on-LAN. Sleep works, but waking needs the power button"
fi

cat <<'EOT'

          z
        z
      Z        .--------------.
   (-.-)       |  sleep: on   |
   /|_|\       '--------------'

EOT
printf '\033[1;32m  All set.\033[0m Try it from YT Buddy: Player tab, 😴 Sleep. Stay near the power button the first time.\n'
