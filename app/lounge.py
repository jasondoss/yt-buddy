"""Keeps one persistent Lounge API connection to the youtube.com/tv screen."""

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Optional

import aiohttp
from pyytlounge import (
    AutoplayModeChangedEvent,
    AutoplayUpNextEvent,
    EventListener,
    NowPlayingEvent,
    PlaybackStateEvent,
    VolumeChangedEvent,
    DisconnectedEvent,
    YtLoungeApi,
    State,
)
from pyytlounge.models import DpadCommand

from .store import Dislikes, Favorites, History, Later, Loved
from .store import State as AppState

log = logging.getLogger("ytbuddy")

def _env(name: str, default=None):
    return os.environ.get(f"YTBUDDY_{name}") or os.environ.get(f"YTREMOTE_{name}") or default  # old names still work


DATA_DIR = Path(_env("DATA", Path(__file__).resolve().parent.parent / "data"))
AUTH_FILE = DATA_DIR / "auth.json"
DEVICE_NAME = _env("NAME", "YT Buddy")

STATE_NAMES = {
    State.Stopped: "stopped",
    State.Buffering: "ended",
    State.Playing: "playing",
    State.Paused: "paused",
    State.Starting: "buffering",
    State.Cued: "cued",
    State.Advertisement: "ad",
    State.AdSkipped: "ad",
}


class _Listener(EventListener):
    def __init__(self, mgr: "LoungeManager"):
        super().__init__()
        self.mgr = mgr

    async def playback_state_changed(self, e: PlaybackStateEvent) -> None:
        before = self.mgr.status.get("state")
        self.mgr._set(state=STATE_NAMES.get(e.state, "unknown"),
                      current_time=e.current_time, duration=e.duration)
        self.mgr._note_progress()
        self.mgr._maybe_still_watching(before)

    async def now_playing_changed(self, e: NowPlayingEvent) -> None:
        upd: dict[str, Any] = {"state": STATE_NAMES.get(e.state, "unknown")}
        if e.current_time is not None:
            upd["current_time"] = e.current_time
        if e.duration is not None:
            upd["duration"] = e.duration
        if e.video_id and e.video_id in self.mgr.status["queue"]:
            q = self.mgr.status["queue"]
            self.mgr.status["queue"] = q[q.index(e.video_id) + 1:]
        if e.video_id != self.mgr.status.get("video_id"):
            self.mgr._note_progress()
            self.mgr.history.flush()
            upd["video_id"] = e.video_id
            upd["title"] = upd["author"] = upd["channel_id"] = None
            upd["published"] = upd["published_text"] = upd["views"] = None
            upd["live"] = False
            if e.video_id:
                asyncio.create_task(self.mgr._on_new_video(e.video_id))
        self.mgr._set(**upd)

    async def autoplay_changed(self, e: AutoplayModeChangedEvent) -> None:
        self.mgr._set(autoplay=e.enabled if e.supported else None)

    async def autoplay_up_next_changed(self, e: AutoplayUpNextEvent) -> None:
        vid = e.video_id or None
        self.mgr._set(up_next=vid)
        if vid:
            asyncio.create_task(self.mgr._lookup_meta(vid))

    async def volume_changed(self, e: VolumeChangedEvent) -> None:
        self.mgr._set(volume=e.volume, muted=e.muted)

    async def disconnected(self, e: DisconnectedEvent) -> None:
        self.mgr._set(connected=False, error=f"Screen disconnected ({e.reason or 'no reason given'})")


class LoungeManager:
    def __init__(self) -> None:
        self.api: Optional[YtLoungeApi] = None
        self._task: Optional[asyncio.Task] = None
        self._qlock = asyncio.Lock()
        self.meta: dict[str, dict] = {}  # video id -> {title, author, channel_id, author_url}
        self.favorites = Favorites(DATA_DIR)
        self.history = History(DATA_DIR)
        self.later = Later(DATA_DIR)
        self.loved = Loved(DATA_DIR)
        self.music = Loved(DATA_DIR, "music.json")  # 🎵 the music list: same shape as favorites
        self.state = AppState(DATA_DIR)
        self.last_cmd = time.time()
        self._last_poke = 0.0
        self._rescuing = False
        self.dislikes = Dislikes(DATA_DIR)
        self.resolver = None  # set by main: async (url) -> channel id
        self.details = None  # set by main: async (video id) -> {published, published_text, views, channel_id}
        self._http: Optional[aiohttp.ClientSession] = None
        self.status: dict[str, Any] = self._blank_status()

    @staticmethod
    def _blank_status() -> dict[str, Any]:
        return {
            "paired": False, "connected": False, "screen_name": None, "error": None,
            "video_id": None, "title": None, "author": None, "channel_id": None,
            "state": "stopped", "current_time": 0.0, "duration": 0.0,
            "volume": None, "muted": False, "updated_at": time.time(),
            "autoplay": None, "up_next": None, "queue": [],
            "published": None, "published_text": None, "views": None, "live": False,
        }

    def _set(self, **kw: Any) -> None:
        self.status.update(kw)
        self.status["updated_at"] = time.time()

    # ---------- lifecycle ----------
    async def start(self) -> None:
        self._http = aiohttp.ClientSession()
        self._ticker = asyncio.create_task(self._progress_loop())
        self.api = YtLoungeApi(DEVICE_NAME, _Listener(self), logger=log)
        await self.api.__aenter__()
        if AUTH_FILE.exists():
            try:
                self.api.load_auth_state(json.loads(AUTH_FILE.read_text()))
                self._set(paired=self.api.paired())
            except Exception:
                log.exception("Could not load saved pairing; ignoring it")
        self._restart_loop()

    def _note_progress(self) -> None:
        """How far into the current video the TV is, for History's progress bars."""
        st = self.status
        vid, dur = st.get("video_id"), st.get("duration") or 0
        if not vid or dur <= 0 or st.get("live"):
            return
        pos = st.get("current_time") or 0
        if st.get("state") == "playing":
            pos += time.time() - st.get("updated_at", time.time())
        if st.get("state") == "ended":
            pos = dur
        self.history.progress(vid, min(pos, dur), dur)

    async def _progress_loop(self) -> None:
        n = 0
        while True:
            await asyncio.sleep(15)
            try:
                if self.status.get("connected"):
                    self._note_progress()
                    await self._keepalive()
                n += 1
                if n % 4 == 0:  # write to disk about once a minute
                    self.history.flush()
            except Exception:
                log.debug("progress tick failed", exc_info=True)

    async def stop(self) -> None:
        if getattr(self, "_ticker", None):
            self._ticker.cancel()
        self.history.flush()
        if self._task:
            self._task.cancel()
        if self.api:
            await self.api.close()
        if self._http:
            await self._http.close()

    def _restart_loop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = asyncio.create_task(self._run())

    def _save_auth(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        AUTH_FILE.write_text(json.dumps(self.api.store_auth_state()))

    async def _run(self) -> None:
        """Connect, long-poll for events, and reconnect forever."""
        api = self.api
        backoff = 2
        while True:
            if not api.paired():
                self._set(connected=False)
                return  # nothing to do until someone pairs
            try:
                if not api.linked():
                    await api.refresh_auth()
                if not api.connected():
                    ok = await api.connect()
                    if not ok:  # token probably expired, refresh once and retry
                        await api.refresh_auth()
                        ok = await api.connect()
                    if not ok:
                        raise RuntimeError("Screen refused the connection. Is the youtube.com/tv tab open?")
                    self._save_auth()
                    try:
                        name = api.screen_name
                    except Exception:
                        name = None
                    self._set(connected=True, error=None, screen_name=name)
                    backoff = 2
                    await api.get_now_playing()
                await api.subscribe()  # blocks until the long-poll ends
            except asyncio.CancelledError:
                raise
            except Exception as e:  # network blip, tab closed, etc.
                log.warning("Lounge loop error: %s", e)
                self._set(connected=api.connected(), error=str(e) or e.__class__.__name__)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)

    # ---------- pairing ----------
    async def pair(self, code: str) -> None:
        code = "".join(ch for ch in code if ch.isdigit())
        if not code:
            raise ValueError("Enter the code shown on the TV page")
        if self._task:
            self._task.cancel()
        try:
            ok = await self.api.pair(code)
        except Exception:
            ok = False
        if not ok:
            self._restart_loop()  # keep any previous pairing alive
            raise ValueError("That code didn't work. Codes expire fast, so grab a fresh one.")
        self._save_auth()
        self.status = self._blank_status()
        self._set(paired=True, screen_name=self.api._screen_name)
        self._restart_loop()

    async def unpair(self) -> None:
        if self._task:
            self._task.cancel()
        try:
            if self.api.connected():
                await self.api.disconnect()
        except Exception:
            pass
        AUTH_FILE.unlink(missing_ok=True)
        # fresh api object = fresh device id
        await self.api.close()
        self.api = YtLoungeApi(DEVICE_NAME, _Listener(self), logger=log)
        await self.api.__aenter__()
        self.status = self._blank_status()

    def reconnect(self) -> None:
        self._restart_loop()

    # ---------- commands ----------
    def _require(self) -> YtLoungeApi:
        if not self.api or not self.api.connected():
            raise ConnectionError("Not connected to the TV page")
        self.last_cmd = time.time()  # someone is actually using YT Buddy
        return self.api

    # ---------- "Are you still watching?" ----------
    # YouTube pauses after a long stretch with no button presses, which is exactly what background music
    # looks like. Two defenses: a harmless poke every ~25 minutes while playing, and a rescue when the TV
    # pauses at a video's very start or end after a long quiet stretch (that's the prompt, not a person).
    KEEPALIVE_EVERY = 25 * 60
    QUIET_BEFORE_RESCUE = 40 * 60

    def keep_playing_on(self) -> bool:
        return self.state.get("keep_playing", True)

    async def _keepalive(self) -> None:
        st = self.status
        if not self.keep_playing_on() or st.get("state") != "playing" or not self.api or not self.api.connected():
            return
        if time.time() - max(self.last_cmd, self._last_poke) < self.KEEPALIVE_EVERY:
            return
        self._last_poke = time.time()
        try:
            vol = st.get("volume")
            if vol is not None:
                await self.api.set_volume(int(vol))  # same level: nothing changes, but YouTube sees activity
            log.info("Still-watching keepalive sent")
        except Exception:
            log.debug("keepalive failed", exc_info=True)

    def _maybe_still_watching(self, before: Optional[str]) -> None:
        st = self.status
        if not self.keep_playing_on() or st.get("state") != "paused" or before not in ("playing", "buffering", "ended"):
            return
        if time.time() - self.last_cmd < self.QUIET_BEFORE_RESCUE:
            return  # somebody pressed something recently: this pause is theirs
        t, d = st.get("current_time") or 0, st.get("duration") or 0
        at_edge = t <= 10 or (d and d - t <= 10)
        if not at_edge or st.get("live"):
            return  # a mid-video pause is a person (from the phone app or the TV remote); leave it alone
        if self._rescuing:
            return
        self._rescuing = True
        asyncio.create_task(self._rescue())

    async def _rescue(self) -> None:
        try:
            api = self.api
            await asyncio.sleep(2)
            if self.status.get("state") != "paused" or not api or not api.connected():
                return
            log.info("Looks like 'Are you still watching?': answering it")
            await api.send_dpad_command(DpadCommand("ENTER"))  # the "Yes" button has focus
            await asyncio.sleep(1.5)
            if self.status.get("state") == "paused":
                await api.play()
            n = self.state.get("still_watching_saves", 0) + 1
            self.state.set("still_watching_saves", n)
            self._set(still_watching_at=time.time(), still_watching_saves=n)
            self._last_poke = time.time()
        except Exception:
            log.warning("Still-watching rescue failed", exc_info=True)
        finally:
            self._rescuing = False

    async def command(self, name: str) -> None:
        api = self._require()
        fn = {
            "play": api.play, "pause": api.pause, "next": api.next,
            "previous": api.previous, "skip_ad": api.skip_ad,
        }.get(name)
        if not fn:
            raise ValueError(f"Unknown command {name}")
        await fn()

    async def toggle(self) -> None:
        await self.command("pause" if self.status.get("state") == "playing" else "play")

    async def seek(self, seconds: float) -> None:
        await self._require().seek_to(max(0.0, seconds))
        self._set(current_time=max(0.0, seconds))

    async def volume(self, level: int) -> None:
        level = max(0, min(100, int(level)))
        await self._require().set_volume(level)
        self._set(volume=level)

    async def play_video(self, video_id: str) -> None:
        """Play now, starting a fresh queue (so old queued videos don't come back afterwards)."""
        api = self._require()
        try:
            # a new one-video playlist replaces whatever list the TV had
            await api._command("setPlaylist", {"videoId": video_id, "videoIds": video_id,
                                               "currentIndex": 0, "currentTime": 0, "listId": ""})
        except Exception:
            log.warning("Fresh-playlist play failed; falling back to plain play", exc_info=True)
            await api.play_video(video_id)
        self._set(queue=[])

    async def queue_video(self, video_id: str) -> None:
        # addVideo appends to the screen's queue (same as "Add to queue" on the phone)
        await self._require()._command("addVideo", {"videoId": video_id})
        self._set(queue=self.status["queue"] + [video_id])
        asyncio.create_task(self._lookup_meta(video_id))

    async def clear_queue(self) -> None:
        """Empty the TV's queue but keep the current video playing."""
        async with self._qlock:
            await self._clear_keep_current()

    async def set_queue(self, ids: list[str]) -> None:
        """Reorder / trim what YT Buddy queued. The Lounge API has no "move", so: clear, then re-add in order."""
        from collections import Counter
        current = self.status["queue"]
        if Counter(ids) - Counter(current):
            raise ValueError("The queue changed in the meantime; try again")
        if ids == current:
            return
        async with self._qlock:
            api = self._require()
            await self._clear_keep_current()
            for vid in ids:
                await api._command("addVideo", {"videoId": vid})
            self._set(queue=list(ids))

    async def _clear_keep_current(self) -> None:
        api = self._require()
        vid, t = self.status.get("video_id"), self.status.get("current_time") or 0
        playing = self.status.get("state") == "playing"
        if self.status.get("state") == "playing":
            t += time.time() - self.status.get("updated_at", time.time())
        await api._command("clearPlaylist")
        self._set(queue=[])
        await asyncio.sleep(1.5)
        # some TVs stop the current video along with the queue: put it back where it was
        if vid and (self.status.get("video_id") != vid or self.status.get("state") in ("stopped", "ended")):
            await self.play_video(vid)
            await asyncio.sleep(1.5)
            if t > 5:
                await api.seek_to(t)
            if not playing:
                await api.pause()

    async def set_autoplay(self, on: bool) -> None:
        await self._require().set_auto_play_mode(on)
        self._set(autoplay=on)

    async def dpad(self, key: str) -> None:
        await self._require().send_dpad_command(DpadCommand(key.upper()))

    # ---------- metadata & history ----------
    def remember(self, vid: str, **info: Any) -> None:
        """Cache what we know about a video (search/channel results call this)."""
        m = self.meta.setdefault(vid, {})
        m.update({k: v for k, v in info.items() if v})

    def titles(self, ids: list[str]) -> list[dict]:
        return [{"id": i, "title": self.meta.get(i, {}).get("title"), "author": self.meta.get(i, {}).get("author")}
                for i in ids]

    async def _lookup_meta(self, vid: str) -> dict:
        m = self.meta.setdefault(vid, {})
        if not m.get("title") or not m.get("author_url") and not m.get("channel_id"):
            try:
                url = f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={vid}&format=json"
                async with self._http.get(url, timeout=aiohttp.ClientTimeout(total=8)) as r:
                    if r.status == 200:
                        d = await r.json()
                        m.setdefault("title", d.get("title"))
                        m.setdefault("author", d.get("author_name"))
                        m["author_url"] = d.get("author_url")
            except Exception:
                log.debug("oEmbed lookup failed for %s", vid)
        return m

    async def _load_details(self, vid: str) -> None:
        """Publish time + view count for what's playing."""
        try:
            d = await self.details(vid)
        except Exception:
            log.debug("details lookup failed for %s", vid, exc_info=True)
            return
        if d.get("channel_id"):
            self.meta.setdefault(vid, {}).setdefault("channel_id", d["channel_id"])
        if self.status.get("video_id") == vid:
            upd = {"published": d.get("published"), "published_text": d.get("published_text"), "views": d.get("views"),
                   "live": bool(d.get("live"))}
            if d.get("channel_id") and not self.status.get("channel_id"):
                upd["channel_id"] = d["channel_id"]
            self.status.update(upd)  # (not _set: that would nudge the progress bar's clock)

    async def _on_new_video(self, vid: str) -> None:
        if self.details:
            asyncio.create_task(self._load_details(vid))
        m = await self._lookup_meta(vid)
        if self.status.get("video_id") == vid:
            self._set(title=m.get("title"), author=m.get("author"), channel_id=m.get("channel_id"))
        self.history.add(vid, m.get("title"), m.get("author"), m.get("channel_id"))
        self.later.mark_watched(vid)
        # find the channel id from the author's @handle so "view channel" works for anything playing
        if not m.get("channel_id") and m.get("author_url") and self.resolver:
            cid = await self.resolver(m["author_url"])
            if cid:
                m["channel_id"] = cid
                if self.status.get("video_id") == vid:
                    self._set(channel_id=cid)
                self.history.add(vid, m.get("title"), m.get("author"), cid)
