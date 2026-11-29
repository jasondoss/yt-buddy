"""YouTube search without an API key.

Primary: YouTube's internal "innertube" search endpoint (what youtube.com itself uses).
Fallback: yt-dlp, in case Google changes the response shape.
"""

import asyncio
import base64
import logging
import os
import re
from typing import Any, Optional

import aiohttp

log = logging.getLogger("ytbuddy.search")

INNERTUBE_URL = "https://www.youtube.com/youtubei/v1/search?prettyPrint=false"
CLIENT_VERSION = os.environ.get("YTBUDDY_CLIENT_VERSION") or os.environ.get("YTREMOTE_CLIENT_VERSION", "2.20251120.01.00")

# ---- filters & sorting -------------------------------------------------------
# YouTube encodes search filters as a tiny protobuf ("sp=" in the URL):
#   field 1 = sort (0 relevance, 2 upload date, 3 view count)
#   field 2 = filters { 1: upload date (1 hour, 2 today, 3 week, 4 month, 5 year),
#                       2: type (1 = video), 3: duration (1 <4m, 2 >20m, 3 4-20m) }
TIME_FILTERS = {  # ours -> (YouTube upload-date code, our own max age in seconds)
    "hour": (1, 3600),
    "day": (2, 86400),
    "2days": (3, 2 * 86400),  # YouTube has no 2-day filter: ask for "this week", trim locally
    "week": (3, 7 * 86400),
    "month": (4, 31 * 86400),
}
SORTS = {"relevance": 0, "newest": 2, "views": 3}
LENGTHS = {"short": (1, 0, 240), "medium": (3, 240, 1200), "long": (2, 1200, 10**9)}


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def build_params(time: str = "", sort: str = "", length: str = "") -> str:
    inner = b""
    if time == "live":
        inner += b"\x40\x01"  # filters field 8: live right now
    if time in TIME_FILTERS:
        inner += b"\x08" + _varint(TIME_FILTERS[time][0])
    inner += b"\x10\x01"  # videos only (skips channels, playlists, mixes)
    if length in LENGTHS:
        inner += b"\x18" + _varint(LENGTHS[length][0])
    msg = b""
    if SORTS.get(sort):
        msg += b"\x08" + _varint(SORTS[sort])
    msg += b"\x12" + _varint(len(inner)) + inner
    return base64.b64encode(msg).decode()


VIDEOS_ONLY = build_params()

_UNITS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 604800, "month": 2592000, "year": 31536000}


def age_seconds(published: Optional[str]) -> Optional[int]:
    """'3 hours ago' / 'Streamed 2 days ago' -> seconds (approximate)."""
    if not published:
        return None
    m = re.search(r"(\d+)\s*(second|minute|hour|day|week|month|year)", published.lower())
    return int(m.group(1)) * _UNITS[m.group(2)] if m else None


def view_count(views: Optional[str]) -> Optional[int]:
    """'1.2M views' / '12,345 views' / 'No views' -> int."""
    if not views:
        return None
    v = views.lower().replace(",", "")
    if v.startswith("no "):
        return 0
    m = re.search(r"([\d.]+)\s*([kmb]?)", v)
    if not m:
        return None
    return int(float(m.group(1)) * {"": 1, "k": 1e3, "m": 1e6, "b": 1e9}[m.group(2)])


def duration_seconds(d: Optional[str]) -> Optional[int]:
    if not d or not re.fullmatch(r"[\d:]+", d):
        return None
    secs = 0
    for part in d.split(":"):
        secs = secs * 60 + int(part)
    return secs


def apply_filters(results: list[dict], time: str = "", length: str = "") -> list[dict]:
    """Belt-and-suspenders: enforce filters locally in case YouTube is loose about them."""
    out = []
    for r in results:
        if time == "live" and not r.get("live"):
            continue
        if time in TIME_FILTERS:
            if not r["live"]:  # live-right-now always counts as recent
                # YouTube floors ages ("1 day ago" = 24-47h), so the 2-day cutoff is strict;
                # the others defer to YouTube's own filter and only drop clear outliers.
                limit = TIME_FILTERS[time][1]
                if r["age_s"] is None or (r["age_s"] >= limit if time == "2days" else r["age_s"] > limit):
                    continue
        if length in LENGTHS and r["dur_s"] is not None:
            _, lo, hi = LENGTHS[length]
            if not (lo <= r["dur_s"] <= hi):
                continue
        out.append(r)
    return out


def _enrich(r: dict) -> dict:
    r["age_s"] = 0 if r.get("live") or r.get("upcoming") else age_seconds(r.get("published"))
    r["views_n"] = view_count(r.get("views"))
    r["dur_s"] = duration_seconds(r.get("duration"))
    r["short"] = bool(r.get("short")) or "#shorts" in (r.get("title") or "").lower() or (
        not r.get("live") and not r.get("upcoming") and r["dur_s"] is not None and r["dur_s"] <= 60)
    return r


def no_shorts(videos: list[dict]) -> list[dict]:
    """YT Buddy never shows Shorts."""
    return [v for v in videos if not v.get("short")]


def _text(node: Any) -> Optional[str]:
    if not isinstance(node, dict):
        return None
    if "simpleText" in node:
        return node["simpleText"]
    runs = node.get("runs")
    if runs:
        return "".join(r.get("text", "") for r in runs)
    return None


def _walk(node: Any, key: str):
    """Yield every value stored under `key`, anywhere in the JSON tree."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k == key:
                yield v
            else:
                yield from _walk(v, key)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item, key)


def _parse(data: dict) -> tuple[list[dict], Optional[str]]:
    results, seen = [], set()
    for vr in _walk(data, "videoRenderer"):
        vid = vr.get("videoId")
        if not vid or vid in seen:
            continue
        seen.add(vid)
        badge_bits = [(b.get("metadataBadgeRenderer") or {}) for b in vr.get("badges", [])]
        badges = " ".join(f'{b.get("label", "")} {b.get("style", "")}' for b in badge_bits).upper()
        overlay_styles = " ".join(str(ov.get("style", "")) for ov in
                                  _walk(vr.get("thumbnailOverlays", []), "thumbnailOverlayTimeStatusRenderer")).upper()
        views_txt = (_text(vr.get("viewCountText")) or "").lower()
        live = ("LIVE_NOW" in badges or "LIVE" in badges.split() or overlay_styles.split().count("LIVE") > 0
                or "watching" in views_txt)
        upcoming = "upcomingEventData" in vr or "UPCOMING" in overlay_styles
        start_ts = (vr.get("upcomingEventData") or {}).get("startTime")
        owner = (vr.get("ownerText") or vr.get("longBylineText") or {}).get("runs") or [{}]
        channel_id = ((owner[0].get("navigationEndpoint") or {}).get("browseEndpoint") or {}).get("browseId")
        duration = _text(vr.get("lengthText"))
        if not duration:  # channel grids sometimes only put the length in the thumbnail overlay
            for ov in _walk(vr.get("thumbnailOverlays", []), "thumbnailOverlayTimeStatusRenderer"):
                duration = _text(ov.get("text"))
                break
        nav = vr.get("navigationEndpoint") or {}
        url = ((nav.get("commandMetadata") or {}).get("webCommandMetadata") or {}).get("url") or ""
        short = "/shorts/" in url or "reelWatchEndpoint" in nav
        if duration and not any(ch.isdigit() for ch in duration):
            duration = None  # "LIVE", "SHORTS", "UPCOMING" etc.
        results.append({
            "id": vid,
            "channel_id": channel_id,
            "title": _text(vr.get("title")) or vid,
            "channel": _text(vr.get("ownerText")) or _text(vr.get("longBylineText")),
            "duration": duration,
            "views": _text(vr.get("shortViewCountText")) or _text(vr.get("viewCountText")),
            "published": _text(vr.get("publishedTimeText")),
            "live": live and not upcoming,
            "upcoming": upcoming,
            "start_ts": int(start_ts) if str(start_ts or "").isdigit() else None,
            "watching": _text(vr.get("viewCountText")) if live else None,
            "short": short and not live,
            "thumb": f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg",
        })
    results += _parse_lockups(data, seen)
    token = None
    for cmd in _walk(data, "continuationCommand"):
        token = cmd.get("token") or token
    return results, token


def _content(node: Any) -> Optional[str]:
    """Text in the newer view-model format: {"content": "..."}; falls back to the older formats."""
    if isinstance(node, dict):
        if isinstance(node.get("content"), str):
            return node["content"]
        return _text(node)
    return node if isinstance(node, str) else None


def _parse_lockups(data: dict, seen: set) -> list[dict]:
    """YouTube is moving channel pages (Live tab first) to "lockupViewModel" cards. Same fields, new shape."""
    out = []
    for lv in _walk(data, "lockupViewModel"):
        vid = lv.get("contentId")
        ctype = str(lv.get("contentType", ""))
        if not vid or vid in seen or (ctype and "VIDEO" not in ctype):
            continue
        seen.add(vid)
        meta = ((lv.get("metadata") or {}).get("lockupMetadataViewModel")) or {}
        title = _content(meta.get("title")) or vid
        badges = [(str(b.get("text") or _content(b.get("text")) or ""), str(b.get("badgeStyle", "")))
                  for b in _walk(lv.get("contentImage") or lv, "thumbnailBadgeViewModel")]
        parts = [(_content(p.get("text")) or "") for p in _walk(meta, "metadataParts") for p in (p if isinstance(p, list) else [p])]
        parts = [p for p in parts if p]
        duration = next((t for t, _ in badges if re.fullmatch(r"\d+(:\d{2}){1,2}", t.strip())), None)
        live = any(t.strip().upper() == "LIVE" or "LIVE" in st.upper() for t, st in badges) or \
            any("watching" in p.lower() for p in parts)
        upcoming = any("UPCOMING" in (t + st).upper() for t, st in badges) or \
            any(p.lower().startswith(("scheduled", "premieres")) for p in parts)
        views = next((p for p in parts if re.search(r"(views?|watching)$", p.lower())), None)
        published = next((p for p in parts if "ago" in p.lower()), None)
        url = str(next(_walk(lv, "url"), "") or "")
        out.append({
            "id": vid, "channel_id": None, "title": title,
            "channel": next((p for p in parts if p not in (views, published)), None),
            "duration": duration, "views": None if live else views, "published": published,
            "live": live and not upcoming, "upcoming": upcoming, "start_ts": None,
            "watching": views if live else None, "short": "/shorts/" in url,
            "thumb": f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg",
        })
    return out


async def _innertube(http: aiohttp.ClientSession, query: str, token: Optional[str], params: str = VIDEOS_ONLY):
    body: dict[str, Any] = {
        "context": {"client": {"clientName": "WEB", "clientVersion": CLIENT_VERSION, "hl": "en", "gl": "US"}}
    }
    if token:
        body["continuation"] = token
    else:
        body["query"] = query
        body["params"] = params
    async with http.post(INNERTUBE_URL, json=body, timeout=aiohttp.ClientTimeout(total=10)) as r:
        r.raise_for_status()
        return _parse(await r.json())


def _ytdlp_search(query: str, n: int = 24) -> list[dict]:
    import yt_dlp  # imported lazily; only needed for the fallback

    opts = {"quiet": True, "skip_download": True, "extract_flat": True, "noplaylist": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch{n}:{query}", download=False)
    out = []
    for e in info.get("entries") or []:
        vid = e.get("id")
        if not vid:
            continue
        d = e.get("duration")
        dur = None
        if d:
            d = int(d)
            dur = f"{d // 3600}:{d % 3600 // 60:02d}:{d % 60:02d}" if d >= 3600 else f"{d // 60}:{d % 60:02d}"
        views = e.get("view_count")
        out.append({
            "id": vid, "channel_id": e.get("channel_id"), "short": "/shorts/" in (e.get("url") or ""),
            "title": e.get("title") or vid, "channel": e.get("channel") or e.get("uploader"),
            "duration": dur, "views": f"{views:,} views" if views else None, "published": None,
            "live": e.get("live_status") == "is_live",
            "thumb": f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg",
        })
    return out


async def search(http: aiohttp.ClientSession, query: str, token: Optional[str] = None,
                 time: str = "", sort: str = "", length: str = "") -> dict:
    """Returns {"results": [...], "next": token_or_None, "source": "innertube"|"yt-dlp", "raw": n}."""
    params = build_params(time, sort, length)
    source = "innertube"
    try:
        results, nxt = await _innertube(http, query, token, params)
        if not results and not token:
            log.warning("Innertube returned no videos for %r; trying yt-dlp", query)
            raise LookupError("empty")
    except Exception as e:
        if token:
            raise
        if not isinstance(e, LookupError):
            log.warning("Innertube search failed (%s); trying yt-dlp", e)
        results, nxt, source = await asyncio.to_thread(_ytdlp_search, query), None, "yt-dlp"
    results = no_shorts([_enrich(r) for r in results])
    raw = len(results)
    return {"results": apply_filters(results, time, length), "next": nxt, "source": source, "raw": raw}
