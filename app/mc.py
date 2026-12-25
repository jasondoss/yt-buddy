"""The media center agent (agent/mc_agent.py on the media center, Windows or Linux): switch screens, play movies in VLC.

YT Buddy talks to it so the phone never needs the agent's key, and so it can pause YouTube when a movie starts.
Where it is: ⚙ → Media center in the app (saved in state.json), or YTBUDDY_AGENT_URL / YTBUDDY_AGENT_KEY.
"""

import asyncio
import logging
import os
import re
import time
from pathlib import Path
from typing import Optional

import aiohttp
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel

from . import wake

log = logging.getLogger("ytbuddy")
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
    global _looked
    url, _ = _conf()
    if not url:
        return {"enabled": False}
    held = _let_it_sleep()
    if held:
        return held
    _looked = time.time()
    try:
        st = await agent("GET", "/status", timeout=4)
    except HTTPException as e:
        return _offline(e.detail, gone=e.status_code == 502)
    extra = _online(st)
    bv = bundled_version()
    return {"enabled": True, "online": True, **st, **extra,
            "agent_update": bool(bv and st.get("version") and bv > st["version"]), "bundled_version": bv}


# ---------- 😴 sleep, ⏰ wake (agent v16+) ----------
# The agent can't answer in its sleep, so YT Buddy keeps its own note of what's going on:
#   mc_nap (saved)  {"at": when we sent it to bed, "off": True once it stopped answering}
#   mc_bed (saved)  when its sleep timer runs out, if one is set
#   mc_net (saved)  its MAC address and network, from the last time it was up
#   _waking         {"at", "sent", "helper"} while we're trying to get it up
FALL_ASLEEP = 45   # still answering this long after "good night": it didn't take
WAKE_FOR = 90      # keep sending wake-up packets for this long
ASLEEP_CHECK = 15  # how often to look in on it while it's asleep (someone may use the power button)
_waking: Optional[dict] = None
_wake_task: Optional[asyncio.Task] = None
_looked = 0.0      # last time we knocked while it was asleep
NEEDS_V16 = "Sleep needs a newer agent: ⚙ → Media center → Update agent"


def _nap() -> Optional[dict]:
    return mgr.state.get("mc_nap")


def _offline(error: str, gone: bool = True) -> dict:
    """It isn't answering. Asleep because we sent it to bed, or just gone?"""
    net, nap = mgr.state.get("mc_net") or {}, _nap()
    out = {"enabled": True, "online": False, "error": error, "hostname": net.get("hostname"),
           "can_wake": bool(gone and net.get("mac"))}
    if not gone:  # it answered, just not nicely (wrong key): that's not sleep
        return out
    bed = mgr.state.get("mc_bed")
    if bed and not nap and time.time() > bed - 5:  # its sleep timer ran out: that's why it's quiet
        nap = {"at": bed, "off": False}
        mgr.state.set("mc_bed", None)
    if nap:
        if not nap.get("off"):
            nap = {**nap, "off": True}
            mgr.state.set("mc_nap", nap)
        out.update(asleep=True, since=nap["at"])
    if _waking:
        out["waking"] = {"since": _waking["at"], "failed": _waking.get("failed"), "for": WAKE_FOR}
    return out


def _let_it_sleep() -> Optional[dict]:
    """While it's asleep the page still asks every 2 seconds; only really knock now and then."""
    nap = _nap()
    if not nap or not nap.get("off") or (_waking and not _waking.get("failed")) or time.time() - _looked > ASLEEP_CHECK:
        return None
    return _offline("Asleep")


def _online(st: dict) -> dict:
    """It answered: remember how to wake it, and notice if it just got up."""
    global _waking
    if st.get("net"):
        net = {**st["net"], "hostname": st.get("hostname")}
        if net != mgr.state.get("mc_net"):
            mgr.state.set("mc_net", net)
    bed, old = (st.get("sleep") or {}).get("at"), mgr.state.get("mc_bed")
    if _nap():  # "sleep now" is a one-second timer to the agent; mc_nap already covers it
        bed = None
    # (just past bedtime the agent has already dropped its timer but isn't out yet: hold on to it a little longer)
    if bed != old and not (old and not bed and not _nap() and 0 < time.time() - old < FALL_ASLEEP):
        mgr.state.set("mc_bed", bed)
    out: dict = {}
    nap = _nap()
    if nap:
        if nap.get("off"):  # good morning!
            mgr.state.set("mc_nap", None)
            mgr.nudge()     # its YouTube window is back too: hook up now, not after the backoff
        elif time.time() - nap["at"] < FALL_ASLEEP and not (st.get("sleep") or {}).get("error"):
            out["dozing"] = True
        else:
            mgr.state.set("mc_nap", None)
    if _waking and not nap:
        _waking = None
    elif _waking and nap and nap.get("off"):
        _waking = None
    return out


class SleepBody(BaseModel):
    minutes: float = 0


@router.post("/sleep")
async def sleep(b: SleepBody):
    """😴 Now, or in so many minutes (the agent keeps that timer, so it works with your phone off)."""
    global _waking
    try:
        res = await agent("POST", "/sleep", b.model_dump(), timeout=8)
    except HTTPException as e:
        if e.status_code == 404 and e.detail in ("Not Found", "Agent said 404"):
            raise HTTPException(426, NEEDS_V16)
        raise
    mgr.state.set("mc_bed", res.get("at") if b.minutes else None)
    if not b.minutes:
        _waking = None
        if _wake_task:
            _wake_task.cancel()
        mgr.state.set("mc_nap", {"at": time.time(), "off": False})
        await pause_youtube()
    return res


@router.post("/sleep/cancel")
async def sleep_cancel():
    res = await agent("POST", "/sleep/cancel", timeout=8)
    mgr.state.set("mc_bed", None)
    return res


async def _call_helper(url: str, net: dict) -> str:
    """Ask the helper (a webhook on the media center's own network) to send the packet. "" = it said OK."""
    n = wake.network(net)
    body = {"action": "wake", "host": net.get("hostname"), "mac": net.get("mac"),
            "broadcast": str(n.broadcast_address) if n else None}
    try:
        async with mgr._http.post(url, json=body, timeout=aiohttp.ClientTimeout(total=6)) as r:
            return "" if r.status < 400 else f"the wake-up helper said {r.status}"
    except (aiohttp.ClientError, TimeoutError) as e:
        return f"couldn't reach the wake-up helper ({e.__class__.__name__})"


async def _keep_knocking(net: dict, url: str) -> None:
    """Packets every 2 seconds and the helper every 10, until it answers or WAKE_FOR is up."""
    global _waking
    me = _waking
    n = 0
    while me is _waking and time.time() - me["at"] < WAKE_FOR:
        me["sent"] = await asyncio.to_thread(wake.send, net)
        if url and n % 5 == 0:
            me["helper"] = await _call_helper(url, net)
        n += 1
        await asyncio.sleep(2)
        try:
            _online(await agent("GET", "/status", timeout=2))  # clears _waking when it's up
        except HTTPException:
            pass
    if me is _waking:
        me["failed"] = why_no_wake(net, url, me.get("helper") or "")
        log.info("Wake: %s didn't get up. %s", net.get("hostname"), me["failed"])


def why_no_wake(net: dict, url: str, helper_error: str) -> str:
    """The likeliest reason it's still in bed."""
    host = net.get("hostname") or "It"
    if net.get("wol") is False:
        return f"Wake-on-LAN was off on {host} last time it was up. ⚙ → Media center → Sleep & wake has the fix."
    if helper_error:
        return f"{helper_error[0].upper()}{helper_error[1:]}."
    if wake.neighbors(net) is False and not url:
        return (f"{host} is on another network, and routers don't usually pass wake-up packets along. "
                "A wake-up helper gets around that: ⚙ → Media center → Sleep & wake.")
    hint = " Check that the helper really passed it on." if url else ""
    return f"{host} never answered.{hint} Its power button still works."


@router.post("/wake")
async def wake_up():
    """⏰ Rise and shine."""
    global _waking, _wake_task
    net = mgr.state.get("mc_net") or {}
    if not net.get("mac"):
        raise HTTPException(412, "YT Buddy hasn't met this media center's network card yet. Wake it by hand once, with agent v16 or newer")
    if _wake_task:
        _wake_task.cancel()
    _waking = {"at": time.time()}
    _wake_task = asyncio.create_task(_keep_knocking(net, mgr.state.get("mc_wake_url") or ""))
    return {"ok": True, "for": WAKE_FOR}


class WakeConf(BaseModel):
    url: str = ""


@router.get("/wake-config")
async def wake_config():
    """What ⚙ → Media center shows under Sleep & wake."""
    net = mgr.state.get("mc_net") or None
    return {"net": net, "neighbors": await asyncio.to_thread(wake.neighbors, net) if net else None,
            "helper": mgr.state.get("mc_wake_url") or ""}


@router.post("/wake-config")
async def set_wake_config(b: WakeConf):
    try:
        mgr.state.set("mc_wake_url", wake.clean_url(b.url))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return await wake_config()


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
