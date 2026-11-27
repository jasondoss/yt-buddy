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
    """[{id, name, avatar, added}] in the order they were added."""

    def __init__(self, data_dir: Path):
        super().__init__(data_dir / "favorites.json", [])

    def ids(self) -> set[str]:
        return {c["id"] for c in self.data}

    def add(self, cid: str, name: Optional[str], avatar: Optional[str]) -> None:
        for c in self.data:
            if c["id"] == cid:  # already there: refresh name/avatar
                c["name"] = name or c.get("name")
                c["avatar"] = avatar or c.get("avatar")
                break
        else:
            self.data.append({"id": cid, "name": name or cid, "avatar": avatar, "added": time.time()})
        self.save()

    def remove(self, cid: str) -> None:
        self.data = [c for c in self.data if c["id"] != cid]
        self.save()


class History(JsonStore):
    """Most recent first: [{id, title, author, channel_id, played_at}]."""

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

    def remove(self, index_played_at: float) -> None:
        self.data = [h for h in self.data if h["played_at"] != index_played_at]
        self.save()

    def clear(self) -> None:
        self.data = []
        self.save()
