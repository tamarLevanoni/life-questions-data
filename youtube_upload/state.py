from __future__ import annotations

import fcntl
import json
import os
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .core import DATA_DIR, ToolError


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def atomic_json(path: Path, data: dict) -> None:
    private_dir(path.parent)
    fd, name = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


class State:
    def __init__(self, directory: Path = DATA_DIR):
        self.directory = directory
        self.path = directory / "state.json"
        self.data = {"version": 1, "channel_id": None, "entries": {}, "playlists": {}, "pilots": {}}

    def load(self):
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if data.get("version") != 1 or not all(isinstance(data.get(k), dict)
                                                       for k in ("entries", "playlists", "pilots")):
                raise ValueError()
            for key, entry in data["entries"].items():
                if not isinstance(entry, dict) or entry.get("story_id") != key or not entry.get("status"):
                    raise ValueError()
                if entry.get("status") == "uploaded" and not entry.get("video_id"):
                    raise ValueError()
            self.data = data
        except (ValueError, TypeError, AttributeError):
            raise ToolError("קובץ המעקב פגום או בגרסה לא נתמכת; אין לאפס אותו או להעלות לפני בדיקה.") from None

    def save(self):
        atomic_json(self.path, self.data)

    @contextmanager
    def locked(self):
        private_dir(self.directory)
        with (self.directory / "tool.lock").open("a+") as stream:
            os.fchmod(stream.fileno(), 0o600)
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ToolError("מופע נוסף של הכלי פועל; יש להמתין לסיומו.") from None
            try:
                self.load()
                yield self
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)
