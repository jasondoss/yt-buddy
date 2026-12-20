"""YT Buddy: a web remote for a youtube.com/tv tab."""

import asyncio
import json
import time
import logging
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from typing import Optional

from .lounge import LoungeManager
from .search import search as yt_search
from .channels import _short_views, debug_live, get_channel, resolve_channel, subs_feed, video_details
from . import mc

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("pyytlounge").setLevel(logging.WARNING)

STATIC = Path(__file__).resolve().parent / "static"
mgr = LoungeManager()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await mgr.start()
    mgr.resolver = lambda url: resolve_channel(mgr._http, url)
    mgr.details = lambda vid: video_details(mgr._http, vid)
    if mgr.status.get("video_id"):
        asyncio.create_task(mgr._load_details(mgr.status["video_id"]))
    yield
    await mgr.stop()


app = FastAPI(title="YT Buddy", lifespan=lifespan)
mc.mgr = mgr
app.include_router(mc.router)  # the media center agent: switch screens, movies in VLC
app.mount("/static", StaticFiles(directory=STATIC), name="static")

VID_RE = re.compile(r"(?:v=|youtu\.be/|shorts/|live/|embed/)([A-Za-z0-9_-]{11})")


def parse_video_id(text: str) -> str:
    text = text.strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", text):
        return text
    m = VID_RE.search(text)
    if not m:
        raise HTTPException(400, "Couldn't find a video ID in that")
    return m.group(1)


async def run(coro):
    try:
        await coro
    except ConnectionError as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"TV didn't accept that: {e}")
    return await status()


class PairBody(BaseModel):
    code: str

class SeekBody(BaseModel):
    seconds: float

class VolumeBody(BaseModel):
    volume: int

class VideoBody(BaseModel):
    url: str
    queue: bool = False

class DpadBody(BaseModel):
    key: str


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    # browsers ask for this before reading the page; the SVG works in all current ones
    return FileResponse(STATIC / "icons" / "favicon.svg", media_type="image/svg+xml")


@app.get("/api/status")
async def status():
    st = dict(mgr.status)
    st["queue"] = mgr.titles(mgr.status["queue"])
    st["up_next"] = mgr.titles([mgr.status["up_next"]])[0] if mgr.status.get("up_next") else None
    return st


@app.post("/api/pair")
async def pair(b: PairBody):
    return await run(mgr.pair(b.code))


@app.post("/api/unpair")
async def unpair():
    return await run(mgr.unpair())


@app.post("/api/reconnect")
async def reconnect():
    mgr.reconnect()
    return mgr.status


@app.post("/api/nudge")
async def nudge():
    """The app is open and in use: if the TV link is down, try again now rather than waiting out the backoff."""
    mgr.nudge()
    return {"ok": True}


@app.post("/api/cmd/{name}")
async def cmd(name: str):
    if name == "toggle":
        return await run(mgr.toggle())
    return await run(mgr.command(name))


@app.post("/api/seek")
async def seek(b: SeekBody):
    return await run(mgr.seek(b.seconds))


@app.post("/api/volume")
async def volume(b: VolumeBody):
    return await run(mgr.volume(b.volume))


@app.get("/api/video/info")
async def video_info(url: str):
    """Everything worth showing about one video from a pasted link: title, channel, length, live/upcoming."""
    vid = parse_video_id(url)
    m = await mgr._lookup_meta(vid)
    try:
        d = await video_details(mgr._http, vid)
    except Exception:
        d = {}
    secs = d.get("length")
    dur = None
    if secs:
        h, mi, se = secs // 3600, secs % 3600 // 60, secs % 60
        dur = f"{h}:{mi:02d}:{se:02d}" if h else f"{mi}:{se:02d}"
    title = m.get("title") or d.get("title")
    if not title:
        raise HTTPException(404, "Couldn't find that video (private or removed?)")
    cid = m.get("channel_id") or d.get("channel_id")
    mgr.remember(vid, title=title, author=m.get("author") or d.get("author"), channel_id=cid)
    views = d.get("views")
    return {"id": vid, "title": title, "channel": m.get("author") or d.get("author"), "channel_id": cid,
            "duration": dur, "live": bool(d.get("live")), "upcoming": bool(d.get("upcoming")),
            "views": _short_views(views) if views is not None and not d.get("live") else None,
            "published": d.get("published"), "thumb": f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg"}


@app.post("/api/video")
async def video(b: VideoBody):
    vid = parse_video_id(b.url)
    return await run(mgr.queue_video(vid) if b.queue else mgr.play_video(vid))


@app.get("/api/search")
async def search(q: str = "", next: Optional[str] = None, time: str = "", sort: str = "", length: str = "",
                 live: str = ""):
    """live: "only" (just streams that are live now) or "hide" (no live or upcoming streams)."""
    q = q.strip()
    if not q and not next:
        raise HTTPException(400, "Type something to search for")
    if live == "only":
        time = "live"
    try:
        res = await yt_search(mgr._http, q, next, time=time, sort=sort, length=length)
    except Exception as e:
        raise HTTPException(502, f"Search failed: {e}")
    if live == "hide":
        res["results"] = [r for r in res["results"] if not r.get("live") and not r.get("upcoming")]
    remember(res["results"])
    return res


def remember(videos: list[dict]) -> None:
    """Pre-fill titles/channels so "now playing" and history are instant and complete."""
    for r in videos:
        mgr.remember(r["id"], title=r.get("title"), author=r.get("channel"), channel_id=r.get("channel_id"))


# ---------- channels ----------
@app.get("/api/channel/{cid}")
async def channel(cid: str, sort: str = "latest"):
    try:
        data = await get_channel(mgr._http, cid, sort="popular" if sort == "popular" else "latest")
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, f"Couldn't load that channel: {e}")
    remember(data["videos"])
    data["favorite"] = cid in mgr.favorites.ids()
    if data["favorite"]:  # keep saved name/avatar fresh
        mgr.favorites.add(cid, data["name"], data.get("avatar"))
    return data


@app.get("/api/debug/live")
async def debug_live_endpoint(channel: str):
    """Troubleshooting: what YouTube says about a channel's live streams. ?channel=@handle or a UC… id."""
    cid = await resolve_channel(mgr._http, channel)
    if not cid:
        raise HTTPException(404, "Couldn't find that channel")
    return await debug_live(mgr._http, cid)


@app.get("/api/resolve")
async def resolve(url: str):
    cid = await resolve_channel(mgr._http, url)
    if not cid:
        raise HTTPException(404, "Couldn't find that channel")
    return {"id": cid}


class FavBody(BaseModel):
    id: str
    name: Optional[str] = None
    avatar: Optional[str] = None
    group: Optional[str] = None


@app.get("/api/favorites")
async def favorites():
    return mgr.favorites.data


@app.post("/api/favorites")
async def add_favorite(b: FavBody):
    if not re.fullmatch(r"UC[A-Za-z0-9_-]{22}", b.id):
        raise HTTPException(400, "Bad channel id")
    mgr.favorites.add(b.id, b.name, b.avatar, b.group)
    return mgr.favorites.data


@app.delete("/api/favorites/{cid}")
async def remove_favorite(cid: str):
    mgr.favorites.remove(cid)
    return mgr.favorites.data


# ---------- channel groups ----------
class GroupBody(BaseModel):
    name: str
    new_name: Optional[str] = None


class OrderBody(BaseModel):
    groups: list[str]


class MoveBody(BaseModel):
    id: str
    group: str = ""
    index: Optional[int] = None


def _subs(fn, *args):
    try:
        fn(*args)
    except KeyError as e:
        raise HTTPException(404, str(e).strip("'"))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return mgr.favorites.snapshot()


@app.get("/api/subs")
async def subs():
    """Saved channels plus their groups, in display order."""
    return mgr.favorites.snapshot()


@app.post("/api/groups")
async def create_group(b: GroupBody):
    return _subs(mgr.favorites.create_group, b.name)


@app.post("/api/groups/rename")
async def rename_group(b: GroupBody):
    return _subs(mgr.favorites.rename_group, b.name, b.new_name or "")


@app.post("/api/groups/delete")
async def delete_group(b: GroupBody):
    return _subs(mgr.favorites.delete_group, b.name)


@app.post("/api/groups/order")
async def order_groups(b: OrderBody):
    return _subs(mgr.favorites.order_groups, b.groups)


@app.post("/api/subs/move")
async def move_channel(b: MoveBody):
    return _subs(mgr.favorites.move, b.id, b.group, b.index)


@app.get("/api/feed")
async def feed(refresh: bool = False):
    res = await subs_feed(mgr._http, mgr.favorites.data, force=refresh)
    remember(res["videos"])
    res["seen_at"] = mgr.state.get("subs_seen_at")
    return res


def _is_new(v: dict, since: float) -> bool:
    # real uploads only: a stream found on a channel's Live tab has no upload time of its own
    return not v.get("live_tab") and (v.get("ts") or 0) > since


@app.get("/api/feed/unseen")
async def feed_unseen():
    """How many uploads from saved channels arrived since you last looked at Subs (for the 🔔)."""
    since = mgr.state.get("subs_seen_at")
    if since is None:  # first time: start counting from now
        since = time.time()
        mgr.state.set("subs_seen_at", since)
    if not mgr.favorites.data:
        return {"count": 0, "seen_at": since}
    try:
        res = await subs_feed(mgr._http, mgr.favorites.data)
    except Exception:
        return {"count": 0, "seen_at": since}
    new = [v for v in res["videos"] if _is_new(v, since)]
    return {"count": len(new), "seen_at": since, "channels": sorted({v.get("channel") or "" for v in new})[:5]}


class SeenBody(BaseModel):
    at: Optional[float] = None


@app.post("/api/feed/seen")
async def feed_seen(b: Optional[SeenBody] = None):
    mgr.state.set("subs_seen_at", (b.at if b and b.at else None) or time.time())
    return {"count": 0, "seen_at": mgr.state.get("subs_seen_at")}


# ---------- save for later ----------
class LaterBody(BaseModel):
    id: str
    title: Optional[str] = None
    channel: Optional[str] = None
    channel_id: Optional[str] = None
    duration: Optional[str] = None


# ---------- ❤️ favorite videos ----------
@app.get("/api/loved")
async def loved():
    return mgr.loved.data


@app.post("/api/loved")
async def add_loved(b: LaterBody):
    vid = parse_video_id(b.id)
    m = mgr.meta.get(vid, {})
    mgr.loved.add(vid, title=b.title or m.get("title"), channel=b.channel or m.get("author"),
                  channel_id=b.channel_id or m.get("channel_id"), duration=b.duration)
    return mgr.loved.data


@app.delete("/api/loved/{vid}")
async def remove_loved(vid: str):
    mgr.loved.remove(vid)
    return mgr.loved.data


# ---------- 🎵 music list ----------
@app.get("/api/music")
async def music():
    return mgr.music.data


@app.post("/api/music")
async def add_music(b: LaterBody):
    vid = parse_video_id(b.id)
    m = mgr.meta.get(vid, {})
    mgr.music.add(vid, title=b.title or m.get("title"), channel=b.channel or m.get("author"),
                  channel_id=b.channel_id or m.get("channel_id"), duration=b.duration)
    return mgr.music.data


@app.delete("/api/music/{vid}")
async def remove_music(vid: str):
    mgr.music.remove(vid)
    return mgr.music.data


@app.get("/api/later")
async def later():
    return mgr.later.data


@app.post("/api/later")
async def add_later(b: LaterBody):
    vid = parse_video_id(b.id)
    m = mgr.meta.get(vid, {})
    mgr.later.add(vid, title=b.title or m.get("title"), channel=b.channel or m.get("author"),
                  channel_id=b.channel_id or m.get("channel_id"), duration=b.duration)
    return mgr.later.data


@app.delete("/api/later/{vid}")
async def remove_later(vid: str):
    mgr.later.remove(vid)
    return mgr.later.data


@app.post("/api/later/clear-watched")
async def clear_watched():
    mgr.later.clear_watched()
    return mgr.later.data


# ---------- dislikes (just for you: YouTube never hears about them) ----------
@app.get("/api/dislikes")
async def dislikes():
    """{video id: level} where 1 = 🤮 and 2 = 💩."""
    return mgr.dislikes.levels()


class DislikeBody(BaseModel):
    title: Optional[str] = None
    channel: Optional[str] = None
    channel_id: Optional[str] = None


@app.post("/api/dislikes/{vid}")
async def dislike(vid: str, level: int = 1, b: Optional[DislikeBody] = None):
    """level 1 = 🤮, 2 = 💩."""
    vid = parse_video_id(vid)
    m, b = mgr.meta.get(vid, {}), b or DislikeBody()
    mgr.dislikes.add(vid, level, title=b.title or m.get("title"), channel=b.channel or m.get("author"),
                     channel_id=b.channel_id or m.get("channel_id"))
    return mgr.dislikes.levels()


@app.get("/api/dislikes/shame")
async def hall_of_shame():
    """Every video you've hurled on, and which channels earned the most."""
    for vid in mgr.dislikes.data:  # fill in anything learned since
        m = mgr.meta.get(vid, {})
        mgr.dislikes.fill(vid, title=m.get("title"), channel=m.get("author"), channel_id=m.get("channel_id"))
    return mgr.dislikes.shame()


@app.delete("/api/dislikes/{vid}")
async def undislike(vid: str):
    mgr.dislikes.remove(vid)
    return mgr.dislikes.levels()


# ---------- history ----------
@app.get("/api/history")
async def history():
    return mgr.history.data


@app.delete("/api/history")
async def clear_history():
    mgr.history.clear()
    return []


@app.delete("/api/history/{played_at}")
async def remove_history(played_at: float):
    mgr.history.remove(played_at)
    return mgr.history.data


class QueueBody(BaseModel):
    ids: list[str]


@app.post("/api/queue/set")
async def set_queue(b: QueueBody):
    """New order for the queue (leave ids out to remove them)."""
    return await run(mgr.set_queue(b.ids))


@app.post("/api/queue/clear")
async def clear_queue():
    return await run(mgr.clear_queue())


class AutoplayBody(BaseModel):
    on: bool


@app.post("/api/autoplay")
async def autoplay(b: AutoplayBody):
    return await run(mgr.set_autoplay(b.on))


@app.post("/api/dpad")
async def dpad(b: DpadBody):
    return await run(mgr.dpad(b.key))


# ---------- updates from the app (the container's yt-buddy-updater does the work, as root) ----------
# The app only writes a request file (check / update) into YTBUDDY_UPDATE_DIR and reads the status the updater leaves.
_ud = os.environ.get("YTBUDDY_UPDATE_DIR", "")
UPDATE_DIR = Path(_ud) if _ud and Path(_ud).is_dir() else None
VERSION_FILE = Path(os.environ.get("YTBUDDY_VERSION_FILE", "/opt/yt-buddy/version"))


def _version() -> Optional[dict]:
    try:
        h, short, subject, date = (VERSION_FILE.read_text().splitlines() + [""] * 4)[:4]
        return {"hash": h, "short": short, "subject": subject, "date": date}
    except OSError:
        return None


# ---------- "Are you still watching?" defense ----------
class KeepBody(BaseModel):
    on: bool


@app.get("/api/keep-playing")
async def keep_playing():
    return {"on": mgr.keep_playing_on(), "saves": mgr.state.get("still_watching_saves", 0)}


@app.post("/api/keep-playing")
async def set_keep_playing(b: KeepBody):
    mgr.state.set("keep_playing", b.on)
    return await keep_playing()


@app.get("/api/update")
async def update_status():
    if UPDATE_DIR is None:
        return {"enabled": False, "version": _version()}
    try:
        st = json.loads((UPDATE_DIR / "status.json").read_text())
    except (OSError, ValueError):
        st = None
    return {"enabled": True, "pending": (UPDATE_DIR / "request").exists(), "status": st, "version": _version()}


@app.post("/api/update/{what}")
async def update_request(what: str):
    if UPDATE_DIR is None:
        raise HTTPException(400, "Updating from the app needs the container install (deploy/install.sh).")
    if what not in ("check", "update"):
        raise HTTPException(404, "Unknown")
    (UPDATE_DIR / "request").write_text(what)
    return {"requested": what}
