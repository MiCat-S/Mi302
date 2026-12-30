"""線上片頭片尾庫。只查單集，命中長期保留，查無資料七天後再試。"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from email.utils import parsedate_to_datetime

import httpx

from .workers import WorkQueue

log = logging.getLogger(__name__)
MISS_TTL = 7 * 86400
SOURCES = (
    ("theintrodb", "https://api.theintrodb.org/v4/media", "Tmdb"),
    ("introdb", "https://api.introdb.app/segments", "Imdb"),
    ("skipdb", "https://api.skipdb.tv/api/segments", "Imdb"),
)


def _reset(value: str, now: int) -> int:
    """重設時間可能是剩餘秒數、Unix 時間、ISO 8601 或 HTTP 日期。"""
    if value.isdecimal():
        n = int(value)
        if n >= 10**12:
            return n // 1000
        return n if n >= 10**9 else now + n
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except ValueError:
        try:
            return int(parsedate_to_datetime(value).timestamp())
        except (ValueError, TypeError, OverflowError):
            return 0


def cooldown_until(response: httpx.Response, now: int) -> int:
    headers = response.headers
    limited = response.status_code == 429
    until = _reset(headers["Retry-After"], now) if "Retry-After" in headers else 0
    for prefix in ("X-RateLimit", "X-UsageLimit"):
        remaining = headers.get(prefix + "-Remaining")
        reset = headers.get(prefix + "-Reset")
        # 每次請求都可能帶每日額度的重設時間，還有餘額不能把短期限流當成整天。
        if reset and (remaining == "0" or (limited and remaining is None)):
            until = max(until, _reset(reset, now))
    if until > now:
        return until
    return now + 60 if limited else 0


def _segment(value) -> dict:
    if isinstance(value, list):  # TheIntroDB 可有多段，播放器只支援一組
        value = value[0] if value else None
    return value or {}


def _ticks(segment: dict, key: str) -> int:
    if segment.get(key + "_ms") is not None:
        return int(segment[key + "_ms"]) * 10_000
    return round(float(segment.get(key + "_sec") or 0) * 10_000_000)


def parse_marks(data: dict, runtime: int) -> dict:
    parts = data.get("segments", data)  # SkipDB 多包一層
    intro = _segment(parts.get("intro"))
    credits = _segment(parts.get("credits") or parts.get("outro"))
    start, end, tail = _ticks(intro, "start"), _ticks(intro, "end"), _ticks(credits, "start")
    marks = {}
    if 0 <= start < end and (not runtime or end <= runtime):
        marks["intro"] = (start, end)
    if tail > 0 and (not runtime or tail < runtime):
        marks["credits"] = tail
    return marks


class OnlineIntros:
    def __init__(self, db, config):
        self.db = db
        self.config = config
        self.queue = WorkQueue(self._lookup, 64)
        self.cooldowns: dict[str, int] = {}
        self.last_error = ""

    def status(self) -> dict:
        return {
            "enabled": self.config.intro_online.enabled,
            "cached": self.db.scalar("SELECT COUNT(*) FROM intro_online WHERE miss_until=0"),
            "queue": len(self.queue),
            "cooldowns": {k: v for k, v in self.cooldowns.copy().items() if v > time.time()},
            "last_error": self.last_error,
        }

    def _error(self, name: str, reason: str, until: int) -> None:
        self.last_error = f"{name}：{reason}"
        self.cooldowns[name] = until
        log.warning("線上片頭片尾查詢失敗，暫停使用 %s", self.last_error)

    def _fetch(self, name, url, params, runtime):
        cfg = self.config.intro_online
        key = getattr(cfg, name + "_key")
        headers = {"Authorization": "Bearer " + key} if key else {}
        try:
            response = httpx.get(url, params=params, headers=headers, proxy=cfg.proxy or None, trust_env=False, timeout=5)
            now = int(time.time())
            until = cooldown_until(response, now)
            if until:
                self.cooldowns[name] = until
            if response.status_code in (404, 204):
                return {}
            if response.status_code != 200:
                delay = 300 if response.status_code in (401, 403) else 60
                self._error(name, f"HTTP {response.status_code}", until or now + delay)
                return None
            return parse_marks(response.json(), runtime)
        except ImportError:
            self._error(name, "使用 SOCKS 代理需要安裝 socksio", int(time.time()) + 60)
            return None
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, TypeError, AttributeError, OverflowError) as exc:
            self._error(name, f"連線或回應格式錯誤（{type(exc).__name__}）", int(time.time()) + 60)
            return None

    def _lookup(self, item_id: int) -> None:
        row = self.db.one(
            "SELECT e.parent_index_number, e.index_number, e.runtime_ticks, s.provider_ids "
            "FROM items e JOIN items s ON s.id=e.series_id WHERE e.id=?", (item_id,))
        if not row or row["parent_index_number"] is None or not row["index_number"]:
            return
        ids = json.loads(row["provider_ids"] or "{}")
        runtime = row["runtime_ticks"] or 0
        tried = failed = False
        for name, url, provider in SOURCES:
            if self.queue.workers.halted or not self.config.intro_online.enabled or not self.config.server.intro_skip:
                return
            if not ids.get(provider):
                continue
            if self.cooldowns.get(name, 0) > time.time():
                failed = True
                continue
            params = {"season": row["parent_index_number"], "episode": row["index_number"],
                      provider.lower() + "_id": ids[provider]}
            if runtime and name == "theintrodb":
                params["duration_ms"] = runtime // 10_000
            if runtime and name == "skipdb":
                params["duration"] = runtime / 10_000_000
            tried = True
            marks = self._fetch(name, url, params, runtime)
            if marks:
                self._save(item_id, name, marks, 0)
                return
            if marks is None:
                failed = True
        # 暫時連不上、限流或缺少識別碼，都不能當作查無資料封住七天。
        if tried and not failed:
            self._save(item_id, None, {}, int(time.time()) + MISS_TTL)

    def _save(self, item_id, source, marks, miss_until):
        start, end = marks.get("intro", (None, None))
        self.db.execute(
            "INSERT OR REPLACE INTO intro_online(item_id,source,intro_start,intro_end,credits_start,miss_until) "
            "SELECT COALESCE(version_of,id),?,?,?,?,? FROM items WHERE id=?",
            (source, start, end, marks.get("credits"), miss_until, item_id),
        )
