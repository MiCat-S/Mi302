"""Telegram 通知。同步和播放只負責排隊，查新片、讀圖、傳送都在背景。"""

from __future__ import annotations

import html
import logging
import threading
import time
from collections import defaultdict
from dataclasses import replace
from itertools import groupby
from pathlib import Path

import httpx

from . import settings
from .dto import Prefetch
from .workers import WorkQueue

log = logging.getLogger(__name__)


def episode_ranges(episodes) -> str:
    """各季分開，只合併連續的集號。"""
    by_season = defaultdict(set)
    unknown = 0
    for ep in episodes:
        if ep["index_number"] is None or ep["parent_index_number"] is None:
            unknown += 1
        else:
            by_season[ep["parent_index_number"]].add(ep["index_number"])
    ranges = []
    for season in sorted(by_season):
        for _, run in groupby(enumerate(sorted(by_season[season])), lambda pair: pair[1] - pair[0]):
            numbers = [n for _, n in run]
            end = f"–E{numbers[-1]:02d}" if len(numbers) > 1 else ""
            ranges.append(f"S{season:02d}E{numbers[0]:02d}{end}")
    if unknown:
        ranges.append(f"未編號 {unknown} 集")
    return "、".join(ranges)


def _image(rows):
    for row in rows:
        for col in ("primary_image", "backdrop_image", "thumb_image"):
            if row[col] and Path(row[col]).is_file():
                return Path(row[col])
    return None


def additions(db, paths, favorites_only: bool):
    """同部電影的不同版本共用一則；集數聚合到劇，以任一使用者收藏整部劇為準。"""
    grouped = defaultdict(list)
    for row in Prefetch.select(db, "SELECT * FROM items WHERE path IN ({}) AND type IN ('Movie','Episode')", paths):
        owner = row["series_id"] if row["type"] == "Episode" else row["version_of"] or row["id"]
        grouped[owner].append(row)
    sql = "SELECT * FROM items i WHERE i.id IN ({})"
    if favorites_only:
        sql += " AND (i.type='Movie' OR EXISTS (SELECT 1 FROM user_data WHERE item_id=i.id AND is_favorite=1))"
    for row in Prefetch.select(db, sql, list(grouped)):
        files = grouped[row["id"]]
        year = f"（{row['year']}）" if row["year"] else ""
        title = row["name"] + year
        if row["type"] == "Series":
            text = f"新集入庫｜{title}\n{episode_ranges(files)}"
        else:
            text = f"電影入庫｜{title}"
        yield text, _image([row, *files])


class TelegramError(Exception):
    """適合直接顯示的失敗原因，不含 Telegram API 網址或憑證。"""


def _post(cfg, proxy, text, photo=None) -> None:
    method = "sendPhoto" if photo else "sendMessage"
    url = f"https://api.telegram.org/bot{cfg.bot_token}/{method}"
    data = {"chat_id": cfg.chat_id, "parse_mode": "HTML"}
    # Telegram 的長度上限按解析 HTML 後的文字計算。先截斷，避免切到一半的跳脫字元。
    data["caption" if photo else "text"] = html.escape(text[:1024 if photo else 4096])
    files = {"photo": photo} if photo else None
    response = httpx.post(url, data=data, files=files, proxy=proxy or None, trust_env=False, timeout=10)
    if response.status_code != 200:
        raise TelegramError(f"HTTP {response.status_code}")
    result = response.json()
    if not isinstance(result, dict) or not result.get("ok"):
        raise TelegramError("Telegram 未接受訊息")


class Telegram:
    def __init__(self, db, config):
        self.db = db
        self.config = config
        self.cfg = config.telegram
        self.queue = WorkQueue(self._deliver, 128)
        self._lock = threading.Lock()
        self.sent = self.failed = 0
        self.last_sent_at = None
        self.last_error = ""

    def status(self) -> dict:
        with self._lock:
            return {"enabled": self.cfg.enabled, "configured": bool(self.cfg.bot_token and self.cfg.chat_id),
                    "queue": len(self.queue), "sent": self.sent, "failed": self.failed,
                    "last_sent_at": self.last_sent_at, "last_error": self.last_error}

    def _failure(self, message: str) -> None:
        with self._lock:
            self.last_error = message
            self.failed += 1
        log.warning("Telegram 通知失敗：%s", message)

    def _enqueue(self, job) -> None:
        if self.cfg.enabled and not self.queue.submit(job):
            self._failure("通知佇列已滿或伺服器正在關閉")

    def alert(self, text: str) -> None:
        if self.cfg.notify_alerts:
            self._enqueue(text)

    def after_sync(self, result) -> None:
        if not self.cfg.enabled:
            return
        if self.cfg.notify_sync_summary and (result.new_files or result.errors):
            self._enqueue(f"115 同步完成｜新增 {len(result.new_files)}、移除 {result.removed}、錯誤 {len(result.errors)}")
        if self.cfg.notify_added and result.new_files:
            self._enqueue(result.new_files)

    def _deliver(self, job) -> None:
        if not self.cfg.enabled:
            return
        if isinstance(job, str):
            self._send(self.cfg, job)
            return
        # 同一對話連發容易遇到 429。群組每分鐘 20 則，私聊每秒 1 則。
        interval = 3 if self.cfg.chat_id.startswith("-") else 1
        for i, (text, photo) in enumerate(additions(self.db, job, self.cfg.added_favorites_only)):
            if i and self.queue.workers.wait(interval):
                return
            if self.queue.workers.halted or not self.cfg.enabled:
                return
            self._send(self.cfg, text, photo)
            if not self.cfg.bot_token or not self.cfg.chat_id:
                return  # 同批缺少設定只報一次

    def test(self, body: dict) -> dict:
        cfg = replace(self.cfg)
        try:
            overrides = {k: body[k] for k in ("bot_token", "chat_id", "proxy") if k in body}
            settings.apply_service("telegram", cfg, overrides)
        except settings.SettingsError as exc:
            return {"ok": False, "message": str(exc)}
        return self._send(cfg, "Mi302 測試通知：Telegram 已連線。")

    def _send(self, cfg, text: str, photo=None) -> dict:
        proxy = cfg.proxy or self.config.server.update_proxy
        try:
            if not cfg.bot_token or not cfg.chat_id:
                raise TelegramError("請填寫 Telegram Bot Token 和 Chat ID")
            sent_photo = False
            if photo:
                try:
                    with photo.open("rb") as file:
                        _post(cfg, proxy, text, file)
                    sent_photo = True
                except (OSError, httpx.HTTPError, ValueError, TelegramError) as exc:
                    log.warning("Telegram 圖片傳送失敗（%s），改傳文字", type(exc).__name__)
            if not sent_photo:
                _post(cfg, proxy, text)
        except (httpx.HTTPError, httpx.InvalidURL, ImportError, OSError, ValueError, TelegramError) as exc:
            # httpx 例外可能含帶 Bot Token 的完整網址，不能原樣印出。
            message = str(exc) if isinstance(exc, TelegramError) else f"無法傳送 Telegram 通知（{type(exc).__name__}）"
            if isinstance(exc, ImportError):
                message = "使用 SOCKS 代理需要安裝 socksio"
            self._failure(message)
            return {"ok": False, "message": message}
        with self._lock:
            self.sent += 1
            self.last_sent_at = int(time.time())
            self.last_error = ""
        return {"ok": True, "message": "已傳送 Telegram 通知"}
