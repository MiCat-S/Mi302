"""片頭片尾：整合手動設定、播放行為、匯入的章節和線上快取，給播放器使用。

詳細說明見 docs/modules.md 的「embyserver/intro.py」。
"""

from __future__ import annotations

import logging
import statistics
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

from . import versions
from .db import Database
from .dto import media_files
from .intro_online import OnlineIntros
from .mediainfo import MARKERS
from .textutil import title_match

log = logging.getLogger(__name__)

TICK = 10_000_000  # 一秒
# 範圍是查過資料訂的：Emby、Intro Skipper 都掃前 10 分鐘；美劇冷開場最長到 9 分多；動畫 OP 前有冷開場的很常見，
# 3 分鐘後才進 OP 的佔一成；動畫 ED 加預告 99.8% 在最後 5 分鐘內；陸劇規範片頭最多 90 秒、片尾加預告最多 3.5 分鐘。
INTRO_WINDOW = 10 * 60 * TICK  # 片頭最晚從開頭 10 分鐘內開始跳
MAX_INTRO_TICKS = 180 * TICK  # 一次跳過的長度上限：片頭 90 秒加前情提要、重複片段（廣電規範合計最多 150 秒）
MIN_JUMP_TICKS = 15 * TICK  # 往前跳至少 15 秒才算跳片頭
CREDITS_WINDOW = 5 * 60 * TICK  # 片尾區：最後 5 分鐘
MIN_CREDITS_JUMP = 60 * TICK  # 片尾區裡往前跳 60 秒以上：跳過 ED（後面可能還有預告，不一定跳到結尾）
MIN_CREDITS_TICKS = 20 * TICK  # 距離結尾至少 20 秒才算片尾（不然是播完了）
ZONE = 0.25  # 短的集改用前 25%、後 25%：24 分鐘的動畫是前 6 分鐘、後 5 分鐘
MODES = ("auto", "manual", "none")  # 手動設定：照學的、用設定的值、這一季沒有
MAX_MANUAL_TICKS = 60 * 60 * TICK  # 手動設定的時間上限：片頭結束、片尾長度都不超過一小時
SESSION_TTL = 6 * 3600
MAX_SESSIONS = 2000


def imported_marks(chapters: list) -> dict:
    ticks = {}
    for chapter in chapters:
        kind = chapter.get("MarkerType")
        if kind in MARKERS:
            try:
                value = int(chapter["StartPositionTicks"])
            except (KeyError, ValueError, TypeError, OverflowError):
                continue  # 旁檔中的壞標記不能影響其他章節
            if value >= 0:
                ticks.setdefault(kind, value)
    marks = {}
    if "IntroStart" in ticks and ticks["IntroStart"] < ticks.get("IntroEnd", 0):
        marks["intro"] = (ticks["IntroStart"], ticks["IntroEnd"])
    if "CreditsStart" in ticks:
        marks["credits"] = ticks["CreditsStart"]
    return marks


def prune(db: Database) -> None:
    with db.transaction() as conn:
        conn.execute("DELETE FROM intro_obs WHERE item_id NOT IN (SELECT id FROM items)")
        conn.execute("DELETE FROM intro_manual WHERE season_id NOT IN (SELECT id FROM items)")
        conn.execute("DELETE FROM intro_online WHERE item_id NOT IN (SELECT id FROM items)")


def windows(runtime: int) -> Tuple[int, Optional[int]]:
    """片頭區的結束、片尾區的開始（ticks）；片長不明時片頭區用上限、沒有片尾區。"""
    if not runtime:
        return INTRO_WINDOW, None
    zone = int(runtime * ZONE)
    return min(INTRO_WINDOW, zone), runtime - min(CREDITS_WINDOW, zone)


class IntroLearner:
    def __init__(self, db: Database, config):
        self.db = db
        self.config = config
        self.online = OnlineIntros(db, config)
        self._sessions: Dict[Tuple[str, int], dict] = {}
        self._lock = threading.Lock()
        self.clock: Callable[[], float] = time.monotonic

    @property
    def enabled(self) -> bool:
        return bool(self.config.server.intro_skip)

    # ---------------- 學 ----------------

    def report(self, user_id: str, item, pos: int, stopped: bool, runtime: Optional[int] = None) -> None:
        """播放器回報進度時呼叫。"""
        if not self.enabled or item["type"] != "Episode" or pos < 0:
            return
        key = (user_id or "", versions.owner(item))
        now = self.clock()
        runtime = runtime or versions.episode_runtime(self.db, item) or 0
        with self._lock:
            if len(self._sessions) > MAX_SESSIONS:
                self._sessions = {k: s for k, s in self._sessions.items() if now - s["at"] < SESSION_TTL}
            s = self._sessions.get(key)
            if s is None or now - s["at"] > SESSION_TTL:
                self._sessions[key] = {"pos": pos, "at": now}
                if stopped:
                    self._credits(user_id, item, pos, runtime)
                return
            elapsed_ticks = int((now - s["at"]) * TICK)
            delta = pos - s["pos"]
            intro_end, credits_start = windows(runtime)
            # 往前跳：位置前進得比實際時間多很多（3 倍以上再加 15 秒，倍速播放不算）。只看跳的那一下
            if delta >= MIN_JUMP_TICKS and delta > elapsed_ticks * 3 + MIN_JUMP_TICKS:
                if s["pos"] < intro_end and delta <= MAX_INTRO_TICKS:  # 在開頭跳過一段片頭長度的東西
                    self._save(versions.owner(item), user_id, "intro", s["pos"], pos)
                    log.info("學到片頭：%s 第 %s 集 %.0f–%.0f 秒", item["name"], item["index_number"], s["pos"] / TICK, pos / TICK)
                elif credits_start is not None and s["pos"] >= credits_start and (
                    pos >= runtime - MIN_CREDITS_TICKS or delta >= MIN_CREDITS_JUMP
                ):
                    self._save(versions.owner(item), user_id, "credits", s["pos"], runtime)  # 從片尾跳到結尾，或跳過 ED
                    log.info("學到片尾：%s 第 %s 集 %.0f 秒起", item["name"], item["index_number"], s["pos"] / TICK)
            s["pos"], s["at"] = pos, now
            if stopped:
                self._credits(user_id, item, pos, runtime)
                self._sessions.pop(key, None)

    def _credits(self, user_id: str, item, pos: int, runtime: int) -> None:
        """在片尾區停下、但離結尾還有 20 秒以上：多半是片尾切下一集。"""
        credits_start = windows(runtime)[1]
        if credits_start is not None and credits_start <= pos <= runtime - MIN_CREDITS_TICKS:
            self._save(versions.owner(item), user_id, "credits", pos, runtime)
            log.info("學到片尾：%s 第 %s 集 %.0f 秒起", item["name"], item["index_number"], pos / TICK)

    def _save(self, item_id: int, user_id: str, kind: str, start: int, end: int) -> None:
        self.db.execute(
            "INSERT INTO intro_obs(item_id, user_id, kind, start_ticks, end_ticks, at) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(item_id, user_id, kind) DO UPDATE SET start_ticks=excluded.start_ticks, "
            "end_ticks=excluded.end_ticks, at=excluded.at",
            (int(item_id), user_id or "", kind, int(start), int(end), int(time.time())),
        )

    # ---------------- 用 ----------------

    def marks_for(self, item, season: Optional[tuple] = None, files=None, demand: bool = False) -> dict:
        """片頭與片尾各自取手動、學習、匯入、線上中優先級最高的值。只有單集請求才排入線上查詢。"""
        if not self.enabled or item["type"] != "Episode":
            return {}
        item_id = versions.owner(item)
        # 舊連結只播放指定檔案，但跳過標記仍取整組。各種標記分別優先用畫質較高的版本。
        if item["version_of"]:
            item = self.db.get_item(item_id)
            files = None
        if files is None:
            files = media_files(self.db, [item])[item_id]
        if not item["runtime_ticks"]:
            item = next((f.item for f in files if f.item["runtime_ticks"]), item)
        manual = season[1] if season else self.manual(item["season_id"])
        out = {}
        for f in files:
            for kind, mark in imported_marks((f.info or {}).get("chapters", [])).items():
                out.setdefault(kind, mark)
        out.update(self.learned_for(item, season[0] if season else None))
        if self.config.intro_online.enabled:
            cached = season[2] if season else self.db.one("SELECT * FROM intro_online WHERE item_id=?", (item_id,))
            if cached and not cached["miss_until"]:
                if cached["intro_end"] is not None:
                    out.setdefault("intro", (cached["intro_start"], cached["intro_end"]))
                if cached["credits_start"] is not None:
                    out.setdefault("credits", cached["credits_start"])
            elif demand and not manual and not out and (not cached or cached["miss_until"] <= time.time()):
                self.online.queue.submit(item_id, unique=True)
        return self._apply_manual(item, manual, out)

    @staticmethod
    def _apply_manual(item, manual, out):
        if not manual:
            return out
        if manual["intro_mode"] == "manual":
            out["intro"] = (manual["intro_start"], manual["intro_end"])
        elif manual["intro_mode"] == "none":
            out.pop("intro", None)
        runtime = int(item["runtime_ticks"] or 0)
        if manual["credits_mode"] == "manual" and runtime > manual["credits_tail"]:
            out["credits"] = runtime - manual["credits_tail"]
        elif manual["credits_mode"] != "auto":
            out.pop("credits", None)  # 標成沒有片尾，或不知道片長、算不出從哪裡開始
        return out

    def learned_for(self, item, season_obs: Optional[list] = None) -> dict:
        """只看學到的：這一集自己的紀錄，沒有就用同一季其他集的中位數。season_obs：先查好的這一季所有紀錄。"""
        out: dict = {}
        item_id = versions.owner(item)
        if season_obs is not None:
            own = [r for r in season_obs if r["item_id"] == item_id]
            season = [r for r in season_obs if r["item_id"] != item_id]  # 算其他集的中位數時不含自己
        else:
            own = self.db.query("SELECT kind, start_ticks, end_ticks FROM intro_obs WHERE item_id=?", (item_id,))
            season = self.db.query(
                "SELECT o.kind, o.start_ticks, o.end_ticks, i.runtime_ticks FROM intro_obs o JOIN items i ON i.id=o.item_id "
                "WHERE i.season_id=? AND o.item_id<>?", (item["season_id"], item_id),
            ) if item["season_id"] else []
        intro = [(r["start_ticks"], r["end_ticks"]) for r in own if r["kind"] == "intro"]
        credits = [r["start_ticks"] for r in own if r["kind"] == "credits"]
        if not intro:
            intro = [(r["start_ticks"], r["end_ticks"]) for r in season if r["kind"] == "intro"]
        if intro:
            start = int(statistics.median(s for s, _ in intro))
            end = int(statistics.median(e for _, e in intro))
            if end > start:
                out["intro"] = (start, end)
        runtime = int(item["runtime_ticks"] or 0)
        if credits:
            out["credits"] = int(statistics.median(credits))
        elif runtime:
            tails = [r["end_ticks"] - r["start_ticks"] for r in season
                     if r["kind"] == "credits" and r["end_ticks"] > r["start_ticks"]]
            if tails:
                out["credits"] = max(0, runtime - int(statistics.median(tails)))
        return out

    def chapters_for(self, item, season: Optional[tuple] = None, files=None, demand: bool = False) -> List[dict]:
        """Emby 的章節標記。"""
        marks = self.marks_for(item, season, files, demand)
        out = []
        if "intro" in marks:
            s, e = marks["intro"]
            out += [
                {"StartPositionTicks": s, "Name": "Intro Start", "MarkerType": "IntroStart"},
                {"StartPositionTicks": e, "Name": "Intro End", "MarkerType": "IntroEnd"},
            ]
        if "credits" in marks:
            out.append({"StartPositionTicks": marks["credits"], "Name": "Credits Start", "MarkerType": "CreditsStart"})
        return out

    def skipper_for(self, item, runtime: Optional[int] = None) -> dict:
        """Jellyfin Intro Skipper 外掛的格式（秒）。"""
        marks = self.marks_for(item, demand=True)
        runtime = runtime or (versions.episode_runtime(self.db, item) if "credits" in marks else 0)

        def seg(start: int, end: int) -> dict:
            return {
                "EpisodeId": str(item["id"]), "Valid": True, "IntroStart": start / TICK, "IntroEnd": end / TICK,
                "ShowSkipPromptAt": start / TICK, "HideSkipPromptAt": min(end, start + 10 * TICK) / TICK,
            }

        empty = {"EpisodeId": str(item["id"]), "Valid": False, "IntroStart": 0, "IntroEnd": 0,
                 "ShowSkipPromptAt": 0, "HideSkipPromptAt": 0}
        intro = seg(*marks["intro"]) if "intro" in marks else empty
        credits = seg(marks["credits"], runtime) if "credits" in marks and runtime else empty
        return {"Introduction": intro, "Credits": credits}

    def segments_for(self, item) -> List[dict]:
        """Jellyfin 10.10 的 MediaSegments。"""
        marks = self.marks_for(item, demand=True)
        runtime = versions.episode_runtime(self.db, item) if "credits" in marks else 0
        out = []
        if "intro" in marks:
            s, e = marks["intro"]
            out.append({"Id": f"{item['id']}-intro", "ItemId": str(item["id"]), "Type": "Intro",
                        "StartTicks": s, "EndTicks": e})
        if "credits" in marks and runtime:
            out.append({"Id": f"{item['id']}-outro", "ItemId": str(item["id"]), "Type": "Outro",
                        "StartTicks": marks["credits"], "EndTicks": runtime})
        return out

    # ---------------- 手動設定 ----------------

    def manual(self, season_id: Optional[int]):
        if not season_id:
            return None
        return self.db.one("SELECT * FROM intro_manual WHERE season_id=?", (int(season_id),))

    def set_manual(self, season_id: int, intro_mode: str = "auto", intro_start: float = 0, intro_end: float = 0,
                   credits_mode: str = "auto", credits_tail: float = 0) -> None:
        """手動設定一季（時間用秒）。片頭、片尾都是 auto 時刪掉設定，改回照學的。值不合理時丟 ValueError。"""
        if intro_mode not in MODES or credits_mode not in MODES:
            raise ValueError("模式只能是 auto、manual 或 none")
        start, end, tail = (int(round(float(v or 0) * TICK)) for v in (intro_start, intro_end, credits_tail))
        if intro_mode == "manual" and not (0 <= start < end <= MAX_MANUAL_TICKS):
            raise ValueError("片頭的開始要早於結束，而且都在 60 分鐘內")
        if credits_mode == "manual" and not (0 < tail <= MAX_MANUAL_TICKS):
            raise ValueError("片尾要填結尾前多久開始，1 秒到 60 分鐘")
        if intro_mode == "auto" and credits_mode == "auto":
            self.db.execute("DELETE FROM intro_manual WHERE season_id=?", (season_id,))
            return
        self.db.execute(
            "INSERT INTO intro_manual(season_id, intro_mode, intro_start, intro_end, credits_mode, credits_tail, at) "
            "VALUES(?,?,?,?,?,?,?) ON CONFLICT(season_id) DO UPDATE SET intro_mode=excluded.intro_mode, "
            "intro_start=excluded.intro_start, intro_end=excluded.intro_end, credits_mode=excluded.credits_mode, "
            "credits_tail=excluded.credits_tail, at=excluded.at",
            (season_id, intro_mode, start if intro_mode == "manual" else None, end if intro_mode == "manual" else None,
             credits_mode, tail if credits_mode == "manual" else None, int(time.time())),
        )

    def sibling_seasons(self, season_id: int) -> List[int]:
        """同一部劇的所有季（含自己）。"""
        row = self.db.one("SELECT series_id FROM items WHERE id=? AND type='Season'", (season_id,))
        if not row:
            return []
        return [r["id"] for r in self.db.query("SELECT id FROM items WHERE type='Season' AND series_id=?", (row["series_id"],))]

    def seasons(self, query: str = "", limit: int = 20, offset: int = 0) -> dict:
        """網頁上的清單：沒有搜尋時列有學到紀錄或手動設定的季（最近有動靜的先）；搜尋時列符合的劇的每一季。"""
        where, params = ["se.type='Season'"], []
        obs = "SELECT {} FROM intro_obs o JOIN items e ON e.id=o.item_id WHERE e.season_id=se.id"
        if query.strip():
            sql, more = title_match(query, "s.name", "s.original_title", "s.search_text")
            where.append(sql)
            params += more
            order = "s.sort_name, s.id, se.index_number"
        else:
            # 先從兩張小表挑出有紀錄或手動設定的季，不要對媒體庫裡每一季逐一去查（幾千季時要十幾秒，期間資料庫被佔住）
            where.append("se.id IN (SELECT e.season_id FROM intro_obs o JOIN items e ON e.id=o.item_id "
                         "UNION SELECT season_id FROM intro_manual)")
            order = f"MAX(COALESCE(m.at, 0), COALESCE(({obs.format('MAX(o.at)')}), 0)) DESC, se.id"
        base = (f"FROM items se JOIN items s ON s.id=se.series_id LEFT JOIN intro_manual m ON m.season_id=se.id "
                f"WHERE {' AND '.join(where)}")
        total = self.db.one(f"SELECT COUNT(*) AS c {base}", params)["c"]
        rows = self.db.query(
            f"SELECT se.id AS season_id, se.series_id, s.name AS series, s.year, se.index_number AS season, "
            f"(SELECT COUNT(*) FROM items e WHERE e.season_id=se.id AND e.type='Episode' AND e.version_of IS NULL) AS episodes, "
            f"({obs.format('COUNT(DISTINCT o.item_id)')}) AS learned, ({obs.format('MAX(o.at)')}) AS last_at "
            f"{base} ORDER BY {order} LIMIT ? OFFSET ?", (*params, limit, offset),
        )
        return {"items": [self._season_view(r) for r in rows], "total": total}

    def _season_view(self, r) -> dict:
        """一季在網頁上的樣子：現在給播放器的值（手動優先）、學到的值（給編輯時當起點），以及手動設定。"""
        sec = lambda t: round(t / TICK) if t is not None else None  # noqa: E731
        sample = self.db.one(
            "SELECT * FROM items WHERE season_id=? AND type='Episode' AND version_of IS NULL ORDER BY index_number LIMIT 1",
            (r["season_id"],),
        )
        runtime = versions.episode_runtime(self.db, sample) if sample else 0

        def view(marks: dict) -> dict:
            intro = marks.get("intro")
            credits = marks.get("credits")
            return {"intro": [sec(intro[0]), sec(intro[1])] if intro else None,
                    "credits_tail": sec(runtime - credits) if credits is not None and runtime else None}

        manual = self.manual(r["season_id"])
        return {
            "season_id": r["season_id"], "series_id": r["series_id"], "series": r["series"], "year": r["year"],
            "season": r["season"], "episodes": r["episodes"], "learned": r["learned"], "last_at": r["last_at"],
            "runtime": sec(runtime) if runtime else None,
            **(view(self.marks_for(sample)) if sample else {"intro": None, "credits_tail": None}),
            "auto": view(self.learned_for(sample)) if sample else {"intro": None, "credits_tail": None},
            "manual": {
                "intro_mode": manual["intro_mode"], "intro": [sec(manual["intro_start"]), sec(manual["intro_end"])]
                if manual["intro_mode"] == "manual" else None,
                "credits_mode": manual["credits_mode"], "credits_tail": sec(manual["credits_tail"]),
            } if manual else None,
        }

    # ---------------- 網頁 ----------------

    def status(self) -> dict:
        """管理網頁上的總數：開了沒有、學到幾集、幾季，手動設定了幾季。"""
        count = self.db.scalar
        return {
            "enabled": self.enabled,
            "online": self.online.status(),
            "episodes": count("SELECT COUNT(DISTINCT item_id) FROM intro_obs"),
            "seasons": count("SELECT COUNT(DISTINCT i.season_id) FROM intro_obs o JOIN items i ON i.id=o.item_id"),
            "manual": count("SELECT COUNT(*) FROM intro_manual"),
        }

    def clear(self, season_id: Optional[int] = None, include_online: bool = False) -> int:
        """清掉學到的紀錄與選取的線上快取，不動手動設定與影片旁檔。"""
        where = " WHERE item_id IN (SELECT id FROM items WHERE season_id=?)" if season_id else ""
        params = (season_id,) if season_id else ()
        with self.db.transaction() as conn:
            removed = conn.execute("DELETE FROM intro_obs" + where, params).rowcount
            if include_online:
                removed += conn.execute("DELETE FROM intro_online" + where, params).rowcount
        return removed

    def prune(self) -> None:
        prune(self.db)
