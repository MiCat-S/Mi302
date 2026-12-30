"""115 讀取用量與播放活躍視窗。日期依伺服器本機時間，播放逾時用單調時鐘。"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, timedelta

from .db import Database

MODULES = ("playback", "prober", "disc", "sync", "webdav", "tools", "other")
COUNTERS = ("requests", "direct_links", "bytes_read")
KEEP_DAYS = 35


@dataclass
class ProbeUsage:
    """有些短連結沒副檔名，讀到檔頭才知道是 ISO，取直鏈和檔頭要一起歸到 disc。"""

    module: str | None = None
    requests: int = 0
    direct_links: int = 0
    bytes_read: int = 0


_module: ContextVar[str | ProbeUsage] = ContextVar("p115_module", default="other")


@contextmanager
def module(name: str | ProbeUsage):
    token = _module.set(name)
    try:
        yield
    finally:
        _module.reset(token)


class Usage:
    def __init__(self, db: Database):
        self.db = db
        self._playing: dict[str, float] = {}
        self._play_lock = threading.Lock()
        self._lock = threading.Lock()
        self._pending: dict[tuple[str, str], list[int]] = {}
        self._last_flush = time.monotonic()
        self._pruned = None

    def mark_playback(self, key: str, active: bool = True, ttl: float = 180.0) -> None:
        with self._play_lock:
            if active:
                self._expire()
                self._playing[key] = time.monotonic() + ttl
            else:
                self._playing.pop(key, None)

    def _expire(self) -> None:
        now = time.monotonic()
        for key in [k for k, until in self._playing.items() if until <= now]:
            del self._playing[key]

    def active_playbacks(self) -> int:
        with self._play_lock:
            self._expire()
            return len(self._playing)

    def is_playback_active(self) -> bool:
        return self.active_playbacks() > 0

    @contextmanager
    def probe(self):
        counts = ProbeUsage()
        try:
            with module(counts):
                yield counts
        finally:
            if counts.module and (counts.requests or counts.bytes_read):
                self.record(**vars(counts))

    def request(self, request) -> None:
        """兩個 115 通道的 httpx 請求掛鉤。目錄樹的下載是檔案，並非 API。"""
        if not request.extensions.get("p115_file"):
            self.record(requests=1, direct_links=int(request.url.path in (
                "/android/2.0/ufile/download", "/open/ufile/downurl",
            )))

    def record(self, module: str | None = None, *, requests=0, direct_links=0, bytes_read=0) -> None:
        name = module or _module.get()
        if isinstance(name, ProbeUsage):
            name.requests += requests
            name.direct_links += direct_links
            name.bytes_read += bytes_read
            return
        key = (date.today().isoformat(), name if name in MODULES else "other")
        with self._lock:
            counts = self._pending.setdefault(key, [0, 0, 0])
            counts[0] += requests
            counts[1] += direct_links
            counts[2] += bytes_read
            if time.monotonic() - self._last_flush >= 5:
                self._flush()

    def flush(self) -> None:
        with self._lock:
            self._flush()

    def _flush(self) -> None:
        today = date.today()
        if not self._pending and self._pruned == today:
            return
        with self.db.transaction() as conn:
            conn.executemany(
                "INSERT INTO p115_usage VALUES (?,?,?,?,?) ON CONFLICT(day,module) DO UPDATE SET "
                "requests=requests+excluded.requests,direct_links=direct_links+excluded.direct_links,"
                "bytes_read=bytes_read+excluded.bytes_read",
                ((day, name, *counts) for (day, name), counts in self._pending.items()),
            )
            if self._pruned != today:
                conn.execute("DELETE FROM p115_usage WHERE day<?", ((today - timedelta(days=KEEP_DAYS - 1)).isoformat(),))
        self._pending.clear()
        self._pruned = today
        self._last_flush = time.monotonic()

    def clear(self) -> int:
        with self._lock:
            self._flush()
            return self.db.execute("DELETE FROM p115_usage").rowcount

    def history(self, days: int) -> list[dict]:
        self.flush()
        today = date.today()
        result = {}
        for offset in range(days):
            day = (today - timedelta(days=offset)).isoformat()
            result[day] = dict(day=day, requests=0, direct_links=0, bytes_read=0, by_module={})
        for row in self.db.query("SELECT * FROM p115_usage WHERE day BETWEEN ? AND ?", (min(result), max(result))):
            entry = result[row["day"]]
            entry["by_module"][row["module"]] = {k: row[k] for k in COUNTERS}
            for k in COUNTERS:
                entry[k] += row[k]
        return list(result.values())
