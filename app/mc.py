"""The media center agent (agent/mc_agent.py on the media center, Windows or Linux): switch screens, play movies in VLC.

YT Buddy talks to it so the phone never needs the agent's key, and so it can pause YouTube when a movie starts.
Where it is: ⚙ → Media center in the app (saved in state.json), or YTBUDDY_AGENT_URL / YTBUDDY_AGENT_KEY.
"""

import os
import re
from pathlib import Path
from typing import Optional

import aiohttp
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel

AGENT_FILE = Path(__file__).resolve().parent.parent / "agent" / "mc_agent.py"
router = APIRouter(prefix="/api/mc")
mgr = None  # LoungeManager, set by main


def bundled_version() -> Optional[int]:
    try:
        m = re.search(r"^VERSION = (\d+)", AGENT_FILE.read_text(), re.M)
        return int(m.group(1)) if m else None
    except OSError:
        return None


def _conf() -> tuple[str, str]:
    url = mgr.state.get("agent_url") or os.environ.get("YTBUDDY_AGENT_URL") or ""
    key = mgr.state.get("agent_key") or os.environ.get("YTBUDDY_AGENT_KEY") or ""
    return url.rstrip("/"), key


async def agent(method: str, path: str, body=None, raw: bool = False, timeout: float = 15, data=None):
    url, key = _conf()
    if not url:
        raise HTTPException(412, "The media center agent isn't set up: ⚙ → Media center")
    try:
        async with mgr._http.request(method, url + path, json=body, data=data, headers={"X-Agent-Key": key},
                                     timeout=aiohttp.ClientTimeout(total=timeout)) as r:
            if raw:
                if r.status != 200:
                    raise HTTPException(r.status, "Not found")
                return await r.read(), r.headers.get("Content-Type", "application/octet-stream")
            j = await r.json(content_type=None)
            if r.status >= 400:
                raise HTTPException(r.status, (j or {}).get("detail") or f"Agent said {r.status}")
            return j
    except HTTPException:
        raise
    except (aiohttp.ClientError, TimeoutError) as e:
        raise HTTPException(502, f"Can't reach the media center ({e.__class__.__name__}). Is the agent running?")


async def pause_youtube() -> bool:
    """Movie time: hush the youtube.com/tv tab (its audio goes all over the house)."""
    if mgr.status.get("connected") and mgr.status.get("state") in ("playing", "buffering", "ad"):
        try:
            await mgr.command("pause")
            return True
        except Exception:
            pass
    return False


# ---------- setup ----------
class ConfBody(BaseModel):
    url: str
    key: Optional[str] = None


@router.get("/config")
async def get_config():
    url, key = _conf()
    return {"url": url, "has_key": bool(key), "bundled_version": bundled_version()}


@router.post("/config")
async def set_config(b: ConfBody):
    url = b.url.strip().rstrip("/")
    if url and not re.match(r"^https?://", url):
        url = "http://" + url
    if url and not re.search(r":\d+$", url):
        url += ":8095"
    old = (mgr.state.get("agent_url"), mgr.state.get("agent_key"))
    mgr.state.set("agent_url", url)
    if b.key is not None and b.key.strip():
        mgr.state.set("agent_key", b.key.strip())
    if not url:
        return {"url": "", "ok": False}
    try:
        st = await agent("GET", "/status", timeout=6)
    except HTTPException as e:
        if e.status_code == 401:
            mgr.state.set("agent_key", old[1])
            raise HTTPException(401, "The agent didn't accept that key")
        raise
    return {"url": url, "ok": True, "status": st}


# ---------- status ----------
@router.get("/status")
async def status():
    url, _ = _conf()
    if not url:
        return {"enabled": False}
    try:
        st = await agent("GET", "/status", timeout=4)
    except HTTPException as e:
        return {"enabled": True, "online": False, "error": e.detail}
    bv = bundled_version()
    return {"enabled": True, "online": True, **st,
            "agent_update": bool(bv and st.get("version") and bv > st["version"]), "bundled_version": bv}


@router.get("/windows")
async def windows():
    return await agent("GET", "/windows")


class ScreenBody(BaseModel):
    exe: Optional[str] = None
    title: Optional[str] = None
    label: Optional[str] = None
    icon: Optional[str] = None
    launch: Optional[list[str]] = None


@router.post("/screens/{name}")
async def set_screen(name: str, b: ScreenBody):
    return await agent("POST", f"/screens/{name}", b.model_dump(exclude_none=True))


# ---------- switching ----------
@router.post("/focus/{name}")
async def focus(name: str):
    paused = await pause_youtube() if name != "youtube" else False
    res = await agent("POST", f"/focus/{name}", timeout=20)
    res["paused_youtube"] = paused
    if name == "youtube":
        mgr.nudge()  # the YouTube window may have just (re)opened: hook back up to it now, not after the backoff
    return res


@router.post("/panic")
async def panic():
    """🙈 Everything stops. YouTube, the movie, all of it."""
    yt = await pause_youtube()
    try:
        await agent("POST", "/vlc/pause", {}, timeout=4)
        movie = True
    except HTTPException:
        movie = False
    try:  # YouTube TV and other browser screens (agent v11+; older agents just don't have it)
        others = (await agent("POST", "/media/pause", {}, timeout=6)).get("paused") or []
    except HTTPException:
        others = []
    return {"youtube": yt, "movie": movie, "others": others}


# ---------- sound (Linux media center: the TV's HDMI audio sometimes slips back to analog) ----------
@router.get("/audio")
async def audio():
    return await agent("GET", "/audio", timeout=8)


@router.post("/audio/fix")
async def audio_fix():
    return await agent("POST", "/audio/fix", timeout=12)


# ---------- movies ----------
@router.get("/movies")
async def movies(refresh: bool = False):
    return await agent("GET", f"/movies?refresh={'true' if refresh else 'false'}", timeout=60)


# 📁 picking the movie folders from the app (agent v12+)
NEEDS_V12 = "Folder picking needs a newer agent: ⚙ → Media center → Update agent"


@router.get("/folders")
async def folders(path: Optional[str] = None):
    from urllib.parse import quote
    try:
        return await agent("GET", "/folders" + (f"?path={quote(path)}" if path else ""), timeout=20)
    except HTTPException as e:
        if e.status_code == 404 and e.detail in ("Not Found", "Agent said 404"):
            raise HTTPException(426, NEEDS_V12)
        raise


class FoldersBody(BaseModel):
    folders: list[str]


@router.post("/folders")
async def set_folders(b: FoldersBody):
    try:
        return await agent("POST", "/movies/folders", b.model_dump(), timeout=90)
    except HTTPException as e:
        if e.status_code in (404, 405) and e.detail in ("Not Found", "Method Not Allowed", "Agent said 404"):
            raise HTTPException(426, NEEDS_V12)
        raise


@router.get("/art")
async def art(id: str):
    from urllib.parse import quote
    data, ctype = await agent("GET", f"/movies/art?id={quote(id)}", raw=True)
    return Response(data, media_type=ctype, headers={"Cache-Control": "max-age=86400"})


class PlayBody(BaseModel):
    id: Optional[str] = None
    from_start: bool = False
    surprise: bool = False


@router.post("/play")
async def play(b: PlayBody):
    paused = await pause_youtube()
    res = await agent("POST", "/movies/play", b.model_dump(), timeout=30)
    res["paused_youtube"] = paused
    return res


class DoneBody(BaseModel):
    id: str
    done: bool = True


@router.post("/watched")
async def watched(b: DoneBody):
    return await agent("POST", "/movies/watched", b.model_dump())


class VlcBody(BaseModel):
    val: Optional[float] = None


@router.post("/vlc/{cmd}")
async def vlc(cmd: str, b: Optional[VlcBody] = None):
    if cmd in ("toggle", "play"):
        await pause_youtube()
    return await agent("POST", f"/vlc/{cmd}", (b or VlcBody()).model_dump())


# ---------- keeping the agent up to date (YT Buddy ships the newest copy in agent/) ----------
@router.post("/agent-update")
async def agent_update(request: Request):
    try:
        code = AGENT_FILE.read_bytes()
    except OSError:
        raise HTTPException(500, "This YT Buddy has no agent/mc_agent.py to send")
    return await agent("POST", "/agent/update", data=code, timeout=20)
