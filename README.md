# YT Buddy

A phone-friendly web remote for a `youtube.com/tv` tab, such as a media center playing YouTube around the house.
It pairs over YouTube's Lounge API (the protocol behind "Link with TV code"), so the TV page treats it like a phone,
and it's a lot nicer to browse with than the YouTube app.

- **Search** with filters (past hour / 24 hours / 2 days / week / month), sorting (newest, most viewed) and length
- **Channels**: tap any channel name for its latest videos, with **Play all** / **Queue all**
- **Subs**: save channels (☆), sort them into your own groups (Financial, Music…), and get one combined
  "latest uploads" feed you can filter by group
- **No Shorts**, ever: they're filtered out of search, channels and the feed
- **⋮ menu** on every video: save for later, save/unsave its channel, go to channel, copy link, dislike
- **❤️ Favorites** and **🎵 Music**: tap the heart or the note on any video; the header icons open each list (Play all, 🔀 Shuffle, Queue all)
- **Save for later** list (marks videos watched when they play; Play all, Clear watched)
- **Channel pages** with Latest / Popular
- **🤮 Dislike**: purely therapeutic. YouTube never hears about it, but the thumbnail gets splattered.
  Tap again for 💩 (the really bad ones), a third time to clean it up. See the 🤮 Hall of Shame in History
- **History** of everything that plays on the TV, even videos started from the phone app
- **Remote**: play/pause, next/previous, seek, volume, play a pasted link, D-pad for the TV interface
- **🎬 Media center** (optional, with the agent on a Windows or Linux media center): switch the big screen between YouTube, YouTube TV and
  movies with one tap, browse your movie folder (posters, resume, "continue watching", 🎲 surprise me) and run VLC
  from your phone: pause, seek, volume, subtitles, audio track. Starting a movie pauses YouTube for you
- **😴 Sleep & ⏰ wake** (Linux media center): suspend it now or on a timer, and get it up again from your phone
- **Beats "Are you still watching?"** so background music doesn't stop (⚙ → Background play)
- **Updates itself** from GitHub: ⚙ → Updates (it also checks once a day and shows **↑ Update** when there's something new)

No API key: search uses YouTube's own web endpoints, with yt-dlp as a fallback.

## Install

**Into an existing Debian/Ubuntu LXC** (run on the Proxmox host, swap in your container id):

    pct exec 114 -- bash -c "apt-get update -qq && apt-get install -y -qq curl && curl -fsSL https://raw.githubusercontent.com/jasondoss/yt-buddy/main/deploy/install.sh | bash"

If the container has the older tarball version (`/opt/ytremote`), the installer moves its pairing, saved channels
and history over, turns the old service off and keeps the old folder as `/opt/ytremote.old`.

**Into a brand-new LXC** (run on the Proxmox host; makes a small Debian container and installs into it):

    curl -fsSL https://raw.githubusercontent.com/jasondoss/yt-buddy/main/deploy/proxmox-install.sh -o proxmox-install.sh
    bash proxmox-install.sh        # CTID=, IP=, GW=, YTBUDDY_PORT= ... to choose up front

Then open `http://<container-ip>:8090` on your phone.

## Pair (one time)
1. On the media center's youtube.com/tv tab: Settings → **Link with TV code**
2. Type the code into YT Buddy → Connect

The pairing is saved and survives reboots. If the TV tab closes or YouTube drops the session, YT Buddy reconnects by itself (quick retries, then every 30 seconds), retries right away when you open the app or press a button, and brags a little when it gets the TV back. The Reconnect button (⚙) still forces a fresh connection.

## Media center agent (Linux)
On a Linux media center with an X11 desktop (Xfce, LXDE, MATE…; not Wayland), in a terminal or over SSH as the user
who's logged in on the TV (not root; it asks for sudo once to install wmctrl, xdotool, pactl and VLC):

    curl -fsSL https://raw.githubusercontent.com/jasondoss/yt-buddy/main/agent/install.sh | bash

It asks where your movies are, starts with your desktop session (`~/.config/autostart/ytbuddy-agent.desktop`), and
prints an **address** and **key** for ⚙ → **Media center** → Connect.

- YouTube and YouTube TV open as their own Chrome app windows (`--app=…`), so the agent can tell them apart by window
  class: `www.youtube.com__tv` and `tv.youtube.com`. VLC is `vlc`. **Pick window** works the same as on Windows
- YouTube opens by itself when the agent starts (`start_screens` in `config.json`), so YT Buddy always has its TV tab
- youtube.com/tv only stays put for browsers that look like a TV, so the agent opens the YouTube window with a TV user
  agent (`tv_user_agent`) in its own Chrome profile (`chrome-tv` in the agent folder), leaving YouTube TV and the rest
  of Chrome alone. Extensions such as h264ify go in that profile separately
- YouTube TV gets a profile of its own too (`chrome-yttv`, `yttv_chrome_profile`), as plain desktop Chrome, so your
  everyday Chrome's synced extensions stay out of it and its sound can be muted apart from YouTube's
- Switching away from YouTube TV pauses it, and switching back picks it up again (`pause_on_leave`); it uses the desktop's
  media controls (MPRIS, via `gdbus`), so a show you paused yourself stays paused. **🙈 Pause everything** pauses it too
- Lives in `~/.local/share/ytbuddy-agent`: `config.json`, `watched.json`, `agent.log`, and `run.sh`, which keeps it
  running (it restarts the agent after a crash or an **↑ Update agent** from YT Buddy)
- Chrome launch flags (`launch` per screen in `config.json`) can include VAAPI switches for older Intel graphics; edit freely.
  They are off unless `"gpu_video": true` (current Chrome already uses the GPU on old Intel graphics, and the switches
  left YouTube's TV page black on an HD 3000).
  Browser windows open maximized, so you can minimize them and get to the desktop; `"browser_fullscreen": true` in
  `config.json` opens them fullscreen instead (F11 leaves fullscreen)
- Muting hidden screens uses `pactl` (PulseAudio or PipeWire)
- **🔊 Fix sound** (next to Pause everything) puts the TV's sound back on HDMI when the card slips to analog: it runs
  `pactl set-card-profile <card> output:hdmi-stereo` and `pactl set-default-sink <that HDMI output>`. The button turns
  orange when the TV isn't getting sound. Card, profile and output are in `hdmi_audio` in `config.json` (blank = find
  them). Every change of output is logged in `agent.log` as `Sound:` (`HDMI LOST:` when it drops), to catch the culprit

### Sleep and wake (Linux)
**😴 Sleep** (Player tab) pauses everything and suspends the media center, now or in 30 minutes / 1 hour / 2 hours. While
it's out, the screen buttons turn into a night sky with **⏰ Wake up!**. Anything streaming from that machine (Sunshine)
stops with it.

One-time setup, on the media center, as the user who's logged in on the TV:

    curl -fsSL https://raw.githubusercontent.com/jasondoss/yt-buddy/main/agent/enable-sleep.sh | sudo bash

It lets that user suspend without a password (a polkit rule, in case the agent wasn't started from the desktop) and turns
on Wake-on-LAN for the wired card, at boot and before every sleep. `| sudo bash -s -- --undo` removes it.
⚙ → Media center → **Sleep & wake** shows whether each piece is ready.

- Waking uses Wake-on-LAN. YT Buddy learns the media center's MAC address while it's up, then sends the packet every
  2 seconds for a minute and a half
- **On another network (VLAN)?** Routers don't usually pass those packets on. Put a webhook that sends the packet from the
  media center's own network in **Wake-up helper**; YT Buddy POSTs `{"action": "wake", "host": …, "mac": …, "broadcast": …}`
  to it. In Home Assistant that's the Wake on LAN integration plus an automation with a webhook trigger
- After waking, the agent puts the TV's sound back on HDMI if it slipped, and everything stays paused until you say so

## Media center agent (Windows)
A small Python program on the media center PC that YT Buddy talks to. In PowerShell on that PC (no admin needed;
Windows asks once for the firewall rule):

    irm https://raw.githubusercontent.com/jasondoss/yt-buddy/main/agent/install.ps1 | iex

It asks where your movies are, installs Python if needed, starts at logon, and prints an **address** and **key**.
Put those in YT Buddy: ⚙ → **Media center** → Connect. Then ⚙ → Media center → **Pick window** tells it which
window is YouTube, which is YouTube TV, and which is VLC (it guesses Chrome / Edge / VLC to start with).

- Lives in `%LOCALAPPDATA%\YTBuddyAgent`: `config.json` (key, `movie_folders`, screens), `watched.json` (progress), `agent.log`
- Movie folders: Movies tab → 📁, browse to the folder and pick it (more than one is fine). On Linux it looks under `/mnt` (network drives), `/media` and `/run/media/<you>` (USB drives), and follows links you put there; add more places with `browse_roots` in `config.json`. On Windows it can browse every drive.
- Posters: drop `poster.jpg` (or `folder.jpg`) in a movie's folder, or `<movie name>.jpg` next to the file
- VLC is started with its web interface on 127.0.0.1 only, so nothing new is exposed. If you open VLC by hand,
  the agent closes it before starting a movie so the sound doesn't double up
- Updating: when YT Buddy has a newer agent, ⚙ → Media center shows **↑ Update agent** and pushes it over

## Updating
- **From the app:** ⚙ → Updates → **Update now**. It pulls from GitHub, refreshes packages and restarts (under a minute);
  the page reloads itself when it's back. Your data isn't touched.
- **From the Proxmox host:** `pct exec <ctid> -- /usr/local/bin/yt-buddy-update`

How it works: the app (running as the unprivileged `ytbuddy` user) only drops a request file in
`/opt/yt-buddy/update/`. A small root service, `yt-buddy-updater` (started by a systemd path unit, plus a daily timer),
does the `git fetch`, and on request runs `yt-buddy-update`. If a package install fails, it rolls back to the commit
it was on.

## Where things live (in the container)
| Path | What |
|---|---|
| `/opt/yt-buddy-src` | this repo (git checkout the app runs from) |
| `/opt/yt-buddy/venv` | Python packages |
| `/opt/yt-buddy/data` | pairing, saved channels, groups, history, later, dislikes (`auth.json`, `favorites.json`, `groups.json`, `history.json`, `later.json`, `loved.json`, `music.json`, `dislikes.json`, `dislikes_info.json`, `state.json`) |
| `/opt/yt-buddy/env` | your settings: `YTBUDDY_PORT`, `YTBUDDY_NAME` (what the TV shows). Updates never overwrite it |
| `/opt/yt-buddy/update` | updater request/status files |

After editing `env`: `systemctl restart yt-buddy`. Logs: `journalctl -u yt-buddy -f`.

## Run locally (dev)

    python3 -m venv .venv && . .venv/bin/activate
    pip install -r requirements.txt
    uvicorn app.main:app --host 0.0.0.0 --port 8090 --reload

## API (handy for Home Assistant)
| Method | Path | Body |
|---|---|---|
| GET | /api/status | – |
| POST | /api/pair | `{"code": "123456789012"}` |
| POST | /api/cmd/{play,pause,toggle,next,previous,skip_ad} | – |
| POST | /api/seek | `{"seconds": 90}` |
| POST | /api/volume | `{"volume": 40}` |
| POST | /api/video | `{"url": "<link or id>", "queue": false}` |
| POST | /api/queue/set | `{"ids": ["…", "…"]}` (new order; leave ids out to remove them) |
| POST | /api/queue/clear | – |
| POST | /api/autoplay | `{"on": false}` |
| POST | /api/dpad | `{"key": "UP\|DOWN\|LEFT\|RIGHT\|ENTER\|BACK"}` |
| GET | /api/search?q=…&time=hour\|day\|2days\|week\|month&sort=newest\|views&length=short\|medium\|long&live=only\|hide&next=<token> | – |
| GET | /api/channel/{UC…id}[?sort=popular] | – (latest ~15 videos, or the most viewed) |
| GET | /api/resolve?url=@handle | – |
| GET | /api/debug/live?channel=@handle | – (troubleshooting: what YouTube says about a channel's live streams) |
| GET / POST | /api/favorites | `{"id": "UC…", "name": "…"}` |
| DELETE | /api/favorites/{id} | – |
| GET | /api/subs | – (saved channels + groups, in display order) |
| POST | /api/groups | `{"name": "Financial"}` |
| POST | /api/groups/rename | `{"name": "Financial", "new_name": "Money"}` |
| POST | /api/groups/delete | `{"name": "Financial"}` (its channels become ungrouped) |
| POST | /api/groups/order | `{"groups": ["Music", "Financial"]}` |
| POST | /api/subs/move | `{"id": "UC…", "group": "Music", "index": 0}` (`""` = ungrouped, no index = end) |
| GET | /api/feed[?refresh=true] | – (newest uploads from saved channels) |
| GET | /api/feed/unseen | – (🔔 count of uploads since you last looked at Subs) |
| POST | /api/feed/seen | – (mark Subs as seen) |
| GET / POST | /api/loved | `{"id": "<id or link>", "title": "…", "channel": "…"}` (❤️ favorites) |
| DELETE | /api/loved/{id} | – |
| GET / POST | /api/music | same as /api/loved (🎵 music list) |
| DELETE | /api/music/{id} | – |
| GET / POST | /api/later | `{"id": "<id or link>", "title": "…", "channel": "…"}` |
| DELETE | /api/later/{id} | – |
| POST | /api/later/clear-watched | – |
| GET | /api/dislikes | – |
| GET | /api/dislikes/shame | – (🤮 Hall of Shame: total, worst channels, every video) |
| POST / DELETE | /api/dislikes/{id}[?level=2] | – (1 = 🤮, 2 = 💩) |
| GET / DELETE | /api/history | – |
| DELETE | /api/history/{played_at} | – |
| GET / POST | /api/keep-playing | `{"on": true}` (beat "Are you still watching?") |
| GET | /api/update | – (version + updater status) |
| POST | /api/update/{check,update} | – |
| POST | /api/reconnect, /api/unpair | – |
| POST | /api/nudge | – (retry the TV connection now if it's down) |
| GET / POST | /api/mc/config | `{"url": "http://192.168.x.x:8095", "key": "…"}` (the media center agent) |
| GET | /api/mc/status | – (which screen is in front, what VLC is playing) |
| POST | /api/mc/focus/{youtube,yttv,movies} | – (bring that screen to the front; pauses YouTube for the others) |
| POST | /api/mc/panic | – (🙈 pause YouTube and the movie) |
| POST | /api/mc/sleep | `{"minutes": 0}` (😴 0 = now) |
| POST | /api/mc/sleep/cancel | – (drop the sleep timer) |
| POST | /api/mc/wake | – (⏰ Wake-on-LAN, plus the helper if there is one) |
| GET / POST | /api/mc/wake-config | `{"url": "http://…/api/webhook/…"}` (the wake-up helper) |
| GET | /api/mc/movies[?refresh=true] | – |
| POST | /api/mc/play | `{"id": "…", "from_start": false}` or `{"surprise": true}` |
| POST | /api/mc/vlc/{toggle,play,pause,stop,seek,skip,volume,subtitle,audio,fullscreen} | `{"val": 30}` |
| POST | /api/mc/watched | `{"id": "…", "done": true}` |
