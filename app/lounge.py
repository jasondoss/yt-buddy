"""Keeps one persistent Lounge API connection to the youtube.com/tv screen."""

import asyncio
import json
import random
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


class _Api(YtLoungeApi):
    """The Lounge client, plus a note of when the TV last sent us anything (so a silent, stuck long-poll shows up)."""
    last_rx = 0.0

    async def _process_events(self, events):
        self.last_rx = time.time()
        await super()._process_events(events)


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
        self.mgr._mark_lost(f"Screen disconnected ({e.reason or 'no reason given'})")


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
        self._wake = asyncio.Event()  # nudge(): cut a retry wait short
        self._ever_connected = False  # so the first connect isn't celebrated as a "reconnect"
        self._lost_at: Optional[float] = None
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
            "reconnecting": False, "reconnects": 0, "reconnected_at": None, "down_for": None,
        }

    def _set(self, **kw: Any) -> None:
        self.status.update(kw)
        self.status["updated_at"] = time.time()

    # ---------- lifecycle ----------
    async def start(self) -> None:
        self._http = aiohttp.ClientSession()
        self._ticker = asyncio.create_task(self._progress_loop())
        self.api = _Api(DEVICE_NAME, _Listener(self), logger=log)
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

    # ---------- staying connected ----------
    # The TV page drops us now and then: YouTube expires the session, the page reloads, Chrome restarts, the network
    # blips. The loop below reconnects by itself, and a watchdog catches the sneaky case where a command finds the
    # session gone (or the long-poll goes silent) while the loop is still sitting in a long-poll that never ends.
    RETRY_STEPS = (1, 2, 4, 8, 15, 30)  # seconds between tries; keeps trying every 30s after that
    QUIET_LIMIT = 5 * 60  # no word at all from the TV for this long: start a fresh long-poll

    def _mark_lost(self, error: Optional[str] = None) -> None:
        if self._lost_at is None:
            self._lost_at = time.time()
        # (status.update, not _set: _set would nudge the progress bar's clock)
        self.status.update(connected=False, reconnecting=self._ever_connected, error=error or self.status.get("error"))

    def _mark_up(self, name: Optional[str]) -> None:
        upd: dict[str, Any] = {"connected": True, "error": None, "screen_name": name, "reconnecting": False}
        if self._ever_connected and self._lost_at is not None:  # back after a drop: worth a little cheer
            down = max(0, round(time.time() - self._lost_at))
            upd.update(reconnects=self.status.get("reconnects", 0) + 1, reconnected_at=time.time(), down_for=down)
            log.info("Reconnected to the TV page after %ss", down)
        self._ever_connected = True
        self._lost_at = None
        self.status.update(upd)

    async def _nap(self, seconds: float) -> bool:
        """Wait before the next try, unless nudge() says someone wants the TV right now (then True)."""
        self._wake.clear()
        try:
            await asyncio.wait_for(self._wake.wait(), seconds + random.uniform(0, seconds * 0.2))
            return True
        except asyncio.TimeoutError:
            return False

    def _step(self, tries: int) -> float:
        return self.RETRY_STEPS[min(tries, len(self.RETRY_STEPS) - 1)]

    def nudge(self) -> None:
        """Someone is using YT Buddy: if we're disconnected, try again now instead of after the backoff."""
        if not self.api or not self.api.paired():
            return
        if self._task is None or self._task.done():
            self._restart_loop()
        else:
            self._wake.set()

    async def _listen(self, api: YtLoungeApi) -> None:
        """Long-poll for events, but keep an eye on it: bail out if the session dies under us or it goes silent."""
        api.last_rx = time.time()
        sub = asyncio.create_task(api.subscribe())
        try:
            while True:
                done, _ = await asyncio.wait({sub}, timeout=1)
                if done:
                    sub.result()  # re-raises whatever went wrong
                    return
                if not api.connected():
                    log.info("TV session is gone (a command found it expired); reconnecting")
                    self._mark_lost("The TV page dropped the connection")
                    return
                if time.time() - api.last_rx > self.QUIET_LIMIT:
                    log.info("No word from the TV for %ss; starting a fresh long-poll", self.QUIET_LIMIT)
                    return
        finally:
            if not sub.done():
                sub.cancel()
                await asyncio.wait({sub})
            if not sub.cancelled():
                sub.exception()  # (already handled above; this just keeps asyncio quiet)

    async def _run(self) -> None:
        """Connect, long-poll for events, and reconnect forever."""
        api = self.api
        tries = 0
        while True:
            if not api.paired():
                self._set(connected=False, reconnecting=False)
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
                    self._mark_up(name)
                    await api.get_now_playing()
                began = time.time()
                await self._listen(api)
                if api.connected() and not self.status.get("connected"):
                    self.status.update(connected=True, reconnecting=False)
                if time.time() - began < 5:  # the long-poll ended right away: don't hammer YouTube
                    tries = 0 if await self._nap(self._step(tries)) else tries + 1
                else:
                    tries = 0
            except asyncio.CancelledError:
                raise
            except Exception as e:  # network blip, tab closed, etc.
                log.warning("Lounge loop error: %s", e)
                err = str(e) or e.__class__.__name__
                if api.connected():
                    self.status.update(error=err)
                else:
                    self._mark_lost(err)
                # a nudge means someone's using it right now: start the quick retries over
                tries = 0 if await self._nap(self._step(tries)) else tries + 1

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
        self._ever_connected, self._lost_at = False, None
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
        self.api = _Api(DEVICE_NAME, _Listener(self), logger=log)
        await self.api.__aenter__()
        self.status = self._blank_status()
        self._ever_connected, self._lost_at = False, None

    def reconnect(self) -> None:
        """The Reconnect button: drop the current session and connect fresh."""
        if self.api and self.api.paired():
            self.api._connection_lost()
            self._mark_lost(self.status.get("error"))
        self._restart_loop()

    # ---------- commands ----------
    async def _ready(self, wait: float = 8.0) -> YtLoungeApi:
        """The connected Lounge client. If the TV dropped us, reconnect right now and wait a moment for it."""
        self.last_cmd = time.time()  # someone is actually using YT Buddy
        if self.api and self.api.connected():
            return self.api
        if not self.api or not self.api.paired():
            raise ConnectionError("Not paired with a TV yet")
        self.nudge()
        end = time.time() + wait
        while time.time() < end:
            await asyncio.sleep(0.25)
            if self.api.connected():
                return self.api
        raise ConnectionError("Not connected to the TV page (still trying to reconnect, try again in a moment)")

    async def _send(self, fn) -> bool:
        """Run one command; if it hits an expired session, reconnect and try it once more."""
        api = await self._ready()
        ok = await fn(api)
        if ok is False and not api.connected():
            log.info("Command hit an expired TV session; reconnecting and retrying")
            self._mark_lost("The TV page dropped the connection")
            api = await self._ready()
            ok = await fn(api)
        return ok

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
        fn = {
            "play": lambda a: a.play(), "pause": lambda a: a.pause(), "next": lambda a: a.next(),
            "previous": lambda a: a.previous(), "skip_ad": lambda a: a.skip_ad(),
        }.get(name)
        if not fn:
            raise ValueError(f"Unknown command {name}")
        await self._send(fn)

    async def toggle(self) -> None:
        await self.command("pause" if self.status.get("state") == "playing" else "play")

    async def seek(self, seconds: float) -> None:
        await self._send(lambda a: a.seek_to(max(0.0, seconds)))
        self._set(current_time=max(0.0, seconds))

    async def volume(self, level: int) -> None:
        level = max(0, min(100, int(level)))
        await self._send(lambda a: a.set_volume(level))
        self._set(volume=level)

    async def play_video(self, video_id: str) -> None:
        """Play now, starting a fresh queue (so old queued videos don't come back afterwards)."""
        try:
            # a new one-video playlist replaces whatever list the TV had
            await self._send(lambda a: a._command("setPlaylist", {"videoId": video_id, "videoIds": video_id,
                                                                  "currentIndex": 0, "currentTime": 0, "listId": ""}))
        except ConnectionError:
            raise
        except Exception:
            log.warning("Fresh-playlist play failed; falling back to plain play", exc_info=True)
            await self._send(lambda a: a.play_video(video_id))
        self._set(queue=[])

    async def queue_video(self, video_id: str) -> None:
        # addVideo appends to the screen's queue (same as "Add to queue" on the phone)
        await self._send(lambda a: a._command("addVideo", {"videoId": video_id}))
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
            await self._ready()
            await self._clear_keep_current()
            api = await self._ready()
            for vid in ids:
                await api._command("addVideo", {"videoId": vid})
            self._set(queue=list(ids))

    async def _clear_keep_current(self) -> None:
        api = await self._ready()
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
        await self._send(lambda a: a.set_auto_play_mode(on))
        self._set(autoplay=on)

    async def dpad(self, key: str) -> None:
        await self._send(lambda a: a.send_dpad_command(DpadCommand(key.upper())))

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
