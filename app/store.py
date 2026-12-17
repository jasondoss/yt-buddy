"""Tiny JSON-file stores for favorite channels and play history (shared by every device)."""

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Optional


class JsonStore:
    def __init__(self, path: Path, default: Any):
        self.path = path
        self._lock = threading.Lock()
        try:
            self.data = json.loads(path.read_text())
        except Exception:
            self.data = default

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=1))
            os.replace(tmp, self.path)  # atomic, so a crash never leaves half a file


class Favorites(JsonStore):
    """Saved channels [{id, name, avatar, added, group}], in display order, plus the ordered list of groups.

    group "" means ungrouped. Groups live in groups.json so favorites.json keeps its original shape.
    """

    def __init__(self, data_dir: Path):
        super().__init__(data_dir / "favorites.json", [])
        self._groups = JsonStore(data_dir / "groups.json", [])

    # ----- channels -----
    def ids(self) -> set[str]:
        return {c["id"] for c in self.data}

    def add(self, cid: str, name: Optional[str], avatar: Optional[str], group: Optional[str] = None) -> None:
        for c in self.data:
            if c["id"] == cid:  # already there: refresh name/avatar
                c["name"] = name or c.get("name")
                c["avatar"] = avatar or c.get("avatar")
                break
        else:
            g = self._find(group) or "" if group else ""
            self.data.append({"id": cid, "name": name or cid, "avatar": avatar, "added": time.time(), "group": g})
        self.save()

    def remove(self, cid: str) -> None:
        self.data = [c for c in self.data if c["id"] != cid]
        self.save()

    def move(self, cid: str, group: str, index: Optional[int] = None) -> None:
        """Put a channel in `group` ("" = ungrouped) at position `index` within it (None = at the end)."""
        group = self._find(group) or "" if group else ""
        ch = next((c for c in self.data if c["id"] == cid), None)
        if ch is None:
            raise KeyError("That channel isn't saved")
        rest = [c for c in self.data if c["id"] != cid]
        ch["group"] = group
        members = [i for i, c in enumerate(rest) if (c.get("group") or "") == group]
        if index is None or index >= len(members):
            pos = members[-1] + 1 if members else len(rest)
        else:
            pos = members[max(0, index)]
        rest.insert(pos, ch)
        self.data = rest
        self.save()

    # ----- groups -----
    @property
    def groups(self) -> list[str]:
        return self._groups.data

    def _find(self, name: str) -> Optional[str]:
        name = (name or "").strip().lower()
        return next((g for g in self.groups if g.lower() == name), None)

    def create_group(self, name: str) -> str:
        name = " ".join((name or "").split())[:40]
        if not name:
            raise ValueError("Give the group a name")
        existing = self._find(name)
        if existing:
            return existing
        self._groups.data.append(name)
        self._groups.save()
        return name

    def rename_group(self, old: str, new: str) -> None:
        old_name = self._find(old)
        new = " ".join((new or "").split())[:40]
        if not old_name:
            raise KeyError("No such group")
        if not new:
            raise ValueError("Give the group a name")
        clash = self._find(new)
        if clash and clash != old_name:
            raise ValueError(f'There\'s already a group called "{clash}"')
        self._groups.data = [new if g == old_name else g for g in self.groups]
        for c in self.data:
            if c.get("group") == old_name:
                c["group"] = new
        self._groups.save()
        self.save()

    def delete_group(self, name: str) -> None:
        """Delete a group; its channels become ungrouped (they stay saved)."""
        name = self._find(name)
        if not name:
            return
        self._groups.data = [g for g in self.groups if g != name]
        for c in self.data:
            if c.get("group") == name:
                c["group"] = ""
        self._groups.save()
        self.save()

    def order_groups(self, names: list[str]) -> None:
        wanted = [g for g in (self._find(n) for n in names) if g]
        self._groups.data = list(dict.fromkeys(wanted + self.groups))  # keep any it left out, at the end
        self._groups.save()

    def snapshot(self) -> dict:
        known = set(self.groups)
        for c in self.data:  # tidy: a channel in a group that no longer exists is ungrouped
            if c.get("group") and c["group"] not in known:
                c["group"] = ""
            c.setdefault("group", "")
        return {"groups": self.groups, "channels": self.data}


class History(JsonStore):
    """Most recent first: [{id, title, author, channel_id, played_at, pos, dur}] (pos/dur = how far you got, seconds)."""

    MAX = 300

    def __init__(self, data_dir: Path):
        super().__init__(data_dir / "history.json", [])

    def add(self, vid: str, title: Optional[str], author: Optional[str], channel_id: Optional[str]) -> None:
        now = time.time()
        if self.data and self.data[0]["id"] == vid and now - self.data[0]["played_at"] < 6 * 3600:
            # same video still/again on screen: just fill in anything we learned since
            self.data[0].update({k: v for k, v in
                                 {"title": title, "author": author, "channel_id": channel_id}.items() if v})
        else:
            self.data.insert(0, {"id": vid, "title": title, "author": author,
                                 "channel_id": channel_id, "played_at": now})
            del self.data[self.MAX:]
        self.save()

    _dirty = False

    def progress(self, vid: str, pos: float, dur: float) -> None:
        """Remember the furthest point reached (kept in memory; flush() writes it out)."""
        for h in self.data[:5]:
            if h["id"] == vid:
                if pos > (h.get("pos") or 0) + 1 or h.get("dur") != round(dur):
                    h["pos"], h["dur"] = round(max(pos, h.get("pos") or 0)), round(dur)
                    self._dirty = True
                return

    def flush(self) -> None:
        if self._dirty:
            self._dirty = False
            self.save()

    def remove(self, index_played_at: float) -> None:
        self.data = [h for h in self.data if h["played_at"] != index_played_at]
        self.save()

    def clear(self) -> None:
        self.data = []
        self.save()


class Loved(JsonStore):
    """❤️ favorite videos, newest first: [{id, title, channel, channel_id, duration, added}]."""

    def __init__(self, data_dir: Path, filename: str = "loved.json"):
        super().__init__(data_dir / filename, [])

    def has(self, vid: str) -> bool:
        return any(v["id"] == vid for v in self.data)

    def add(self, vid: str, **info: Any) -> None:
        if self.has(vid):
            return
        keep = {k: info.get(k) for k in ("title", "channel", "channel_id", "duration")}
        self.data.insert(0, {"id": vid, **keep, "added": time.time()})
        self.save()

    def remove(self, vid: str) -> None:
        self.data = [v for v in self.data if v["id"] != vid]
        self.save()


class Later(JsonStore):
    """"Save for later": [{id, title, channel, channel_id, duration, added, watched}] oldest first."""

    def __init__(self, data_dir: Path):
        super().__init__(data_dir / "later.json", [])

    def has(self, vid: str) -> bool:
        return any(v["id"] == vid for v in self.data)

    def add(self, vid: str, **info: Any) -> None:
        if self.has(vid):
            return
        keep = {k: info.get(k) for k in ("title", "channel", "channel_id", "duration")}
        self.data.append({"id": vid, **keep, "added": time.time(), "watched": False})
        self.save()

    def remove(self, vid: str) -> None:
        self.data = [v for v in self.data if v["id"] != vid]
        self.save()

    def mark_watched(self, vid: str) -> None:
        for v in self.data:
            if v["id"] == vid and not v.get("watched"):
                v["watched"] = True
                v["watched_at"] = time.time()
                self.save()

    def clear_watched(self) -> None:
        self.data = [v for v in self.data if not v.get("watched")]
        self.save()


class Dislikes(JsonStore):
    """Videos you've hurled on: {video id: when}, plus what they were and how bad (dislikes_info.json:
    level 1 = 🤮, 2 = 💩) for the Hall of Shame. Purely for your own satisfaction."""

    def __init__(self, data_dir: Path):
        super().__init__(data_dir / "dislikes.json", {})
        self.info = JsonStore(data_dir / "dislikes_info.json", {})

    def add(self, vid: str, level: int = 1, **info: Any) -> None:
        self.data[vid] = time.time()
        known = self.info.data.get(vid, {})
        known.update({k: v for k, v in info.items() if v})
        known["level"] = 2 if level >= 2 else 1
        self.info.data[vid] = known
        self.info.save()
        self.save()

    def fill(self, vid: str, **info: Any) -> None:
        """Fill in details we learned later (never overwrites)."""
        known = self.info.data.setdefault(vid, {})
        new = {k: v for k, v in info.items() if v and not known.get(k)}
        if new:
            known.update(new)
            self.info.save()

    def levels(self) -> dict[str, int]:
        return {vid: self.info.data.get(vid, {}).get("level", 1) for vid in self.data}

    def shame(self) -> dict:
        videos = [{"id": vid, "at": at, **self.info.data.get(vid, {})}
                  for vid, at in sorted(self.data.items(), key=lambda kv: kv[1], reverse=True)]
        by: dict[str, dict] = {}
        for v in videos:
            key = v.get("channel_id") or v.get("channel") or "?"
            c = by.setdefault(key, {"channel": v.get("channel") or "Unknown channel", "channel_id": v.get("channel_id"),
                                    "count": 0, "vomit": 0, "poop": 0, "score": 0, "last": 0})
            v.setdefault("level", 1)
            c["count"] += 1
            c["poop" if v["level"] >= 2 else "vomit"] += 1
            c["score"] += 2 if v["level"] >= 2 else 1  # 💩 counts double
            c["last"] = max(c["last"], v["at"])
        ranking = sorted(by.values(), key=lambda c: (-c["score"], -c["last"]))
        poop = sum(1 for v in videos if v["level"] >= 2)
        return {"total": len(videos), "poop": poop, "channels": ranking, "videos": videos}

    def remove(self, vid: str) -> None:
        self.data.pop(vid, None)
        self.info.data.pop(vid, None)
        self.info.save()
        self.save()


class State(JsonStore):
    """Small odds and ends: {"subs_seen_at": when you last looked at Subs}."""

    def __init__(self, data_dir: Path):
        super().__init__(data_dir / "state.json", {})

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self.data[key] = value
        self.save()
