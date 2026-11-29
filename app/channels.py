"""Channel pages, channel lookup, and the combined "Subs" feed.

Channel videos: innertube browse (has durations + avatar) -> RSS feed -> yt-dlp.
Subs feed: each favorite's RSS feed (light and very stable), cached for a few minutes.
"""

import asyncio
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, Optional

import aiohttp

from .search import CLIENT_VERSION, _enrich, _parse, _text, _walk, no_shorts

log = logging.getLogger("ytbuddy.channels")

BROWSE_URL = "https://www.youtube.com/youtubei/v1/browse?prettyPrint=false"
PLAYER_URL = "https://www.youtube.com/youtubei/v1/player?prettyPrint=false"
NEXT_URL = "https://www.youtube.com/youtubei/v1/next?prettyPrint=false"
RESOLVE_URL = "https://www.youtube.com/youtubei/v1/navigation/resolve_url?prettyPrint=false"
RSS_URL = "https://www.youtube.com/feeds/videos.xml?channel_id={}"
VIDEOS_TAB = "EgZ2aWRlb3PyBgQKAjoA"  # protobuf for the channel's "Videos" tab
STREAMS_TAB = "EgdzdHJlYW1z8gYECgJ6AA=="  # the channel's "Live" tab (streams: live now, upcoming, past)
VIDEOS_POPULAR_OLD = "EgZ2aWRlb3MYASAAMAE%3D"  # older "Videos, sort=popular" params (fallback)
CID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")
NS = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015",
      "media": "http://search.yahoo.com/mrss/"}

_CTX = {"client": {"clientName": "WEB", "clientVersion": CLIENT_VERSION, "hl": "en", "gl": "US"}}
_rss_cache: dict[str, tuple[float, dict]] = {}
_resolve_cache: dict[str, str] = {}
RSS_TTL = 600


def _ago(ts: float) -> str:
    s = max(0, int(time.time() - ts))
    for unit, n in (("year", 31536000), ("month", 2592000), ("week", 604800), ("day", 86400),
                    ("hour", 3600), ("minute", 60)):
        if s >= n:
            k = s // n
            return f"{k} {unit}{'s' if k > 1 else ''} ago"
    return "just now"


def _short_views(n: Optional[int]) -> Optional[str]:
    if n is None:
        return None
    for div, suf in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if n >= div:
            return f"{n / div:.1f}".rstrip("0").rstrip(".") + f"{suf} views"
    return f"{n} views"


# ---------- RSS ----------
async def _rss(http: aiohttp.ClientSession, cid: str, use_cache: bool = True) -> dict:
    hit = _rss_cache.get(cid)
    if use_cache and hit and time.time() - hit[0] < RSS_TTL:
        return hit[1]
    async with http.get(RSS_URL.format(cid), timeout=aiohttp.ClientTimeout(total=10)) as r:
        r.raise_for_status()
        root = ET.fromstring(await r.text())
    name = root.findtext("a:title", default=cid, namespaces=NS)
    videos = []
    for e in root.findall("a:entry", NS):
        vid = e.findtext("yt:videoId", namespaces=NS)
        if not vid:
            continue
        link = (e.find("a:link", NS).get("href") if e.find("a:link", NS) is not None else "") or ""
        published = e.findtext("a:published", namespaces=NS)
        ts = datetime.fromisoformat(published.replace("Z", "+00:00")).timestamp() if published else None
        stats = e.find("media:group/media:community/media:statistics", NS)
        views = int(stats.get("views")) if stats is not None and stats.get("views", "").isdigit() else None
        videos.append(_enrich({
            "id": vid, "channel_id": cid, "title": e.findtext("a:title", default=vid, namespaces=NS),
            "channel": e.findtext("a:author/a:name", default=name, namespaces=NS),
            "duration": None, "views": _short_views(views), "published": _ago(ts) if ts else None,
            "live": False, "short": "/shorts/" in link, "ts": ts,
            "thumb": f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg",
        }))
    data = {"id": cid, "name": name, "avatar": None, "videos": no_shorts(videos), "source": "rss"}
    _rss_cache[cid] = (time.time(), data)
    return data


# ---------- innertube ----------
async def _post(http: aiohttp.ClientSession, body: dict) -> dict:
    async with http.post(BROWSE_URL, json={"context": _CTX, **body}, timeout=aiohttp.ClientTimeout(total=10)) as r:
        r.raise_for_status()
        return await r.json()


def _sort_token(data: dict, label: str) -> Optional[str]:
    """The continuation token behind the channel's "Latest / Popular / Oldest" chip called `label`."""
    for key in ("chipCloudChipRenderer", "chipViewModel"):
        for chip in _walk(data, key):
            text = _text(chip.get("text")) or chip.get("text") or ""
            if isinstance(text, str) and text.strip().lower() == label:
                tok = next(_walk(chip, "token"), None)
                if tok:
                    return tok
    return None


async def _browse(http: aiohttp.ClientSession, cid: str, sort: str = "latest") -> dict:
    data = await _post(http, {"browseId": cid, "params": VIDEOS_TAB})
    head = data
    if sort == "popular":
        tok = _sort_token(data, "popular")
        if tok:
            data = await _post(http, {"continuation": tok})
        else:
            data = await _post(http, {"browseId": cid, "params": VIDEOS_POPULAR_OLD.replace("%3D", "=")})
    meta = next(_walk(head, "channelMetadataRenderer"), {}) or {}
    meta = next(_walk(data, "channelMetadataRenderer"), {}) or {}
    name = meta.get("title")
    avatar = ((meta.get("avatar") or {}).get("thumbnails") or [{}])[0].get("url")
    videos, _ = _parse(data)
    for v in videos:
        v["channel"] = v.get("channel") or name
        v["channel_id"] = cid
        _enrich(v)
    return {"id": cid, "name": name or cid, "avatar": avatar, "videos": no_shorts(videos), "source": "innertube"}


# ---------- yt-dlp (last resort) ----------
def _ytdlp_channel(cid: str, n: int) -> dict:
    import yt_dlp

    opts = {"quiet": True, "skip_download": True, "extract_flat": True, "playlistend": n}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"https://www.youtube.com/channel/{cid}/videos", download=False)
    videos = []
    for e in info.get("entries") or []:
        if not e.get("id"):
            continue
        d = int(e["duration"]) if e.get("duration") else None
        videos.append(_enrich({
            "id": e["id"], "channel_id": cid, "title": e.get("title") or e["id"],
            "channel": info.get("channel") or info.get("uploader"),
            "duration": (f"{d // 3600}:{d % 3600 // 60:02d}:{d % 60:02d}" if d and d >= 3600
                         else f"{d // 60}:{d % 60:02d}" if d else None),
            "views": _short_views(e.get("view_count")), "published": None, "live": False,
            "short": "/shorts/" in (e.get("url") or ""),
            "thumb": f"https://i.ytimg.com/vi/{e['id']}/mqdefault.jpg",
        }))
    return {"id": cid, "name": info.get("channel") or info.get("uploader") or cid,
            "avatar": None, "videos": no_shorts(videos), "source": "yt-dlp"}


# channel id -> (when checked, [videos live right now]). Streams that have run for years never show up in
# the RSS feed or on the Videos page, only on the channel's Live tab, so it gets its own (short-lived) check.
_live_tab: dict[str, tuple[float, list[dict]]] = {}
_LIVE_TAB_TTL = 240


async def live_now(http: aiohttp.ClientSession, cid: str, name: Optional[str] = None, force: bool = False) -> list[dict]:
    hit = _live_tab.get(cid)
    if hit and not force and time.time() - hit[0] < _LIVE_TAB_TTL:
        return hit[1]
    try:
        data = await _post(http, {"browseId": cid, "params": STREAMS_TAB})
    except Exception as e:
        log.debug("Live tab for %s failed: %s", cid, e)
        return hit[1] if hit else []
    if not name:
        meta = next(_walk(data, "channelMetadataRenderer"), {}) or {}
        name = meta.get("title")
    live = []
    for v in _parse(data)[0]:
        if v.get("live"):
            v.update(channel=v.get("channel") or name, channel_id=cid, short=False, ts=time.time(), live_tab=True)
            live.append(_enrich(v))
    if not live:  # second opinion: youtube.com/channel/<id>/live points straight at the current stream
        v = await _live_via_url(http, cid, name)
        if v:
            live.append(v)
    for v in live:
        _live_state[v["id"]] = (time.time(), {"live": True, "upcoming": False, "start_ts": None,
                                              "watching": v.get("watching")})
    _live_tab[cid] = (time.time(), live)
    return live


async def _live_via_url(http: aiohttp.ClientSession, cid: str, name: Optional[str], report: Optional[dict] = None) -> Optional[dict]:
    """Ask YouTube where /channel/<id>/live goes. If it's a video and the player says it's live, that's the stream."""
    timeout = aiohttp.ClientTimeout(total=8)
    try:
        async with http.post(RESOLVE_URL, json={"context": _CTX, "url": f"https://www.youtube.com/channel/{cid}/live"},
                             timeout=timeout) as r:
            res = await r.json() if r.status == 200 else {}
    except Exception as e:
        if report is not None:
            report["resolve_error"] = str(e)
        return None
    vid = next((w.get("videoId") for w in _walk(res, "watchEndpoint") if w.get("videoId")), None)
    if report is not None:
        report["resolved_video"] = vid
    if not vid:
        return None
    try:
        async with http.post(PLAYER_URL, json={"context": _CTX, "videoId": vid}, timeout=timeout) as r:
            d = await r.json() if r.status == 200 else {}
    except Exception as e:
        if report is not None:
            report["player_error"] = str(e)
        return None
    vd = d.get("videoDetails") or {}
    lbd = ((d.get("microformat") or {}).get("playerMicroformatRenderer") or {}).get("liveBroadcastDetails") or {}
    is_live = bool(vd.get("isLive") or lbd.get("isLiveNow"))
    if report is not None:
        report["player"] = {"title": vd.get("title"), "isLive": vd.get("isLive"), "isLiveNow": lbd.get("isLiveNow"),
                            "isUpcoming": vd.get("isUpcoming"), "status": (d.get("playabilityStatus") or {}).get("status")}
    if not is_live:
        return None
    return _enrich({"id": vid, "channel_id": cid, "live_tab": True, "title": vd.get("title") or vid, "channel": vd.get("author") or name,
                    "duration": None, "views": None, "published": None, "live": True, "upcoming": False,
                    "watching": None, "short": False, "ts": time.time(), "thumb": f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg"})


async def debug_live(http: aiohttp.ClientSession, cid: str) -> dict:
    """What YouTube actually returns for a channel's Live tab, for troubleshooting (GET /api/debug/live)."""
    rep: dict[str, Any] = {"channel_id": cid}
    try:
        data = await _post(http, {"browseId": cid, "params": STREAMS_TAB})
        counts = {k: sum(1 for _ in _walk(data, k)) for k in
                  ("videoRenderer", "lockupViewModel", "richItemRenderer", "gridVideoRenderer", "reelItemRenderer")}
        tabs = [_text(t.get("title")) or t.get("title") for t in _walk(data, "tabRenderer")]
        sel = [_text(t.get("title")) or t.get("title") for t in _walk(data, "tabRenderer") if t.get("selected")]
        parsed = _parse(data)[0]
        rep["live_tab"] = {"renderers": counts, "tabs": tabs, "selected_tab": sel,
                           "videos": [{"id": v["id"], "title": v["title"], "live": v.get("live"),
                                       "upcoming": v.get("upcoming"), "duration": v.get("duration"),
                                       "views": v.get("views"), "watching": v.get("watching")} for v in parsed[:12]]}
        lv = next(_walk(data, "lockupViewModel"), None)
        if lv is not None:  # one raw card, trimmed, so the format can be checked
            rep["first_lockup_sample"] = json.dumps(lv)[:3000]
    except Exception as e:
        rep["live_tab_error"] = str(e)
    url_rep: dict[str, Any] = {}
    await _live_via_url(http, cid, None, url_rep)
    rep["live_url"] = url_rep
    return rep


async def get_channel(http: aiohttp.ClientSession, cid: str, limit: int = 15, sort: str = "latest") -> dict:
    """sort: "latest" or "popular" (most viewed of all time). Anything live right now is put on top."""
    if not CID_RE.match(cid):
        raise ValueError("That doesn't look like a channel ID")
    data, live = await asyncio.gather(_get_channel(http, cid, limit, sort), live_now(http, cid))
    if live and sort != "popular":
        data["videos"] = live + [v for v in data["videos"] if v["id"] not in {x["id"] for x in live}]
    data["live"] = bool(live)
    return data


async def _get_channel(http: aiohttp.ClientSession, cid: str, limit: int, sort: str) -> dict:
    if sort == "popular":
        return await _popular(http, cid, max(limit, 30))
    errors = []
    for name, fn in (("innertube", lambda: _browse(http, cid)), ("rss", lambda: _rss(http, cid, False))):
        try:
            data = await fn()
            if data["videos"]:
                data["videos"] = data["videos"][:limit]
                if not data.get("avatar"):
                    data["avatar"] = None
                return data
            errors.append(f"{name}: no videos")
        except Exception as e:
            errors.append(f"{name}: {e}")
    log.warning("Channel %s fell back to yt-dlp (%s)", cid, "; ".join(errors))
    data = await asyncio.to_thread(_ytdlp_channel, cid, limit)
    return data


async def _popular(http: aiohttp.ClientSession, cid: str, limit: int) -> dict:
    try:
        data = await _browse(http, cid, "popular")
        if data["videos"]:
            data["videos"].sort(key=lambda v: v.get("views_n") or 0, reverse=True)
            data["videos"] = data["videos"][:limit]
            data["sort"] = "popular"
            return data
    except Exception as e:
        log.warning("Popular for %s failed (%s); sorting the latest by views instead", cid, e)
    data = await _get_channel(http, cid, 50, "latest")
    data["videos"].sort(key=lambda v: v.get("views_n") or 0, reverse=True)
    data["videos"] = data["videos"][:limit]
    data["sort"] = "popular-recent"  # best we could do: the most viewed of the recent uploads
    return data


# ---------- lookups ----------
async def resolve_channel(http: aiohttp.ClientSession, url: str) -> Optional[str]:
    """'@handle' / youtube.com/@handle / .../channel/UC... -> 'UC...'"""
    url = url.strip()
    m = re.search(r"(UC[A-Za-z0-9_-]{22})", url)
    if m:
        return m.group(1)
    if url.startswith("@"):
        url = f"https://www.youtube.com/{url}"
    if url in _resolve_cache:
        return _resolve_cache[url]
    cid = None
    try:
        body = {"context": _CTX, "url": url}
        async with http.post(RESOLVE_URL, json=body, timeout=aiohttp.ClientTimeout(total=8)) as r:
            if r.status == 200:
                cid = next(_walk(await r.json(), "browseId"), None)
    except Exception as e:
        log.debug("resolve_url failed for %s: %s", url, e)
    if not cid:
        try:
            cid = await asyncio.to_thread(_ytdlp_resolve, url)
        except Exception as e:
            log.warning("Could not resolve channel %s: %s", url, e)
    if cid and CID_RE.match(cid):
        _resolve_cache[url] = cid
        return cid
    return None


def _ytdlp_resolve(url: str) -> Optional[str]:
    import yt_dlp

    with yt_dlp.YoutubeDL({"quiet": True, "skip_download": True, "extract_flat": True, "playlistend": 1}) as ydl:
        info = ydl.extract_info(url, download=False)
    return info.get("channel_id") or info.get("id")


# video id -> (length text like "12:34", False). Only finished videos: lengths never change, so this only grows.
_durations: dict[str, tuple[Optional[str], bool]] = {}
# video id -> (when checked, {"live": bool, "upcoming": bool, "start_ts": int|None, "watching": str|None})
_live_state: dict[str, tuple[float, dict]] = {}
_LIVE_TTL = 240
_DUR_MAX = 20000
_dur_tried: dict[str, float] = {}  # video id -> when we last looked and found no length (premieres, etc.)
_DUR_RETRY = 1800


async def _learn_durations(http: aiohttp.ClientSession, cid: str) -> None:
    """The RSS feed has no lengths; the channel's Videos page does. Remember them for every video on it."""
    try:
        data = await _post(http, {"browseId": cid, "params": VIDEOS_TAB})
    except Exception as e:
        log.debug("Couldn't get lengths for %s: %s", cid, e)
        return
    videos, _ = _parse(data)
    for v in videos:
        if v.get("duration") and not v.get("live"):
            _durations[v["id"]] = (v.get("duration"), False)
        elif v.get("live") or v.get("upcoming"):
            _live_state[v["id"]] = (time.time(), {k: v.get(k) for k in ("live", "upcoming", "start_ts", "watching")})
    if len(_durations) > _DUR_MAX:  # trim the oldest entries
        for k in list(_durations)[: len(_durations) - _DUR_MAX]:
            del _durations[k]


async def _check_stream(http: aiohttp.ClientSession, vid: str) -> None:
    """For feed videos with no length: is it live right now, coming up, or a finished stream (then learn its length)?"""
    try:
        async with http.post(PLAYER_URL, json={"context": _CTX, "videoId": vid},
                             timeout=aiohttp.ClientTimeout(total=8)) as r:
            if r.status != 200:
                return
            d = await r.json()
    except Exception as e:
        log.debug("stream check failed for %s: %s", vid, e)
        return
    vd = d.get("videoDetails") or {}
    lbd = ((d.get("microformat") or {}).get("playerMicroformatRenderer") or {}).get("liveBroadcastDetails") or {}
    live = bool(vd.get("isLive") or lbd.get("isLiveNow"))
    upcoming = bool(vd.get("isUpcoming")) and not live
    secs = int(vd["lengthSeconds"]) if str(vd.get("lengthSeconds", "")).isdigit() else 0
    if not live and not upcoming and secs:
        h, m, s = secs // 3600, secs % 3600 // 60, secs % 60
        _durations[vid] = (f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}", False)
        _live_state.pop(vid, None)
        return
    start = lbd.get("startTimestamp")
    start_ts = None
    if upcoming and start:
        try:
            start_ts = int(datetime.fromisoformat(start.replace("Z", "+00:00")).timestamp())
        except ValueError:
            pass
    _live_state[vid] = (time.time(), {"live": live, "upcoming": upcoming, "start_ts": start_ts, "watching": None})


async def subs_feed(http: aiohttp.ClientSession, favorites: list[dict], per_channel: int = 8,
                    limit: int = 200, force: bool = False) -> dict:
    """Newest uploads across every favorite channel, newest first, with their lengths."""
    async def one(c: dict):
        try:
            return (await _rss(http, c["id"], use_cache=not force))["videos"][:per_channel]
        except Exception as e:
            log.warning("Feed: %s failed (%s)", c.get("name"), e)
            return None

    gate0 = asyncio.Semaphore(6)

    async def live_of(c: dict):
        async with gate0:
            return await live_now(http, c["id"], c.get("name"), force)

    lists, lives = await asyncio.gather(asyncio.gather(*(one(c) for c in favorites)),
                                        asyncio.gather(*(live_of(c) for c in favorites)))
    failed = [c.get("name") for c, l in zip(favorites, lists) if l is None]
    live_channels = [c["id"] for c, l in zip(favorites, lives) if l]

    # lengths: one Videos-page lookup per channel that has a video we haven't measured yet
    now = time.time()
    unknown = lambda v: v["id"] not in _durations and now - _dur_tried.get(v["id"], 0) > _DUR_RETRY
    need = [c["id"] for c, l in zip(favorites, lists) if l and any(unknown(v) for v in l)]
    if need:
        gate = asyncio.Semaphore(6)

        async def learn(cid: str):
            async with gate:
                await _learn_durations(http, cid)
        await asyncio.gather(*(learn(cid) for cid in need))
        for l in lists:
            for v in l or []:
                if v["id"] not in _durations:
                    _dur_tried[v["id"]] = now

    # still no length? probably a stream: ask whether it's live, upcoming or finished (re-asked every few minutes)
    recent = lambda v: (v.get("ts") or 0) > now - 3 * 86400
    stale = [v["id"] for l in lists for v in l or [] if v["id"] not in _durations and recent(v)
             and now - _live_state.get(v["id"], (0, {}))[0] > _LIVE_TTL]
    if stale:
        gate2 = asyncio.Semaphore(6)

        async def check(vid: str):
            async with gate2:
                await _check_stream(http, vid)
        await asyncio.gather(*(check(v) for v in stale[:40]))

    videos = []
    for l in lists:
        for v in l or []:
            if v["id"] in _durations:
                v["duration"], _ = _durations[v["id"]]
                v["live"] = v["upcoming"] = False
            elif v["id"] in _live_state:
                v.update(_live_state[v["id"]][1])
            _enrich(v)  # recheck: a known length of 60s or less means it's a Short
            videos.append(v)
    seen = {v["id"] for v in videos}
    for l in lives:  # long-running streams that the RSS feed doesn't list
        for v in l:
            if v["id"] in seen:
                for x in videos:
                    if x["id"] == v["id"]:
                        x.update(live=True, upcoming=False, watching=v.get("watching"))
            else:
                videos.append(dict(v)); seen.add(v["id"])
    videos = no_shorts(videos)
    # live right now first, then coming up soonest, then everything else newest first
    videos.sort(key=lambda v: v.get("ts") or 0, reverse=True)
    videos.sort(key=lambda v: 0 if v.get("live") else 1 if v.get("upcoming") else 2)
    for v in videos:  # refresh "x hours ago" text from the real timestamp
        if v.get("ts") and not v.get("upcoming"):
            v["published"] = _ago(v["ts"])
            v["age_s"] = int(time.time() - v["ts"])
    return {"videos": videos[:limit], "failed": failed, "live_channels": live_channels}


# ---------- one video's details (for "now playing") ----------
_details_cache: dict[str, dict] = {}


async def video_details(http: aiohttp.ClientSession, vid: str) -> dict:
    """{"published": ISO date/datetime or None, "published_text": str or None, "views": int or None, "channel_id"}.

    innertube "player" has the exact publish time; "next" has the date as text; yt-dlp is the last resort.
    """
    if vid in _details_cache:
        return _details_cache[vid]
    out: dict[str, Any] = {"published": None, "published_text": None, "views": None, "channel_id": None,
                           "title": None, "author": None, "length": None, "upcoming": False,
                           "live": False, "watching": None}
    timeout = aiohttp.ClientTimeout(total=8)
    try:
        async with http.post(PLAYER_URL, json={"context": _CTX, "videoId": vid}, timeout=timeout) as r:
            if r.status == 200:
                d = await r.json()
                mf = (d.get("microformat") or {}).get("playerMicroformatRenderer") or {}
                live = mf.get("liveBroadcastDetails") or {}
                out["published"] = live.get("startTimestamp") or mf.get("publishDate") or mf.get("uploadDate")
                vd = d.get("videoDetails") or {}
                out["live"] = bool(vd.get("isLive") or live.get("isLiveNow"))
                out["upcoming"] = bool(vd.get("isUpcoming")) and not out["live"]
                out["title"], out["author"] = vd.get("title"), vd.get("author")
                if str(vd.get("lengthSeconds", "")).isdigit() and int(vd["lengthSeconds"]) > 0:
                    out["length"] = int(vd["lengthSeconds"])
                if str(vd.get("viewCount", "")).isdigit():
                    out["views"] = int(vd["viewCount"])
                out["channel_id"] = vd.get("channelId") or mf.get("externalChannelId")
    except Exception as e:
        log.debug("player lookup failed for %s: %s", vid, e)
    if not out["published"]:
        try:
            async with http.post(NEXT_URL, json={"context": _CTX, "videoId": vid}, timeout=timeout) as r:
                if r.status == 200:
                    d = await r.json()
                    prim = next(_walk(d, "videoPrimaryInfoRenderer"), {}) or {}
                    out["published_text"] = _text(prim.get("dateText")) or _text(prim.get("relativeDateText"))
        except Exception as e:
            log.debug("next lookup failed for %s: %s", vid, e)
    if not out["published"] and not out["published_text"]:
        try:
            info = await asyncio.to_thread(_ytdlp_video, vid)
            ts = info.get("release_timestamp") or info.get("timestamp")
            if ts:
                out["published"] = datetime.fromtimestamp(ts, timezone.utc).isoformat()
            elif info.get("upload_date"):
                u = info["upload_date"]
                out["published"] = f"{u[:4]}-{u[4:6]}-{u[6:]}"
            out["views"] = out["views"] or info.get("view_count")
            out["channel_id"] = out["channel_id"] or info.get("channel_id")
        except Exception as e:
            log.debug("yt-dlp lookup failed for %s: %s", vid, e)
    if (out["published"] or out["published_text"]) and not out["live"]:
        _details_cache[vid] = out
    return out


def _ytdlp_video(vid: str) -> dict:
    import yt_dlp

    opts = {"quiet": True, "skip_download": True, "noplaylist": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False, process=False) or {}
