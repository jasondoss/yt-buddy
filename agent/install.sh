#!/usr/bin/env bash
# YT Buddy agent installer, for a Linux media center (Ubuntu/Debian with an X11 desktop such as Xfce).
# On that box, as your normal desktop user (not root; it asks for sudo once to install a few packages):
#   curl -fsSL https://raw.githubusercontent.com/jasondoss/yt-buddy/main/agent/install.sh | bash
# Safe to run again: it keeps your config.json (key, movie folders, screens) and progress.
# Optional: YTB_MOVIES=/path/to/movies (skips the question), YTB_REPO, YTB_BRANCH.
set -euo pipefail
REPO="${YTB_REPO:-jasondoss/yt-buddy}"
BRANCH="${YTB_BRANCH:-main}"
DIR="${XDG_DATA_HOME:-$HOME/.local/share}/ytbuddy-agent"
PORT=8095

say() { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
ok()  { printf '\033[1;32m%s\033[0m\n' "$*"; }
dim() { printf '\033[2m%s\033[0m\n' "$*"; }
[ "$(id -u)" != 0 ] || { echo "Run this as the user who's logged in on the TV, not root (no sudo in front)."; exit 1; }
mkdir -p "$DIR"

# --- packages: Python, window tools, the sound mixer's command line, VLC
need=()
command -v python3 >/dev/null || need+=(python3)
python3 -c 'import ensurepip, venv' 2>/dev/null || need+=(python3-venv)
command -v wmctrl  >/dev/null || need+=(wmctrl)
command -v xdotool >/dev/null || need+=(xdotool)
command -v xprop   >/dev/null || need+=(x11-utils)
command -v pactl   >/dev/null || need+=(pulseaudio-utils)
command -v vlc     >/dev/null || [ -x /snap/bin/vlc ] || need+=(vlc)
command -v curl    >/dev/null || need+=(curl)
if [ ${#need[@]} -gt 0 ]; then
  say "Installing ${need[*]} (sudo will ask for your password)"
  sudo apt-get update -qq
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${need[@]}" >/dev/null
fi

# --- the agent itself (from this folder if you're running a checkout, otherwise from GitHub)
say "Getting the agent"
here="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || true)"
for f in mc_agent.py requirements.txt; do
  if [ -n "$here" ] && [ -f "$here/$f" ] && [ "$here" != "$DIR" ]; then cp "$here/$f" "$DIR/$f"
  else curl -fsSL "https://raw.githubusercontent.com/$REPO/$BRANCH/agent/$f" -o "$DIR/$f.new" && mv "$DIR/$f.new" "$DIR/$f"
  fi
done

# --- run.sh keeps it going inside your desktop session (restarts it after a crash or an update from YT Buddy)
cat > "$DIR/run.sh" <<'RUN'
#!/usr/bin/env bash
# Started by ~/.config/autostart/ytbuddy-agent.desktop when you log in. Only one copy runs at a time.
DIR="$(cd "$(dirname "$0")" && pwd)"
exec 9>"$DIR/.run.lock"
flock -n 9 || exit 0
export DISPLAY="${DISPLAY:-:0}" YTB_AGENT_SUPERVISED=1
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
[ -z "${XAUTHORITY:-}" ] && [ -f "$HOME/.Xauthority" ] && export XAUTHORITY="$HOME/.Xauthority"
# the same video settings your desktop gets (e.g. LIBVA_DRIVER_NAME), so Chrome and VLC we start use the GPU
for f in "$HOME"/.config/environment.d/*.conf; do [ -f "$f" ] && { set -a; . "$f"; set +a; }; done
cd "$DIR"
while true; do
  "$DIR/venv/bin/python" "$DIR/mc_agent.py" 9>&- >/dev/null 2>&1
  sleep 2
done
RUN
chmod +x "$DIR/run.sh"

# --- stop a running copy before we touch its packages
pkill -f "$DIR/run.sh" 2>/dev/null || true
pkill -f "$DIR/mc_agent.py" 2>/dev/null || true
sleep 0.5

say "Installing Python packages"
[ -x "$DIR/venv/bin/python" ] || python3 -m venv "$DIR/venv"
"$DIR/venv/bin/python" -m pip install -q --disable-pip-version-check -r "$DIR/requirements.txt"

# --- first-time settings
cfg="$DIR/config.json"
if [ ! -f "$cfg" ]; then
  movies="${YTB_MOVIES:-}"
  if [ -z "$movies" ]; then
    printf 'Where are your movies? (you can add more folders later in config.json) [%s]: ' "$HOME/Movies"
    read -r movies </dev/tty || true
  fi
  movies="${movies:-$HOME/Movies}"
  movies="${movies/#\~/$HOME}"
  "$DIR/venv/bin/python" -c 'import json,sys; json.dump({"movie_folders": [sys.argv[1]]}, open(sys.argv[2], "w"), indent=2)' "$movies" "$cfg"
  [ -d "$movies" ] || dim "    (Heads up: $movies doesn't exist yet. Movies will show up once it does.)"
fi
key="$(cd "$DIR" && "$DIR/venv/bin/python" mc_agent.py --show-key 2>/dev/null | tail -1)"

# --- start when you log in (it has to run in your desktop session to see your windows)
say "Making it start when you log in"
mkdir -p "$HOME/.config/autostart"
cat > "$HOME/.config/autostart/ytbuddy-agent.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=YT Buddy agent
Comment=Lets YT Buddy switch screens and play movies
Exec=$DIR/run.sh
X-GNOME-Autostart-enabled=true
NoDisplay=true
EOF

say "Starting it"
setsid -f "$DIR/run.sh" >/dev/null 2>&1 </dev/null
st=""
for _ in $(seq 1 20); do
  sleep 0.5
  st="$(curl -fsS -H "X-Agent-Key: $key" "http://127.0.0.1:$PORT/status" 2>/dev/null || true)"
  [ -n "$st" ] && break
done
if [ -n "$st" ]; then
  sees="$(printf '%s' "$st" | "$DIR/venv/bin/python" -c 'import json,sys; s=json.load(sys.stdin); print("v%s, sees: %s" % (s["version"], ", ".join(x["label"] for x in s["screens"] if x["running"]) or "nothing open yet"))')"
  ok "    Running ($sees)"
else
  printf '\033[1;33m    It didn'"'"'t answer yet. Check %s/agent.log\033[0m\n' "$DIR"
fi

if command -v ufw >/dev/null && sudo -n ufw status 2>/dev/null | grep -q "Status: active"; then
  dim "    ufw is on: let YT Buddy in with  sudo ufw allow from <YT Buddy's IP> to any port $PORT proto tcp"
fi

ip="$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -1 || true)"
[ -n "$ip" ] || ip="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
[ -n "$ip" ] || ip="<this box's IP>"
cat <<EOF

        .-----------------.
        |  🍿  YT Buddy    |   $(hostname) is ready for movie night
        |    agent: on     |
        '-----------------'
          /           \\

EOF
ok "  All set! In YT Buddy: Settings (gear) -> Media center, then enter:"
echo "    Address:  http://$ip:$PORT"
echo "    Key:      $key"
echo
echo "  Settings: $cfg   (movie folders, which window is which screen)"
echo "  Log:      $DIR/agent.log"
