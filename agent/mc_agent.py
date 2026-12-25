"""YT Buddy agent: runs on the media center (Windows, or Linux with an X11 desktop) so YT Buddy can drive it.

It answers a handful of HTTP endpoints on your LAN:
  - which screen is in front (YouTube, YouTube TV, a movie in VLC) and switching between them
  - your movie folder(s), with posters, progress and "continue watching"; pick them from YT Buddy (📁 browses
    browse_roots, /mnt and /media on Linux)
  - VLC: play a movie fullscreen, pause, seek, volume, subtitles, audio track
  - 😴 suspend this machine, now or on a timer (Linux), and what YT Buddy needs to know to wake it up again

Every request needs the X-Agent-Key header from config.json (the installer makes one for you).
Run it:  Windows: pythonw mc_agent.py   (install.ps1 sets it to start at logon)
         Linux:   ~/.local/share/ytbuddy-agent/run.sh   (install.sh starts it with your desktop session)
Linux needs wmctrl + xdotool (windows), pactl (muting) and vlc; install.sh gets them.
"""

from __future__ import annotations

import ctypes
import hmac
import json
import logging
import os
import random
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import warnings
from base64 import b64encode
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

warnings.filterwarnings("ignore")  # Windows PowerShell treats any warning on stderr as a fatal error

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

VERSION = 16  # bump when this file changes, so YT Buddy offers to push the new one

HERE = Path(__file__).resolve().parent
CONFIG_FILE = Path(os.environ.get("MC_AGENT_CONFIG", HERE / "config.json"))
DATA_FILE = Path(os.environ.get("MC_AGENT_DATA", HERE / "watched.json"))
LOG_FILE = HERE / "agent.log"
IS_WIN = sys.platform == "win32"
FAKE = bool(os.environ.get("MC_AGENT_FAKE"))  # tests: no real windows, VLC or mixer

if sys.stdout is None or sys.stderr is None:  # pythonw has no console; uvicorn and logging expect one
    sys.stdout = sys.stderr = open(os.devnull, "w")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                    handlers=[logging.FileHandler(LOG_FILE, encoding="utf-8"), logging.StreamHandler()])
log = logging.getLogger("mc-agent")

VIDEO_EXT = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".mpg", ".mpeg", ".ts", ".m2ts", ".webm", ".flv"}
ART_NAMES = ("poster", "folder", "cover", "movie")
ART_EXT = (".jpg", ".jpeg", ".png", ".webp")

# Chrome's hardware video decoding on older Intel graphics (Gus's HD 3000) wants these; harmless elsewhere.
# On Linux they're added to every Chrome the agent starts (chrome_flags in config.json), even older saved commands.
VAAPI_FLAGS = ["--ignore-gpu-blocklist",
               "--enable-features=VaapiVideoDecoder,VaapiVideoDecodeLinuxGL,VaapiIgnoreDriverChecks"]
CHROME = ["google-chrome", *VAAPI_FLAGS, "--start-maximized"]

DEFAULTS: dict[str, Any] = {
    "port": 8095,
    "key": "",
    "movie_folders": [r"D:\Movies"],
    "vlc_path": "",              # blank = look in the usual Program Files spots
    "vlc_http_port": 8096,       # VLC's own web interface, only on 127.0.0.1
    "pause_movie_on_switch": True,
    "vlc_args": [],              # extra VLC options, e.g. ["--avcodec-hw=none"] if a movie plays green or stutters
    # where YT Buddy's 📁 folder picker may look (it can't climb above these). [] on Windows = every drive letter.
    "browse_roots": [],
    "mute_hidden": ["youtube", "yttv"],  # screens to mute (Windows volume mixer) whenever they're not in front
    "screens": {
        "youtube": {"label": "YouTube", "icon": "▶️", "exe": "chrome.exe", "title": "",
                    "launch": ["chrome.exe", "--start-fullscreen", "https://www.youtube.com/tv"]},
        "yttv": {"label": "YouTube TV", "icon": "📺", "exe": "msedge.exe", "title": "",
                 "launch": ["msedge.exe", "--start-fullscreen", "https://tv.youtube.com"]},
        "movies": {"label": "Movies", "icon": "🎬", "exe": "vlc.exe", "title": ""},
    },
}

if not IS_WIN:
    # On Linux a window's "exe" is its X11 class name. Chrome gives each --app=URL window its own one, so YouTube and
    # YouTube TV can both be Chrome and still be told apart ("www.youtube.com__tv" vs "tv.youtube.com").
    DEFAULTS.update({
        "movie_folders": [],  # picked in YT Buddy (Movies -> 📁)
        "browse_roots": [],  # extra places for the 📁 picker; /mnt, /media and /run/media/<you> are always there
        "start_screens": ["youtube"],  # opened when the agent starts if they aren't already (keeps the TV tab alive)
        # youtube.com/tv sends desktop browsers off to youtube.com unless they look like a TV. The YouTube window gets
        # its own Chrome profile so only it wears this disguise (YouTube TV and everything else stay normal Chrome).
        # "" turns the disguise off; tv_chrome_profile "" = <agent folder>/chrome-tv, "none" = your normal profile.
        "tv_user_agent": "Mozilla/5.0 (SMART-TV; Linux; Tizen 5.0) AppleWebKit/538.1 (KHTML, like Gecko) "
                         "Version/5.0 NativeTVAds Safari/538.1",
        "tv_chrome_profile": "",
        # YouTube TV (tv.youtube.com) gets a Chrome profile of its own too, so your everyday Chrome's synced extensions
        # stay out of it (they ate the CPU on Gus) and it has its own sound stream. "" = <agent folder>/chrome-yttv,
        # "none" = your normal profile. yttv_user_agent "" = plain desktop Chrome, which is what tv.youtube.com expects.
        "yttv_chrome_profile": "",
        "yttv_user_agent": "",
        # browser screens that get paused when you switch away and picked up again when you come back (YouTube itself
        # is paused by YT Buddy through its TV link). Live TV resumes from where you left it, like a DVR.
        "pause_on_leave": ["yttv"],
        # false = browser windows open maximized (minimize/restore like any window); true = fullscreen (F11 to leave)
        "browser_fullscreen": False,
        "chrome_flags": VAAPI_FLAGS,
        # true = add the video-decoding flags above to every Chrome we start. Off by default: current Chrome already uses
        # the GPU on Gus's old HD 3000 by itself, and the flags left YouTube's TV page black there. chrome_flags you
        # add yourself stay either way.
        "gpu_video": False,
        # extra environment for programs we start; LIBVA_DRIVER_NAME is also picked up from your desktop's settings
        "launch_env": {},
        # The TV's sound over HDMI. Some days the sound card slips back to its analog output and the TV goes quiet;
        # 🔊 Fix sound in YT Buddy switches it back. card "" = the first card that has this profile; sink "" = that
        # card's matching output. The agent also logs every change of output (agent.log, "Sound:") to catch the culprit.
        "hdmi_audio": {"card": "", "profile": "output:hdmi-stereo", "sink": "", "watch_seconds": 15},
        "screens": {
            "youtube": {"label": "YouTube", "icon": "▶️", "exe": "www.youtube.com__tv", "title": "",
                        "launch": CHROME + ["--app=https://www.youtube.com/tv"]},
            "yttv": {"label": "YouTube TV", "icon": "📺", "exe": "tv.youtube.com", "title": "",
                     "launch": CHROME + ["--app=https://tv.youtube.com"]},
            "movies": {"label": "Movies", "icon": "🎬", "exe": "vlc", "title": ""},
        },
    })


# ---------------------------------------------------------------- config + saved progress
def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        out[k] = _merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def load_config() -> dict:
    try:
        raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raw = {}
    cfg = _merge(DEFAULTS, raw)
    if not cfg.get("key") or not cfg.get("vlc_http_password"):
        cfg.setdefault("vlc_http_password", "")
        cfg["key"] = cfg["key"] or secrets.token_urlsafe(18)
        cfg["vlc_http_password"] = cfg["vlc_http_password"] or secrets.token_urlsafe(12)
        save_config(cfg)
    return cfg


def save_config(cfg: dict) -> None:
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(CONFIG_FILE)


CFG = load_config()
_lock = threading.RLock()


class Watched:
    """Per-movie progress: {path: {"pos": s, "len": s, "last": ts, "done": bool, "plays": n}}."""

    def __init__(self, path: Path):
        self.path = path
        try:
            self.data: dict[str, dict] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}
        self._dirty_at = 0.0

    def note(self, key: str, pos: float, length: float, force: bool = False) -> None:
        with _lock:
            d = self.data.setdefault(key, {"pos": 0, "len": 0, "last": 0, "done": False, "plays": 0})
            d.update(pos=round(pos), len=round(length) or d.get("len", 0), last=time.time())
            if length and pos / length > 0.92:
                d["done"] = True
            if force or time.time() - self._dirty_at > 20:
                self.save()

    def started(self, key: str) -> None:
        with _lock:
            d = self.data.setdefault(key, {"pos": 0, "len": 0, "last": 0, "done": False, "plays": 0})
            d["plays"] = d.get("plays", 0) + 1
            d["last"] = time.time()
            self.save()

    def set_done(self, key: str, done: bool) -> None:
        with _lock:
            d = self.data.setdefault(key, {"pos": 0, "len": 0, "last": 0, "done": False, "plays": 0})
            d["done"] = done
            if not done:
                d["pos"] = 0
            self.save()

    def save(self) -> None:
        self._dirty_at = time.time()
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1), encoding="utf-8")
        tmp.replace(self.path)


WATCHED = Watched(DATA_FILE)


# ---------------------------------------------------------------- windows (ctypes, no pywin32 needed)
class Win:
    """The few user32/kernel32 calls we need (Windows)."""

    def __init__(self):
        from ctypes import wintypes as wt
        self.wt = wt
        self.u = ctypes.WinDLL("user32", use_last_error=True)
        self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.EnumProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        self.u.EnumWindows.argtypes = [self.EnumProc, wt.LPARAM]
        self.u.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        self.u.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        self.u.GetWindowThreadProcessId.restype = wt.DWORD
        self.u.GetForegroundWindow.restype = wt.HWND
        self.u.GetWindow.restype = wt.HWND
        self.u.GetWindow.argtypes = [wt.HWND, ctypes.c_uint]
        self.k.OpenProcess.restype = wt.HANDLE
        self.k.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]

    def _exe(self, hwnd) -> str:
        pid = self.wt.DWORD()
        self.u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        h = self.k.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ""
        try:
            buf, n = ctypes.create_unicode_buffer(520), self.wt.DWORD(520)
            if self.k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                return os.path.basename(buf.value).lower()
            return ""
        finally:
            self.k.CloseHandle(h)

    def windows(self) -> list[dict]:
        """Visible, titled, top-level windows, front-most first."""
        out: list[dict] = []
        fg = self.u.GetForegroundWindow()

        def cb(hwnd, _):
            if not self.u.IsWindowVisible(hwnd) or self.u.GetWindow(hwnd, 4):  # GW_OWNER: skip dialogs/tooltips
                return True
            n = self.u.GetWindowTextLengthW(hwnd)
            if n == 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            self.u.GetWindowTextW(hwnd, buf, n + 1)
            exe = self._exe(hwnd)
            if exe in ("explorer.exe", "textinputhost.exe", "applicationframehost.exe", "pythonw.exe", "python.exe"):
                return True
            out.append({"hwnd": int(hwnd), "title": buf.value, "exe": exe, "front": hwnd == fg,
                        "minimized": bool(self.u.IsIconic(hwnd))})
            return True

        self.u.EnumWindows(self.EnumProc(cb), 0)
        return out

    def focus(self, hwnd: int) -> bool:
        u = self.u
        if u.IsIconic(hwnd):
            u.ShowWindow(hwnd, 9)  # SW_RESTORE
        # Windows only lets the process that got the last input take the foreground, so: give ourselves "input"
        # (a press of F24, which nothing uses) and borrow the current foreground thread's input state.
        fg = u.GetForegroundWindow()
        me = self.k.GetCurrentThreadId()
        them = u.GetWindowThreadProcessId(fg, None) if fg else 0
        u.keybd_event(0x87, 0, 0, 0)
        u.keybd_event(0x87, 0, 2, 0)
        attached = bool(them and them != me and u.AttachThreadInput(me, them, True))
        try:
            u.BringWindowToTop(hwnd)
            u.SetForegroundWindow(hwnd)
            u.SetFocus(hwnd)
        finally:
            if attached:
                u.AttachThreadInput(me, them, False)
        if u.GetForegroundWindow() != hwnd:  # last resort: the old Alt-tap trick
            u.keybd_event(0x12, 0, 0, 0)
            u.SetForegroundWindow(hwnd)
            u.keybd_event(0x12, 0, 2, 0)
        return u.GetForegroundWindow() == hwnd


class X11:
    """Linux desktops (Xfce and friends, on X11) through wmctrl + xdotool. A window's "exe" is its WM_CLASS name;
    "proc" is the program behind it (chrome, vlc), which is what the sound mixer knows it by."""

    GENERIC = {"navigator", "main", "n/a", ""}  # Firefox's class name is "Navigator": use its class ("firefox")
    SKIP = {"xfce4-panel", "xfdesktop", "xfce4-notifyd", "wrapper-2.0", "plank", "conky", "lightdm", "light-locker"}

    def __init__(self):
        os.environ.setdefault("DISPLAY", ":0")  # started over SSH or by the installer: still drive the TV's desktop
        xa = Path.home() / ".Xauthority"
        if "XAUTHORITY" not in os.environ and xa.exists():
            os.environ["XAUTHORITY"] = str(xa)
        self._warned = False

    def _run(self, *args: str, timeout: float = 3) -> str:
        try:
            r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
            return r.stdout if r.returncode == 0 else ""
        except (OSError, subprocess.TimeoutExpired) as e:
            if not self._warned:
                log.warning("%s didn't work (%s). Is it installed? sudo apt install wmctrl xdotool x11-utils", args[0], e)
                self._warned = True
            return ""

    def active(self) -> int:
        out = self._run("xdotool", "getactivewindow").strip()
        return int(out) if out.isdigit() else 0

    def _stacking(self) -> list[int]:
        """Window ids, top of the pile first."""
        out = self._run("xprop", "-root", "_NET_CLIENT_LIST_STACKING")
        return [int(x, 16) for x in re.findall(r"0x[0-9a-fA-F]+", out)][::-1]

    @staticmethod
    def _proc(pid: str) -> str:
        try:
            return Path(f"/proc/{int(pid)}/comm").read_text().strip().lower()
        except (OSError, ValueError):
            return ""

    @staticmethod
    def parse_wmctrl(out: str) -> list[dict]:
        """`wmctrl -lpx` lines: id, desktop, pid, instance.Class, host, title."""
        wins = []
        for line in out.splitlines():
            parts = line.split(None, 5)
            if len(parts) < 5:
                continue
            wid, desk, pid, cls = parts[:4]
            title = parts[5] if len(parts) > 5 else ""
            if desk == "-1" or not title.strip():  # -1 = on every desktop: panels, the desktop itself
                continue
            inst, klass = cls.rsplit(".", 1) if "." in cls else (cls, cls)  # class never has dots; instance can
            exe = inst.lower() if inst.lower() not in X11.GENERIC else klass.lower()
            try:
                wins.append({"hwnd": int(wid, 16), "title": title, "exe": exe, "pid": pid, "front": False,
                             "minimized": False})
            except ValueError:
                continue
        return wins

    def windows(self) -> list[dict]:
        """Titled, normal windows, front-most first."""
        fg = self.active()
        order = {wid: i for i, wid in enumerate(self._stacking())}
        out = []
        for w in self.parse_wmctrl(self._run("wmctrl", "-lpx")):
            w["proc"] = self._proc(w["pid"])
            if w["exe"] in self.SKIP or w["proc"] in self.SKIP or w["proc"].startswith("python"):
                continue
            w["front"] = w["hwnd"] == fg
            out.append(w)
        out.sort(key=lambda w: (not w["front"], order.get(w["hwnd"], 999)))
        return out

    def focus(self, hwnd: int) -> bool:
        # xdotool asks the window manager the way a taskbar does, which it won't refuse as "focus stealing"
        self._run("xdotool", "windowactivate", "--sync", str(hwnd), timeout=4)
        if self.active() != hwnd:
            self._run("wmctrl", "-i", "-a", hex(hwnd))
            time.sleep(0.2)
        return self.active() == hwnd


class Fake:
    """Tests: windows are whatever FAKE_WINDOWS says."""

    def windows(self) -> list[dict]:
        return FAKE_WINDOWS

    def focus(self, hwnd: int) -> bool:
        for w in FAKE_WINDOWS:
            w["front"] = w["hwnd"] == hwnd
        return True


FAKE_WINDOWS: list[dict] = []  # tests fill this in
WIN = Fake() if FAKE else Win() if IS_WIN else X11()


def with_chrome_flags(args: list[str], flags: list[str]) -> list[str]:
    """Add flags that aren't there yet; --enable-features lists are merged into one (Chrome only reads the last)."""
    args = list(args)
    for f in flags:
        if f in args:
            continue
        name = f.split("=", 1)[0]
        if name in ("--enable-features", "--disable-features"):
            have = [a for a in args if a.startswith(name + "=")]
            feats: list[str] = []
            for a in have + [f]:
                feats += [x for x in a.split("=", 1)[1].split(",") if x and x not in feats]
            args = [a for a in args if not a.startswith(name + "=")]
            args.insert(1, f"{name}={','.join(feats)}")
        elif not any(a == f or a.startswith(name + "=") for a in args):
            args.insert(1, f)
    return args


def without_vaapi(args: list[str]) -> list[str]:
    """Take the VAAPI_FLAGS back out (and the matching features out of a merged --enable-features list)."""
    feats_off = set(VAAPI_FLAGS[1].split("=", 1)[1].split(","))
    out = []
    for a in args:
        if a == "--ignore-gpu-blocklist":
            continue
        if a.startswith("--enable-features="):
            keep = [x for x in a.split("=", 1)[1].split(",") if x and x not in feats_off]
            if not keep:
                continue
            a = "--enable-features=" + ",".join(keep)
        out.append(a)
    return out


def launch_env() -> dict:
    """Environment for browsers/VLC we start: ours, plus launch_env from config, plus the desktop's LIBVA_DRIVER_NAME
    (which tells Chrome and VLC which video-decoding driver to use) if we were started without it."""
    env = dict(os.environ)
    if not IS_WIN and "LIBVA_DRIVER_NAME" not in env:
        home = Path.home()
        for f in sorted((home / ".config/environment.d").glob("*.conf")) + [home / ".xsessionrc", home / ".profile"]:
            try:
                m = re.search(r"^\s*(?:export\s+)?LIBVA_DRIVER_NAME=[\"']?([\w.-]+)", f.read_text(), re.M)
            except OSError:
                continue
            if m:
                env["LIBVA_DRIVER_NAME"] = m.group(1)
                break
    env.update({k: str(v) for k, v in (CFG.get("launch_env") or {}).items()})
    return env


def launch_args(screen: dict) -> list[str]:
    """A screen's launch command, plus (Linux) the TV disguise for youtube.com/tv in Chrome."""
    args = list(screen.get("launch") or [])
    if IS_WIN or not args:
        return args
    is_chrome = re.search(r"(google-chrome|chromium|chrome)(-stable|-browser)?$", Path(args[0]).name)
    if is_chrome:  # older configs saved --start-fullscreen; browser_fullscreen decides now
        args = [a for a in args if a not in ("--start-fullscreen", "--start-maximized", "--kiosk")]
        args.append("--start-fullscreen" if CFG.get("browser_fullscreen") else "--start-maximized")
        args = with_chrome_flags(args, CFG.get("chrome_flags") or [])
        if not CFG.get("gpu_video"):
            args = without_vaapi(args)
    if not is_chrome:
        return args
    if any("tv.youtube.com" in a for a in args):  # YouTube TV: own profile, normal desktop Chrome
        return _with_profile(args, CFG.get("yttv_user_agent") or "", CFG.get("yttv_chrome_profile") or "", "chrome-yttv")
    ua = CFG.get("tv_user_agent") or ""
    wants_tv = any(re.search(r"youtube\.com/tv\b", a) for a in args)
    if not ua or not wants_tv:
        return args
    return _with_profile(args, ua, CFG.get("tv_chrome_profile") or "", "chrome-tv")


def _with_profile(args: list[str], ua: str, prof: str, default_dir: str) -> list[str]:
    """Give a Chrome window its own profile folder (and user agent, if any). Things already in the command win."""
    extra = ["--no-first-run", "--no-default-browser-check"]
    if ua and not any(a.startswith("--user-agent") for a in args):
        extra.insert(0, f"--user-agent={ua}")
    if prof.lower() != "none" and not any(a.startswith("--user-data-dir") for a in args):
        prof_dir = Path(os.path.expanduser(prof)) if prof else HERE / default_dir
        prof_dir.mkdir(parents=True, exist_ok=True)
        extra.append(f"--user-data-dir={prof_dir}")
    return args[:1] + [a for a in extra if a not in args] + args[1:]


def spawn(args: list[str]) -> subprocess.Popen:
    """Start a program that should outlive us (a browser, VLC)."""
    if IS_WIN:
        return subprocess.Popen(args, close_fds=True)
    env = launch_env()
    log.info("Starting %s (LIBVA_DRIVER_NAME=%s)", " ".join(args), env.get("LIBVA_DRIVER_NAME", "not set"))
    return subprocess.Popen(args, close_fds=True, start_new_session=True, env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def match(screen: dict, w: dict) -> bool:
    exe, title = (screen.get("exe") or "").lower(), (screen.get("title") or "").lower()
    if not exe and not title:
        return False
    return (not exe or w["exe"] == exe) and (not title or title in w["title"].lower())


def find_window(name: str, wins: Optional[list[dict]] = None) -> Optional[dict]:
    screen = CFG["screens"].get(name)
    if not screen:
        return None
    for w in wins if wins is not None else WIN.windows():
        if match(screen, w):
            return w
    return None


def front_screen(wins: list[dict]) -> Optional[str]:
    front = next((w for w in wins if w["front"]), None)
    if not front:
        return None
    return next((n for n, s in CFG["screens"].items() if match(s, front)), None)


# ---------------------------------------------------------------- VLC
def vlc_exe() -> str:
    if CFG.get("vlc_path"):
        return CFG["vlc_path"]
    if not IS_WIN:
        return shutil.which("vlc") or ("/snap/bin/vlc" if Path("/snap/bin/vlc").exists() else "vlc")
    for base in (os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")):
        p = Path(base) / "VideoLAN" / "VLC" / "vlc.exe"
        if p.exists():
            return str(p)
    return "vlc.exe"


class VLC:
    """Talks to VLC's built-in web interface (we start VLC with it turned on, bound to 127.0.0.1).
    Linux: if the web interface doesn't answer (some VLC builds, like the snap, don't bring it up), it falls back to
    MPRIS, the desktop's media-player remote, which every VLC on Linux speaks. MPRIS can't pick subtitle/audio tracks."""

    def __init__(self):
        self.current: Optional[str] = None  # movie key ("<folder #>/<relative path>") we last started
        self.via = "http"   # how we last reached VLC: http, mpris or none
        self._said = ""     # last thing logged about how we reach VLC, so the log doesn't repeat itself

    def _url(self, query: dict | None = None) -> str:
        q = ("?" + urllib.parse.urlencode(query, quote_via=urllib.parse.quote)) if query else ""
        return f"http://127.0.0.1:{CFG['vlc_http_port']}/requests/status.json{q}"

    def call(self, command: Optional[str] = None, timeout: float = 1.5, **params) -> Optional[dict]:
        q = {"command": command, **params} if command else None
        req = urllib.request.Request(self._url(q))
        tok = b64encode(f":{CFG['vlc_http_password']}".encode()).decode()
        req.add_header("Authorization", f"Basic {tok}")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                out = json.loads(r.read().decode("utf-8", "replace"))
            self._via("http")
            return out
        except Exception:
            pass
        if IS_WIN or FAKE:
            return None
        return self._mpris_call(command, params)

    def _via(self, how: str) -> None:
        self.via = how
        if how != self._said:
            self._said = how
            if how == "mpris":
                log.warning("VLC's web interface isn't answering on port %s; using MPRIS instead (no subtitle/audio "
                            "track picking). VLC: %s", CFG["vlc_http_port"], vlc_exe())
            elif how == "http":
                log.info("Talking to VLC through its web interface")

    # ---- MPRIS fallback (Linux) ----
    def _bus(self) -> str:
        rc, out = _gdbus("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus.ListNames")
        m = re.search(r"'(org\.mpris\.MediaPlayer2\.vlc(?:\.instance\d+)?)'", out) if rc == 0 else None
        return m.group(1) if m else ""

    def _mpris_props(self, bus: str) -> Optional[dict]:
        rc, out = _gdbus(bus, "/org/mpris/MediaPlayer2", "org.freedesktop.DBus.Properties.GetAll", f"{MPRIS}.Player")
        if rc != 0:
            return None
        num = lambda pat, d=0.0: float(m.group(1)) if (m := re.search(pat, out)) else d
        txt = lambda pat: m.group(1) if (m := re.search(pat, out)) else ""
        rc2, out2 = _gdbus(bus, "/org/mpris/MediaPlayer2", "org.freedesktop.DBus.Properties.Get", MPRIS, "Fullscreen")
        return {"status": txt(r"'PlaybackStatus': <'(\w+)'>"), "pos": num(r"'Position': <int64 (-?\d+)>") / 1e6,
                "len": num(r"'mpris:length': <int64 (\d+)>") / 1e6, "vol": num(r"'Volume': <([\d.]+)>"),
                "url": txt(r"'xesam:url': <'([^']*)'>"), "title": txt(r"'xesam:title': <'([^']*)'>"),
                "track": txt(r"'mpris:trackid': <objectpath '([^']+)'>"), "fullscreen": "true" in out2 if rc2 == 0 else False}

    def _mpris_call(self, command: Optional[str], params: dict) -> Optional[dict]:
        bus = self._bus()
        if not bus:
            self.via = "none"
            return None
        player, obj = f"{MPRIS}.Player", "/org/mpris/MediaPlayer2"
        val = str(params.get("val", ""))
        if command == "pl_pause":
            _gdbus(bus, obj, f"{player}.PlayPause")
        elif command == "pl_forcepause":
            _gdbus(bus, obj, f"{player}.Pause")
        elif command == "pl_forceresume":
            _gdbus(bus, obj, f"{player}.Play")
        elif command == "pl_stop":
            _gdbus(bus, obj, f"{player}.Stop")
        elif command == "in_play" and params.get("input"):
            _gdbus(bus, obj, f"{player}.OpenUri", str(params["input"]))
        elif command == "seek" and val:
            if val[0] in "+-":  # relative, in seconds
                _gdbus(bus, obj, f"{player}.Seek", f"int64 {int(float(val) * 1e6)}")
            else:
                pr = self._mpris_props(bus) or {}
                if pr.get("track"):
                    _gdbus(bus, obj, f"{player}.SetPosition", pr["track"], f"int64 {int(float(val) * 1e6)}")
        elif command == "volume" and val:
            _gdbus(bus, obj, "org.freedesktop.DBus.Properties.Set", player, "Volume", f"<{float(val) / 256:.3f}>")
        elif command == "fullscreen":
            pr = self._mpris_props(bus) or {}
            _gdbus(bus, obj, "org.freedesktop.DBus.Properties.Set", MPRIS, "Fullscreen",
                   "<false>" if pr.get("fullscreen") else "<true>")
        # pl_empty (OpenUri replaces what's playing), subtitle_track, audio_track: nothing to do over MPRIS
        self._via("mpris")
        return {"mpris": True, "bus": bus}

    def _mpris_status(self) -> Optional[dict]:
        bus = self._bus()
        pr = self._mpris_props(bus) if bus else None
        if not pr:
            return None
        self._via("mpris")
        name = urllib.parse.unquote(pr["url"].rsplit("/", 1)[-1]) if pr["url"] else None
        path = urllib.parse.unquote(urllib.parse.urlparse(pr["url"]).path) if pr["url"].startswith("file://") else None
        return {"state": {"Playing": "playing", "Paused": "paused"}.get(pr["status"], "stopped"),
                "time": int(pr["pos"]), "length": int(pr["len"]), "position": pr["pos"] / pr["len"] if pr["len"] else 0,
                "volume": round(pr["vol"] * 100), "fullscreen": pr["fullscreen"], "file": name,
                "title": pr["title"] or name, "key": self.current, "path": path, "subtitles": [], "audio": [], "via": "mpris",
                "updated_at": time.time()}

    def status(self) -> Optional[dict]:
        """VLC's state, plus which of our movies is playing. After the agent restarts (an update, say) we no longer
        remember what we started, so we work it out from the file VLC has open."""
        st = self._status_raw()
        if st and not self.current and st.get("state") in ("playing", "paused"):
            path = st.get("path") or (self._http_path() if st.get("via") == "http" else None)
            key = key_for_path(path) if path else None
            if key:
                self.current = key
                log.info("VLC is playing %s; picking that back up", key)
        if st:
            st["key"] = self.current
        return st

    def _http_path(self) -> Optional[str]:
        """The file VLC is playing, from its web interface's playlist (status.json only gives the bare file name)."""
        req = urllib.request.Request(f"http://127.0.0.1:{CFG['vlc_http_port']}/requests/playlist.json")
        req.add_header("Authorization", "Basic " + b64encode(f":{CFG['vlc_http_password']}".encode()).decode())
        try:
            with urllib.request.urlopen(req, timeout=1.5) as r:
                tree = json.loads(r.read().decode("utf-8", "replace"))
        except Exception:
            return None
        stack = [tree]
        while stack:
            n = stack.pop()
            if isinstance(n, dict):
                if n.get("current") == "current" and str(n.get("uri", "")).startswith("file://"):
                    return urllib.parse.unquote(urllib.parse.urlparse(n["uri"]).path)
                stack.extend(n.get("children") or [])
        return None

    def _status_raw(self) -> Optional[dict]:
        st = self.call()
        if st and st.get("mpris"):
            return self._mpris_status()
        if not st:
            return None
        info = (st.get("information") or {}).get("category") or {}
        meta = info.get("meta") or {}
        subs, audio = [], []
        for cat, v in info.items():
            m = re.fullmatch(r"(?:Stream|Flux) (\d+)", cat)
            if not m or not isinstance(v, dict):
                continue
            kind = (v.get("Type") or "").lower()
            label = v.get("Language") or v.get("Description") or f"Track {m.group(1)}"
            if v.get("Description") and v.get("Language") and v["Description"] != v["Language"]:
                label = f"{v['Language']} ({v['Description']})"
            if kind in ("subtitle", "sous-titres"):
                subs.append({"id": int(m.group(1)), "label": label})
            elif kind == "audio":
                audio.append({"id": int(m.group(1)), "label": label})
        length = st.get("length") or 0
        return {
            "state": st.get("state"),  # playing / paused / stopped
            "time": st.get("time") or 0, "length": length,
            "position": st.get("position") or 0,
            "volume": round((st.get("volume") or 0) / 2.56),  # VLC's 256 = 100%
            "fullscreen": bool(st.get("fullscreen")),
            "file": meta.get("filename"), "title": meta.get("title") or meta.get("filename"),
            "key": self.current,
            "subtitles": sorted(subs, key=lambda s: s["id"]), "audio": sorted(audio, key=lambda s: s["id"]),
            "via": "http", "updated_at": time.time(),
        }

    def play(self, path: Path, key: str, start: Optional[float]) -> None:
        uri = path.as_uri()
        self.current = key
        if self.call() is not None:  # our VLC is already up: swap the movie in
            self.call("pl_empty")
            self.call("in_play", input=uri)
        else:
            # A VLC someone opened by hand has no web interface we can reach; close it so sound doesn't overlap
            if find_window("movies"):
                if IS_WIN:
                    subprocess.run(["taskkill", "/IM", "vlc.exe", "/F"], capture_output=True)
                else:
                    subprocess.run(["pkill", "-x", "vlc"], capture_output=True)
                time.sleep(0.8)
            args = [vlc_exe(), "--extraintf=http", "--http-host=127.0.0.1", f"--http-port={CFG['vlc_http_port']}",
                    f"--http-password={CFG['vlc_http_password']}", "--fullscreen", "--no-qt-privacy-ask",
                    "--qt-continue=0", "--no-video-title-show", *(CFG.get("vlc_args") or []), str(path)]
            spawn(args)
        # wait for it to start, then: fullscreen, jump to where we left off
        for _ in range(40):
            time.sleep(0.25)
            st = self.status()
            if st and st["state"] == "playing" and st["length"]:
                if not st["fullscreen"]:
                    self.call("fullscreen")
                if start and start > 5:
                    self.call("seek", val=str(int(start)))
                break
        w = find_window("movies")
        if w:
            WIN.focus(w["hwnd"])


VLC_ = VLC()


# ---------------------------------------------------------------- muting (YouTube TV has no pause button we can reach)
# Windows: the volume mixer, by program (chrome.exe). Linux: PulseAudio/PipeWire streams, by program (chrome), via pactl.
MUTED: dict[str, bool] = {}


def _ensure_pycaw() -> None:
    """pycaw talks to the Windows volume mixer. Older installs don't have it, so fetch it once."""
    if not IS_WIN:
        return
    try:
        import pycaw  # noqa: F401
    except ImportError:
        log.info("Installing pycaw for muting")
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--disable-pip-version-check", "pycaw"],
                       capture_output=True, creationflags=0x08000000)  # CREATE_NO_WINDOW


def mixer_name(name: str, wins: Optional[list[dict]] = None) -> str:
    """The program a screen's sound comes from, as the mixer knows it."""
    if IS_WIN:
        return (CFG["screens"].get(name) or {}).get("exe", "").lower()
    w = find_window(name, wins) or {}
    # Chrome windows from different profiles are different browsers with their own sound streams: tell them apart
    # by the browser's process id, not just "chrome"
    return f"pid:{w['pid']}" if str(w.get("pid", "")).isdigit() and w.get("pid") != "0" else w.get("proc", "")


def _parent(pid: int) -> int:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return int(stat.rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return 0


def comes_from(pid: int, root: int) -> bool:
    """Is process pid the browser root itself, or one of its children (Chrome's sound comes from a helper process)?"""
    for _ in range(12):
        if pid == root:
            return True
        if pid <= 1:
            return False
        pid = _parent(pid)
    return False


def pactl_streams(out: str) -> list[tuple[int, str, int]]:
    """(stream #, program, process id) from `pactl -f json list sink-inputs`, or from the plain-text listing."""
    def num(v) -> int:
        return int(v) if str(v).isdigit() else 0
    try:
        return [(int(i["index"]), (i.get("properties") or {}).get("application.process.binary", "").lower(),
                 num((i.get("properties") or {}).get("application.process.id", "")))
                for i in json.loads(out)]
    except (ValueError, TypeError, KeyError):
        pass
    streams, cur = [], None
    for line in out.splitlines():
        m = re.match(r"Sink Input #(\d+)", line.strip())
        if m:
            cur = int(m.group(1))
            streams.append((cur, "", 0))
        m = re.search(r'application\.process\.binary = "([^"]*)"', line)
        if m and cur is not None:
            streams[-1] = (cur, m.group(1).lower(), streams[-1][2])
        m = re.search(r'application\.process\.id = "(\d+)"', line)
        if m and cur is not None:
            streams[-1] = (cur, streams[-1][1], int(m.group(1)))
    return streams


def _set_mute_linux(prog: str, mute: bool) -> bool:
    try:
        r = subprocess.run(["pactl", "-f", "json", "list", "sink-inputs"], capture_output=True, text=True, timeout=3)
        if r.returncode != 0:
            r = subprocess.run(["pactl", "list", "sink-inputs"], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return False
    hit = False
    root = int(prog[4:]) if prog.startswith("pid:") and prog[4:].isdigit() else 0
    for idx, binary, pid in pactl_streams(r.stdout):
        if (comes_from(pid, root) if root else binary == prog):
            subprocess.run(["pactl", "set-sink-input-mute", str(idx), "1" if mute else "0"], capture_output=True)
            hit = True
    return hit


def set_mute(name: str, mute: bool, prog: Optional[str] = None) -> bool:
    exe = (prog if prog is not None else mixer_name(name)).lower()
    if FAKE or not exe:
        MUTED[name] = mute
        return False
    if not IS_WIN:
        MUTED[name] = mute
        return _set_mute_linux(exe, mute)
    try:
        import comtypes
        from pycaw.pycaw import AudioUtilities
    except ImportError:
        return False
    comtypes.CoInitialize()
    hit = False
    for sess in AudioUtilities.GetAllSessions():
        try:
            if sess.Process and sess.Process.name().lower() == exe:
                sess.SimpleAudioVolume.SetMute(1 if mute else 0, None)
                hit = True
        except Exception:
            pass
    MUTED[name] = mute
    return hit


# ---------------------------------------------------------------- play/pause a browser screen (Linux)
# Chrome tells the desktop about whatever it's playing over MPRIS (the thing media keys and the panel's player widget
# use), one per browser named org.mpris.MediaPlayer2.chromium.instance<browser pid>. So we can pause YouTube TV
# without poking at the page, and only that browser, because it runs in its own profile.
PAUSED_BY_US: set[str] = set()   # screens we paused on the way out, to pick back up when you come back
MPRIS = "org.mpris.MediaPlayer2"
FAKE_MPRIS: dict[int, str] = {}  # tests: browser pid -> "Playing" / "Paused"


def _bus_env() -> dict:
    env = dict(os.environ)
    if "DBUS_SESSION_BUS_ADDRESS" not in env:  # started over SSH: use the desktop's session bus
        bus = Path(f"/run/user/{os.getuid()}/bus")
        if bus.exists():
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus}"
    return env


def _gdbus(dest: str, path: str, method: str, *args: str) -> tuple[int, str]:
    try:
        r = subprocess.run(["gdbus", "call", "--session", "--dest", dest, "--object-path", path, "--method", method,
                            *args], capture_output=True, text=True, timeout=3, env=_bus_env())
        return r.returncode, (r.stdout or r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def mpris_players() -> dict[int, str]:
    """{browser pid: bus name} for every Chrome/Chromium that's talking MPRIS right now."""
    if FAKE:
        return {pid: f"{MPRIS}.chromium.instance{pid}" for pid in FAKE_MPRIS}
    rc, out = _gdbus("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus.ListNames")
    if rc != 0:
        return {}
    return {int(pid): name for name, pid in re.findall(r"'(org\.mpris\.MediaPlayer2\.chromium\.instance(\d+))'", out)}


def _player_for(name: str, wins: Optional[list[dict]] = None) -> tuple[int, str]:
    w = find_window(name, wins) or {}
    root = int(w["pid"]) if str(w.get("pid", "")).isdigit() else 0
    if not root:
        return 0, ""
    for pid, bus in mpris_players().items():
        if comes_from(pid, root) or comes_from(root, pid):
            return pid, bus
    return 0, ""


def playback(name: str, wins: Optional[list[dict]] = None) -> str:
    """"Playing", "Paused", "Stopped", or "" when the screen isn't playing anything we can see."""
    pid, bus = _player_for(name, wins)
    if not bus:
        return ""
    if FAKE:
        return FAKE_MPRIS.get(pid, "")
    rc, out = _gdbus(bus, "/org/mpris/MediaPlayer2", "org.freedesktop.DBus.Properties.Get",
                     f"{MPRIS}.Player", "PlaybackStatus")
    m = re.search(r"'(\w+)'", out) if rc == 0 else None
    return m.group(1) if m else ""


def media(name: str, action: str, wins: Optional[list[dict]] = None) -> bool:
    """action = "Pause" or "Play" (never a toggle, so we can't start something you'd stopped)."""
    if IS_WIN:
        return False
    pid, bus = _player_for(name, wins)
    if not bus:
        return False
    if FAKE:
        FAKE_MPRIS[pid] = "Paused" if action == "Pause" else "Playing"
        return True
    rc, out = _gdbus(bus, "/org/mpris/MediaPlayer2", f"{MPRIS}.Player.{action}")
    if rc != 0:
        log.info("Couldn't %s %s: %s", action.lower(), name, out[:200])
    return rc == 0


def pause_on_leave(leaving: Optional[str], going: str, wins: list[dict]) -> Optional[str]:
    """Switching away from YouTube TV (or anything in pause_on_leave): pause it if it's playing. Returns its name."""
    if IS_WIN or not leaving or leaving == going or leaving not in (CFG.get("pause_on_leave") or []):
        return None
    if playback(leaving, wins) == "Playing" and media(leaving, "Pause", wins):
        PAUSED_BY_US.add(leaving)
        log.info("Paused %s on the way to %s", leaving, going)
        return leaving
    return None


def resume_on_return(name: str) -> bool:
    """Coming back to a screen we paused: carry on. If you paused it yourself, it stays paused."""
    if name not in PAUSED_BY_US:
        return False
    PAUSED_BY_US.discard(name)
    time.sleep(0.3)  # let the window come to the front first
    return media(name, "Play")


# ---------------------------------------------------------------- HDMI sound (Linux)
AUDIO: dict[str, Any] = {"state": None, "events": deque(maxlen=20), "drops": 0}
FAKE_AUDIO = {"sink": "alsa_output.pci-0000_00_1b.0.hdmi-stereo", "profile": "output:hdmi-stereo"}  # tests


def _pactl(*args: str, timeout: float = 4) -> tuple[int, str]:
    try:
        r = subprocess.run(["pactl", *args], capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout if r.returncode == 0 else (r.stderr or r.stdout)).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def parse_cards(out: str) -> list[dict]:
    """[{name, active, profiles}] from `pactl -f json list cards`, or from the plain-text listing."""
    try:
        return [{"name": c["name"], "active": c.get("active_profile") or "",
                 "profiles": list((c.get("profiles") or {}).keys())} for c in json.loads(out)]
    except (ValueError, TypeError, KeyError, AttributeError):
        pass
    cards: list[dict] = []
    in_prof = False
    for line in out.splitlines():
        t = line.strip()
        if line.startswith("Card #"):
            cards.append({"name": "", "active": "", "profiles": []})
            in_prof = False
        elif not cards:
            continue
        elif t.startswith("Name:") and not cards[-1]["name"]:
            cards[-1]["name"] = t.split(":", 1)[1].strip()
        elif t.startswith("Active Profile:"):
            cards[-1]["active"] = t.split(":", 1)[1].strip()
            in_prof = False
        elif t == "Profiles:":
            in_prof = True
        elif in_prof and re.match(r"^\t\t\S", line):
            cards[-1]["profiles"].append(t.split(": ", 1)[0])
        elif in_prof and not line.startswith("\t\t"):
            in_prof = False
    return cards


def _hdmi_card(cards: list[dict]) -> Optional[dict]:
    want_card = CFG["hdmi_audio"].get("card") or ""
    prof = CFG["hdmi_audio"].get("profile") or "output:hdmi-stereo"
    for c in cards:
        if (c["name"] == want_card) if want_card else (prof in c["profiles"]):
            return c
    return None


def _hdmi_sink(card: str, sinks_out: str) -> str:
    """The card's output that goes with the profile, e.g. alsa_output.pci-0000_00_1b.0.hdmi-stereo."""
    if CFG["hdmi_audio"].get("sink"):
        return CFG["hdmi_audio"]["sink"]
    prof = (CFG["hdmi_audio"].get("profile") or "output:hdmi-stereo").split(":", 1)[-1]
    base = card.replace("alsa_card.", "alsa_output.", 1)
    names = [ln.split("\t")[1] for ln in sinks_out.splitlines() if ln.count("\t") >= 1]
    for n in names:
        if n.startswith(base) and prof in n:
            return n
    return f"{base}.{prof}"


def audio_state() -> dict:
    """Where the sound goes right now, and whether that's the TV over HDMI."""
    if IS_WIN:
        return {"supported": False}
    if FAKE:
        sink, active, card = FAKE_AUDIO["sink"], FAKE_AUDIO["profile"], "alsa_card.pci-0000_00_1b.0"
        target = "alsa_output.pci-0000_00_1b.0.hdmi-stereo"
    else:
        rc, out = _pactl("-f", "json", "list", "cards")
        if rc != 0:
            rc, out = _pactl("list", "cards")
        if rc != 0:
            return {"supported": True, "ok": False, "error": f"pactl: {out[:200]}"}
        c = _hdmi_card(parse_cards(out))
        card, active = (c["name"], c["active"]) if c else ("", "")
        _, sink = _pactl("get-default-sink")
        _, sinks = _pactl("list", "short", "sinks")
        target = _hdmi_sink(card, sinks) if card else (CFG["hdmi_audio"].get("sink") or "")
    want = CFG["hdmi_audio"].get("profile") or "output:hdmi-stereo"
    return {"supported": True, "ok": True, "card": card, "profile": active, "want_profile": want,
            "sink": sink, "want_sink": target, "hdmi": bool(card) and active == want and sink == target}


def fix_audio() -> dict:
    """The two pactl lines: card back to HDMI, HDMI back to the default output."""
    st = audio_state()
    if not st.get("supported"):
        raise HTTPException(409, "Fix sound is for the Linux media center")
    if not st.get("ok"):
        raise HTTPException(502, st.get("error") or "Couldn't read the sound setup")
    if not st["card"]:
        raise HTTPException(404, f"No sound card offers {st['want_profile']}. Set hdmi_audio.card in config.json")
    steps = []
    if FAKE:
        FAKE_AUDIO.update(profile=st["want_profile"], sink=st["want_sink"])
    else:
        rc, out = _pactl("set-card-profile", st["card"], st["want_profile"])
        steps.append({"cmd": f"set-card-profile {st['card']} {st['want_profile']}", "ok": rc == 0, "out": out})
        time.sleep(0.4)  # give PipeWire a moment to make the HDMI output
        _, sinks = _pactl("list", "short", "sinks")
        sink = _hdmi_sink(st["card"], sinks)
        rc, out = _pactl("set-default-sink", sink)
        steps.append({"cmd": f"set-default-sink {sink}", "ok": rc == 0, "out": out})
    after = audio_state()
    _note_audio(after, why="Fix sound")
    log.info("Sound: Fix sound from YT Buddy -> %s", "HDMI ✓" if after.get("hdmi") else f"still {after.get('sink')}")
    return {**after, "steps": steps, "drops": AUDIO["drops"], "events": list(AUDIO["events"])}


def _note_audio(st: dict, why: str = "") -> None:
    """Log (and remember) every time the output or the card's profile changes, so drops leave a trail."""
    old = AUDIO["state"]
    AUDIO["state"] = st
    if not st.get("ok") or not old or not old.get("ok"):
        return
    if (old["sink"], old["profile"]) == (st["sink"], st["profile"]):
        return
    ev = {"time": time.time(), "sink": [old["sink"], st["sink"]], "profile": [old["profile"], st["profile"]],
          "hdmi": st["hdmi"], "why": why}
    AUDIO["events"].append(ev)
    if old["hdmi"] and not st["hdmi"]:
        AUDIO["drops"] += 1
    log.info("Sound: %s%soutput %s -> %s, card profile %s -> %s", "HDMI LOST: " if old["hdmi"] and not st["hdmi"] else
             "", f"({why}) " if why else "", old["sink"] or "-", st["sink"] or "-", old["profile"] or "-",
             st["profile"] or "-")


def _watch_audio() -> None:
    if IS_WIN:
        return
    while True:
        try:
            _note_audio(audio_state())
        except Exception:
            log.exception("audio watch")
        time.sleep(max(3, float(CFG["hdmi_audio"].get("watch_seconds") or 15)))


def audio_summary() -> Optional[dict]:
    st = AUDIO["state"]
    if IS_WIN or not st:
        return None
    last = next((e["time"] for e in reversed(AUDIO["events"]) if not e["hdmi"]), None)
    return {"hdmi": st.get("hdmi"), "sink": st.get("sink"), "ok": st.get("ok"), "drops": AUDIO["drops"],
            "last_drop": last}


# ---------------------------------------------------------------- 😴 sleep (Linux: suspend through systemd-logind)
# logind decides whether we may: the person logged in at the TV can suspend without a password, but an agent that was
# started over SSH can't. agent/enable-sleep.sh (run once with sudo) settles both that and Wake-on-LAN.
SLEEP: dict[str, Any] = {"at": None, "error": None, "nap": None, "last_ok": None}
FAKE_SLEEP: dict[str, Any] = {"can": "yes", "calls": 0, "slept": 0.0}  # tests
SLEEP_SETUP = "One-time setup needed: ⚙ → Media center → Sleep & wake"


def _logind(method: str, *args: str, timeout: float = 5) -> tuple[int, str]:
    try:
        r = subprocess.run(["gdbus", "call", "--system", "--dest", "org.freedesktop.login1", "--object-path",
                            "/org/freedesktop/login1", "--method", f"org.freedesktop.login1.Manager.{method}", *args],
                           capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout if r.returncode == 0 else r.stderr or r.stdout).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


_can: dict[str, Any] = {"at": 0.0, "v": ""}


def can_sleep(fresh: bool = False) -> str:
    """logind's own answer: yes, challenge (wants a password), no, na (this machine can't), inhibited /
    inhibitor-blocked (a program asked it to stay up). "" when we couldn't ask."""
    if IS_WIN:
        return ""
    if FAKE:
        return FAKE_SLEEP["can"]
    if fresh or time.monotonic() - _can["at"] > 30:
        rc, out = _logind("CanSuspend")
        m = re.search(r"'([\w-]+)'", out) if rc == 0 else None
        _can.update(at=time.monotonic(), v=m.group(1) if m else "")
    return _can["v"]


def _stay_awake_list() -> list[str]:
    """Who's holding a "don't sleep" lock right now."""
    rc, out = _logind("ListInhibitors")
    if rc != 0:
        return []
    # tuples of (what, who, why, mode, uid, pid)
    rows = re.findall(r"\('([^']*)', (?:'([^']*)'|\"([^\"]*)\"), (?:'[^']*'|\"[^\"]*\"), '([\w-]+)', ", out)
    return sorted({a or b for what, a, b, mode in rows if "sleep" in what.split(":") and mode.startswith("block")})


def why_not(can: str) -> Optional[str]:
    """What to tell you when logind won't let us suspend (None = go ahead)."""
    if can == "yes":
        return None
    if can.startswith("challenge"):
        return f"{socket.gethostname()} wants a password before it'll sleep. {SLEEP_SETUP}"
    if can.startswith("inhibit"):
        who = _stay_awake_list() if not FAKE else []
        return f"{', '.join(who) or 'Something'} is keeping {socket.gethostname()} awake. Close it and try again"
    if can == "na":
        return f"{socket.gethostname()} says it doesn't know how to suspend"
    if can == "no":
        return f"{socket.gethostname()} isn't allowed to suspend from here. {SLEEP_SETUP}"
    return "Couldn't ask the system about sleeping (is gdbus installed?)"


def _slept_total() -> float:
    """Seconds this machine has spent suspended since it booted: one clock keeps counting in its sleep, one doesn't."""
    if FAKE:
        return FAKE_SLEEP["slept"]
    return time.clock_gettime(time.CLOCK_BOOTTIME) - time.clock_gettime(time.CLOCK_MONOTONIC)


def _hush() -> None:
    """Pause whatever's playing, so nothing blares at 3am when it wakes up. Movies remember their spot."""
    st = VLC_.status()
    if st and st.get("state") == "playing":
        if VLC_.current and st.get("length"):
            WATCHED.note(VLC_.current, st["time"], st["length"], force=True)
        VLC_.call("pl_forcepause")
    media_pause()


def go_to_sleep() -> bool:
    SLEEP.update(at=None, error=None)
    try:
        _hush()
        time.sleep(0.3)  # players let go of their "stay awake" locks
    except Exception:
        log.exception("pausing before sleep")
    no = why_not(can_sleep(fresh=True))
    if not no:
        log.info("Sleep: good night")
        SLEEP["last_ok"] = (audio_summary() or {}).get("hdmi")
        if FAKE:
            FAKE_SLEEP["calls"] += 1
            return True
        rc, out = _logind("Suspend", "false", timeout=30)
        if rc == 0:
            return True
        no = f"Couldn't suspend: {out[-200:]}"
    log.warning("Sleep: %s", no)
    SLEEP["error"] = {"time": time.time(), "why": no}
    return False


def _woke(slept: float) -> None:
    """Morning! Works however it was put to sleep or woken (YT Buddy, the power button, a menu)."""
    log.info("Sleep: awake again after %d minutes", slept / 60)
    SLEEP.update(nap={"slept": round(slept), "woke_at": time.time()}, at=None, error=None)
    if FAKE:
        return
    WIN._run("xset", "s", "reset")
    was_hdmi = SLEEP["last_ok"]
    SLEEP["last_ok"] = None
    if was_hdmi is False:
        return  # it wasn't on the TV before the nap either: leave it alone
    for _ in range(4):  # the TV takes a moment to say hello over HDMI
        time.sleep(3)
        st = audio_state()
        if not st.get("ok") or not st.get("card"):
            continue
        if not st["hdmi"]:
            log.info("Sleep: the sound woke up on the wrong side of the bed; putting it back on the TV")
            fix_audio()


def _watch_sleep() -> None:
    if IS_WIN:
        return
    before = _slept_total()
    while True:
        time.sleep(0.05 if FAKE else 0.5)
        try:
            now = _slept_total()
            if now - before > 2:
                before, nap = now, now - before
                threading.Thread(target=_woke, args=(nap,), daemon=True).start()
                SLEEP["at"] = None  # a timer that ran out while we were out has had its wish
                continue
            before = now
            if SLEEP["at"] and time.time() >= SLEEP["at"]:
                go_to_sleep()
        except Exception:
            log.exception("sleep watch")


_net: dict[str, Any] = {"at": 0.0, "v": None}


def net_info() -> Optional[dict]:
    """The network card YT Buddy reaches us on: what a wake-up packet needs (its MAC and network), and whether the
    card is set to listen for one. YT Buddy remembers this for when we're asleep and can't answer."""
    if IS_WIN:
        return None
    if _net["v"] and time.monotonic() - _net["at"] < 20:
        return _net["v"]
    try:
        import fcntl
        import struct
        rows = [ln.split() for ln in Path("/proc/net/route").read_text().splitlines()[1:]]
        routes = sorted((int(r[6]), r[0]) for r in rows if r[1] == "00000000" and r[7] == "00000000")
        if not routes:
            return None
        dev = routes[0][1]
        base = Path("/sys/class/net") / dev
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            ask = lambda what: socket.inet_ntoa(fcntl.ioctl(s.fileno(), what, struct.pack("256s", dev[:15].encode()))[20:24])
            ip, mask = ask(0x8915), ask(0x891B)  # SIOCGIFADDR, SIOCGIFNETMASK
        try:  # the kernel's "may this card wake the machine" switch, which is what `ethtool -s <card> wol g` flips
            wol = (base / "device/power/wakeup").read_text().strip() == "enabled"
        except OSError:
            wol = None
        _net.update(at=time.monotonic(), v={"dev": dev, "mac": (base / "address").read_text().strip(), "ip": ip,
                                            "mask": mask, "wired": not (base / "wireless").exists(), "wol": wol})
    except (OSError, ValueError, IndexError):
        log.debug("net info", exc_info=True)
    return _net["v"]


def sleep_summary() -> dict:
    return {"supported": not IS_WIN, "can": can_sleep(), "at": SLEEP["at"], "error": SLEEP["error"], "nap": SLEEP["nap"]}


def apply_mutes(front: str) -> None:
    """Whatever's on screen gets sound; the other screens in mute_hidden get hushed."""
    wins = None if IS_WIN else WIN.windows()
    on_exe = mixer_name(front, wins)
    for name in CFG.get("mute_hidden", []):
        exe = mixer_name(name, wins)
        if name == front:
            set_mute(name, False, exe)
        elif exe and exe != on_exe:  # never mute the browser we're switching to (same app = same mixer slot)
            set_mute(name, True, exe)


def _poll_progress() -> None:
    """Every few seconds, note how far into the movie we are (for resume + "watched")."""
    while True:
        time.sleep(5)
        try:
            if not VLC_.current:
                continue
            st = VLC_.status()
            if st and st["length"] and st["state"] in ("playing", "paused"):
                WATCHED.note(VLC_.current, st["time"], st["length"])
        except Exception:
            log.exception("progress poll")


# ---------------------------------------------------------------- movies
TAGS = re.compile(r"\b(2160p|1080p|720p|480p|4k|uhd|hdr\d*|dv|x26[45]|h\.?26[45]|hevc|avc|bluray|blu-ray|brrip|bdrip|"
                  r"web-?dl|webrip|web|hdtv|dvdrip|remux|aac\d?|ac3|dts(-hd)?|truehd|atmos|10bit|proper|repack|"
                  r"extended|unrated|remastered|imax|yify|yts|rarbg)\b.*$", re.I)


# x265/HEVC files: older graphics (Gus's HD 3000) can't decode these in hardware, so they may stutter. YT Buddy marks them.
HEVC = re.compile(r"x\.?265|hevc|h\.?265", re.I)


def nice_title(stem: str) -> tuple[str, Optional[int]]:
    """"The.Thing.1982.1080p.BluRay.x264" -> ("The Thing", 1982)."""
    s = re.sub(r"^\s*[\[(]?[A-Za-z0-9]+(?:rg\d*|265|264)[\])]?\s+-\s+", "", stem, flags=re.I)  # "GalaxyRG265 - " up front
    s = re.sub(r"[._]+", " ", s)
    s = re.sub(r"\[[^\]]*\]", " ", s)
    year = None
    # the last year-looking number that isn't the very start of the title ("2001 A Space Odyssey 1968")
    years = [m for m in re.finditer(r"\(?\b((?:19|20)\d{2})\b\)?", s) if m.start() > 0 and int(m.group(1)) <= time.localtime().tm_year + 1]
    if years:
        m = years[-1]
        year, s = int(m.group(1)), s[:m.start()]
    s = TAGS.sub("", s)
    s = re.sub(r"\s{2,}", " ", s).strip(" -(")
    return (s or stem), year


def _art(f: Path) -> Optional[Path]:
    for ext in ART_EXT:
        for cand in (f.with_suffix(ext), f.with_name(f.stem + "-poster" + ext)):
            if cand.exists():
                return cand
    folder = f.parent
    if folder.parent != folder:
        for name in ART_NAMES:
            for ext in ART_EXT:
                cand = folder / (name + ext)
                if cand.exists():
                    return cand
    return None


_cache: dict[str, Any] = {"at": 0.0, "movies": []}


def scan(force: bool = False) -> list[dict]:
    if not force and time.time() - _cache["at"] < 60:
        return _cache["movies"]
    movies = []
    for i, root in enumerate(CFG["movie_folders"]):
        rootp = Path(root)
        if not rootp.is_dir():
            log.warning("Movie folder not found: %s", root)
            continue
        for dirpath, dirs, files in os.walk(rootp):
            dirs[:] = [d for d in dirs if not d.startswith((".", "$")) and d.lower() not in
                       ("sample", "samples", "extras", "featurettes", "system volume information", "windows", "lost+found",
                        "program files", "program files (x86)", "programdata", "appdata")]
            for fn in files:
                f = Path(dirpath) / fn
                if f.suffix.lower() not in VIDEO_EXT or "sample" in f.stem.lower():
                    continue
                try:
                    stt = f.stat()
                except OSError:
                    continue
                if stt.st_size < 50_000_000:  # skip trailers and junk under 50 MB
                    continue
                rel = f.relative_to(rootp).as_posix()
                # a movie in its own folder ("Jaws (1975)/jaws.mkv") gets the folder's name
                stem = f.stem
                if f.parent != rootp and (len(re.sub(r"[^A-Za-z]", "", stem)) < 3 or
                                          (nice_title(f.parent.name)[1] and not nice_title(stem)[1])):
                    stem = f.parent.name
                title, year = nice_title(stem)
                if not year and f.parent != rootp:
                    _, year = nice_title(f.parent.name)
                movies.append({"id": f"{i}/{rel}", "title": title, "year": year, "size": stt.st_size,
                               "hevc": bool(HEVC.search(fn)),
                               "added": stt.st_mtime, "art": bool(_art(f)), "folder": f.parent.name if f.parent != rootp else ""})
    movies.sort(key=lambda m: m["title"].lower())
    _cache.update(at=time.time(), movies=movies)
    return movies


def key_for_path(path: str) -> Optional[str]:
    """A file's movie id ("<folder #>/<relative path>"), if it's in one of the movie folders."""
    try:
        f = Path(path).resolve()
    except (OSError, ValueError):
        return None
    for i, root in enumerate(CFG.get("movie_folders") or []):
        try:
            return f"{i}/{f.relative_to(Path(root).resolve()).as_posix()}"
        except (ValueError, OSError):
            continue
    return None


def clean_title(name: str) -> tuple[str, Optional[int]]:
    """A file name as the shelf would show it: "GalaxyRG265 - Django.Unchained.2012.1080p.mkv" -> ("Django Unchained", 2012)."""
    return nice_title(Path(name).stem if Path(name).suffix.lower() in VIDEO_EXT else name)


def resolve(mid: str) -> Path:
    """Movie id -> real file, refusing anything outside the movie folders."""
    try:
        i, rel = mid.split("/", 1)
        root = Path(CFG["movie_folders"][int(i)]).resolve()
    except (ValueError, IndexError):
        raise HTTPException(404, "No such movie")
    p = (root / rel).resolve()
    if root not in p.parents or not p.is_file():
        raise HTTPException(404, "No such movie")
    return p


# ---------------------------------------------------------------- 📁 folder picker (YT Buddy browses, you pick)
SKIP_DIRS = {"lost+found", "system volume information", "$recycle.bin", "@eadir", "#recycle", "proc", "sys"}


def browse_roots() -> list[str]:
    roots = [r for r in (CFG.get("browse_roots") or []) if r]
    if IS_WIN:
        if not roots:
            roots = [f"{c}:\\" for c in "CDEFGHIJKLMNOPQRSTUVWXYZ" if os.path.isdir(f"{c}:\\")]
        return roots
    # Network drives go under /mnt. USB drives land under /media/<you> on Ubuntu, but under /run/media/<you> when
    # udisks is set up that way (Gus does that), so both are always on the list.
    user = os.environ.get("USER") or Path.home().name
    for r in ("/mnt", "/media", f"/run/media/{user}"):
        if r not in roots:
            roots.append(r)
    return roots


def _real(p: str) -> str:
    """The path as written, tidied (".." folded away). Links aren't followed on purpose: a link you put inside /mnt or
    /media (say /media/MyDrive -> /run/media/you/MyDrive) counts as being there, so the picker can walk into it."""
    return os.path.normcase(os.path.abspath(p))


def _under(path: str, root: str) -> bool:
    rp, rr = _real(path), _real(root)
    return rp == rr or rp.startswith(rr.rstrip(os.sep) + os.sep)


def inside_roots(path: str, extra: Optional[list[str]] = None) -> bool:
    """True if path (after following links) is one of the roots or under one. extra = also allowed (saved folders)."""
    return any(_under(path, root) for root in browse_roots() + (extra or []))


def root_of(path: str) -> Optional[str]:
    """The (deepest) browse root this path sits under, for breadcrumbs and the Up button."""
    return max((r for r in browse_roots() if _under(path, r)), key=len, default=None)


def _timed(fn, seconds: float, what: str):
    """Run fn in a side thread: a network mount that's gone away can make listing a folder hang for minutes."""
    box: dict[str, Any] = {}

    def run():
        try:
            box["v"] = fn()
        except BaseException as e:  # noqa: BLE001 - handed back to the caller
            box["e"] = e
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(seconds)
    if t.is_alive():
        raise HTTPException(504, f"{what} isn't answering (network drive asleep or unplugged?)")
    if "e" in box:
        raise box["e"]
    return box["v"]


def _count_videos(top: str, max_entries: int = 4000, max_depth: int = 3, seconds: float = 2.5) -> tuple[int, bool]:
    """Roughly how many movies are in here (a few folders deep). Gives up early on huge trees: (count, gave_up)."""
    n, seen, until = 0, 0, time.time() + seconds
    stack = [(top, 0)]
    while stack:
        d, depth = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    seen += 1
                    if seen > max_entries or time.time() > until:
                        return n, True
                    try:
                        if e.is_dir(follow_symlinks=False):
                            if depth < max_depth and not e.name.startswith((".", "$")) and e.name.lower() not in SKIP_DIRS:
                                stack.append((e.path, depth + 1))
                        elif os.path.splitext(e.name)[1].lower() in VIDEO_EXT and "sample" not in e.name.lower():
                            n += 1
                    except OSError:
                        continue
        except OSError:
            continue
    return n, False


def list_folder(path: Optional[str]) -> dict:
    roots = browse_roots()
    saved = CFG.get("movie_folders") or []
    if not path:  # the top: the roots themselves
        dirs = [{"name": r, "path": r, "saved": r in saved} for r in roots if os.path.isdir(r)]
        return {"path": None, "parent": None, "dirs": dirs, "videos": None, "roots": roots, "saved": False,
                "crumbs": []}
    path = os.path.normpath(path)
    if not inside_roots(path):
        raise HTTPException(403, "That's outside the folders YT Buddy may look in (browse_roots in config.json)")
    if not os.path.isdir(path):
        raise HTTPException(404, "That folder's gone. Unplugged, maybe?")

    def work():
        dirs = []
        with os.scandir(path) as it:
            for e in it:
                if e.name.startswith((".", "$")) or e.name.lower() in SKIP_DIRS:
                    continue
                try:
                    if e.is_dir():  # follows links too (a link you made in /media to a drive mounted elsewhere)
                        dirs.append({"name": e.name, "path": e.path, "saved": e.path in saved})
                except OSError:
                    continue
        dirs.sort(key=lambda d: d["name"].lower())
        count, more = _count_videos(path)
        return dirs[:500], count, more
    try:
        dirs, count, more = _timed(work, 8, os.path.basename(path) or path)
    except PermissionError:
        raise HTTPException(403, "Not allowed to look in there (permissions)")
    except OSError as e:
        raise HTTPException(500, f"Couldn't open that folder: {e.strerror or e}")
    # breadcrumbs from the root we're under down to here
    root = root_of(path)
    crumbs, parent = [], None
    if root:
        cur = path
        while True:
            crumbs.insert(0, {"name": os.path.basename(cur.rstrip(os.sep)) or cur, "path": cur})
            up = os.path.dirname(cur)
            if _real(cur) == _real(root) or up == cur or not _under(up, root):
                break
            cur = up
        if crumbs:
            crumbs[0]["name"] = root
        parent = os.path.dirname(path) if _real(path) != _real(root) else None
    return {"path": path, "parent": parent, "dirs": dirs, "videos": count, "videos_more": more, "roots": roots,
            "saved": path in saved, "crumbs": crumbs}


def set_movie_folders(folders: list[str]) -> list[str]:
    """Save new movie folders. Progress follows its folder: a folder you remove keeps its progress tucked away
    ("@<folder>|<file>") and gets it back if you pick that folder again."""
    old = list(CFG.get("movie_folders") or [])
    new: list[str] = []
    for f in folders:
        f = os.path.normpath(f.strip()) if f and f.strip() else ""
        if not f or f in new:
            continue
        if not inside_roots(f, extra=old):
            raise HTTPException(403, f"{f} is outside the folders YT Buddy may look in")
        if not os.path.isdir(f) and f not in old:
            raise HTTPException(404, f"{f} isn't there")
        new.append(f)
    if len(new) > 12:
        raise HTTPException(400, "That's a lot of shelves. Twelve at most.")
    with _lock:
        def rekey(key: str) -> str:
            if key.startswith("@"):
                folder, _, rel = key[1:].partition("|")
                return f"{new.index(folder)}/{rel}" if folder in new else key
            i, _, rel = key.partition("/")
            try:
                folder = old[int(i)]
            except (ValueError, IndexError):
                return key
            return f"{new.index(folder)}/{rel}" if folder in new else f"@{folder}|{rel}"
        WATCHED.data = {rekey(k): v for k, v in WATCHED.data.items()}
        WATCHED.save()
        if VLC_.current:
            VLC_.current = rekey(VLC_.current)
        CFG["movie_folders"] = new
        save_config(CFG)
    log.info("Movie folders now: %s", new)
    _cache["at"] = 0.0
    return new


def _start_screens() -> None:
    """Linux: open YouTube (and anything else in start_screens) after login, so YT Buddy always has its TV tab."""
    names = CFG.get("start_screens") or []
    if not names or FAKE:
        return
    time.sleep(float(CFG.get("start_delay", 6)))  # let the desktop finish coming up
    for name in names:
        screen = CFG["screens"].get(name) or {}
        if screen.get("launch") and not find_window(name):
            log.info("Opening %s at startup", name)
            try:
                spawn(launch_args(screen))
                time.sleep(4)
            except OSError as e:
                log.warning("Couldn't open %s: %s", name, e)


# ---------------------------------------------------------------- API
@asynccontextmanager
async def lifespan(_app):
    threading.Thread(target=_ensure_pycaw, daemon=True).start()
    threading.Thread(target=_start_screens, daemon=True).start()
    threading.Thread(target=_poll_progress, daemon=True).start()
    threading.Thread(target=_watch_audio, daemon=True).start()
    threading.Thread(target=_watch_sleep, daemon=True).start()
    threading.Thread(target=scan, daemon=True).start()
    log.info("YT Buddy agent v%s listening on port %s (%s)", VERSION, CFG["port"], "Windows" if IS_WIN else "Linux")
    yield


app = FastAPI(title="YT Buddy agent", version=str(VERSION), lifespan=lifespan)


def auth(x_agent_key: str = Header(default="")) -> None:
    if not hmac.compare_digest(x_agent_key.encode(), CFG["key"].encode()):
        raise HTTPException(401, "Wrong or missing X-Agent-Key")


def screens_out(wins: list[dict]) -> list[dict]:
    out = []
    for name, s in CFG["screens"].items():
        w = find_window(name, wins)
        out.append({"name": name, "label": s.get("label", name), "icon": s.get("icon", ""),
                    "exe": s.get("exe", ""), "title": s.get("title", ""), "running": bool(w),
                    "front": bool(w and w["front"]), "window": w["title"] if w else None,
                    "muted": MUTED.get(name, False)})
    return out


@app.get("/status", dependencies=[Depends(auth)])
def status():
    wins = WIN.windows()
    vlc = VLC_.status()
    movie = None
    if vlc:
        m = next((m for m in _cache["movies"] if m["id"] == VLC_.current), None) if VLC_.current else None
        movie = {**(m or {}), **vlc}
        if m:  # one of ours: the shelf's tidy title and year
            movie["title"], movie["year"] = m["title"], m.get("year")
        elif vlc.get("file") or vlc.get("title"):  # something else VLC has open: tidy its name the same way
            movie["title"], movie["year"] = clean_title(vlc.get("file") or vlc["title"])
    return {"version": VERSION, "hostname": os.environ.get("COMPUTERNAME") or socket.gethostname(),
            "os": "windows" if IS_WIN else "linux", "front": front_screen(wins),
            "screens": screens_out(wins), "vlc": movie or vlc, "audio": audio_summary(),
            "sleep": sleep_summary(), "net": net_info(), "time": time.time()}


@app.get("/windows", dependencies=[Depends(auth)])
def windows():
    """Every window open right now, so you can pick which one is which screen."""
    return [{k: w[k] for k in ("title", "exe", "front")} for w in WIN.windows()]


class ScreenBody(BaseModel):
    exe: Optional[str] = None
    title: Optional[str] = None
    label: Optional[str] = None
    icon: Optional[str] = None
    launch: Optional[list[str]] = None


@app.post("/screens/{name}", dependencies=[Depends(auth)])
def set_screen(name: str, b: ScreenBody):
    if not re.fullmatch(r"[a-z0-9_-]{1,20}", name):
        raise HTTPException(400, "Screen names are short lowercase words")
    with _lock:
        s = CFG["screens"].setdefault(name, {"label": name, "icon": "🖥️"})
        for k, v in b.model_dump(exclude_none=True).items():
            s[k] = v.lower() if k == "exe" else v
        save_config(CFG)
    return status()


@app.post("/focus/{name}", dependencies=[Depends(auth)])
def focus(name: str):
    screen = CFG["screens"].get(name)
    if not screen:
        raise HTTPException(404, f"No screen called {name}")
    wins = WIN.windows()
    leaving = front_screen(wins)
    if CFG.get("pause_movie_on_switch") and name != "movies" and leaving == "movies":
        VLC_.call("pl_forcepause")
    paused = pause_on_leave(leaving, name, wins)
    w = find_window(name, wins)
    if not w and screen.get("launch"):
        log.info("Starting %s: %s", name, launch_args(screen))
        try:
            spawn(launch_args(screen))
        except OSError as e:
            raise HTTPException(500, f"Couldn't start {screen.get('label', name)}: {e}")
        for _ in range(60):  # a first start from Gus's slow disk can take a while
            time.sleep(0.25)
            w = find_window(name)
            if w:
                break
    if not w:
        raise HTTPException(404, f"{screen.get('label', name)} isn't open" + ("" if screen.get("launch") else " (and there's no launch command for it)"))
    ok = WIN.focus(w["hwnd"])
    apply_mutes(name)
    if name == "movies":
        VLC_.call("pl_forceresume")
    resumed = resume_on_return(name)
    label = lambda n: (CFG["screens"].get(n) or {}).get("label", n)
    return {"ok": ok, "paused": label(paused) if paused else None, "resumed": label(name) if resumed else None,
            **status()}


@app.post("/media/pause", dependencies=[Depends(auth)])
def media_pause():
    """🙈 Pause everything: stop the browser screens too (YouTube TV). Not picked back up on the next switch."""
    wins = [] if IS_WIN else WIN.windows()
    done = []
    for name in CFG["screens"]:
        if name == "movies" or IS_WIN:
            continue
        if playback(name, wins) == "Playing" and media(name, "Pause", wins):
            done.append(name)
        PAUSED_BY_US.discard(name)
    return {"paused": done}


@app.get("/movies", dependencies=[Depends(auth)])
def movies(refresh: bool = False):
    out = []
    for m in scan(refresh):
        w = WATCHED.data.get(m["id"]) or {}
        out.append({**m, "pos": w.get("pos", 0), "len": w.get("len", 0), "done": w.get("done", False),
                    "last": w.get("last", 0), "plays": w.get("plays", 0)})
    folders = CFG["movie_folders"]
    return {"movies": out, "folders": folders, "missing": [f for f in folders if not os.path.isdir(f)],
            "roots": browse_roots(), "playing": VLC_.current}


@app.get("/folders", dependencies=[Depends(auth)])
def folders(path: Optional[str] = None):
    """📁 One folder's subfolders (or the browse roots), for picking where the movies live."""
    return list_folder(path)


class FoldersBody(BaseModel):
    folders: list[str]


@app.post("/movies/folders", dependencies=[Depends(auth)])
def save_folders(b: FoldersBody):
    set_movie_folders(b.folders)
    return movies(refresh=True)


@app.get("/movies/art", dependencies=[Depends(auth)])
def movie_art(id: str):
    a = _art(resolve(id))
    if not a:
        raise HTTPException(404, "No poster")
    return FileResponse(a, headers={"Cache-Control": "max-age=86400"})


class PlayBody(BaseModel):
    id: Optional[str] = None
    from_start: bool = False
    surprise: bool = False  # 🎲 pick something unwatched for me


@app.post("/movies/play", dependencies=[Depends(auth)])
def play(b: PlayBody):
    mid = b.id
    if b.surprise or not mid:
        pool = [m for m in scan() if not (WATCHED.data.get(m["id"]) or {}).get("done")] or scan()
        if not pool:
            raise HTTPException(404, "No movies found. Pick a folder in YT Buddy: Movies → 📁")
        mid = random.choice(pool)["id"]
    path = resolve(mid)
    w = WATCHED.data.get(mid) or {}
    start = None if b.from_start or w.get("done") else w.get("pos")
    WATCHED.started(mid)
    try:  # a movie is a switch too: pause YouTube TV (and anything else in pause_on_leave) on the way
        wins = WIN.windows()
        pause_on_leave(front_screen(wins), "movies", wins)
    except Exception:
        log.exception("pausing on the way to a movie")
    apply_mutes("movies")
    VLC_.play(path, mid, start)
    return {"id": mid, "resumed_at": start, **status()}


class DoneBody(BaseModel):
    id: str
    done: bool = True


@app.post("/movies/watched", dependencies=[Depends(auth)])
def mark_watched(b: DoneBody):
    resolve(b.id)
    WATCHED.set_done(b.id, b.done)
    return {"ok": True}


class VlcBody(BaseModel):
    val: Optional[float] = None


@app.post("/vlc/{cmd}", dependencies=[Depends(auth)])
def vlc(cmd: str, b: Optional[VlcBody] = None):
    """toggle | play | pause | stop | seek (val = seconds) | skip (val = ± seconds) | volume (0-125)
    | subtitle (val = track id, -1 = off) | audio (val = track id) | fullscreen"""
    v = b.val if b else None
    st = VLC_.status()
    if st is None:
        raise HTTPException(409, "VLC isn't running")
    if cmd == "toggle":
        VLC_.call("pl_pause")
    elif cmd == "play":
        VLC_.call("pl_forceresume")
    elif cmd == "pause":
        VLC_.call("pl_forcepause")
    elif cmd == "stop":
        if VLC_.current:
            WATCHED.note(VLC_.current, st["time"], st["length"], force=True)
        VLC_.call("pl_stop")
    elif cmd == "seek" and v is not None:
        VLC_.call("seek", val=str(int(max(0, v))))
    elif cmd == "skip" and v is not None:
        VLC_.call("seek", val=f"{int(v):+d}")
    elif cmd == "volume" and v is not None:
        VLC_.call("volume", val=str(int(max(0, min(125, v)) * 2.56)))
    elif cmd == "subtitle" and v is not None:
        VLC_.call("subtitle_track", val=str(int(v)))
    elif cmd == "audio" and v is not None:
        VLC_.call("audio_track", val=str(int(v)))
    elif cmd == "fullscreen":
        VLC_.call("fullscreen")
    else:
        raise HTTPException(400, f"Don't know how to {cmd}")
    time.sleep(0.15)
    return VLC_.status()


@app.get("/audio", dependencies=[Depends(auth)])
def audio():
    """Where the sound is going, plus the last few output changes (Linux)."""
    st = audio_state()
    if st.get("ok"):
        _note_audio(st)
    return {**st, "drops": AUDIO["drops"], "events": list(AUDIO["events"])}


@app.post("/audio/fix", dependencies=[Depends(auth)])
def audio_fix():
    """🔊 Put the sound back on the TV: card profile to HDMI, HDMI to the default output."""
    return fix_audio()


class SleepBody(BaseModel):
    minutes: float = 0  # 0 = now (a second from now, so this answer gets out first)


@app.post("/sleep", dependencies=[Depends(auth)])
def sleep_now(b: SleepBody):
    """😴 Suspend now, or in so many minutes. Everything gets paused first."""
    if IS_WIN:
        raise HTTPException(409, "Sleep is for the Linux media center")
    if not 0 <= b.minutes <= 24 * 60:
        raise HTTPException(400, "Between now and a day from now, please")
    can = can_sleep(fresh=True)
    if not can.startswith("inhibit"):  # those may be gone once everything's paused; go_to_sleep looks again
        no = why_not(can)
        if no:
            raise HTTPException(409, no)
    SLEEP.update(at=time.time() + (b.minutes * 60 or 1), error=None)
    log.info("Sleep: %s", f"in {b.minutes:g} minutes" if b.minutes else "now")
    return {"ok": True, **sleep_summary()}


@app.post("/sleep/cancel", dependencies=[Depends(auth)])
def sleep_cancel():
    SLEEP["at"] = None
    return {"ok": True, **sleep_summary()}


# ---------------------------------------------------------------- self-update (YT Buddy pushes its copy of this file)
@app.post("/agent/update", dependencies=[Depends(auth)])
async def self_update(request: Request):
    code = (await request.body()).decode("utf-8")
    m = re.search(r"^VERSION = (\d+)", code, re.M)
    if not m:
        raise HTTPException(400, "That doesn't look like mc_agent.py")
    try:
        compile(code, "mc_agent.py", "exec")
    except SyntaxError as e:
        raise HTTPException(400, f"New version doesn't compile: {e}")
    me = Path(__file__).resolve()
    me.with_suffix(".py.bak").write_bytes(me.read_bytes())
    me.write_text(code, encoding="utf-8")
    log.info("Updated to v%s; restarting", m.group(1))
    threading.Thread(target=_restart, daemon=True).start()
    return {"ok": True, "version": int(m.group(1))}


def _restart() -> None:
    time.sleep(0.7)
    if os.environ.get("YTB_AGENT_SUPERVISED"):  # Linux run.sh starts us again (and picks up the new file)
        os._exit(0)
    flags = 0x00000008 | 0x00000200 if IS_WIN else 0  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--wait-for-port"], creationflags=flags, close_fds=True,
                     start_new_session=not IS_WIN)
    os._exit(0)


def main() -> None:
    import uvicorn
    if "--wait-for-port" in sys.argv:  # after a self-update, the old copy may still be letting go of the port
        for _ in range(40):
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", CFG["port"])) != 0:
                    break
            time.sleep(0.25)
    if "--show-key" in sys.argv:
        print(CFG["key"])
        return
    uvicorn.run(app, host=CFG.get("host", "0.0.0.0"), port=int(CFG["port"]), log_level="warning",
                log_config=None)


if __name__ == "__main__":
    main()
