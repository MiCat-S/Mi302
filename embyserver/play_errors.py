"""播放失敗清單。記錄取直鏈失敗或無效的 strm，成功後自動清除。"""

from __future__ import annotations

import time
from collections import defaultdict

from . import logs
from .db import Database
from .p115 import OPEN_AUTH_CODES, P115Error, P115NotFound, P115Throttled, extract_pickcode
from .p115_open import P115OpenAuthError, P115OpenError

REASONS = ("not_found", "throttled", "auth", "strm_invalid", "other")


def reason_code(exc: P115Error) -> str:
    text = str(exc).lower()
    cause = exc.__cause__
    if isinstance(cause, P115OpenAuthError) or isinstance(cause, P115OpenError) and cause.code in OPEN_AUTH_CODES:
        return "auth"
    if any(word in text for word in ("登入", "登录", "未授權", "授权失效", "授權失效", "cookie", "unauthorized", "401",
                                     "token 過期", "token expired", "invalid token")):
        return "auth"
    if isinstance(exc, P115Throttled) or any(word in text for word in ("限流", "熔斷", "熔断", "429", "405", "too many requests")):
        return "throttled"
    if isinstance(exc, P115NotFound) or any(word in text for word in (
        "不存在", "找不到", "無效", "无效", "刪除", "删除", "not found", "invalid", "404", "沒有回傳下載網址",
    )):
        return "not_found"
    return "other"


def record(db: Database, exc: P115Error | None, item=None, pickcode: str | None = None) -> str:
    """同一項目換了 pickcode，或短連結後來掃進媒體庫，兩邊的次數和忽略狀態一起保留。"""
    code = reason_code(exc) if exc else "strm_invalid"
    message = logs.redact(str(exc)) if exc else "strm 內容無效"
    now = int(time.time())
    if pickcode:
        pickcode = pickcode.lower()
    with db.transaction() as conn:
        if item is None:
            item = conn.execute("SELECT * FROM items WHERE pickcode=? ORDER BY id LIMIT 1", (pickcode,)).fetchone()
        item_id = item["id"] if item else None
        old = conn.execute("SELECT * FROM play_errors WHERE item_id=? OR pickcode=? ORDER BY id",
                           (item_id, pickcode)).fetchall()
        series_id = item["series_id"] if item else None
        series = conn.execute("SELECT name FROM items WHERE id=?", (series_id,)).fetchone() if series_id else None
        path, title = (item["path"], item["name"]) if item else ("", pickcode)
        series_name = series["name"] if series else ""
        if old and not item:
            item_id, path, title, series_id, series_name = (old[0][key] for key in (
                "item_id", "path", "title", "series_id", "series_name"))
        count = 1 + sum(row["count"] for row in old)
        first = min((row["first_at"] for row in old), default=now)
        ignored = any(row["ignored"] for row in old)
        if len(old) == 2:
            conn.execute("DELETE FROM play_errors WHERE id=?", (old[1]["id"],))
        conn.execute(
            "INSERT OR REPLACE INTO play_errors(id,item_id,pickcode,path,title,series_id,series_name,"
            "reason_code,message,count,first_at,last_at,ignored) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (old[0]["id"] if old else None, item_id, pickcode, path, title, series_id, series_name,
             code, message, count, first, now, ignored),
        )
    return message


def resolved(db: Database, item_id: int | None = None, pickcode: str | None = None) -> None:
    # 一般播放沒有失敗紀錄，先走 WAL 唯讀連線，避免每次 302 都要等媒體庫掃描讓出寫入鎖。
    params = (item_id, pickcode.lower() if pickcode else None)
    if db.one("SELECT 1 FROM play_errors WHERE item_id=? OR pickcode=?", params):
        db.execute("DELETE FROM play_errors WHERE item_id=? OR pickcode=?", params)


def retry(st, error) -> dict:
    """先重讀目前的 strm，使用者修好內容後不用等掃描就能重試。"""
    item = st.db.get_item(error["item_id"]) if error["item_id"] else None
    pc = extract_pickcode(st.redirector.strm_target(item)) if item else error["pickcode"]
    if not pc:
        return {"ok": False, "message": record(st.db, None, item)}
    try:
        st.p115.retry_download(pc)
    except P115Error as exc:
        return {"ok": False, "message": record(st.db, exc, item, pc)}
    resolved(st.db, error["item_id"], pc)
    return {"ok": True, "message": "已成功取得 115 直鏈"}


def _counts(db: Database) -> dict:
    by_reason = dict.fromkeys(REASONS, 0)
    ignored = 0
    for row in db.query("SELECT ignored, reason_code, COUNT(*) AS n FROM play_errors GROUP BY ignored, reason_code"):
        if row["ignored"]:
            ignored += row["n"]
        else:
            by_reason[row["reason_code"]] = row["n"]
    return {"total": sum(by_reason.values()), "ignored": ignored, "by_reason": by_reason}


def listing(db: Database, reason: str, q: str, show_ignored: bool, series: bool, offset: int, limit: int) -> dict:
    filters = [] if show_ignored else ["ignored=0"]
    params = []
    if reason:
        filters.append("reason_code=?")
        params.append(reason)
    if q:
        columns = ("title", "series_name", "path", "pickcode")
        filters.append("(" + " OR ".join(f"instr(lower({name}), lower(?))" for name in columns) + ")")
        params.extend([q] * len(columns))
    where = " WHERE " + " AND ".join(filters) if filters else ""
    source = " FROM play_errors" + where
    order = " ORDER BY last_at DESC, id DESC"
    if series:
        # 非劇集用負的錯誤 id 各成一組。先取一頁的組，再取這些組的全部集數。
        key = "COALESCE(series_id, -id)"
        total = db.scalar(f"SELECT COUNT(DISTINCT {key})" + source, params)
        rows = db.query(
            f"WITH filtered AS (SELECT *, {key} AS gid" + source + "), "
            "page AS (SELECT gid FROM filtered GROUP BY gid ORDER BY MAX(last_at) DESC, gid DESC LIMIT ? OFFSET ?) "
            "SELECT f.*, COALESCE(i.version_of,f.item_id) AS owner FROM filtered f JOIN page USING(gid) "
            "LEFT JOIN items i ON i.id=f.item_id ORDER BY f.last_at DESC, gid DESC, f.id DESC", (*params, limit, offset))
        # 同一集的每個失敗版本都能單獨重試或忽略，劇的集數只算一次。
        groups = defaultdict(list)
        owners = defaultdict(set)
        for row in rows:
            episode = dict(row)
            gid = episode.pop("gid")
            owners[gid].add(episode.pop("owner"))
            groups[gid].append(episode)
        items = [{**group[0], "episodes": group, "episode_count": len(owners[gid]),
                  "count": sum(e["count"] for e in group), "first_at": min(e["first_at"] for e in group),
                  "ignored": int(all(e["ignored"] for e in group))} for gid, group in groups.items()]
    else:
        total = db.scalar("SELECT COUNT(*)" + source, params)
        items = [dict(row) for row in db.query("SELECT *" + source + order + " LIMIT ? OFFSET ?", (*params, limit, offset))]
    return {"counts": _counts(db), "total": total, "items": items}
