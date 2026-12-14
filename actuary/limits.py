"""Small building blocks that keep the bot affordable and responsive when strangers use it."""
from __future__ import annotations

import json
import os
import threading
import time
from collections import OrderedDict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Hashable


def write_whole(path: Path, text: str) -> None:
    """The bot and the MCP server share these files: neither may ever read one that is half written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f"{path.suffix}.{os.getpid()}-{threading.get_ident()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    for attempt in range(5):
        try:
            return os.replace(tmp, path)
        except PermissionError:                       # Windows: somebody is reading it this very moment
            if attempt == 4:
                tmp.unlink(missing_ok=True)
                raise
            time.sleep(0.05)


class TTLCache:
    """Thread-safe, forgets the oldest entries past `size`."""

    def __init__(self, size: int):
        self.size, self._d, self._lock = size, OrderedDict(), threading.Lock()

    def get(self, key: Hashable, ttl: float) -> Any | None:
        with self._lock:
            hit = self._d.get(key)
        return hit[1] if hit and time.time() - hit[0] < ttl else None

    def put(self, key: Hashable, value: Any) -> None:
        with self._lock:
            self._d[key] = (time.time(), value)
            self._d.move_to_end(key)
            while len(self._d) > self.size:
                self._d.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._d.clear()


class DailyMeter:
    """Adds up something (requests, dollars) per UTC day in a small file, so a restart does not
    reset it. Several processes may share the file: each adds only its own new amount."""
    SAVE_EVERY_S = 5.0

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._day, self._saved, self._new, self._at = "", 0.0, 0.0, 0.0

    def _read(self, day: str) -> float:
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            return float(d["total"]) if d["day"] == day else 0.0
        except (OSError, ValueError, KeyError, TypeError):
            return 0.0

    def _roll(self) -> None:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if day != self._day:
            self._day, self._saved, self._new, self._at = day, self._read(day), 0.0, 0.0

    def add(self, amount: float) -> None:
        with self._lock:
            self._roll()
            self._new += amount
            if time.monotonic() - self._at >= self.SAVE_EVERY_S:
                self._flush()

    def _flush(self) -> None:
        # the larger of disk and memory: a file that can't be read must not hand out a fresh allowance
        total = max(self._read(self._day), self._saved) + self._new
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps({"day": self._day, "total": total}), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            return                                    # locked: keep counting in memory, save next time
        self._saved, self._new, self._at = total, 0.0, time.monotonic()

    def today(self) -> float:
        with self._lock:
            self._roll()
            return self._saved + self._new


class Allowance:
    """At most `per_minute` and `per_day` uses per person. In memory only."""
    MAX_PEOPLE = 20_000

    def __init__(self, per_minute: int, per_day: int):
        self.per_minute, self.per_day = per_minute, per_day
        self._uses: OrderedDict[Hashable, deque[float]] = OrderedDict()
        self._lock = threading.Lock()

    def wait(self, who: Hashable, now: float | None = None) -> float:
        """0 when allowed (and counted), else the seconds until the next one is."""
        now = time.time() if now is None else now
        with self._lock:
            uses = self._uses.setdefault(who, deque())
            self._uses.move_to_end(who)
            while uses and now - uses[0] >= 86400:
                uses.popleft()
            if len(uses) >= self.per_day:
                return uses[-self.per_day] + 86400 - now
            if len(uses) >= self.per_minute and now - uses[-self.per_minute] < 60:
                return uses[-self.per_minute] + 60 - now
            uses.append(now)
            while len(self._uses) > self.MAX_PEOPLE:
                self._uses.popitem(last=False)
            return 0.0
