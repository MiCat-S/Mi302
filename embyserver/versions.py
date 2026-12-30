"""電影或單集的多個版本共用一張卡片，影片、媒體資訊和來源 id 仍各自獨立。

詳細說明見 docs/modules.md 的「embyserver/versions.py」。
"""

from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from typing import Optional

from .textutil import simplified, title_match

# 解析度、HDR、編碼（沒有媒體資訊時用）
RES_RE = re.compile(r"(?<![0-9])(2160|1080|720|576|480)[pi](?![0-9])|(?<![a-z])(4k|uhd)(?![a-z])", re.I)
DV_RE = re.compile(r"(?<![a-z])(dv|dovi|dolby[ ._-]?vision)(?![a-z])", re.I)
HDR_RE = re.compile(r"(?<![a-z])(hdr10\+|hdr10plus|hdr10|hdr|hlg)(?![a-z0-9])", re.I)
CODEC_RE = {"HEVC": re.compile(r"x265|h\.?265|hevc", re.I), "H264": re.compile(r"x264|h\.?264|avc", re.I),
            "AV1": re.compile(r"(?<![a-z])av1(?![a-z0-9])", re.I)}
# 版本：版本名不同的是不同剪輯，分開算
EDITION_RE = re.compile(
    r"director'?s[ ._-]?cut|extended|unrated|uncut|theatrical|imax|remaster(?:ed)?|criterion|"
    r"导演剪辑|導演剪輯|加长|加長|未删减|未刪減|完整版|特别版|特別版", re.I)
# 分段檔：CD1、Disc 2、Part 3……同一部片的不同段，不是重複
PART_RE = re.compile(r"(?:^|[ ._\-\[(])(?:cd|dvd|disc|disk|part|pt)[ ._-]?\d{1,2}(?=[ ._\-\])]|$)", re.I)

# 多集：E01E02、E01-E02、S01E01-S01E02、E01-02。後面接畫質（如 E01-720p）仍是單集。
MULTI_EP_RE = re.compile(
    r"(?:ep?|(?<!\d)\d{1,2}x)\d{1,4}(?:[ ._]?[~-]?[ ._]?(?:s\d{1,3})?ep?\d{1,4}|"
    r"\s*[~-]\s*\d{1,3}(?![0-9a-z]))", re.I)


def normalized(text: str) -> str:
    return re.sub(r"[\W_]+", "", simplified(text or "").lower())


def quality(info: Optional[dict], name: str) -> dict:
    """一個版本的畫質：先看媒體資訊，沒有的部分從檔名猜。res 是解析度等級（2160、1080……），寬銀幕看寬度。"""
    q: dict = {"res": None, "hdr": None, "codec": None, "audio": None, "audios": 0, "subtitles": 0,
               "from": "mediainfo" if info else "filename"}
    if info:
        streams = info["source"].get("MediaStreams") or []
        video = next((st for st in streams if st.get("Type") == "Video"), None)
        if video:
            w, h = int(video.get("Width") or 0), int(video.get("Height") or 0)
            q["res"] = 2160 if w >= 3200 else 1080 if w >= 1800 else 720 if w >= 1200 else (h or None)
            ext, vr = video.get("ExtendedVideoType"), video.get("VideoRange")
            q["hdr"] = ext if ext and ext != "None" else (vr if vr and vr != "SDR" else None)
            q["codec"] = (video.get("Codec") or "").upper() or None
        audios = [st for st in streams if st.get("Type") == "Audio"]
        q["audios"] = len(audios)
        if audios:
            a = audios[0]
            channels = a.get("ChannelLayout") or (f"{a['Channels']}ch" if a.get("Channels") else "")
            q["audio"] = " ".join(x for x in ((a.get("Codec") or "").upper(), channels) if x) or None
        q["subtitles"] = sum(1 for st in streams if st.get("Type") == "Subtitle")
    if not q["res"]:
        m = RES_RE.search(name)
        if m:
            q["res"] = 2160 if m.group(2) else int(m.group(1))
    if not q["hdr"]:
        hdr = HDR_RE.search(name)
        q["hdr"] = "DolbyVision" if DV_RE.search(name) else (hdr.group(1).upper() if hdr else None)
    elif q["hdr"].lower().replace(" ", "") in ("hdr", "hdr10") and re.search(r"hdr10(?:\+|plus)", name, re.I):
        # ffprobe 的 PQ 轉換特性只辨識到 HDR10，檔名能進一步標出 HDR10+。
        q["hdr"] = "HDR10+"
    if not q["codec"]:
        q["codec"] = next((c for c, rx in CODEC_RE.items() if rx.search(name)), None)
    return q


def owner(row) -> int:
    return row["version_of"] or row["id"]


def episode_runtime(db, item) -> Optional[int]:
    """只探測過部分版本時，片尾仍能使用同一剪輯版已知的片長。"""
    if item["runtime_ticks"]:
        return item["runtime_ticks"]
    primary = owner(item)
    return db.scalar("SELECT runtime_ticks FROM items WHERE (id=? OR version_of=?) AND runtime_ticks>0 ORDER BY id LIMIT 1",
                     (primary, primary))


def title_filter(term: str) -> tuple[str, list]:
    """清單只顯示主項目，但其他版本的片名也找得到。"""
    direct, params = title_match(term, "i.name", "i.original_title", "i.search_text")
    other, extra = title_match(term, "v.name", "v.original_title", "v.search_text")
    number = term.strip()
    if number.isdecimal() and number.lstrip("0"):
        tmdb = number.lstrip("0")
        direct = f"({direct} OR CAST(json_extract(i.provider_ids, '$.Tmdb') AS TEXT)=?)"
        other = f"({other} OR CAST(json_extract(v.provider_ids, '$.Tmdb') AS TEXT)=?)"
        params.append(tmdb)
        extra.append(tmdb)
    return f"({direct} OR EXISTS (SELECT 1 FROM items v WHERE v.version_of=i.id AND {other}))", params + extra


def _identity(row):
    stem = os.path.splitext(os.path.basename(row["path"]))[0]
    if PART_RE.search(stem):
        return None
    edition = EDITION_RE.search(stem)
    scope = (row["library_id"], normalized(edition.group()) if edition else "")
    ids = json.loads(row["provider_ids"] or "{}")
    tmdb = str(ids.get("Tmdb", ""))
    imdb = str(ids.get("Imdb", "")).lower()
    if not tmdb.isdecimal() or not int(tmdb):
        tmdb = ""
    if not re.fullmatch(r"tt\d+", imdb):
        imdb = ""
    if tmdb or imdb:
        return scope, tmdb, imdb
    name = normalized(row["name"])
    if name and row["year"]:
        return scope, (os.path.dirname(row["path"]), name, row["year"]), ""
    return None


def merge_history(conn, old: int, new: int) -> None:
    """每個使用者各自保留最近的續播點、看過和收藏，播放次數相加。"""
    conn.execute("""
        INSERT INTO user_data (user_id,item_id,played,play_count,position_ticks,is_favorite,last_played,hide_from_resume)
        SELECT user_id,?,played,play_count,position_ticks,is_favorite,last_played,hide_from_resume FROM user_data WHERE item_id=?
        ON CONFLICT(user_id,item_id) DO UPDATE SET
          played=MAX(played,excluded.played), is_favorite=MAX(is_favorite,excluded.is_favorite),
          play_count=play_count+excluded.play_count,
          hide_from_resume=CASE WHEN COALESCE(excluded.last_played,'')>COALESCE(last_played,'')
            THEN excluded.hide_from_resume ELSE hide_from_resume END,
          position_ticks=CASE WHEN COALESCE(excluded.last_played,'')>COALESCE(last_played,'')
            THEN excluded.position_ticks ELSE position_ticks END,
          last_played=CASE WHEN last_played IS NULL OR excluded.last_played>last_played
            THEN excluded.last_played ELSE last_played END
    """, (new, old))


def _move_history(conn, old: int, new: int) -> None:
    """分組和主版本移交都只保留一份紀錄。片頭和片尾各取最新觀察，線上命中優先於查無資料。"""
    merge_history(conn, old, new)
    conn.execute("DELETE FROM user_data WHERE item_id=?", (old,))
    conn.execute("""
        INSERT INTO intro_obs(item_id,user_id,kind,start_ticks,end_ticks,at)
        SELECT ?,user_id,kind,start_ticks,end_ticks,at FROM intro_obs WHERE item_id=?
        ON CONFLICT(item_id,user_id,kind) DO UPDATE SET
          start_ticks=excluded.start_ticks, end_ticks=excluded.end_ticks, at=excluded.at
        WHERE excluded.at>at
    """, (new, old))
    conn.execute("DELETE FROM intro_obs WHERE item_id=?", (old,))
    conn.execute("""
        INSERT INTO intro_online(item_id,source,intro_start,intro_end,credits_start,miss_until)
        SELECT ?,source,intro_start,intro_end,credits_start,miss_until FROM intro_online WHERE item_id=?
        ON CONFLICT(item_id) DO UPDATE SET
          source=excluded.source, intro_start=excluded.intro_start, intro_end=excluded.intro_end,
          credits_start=excluded.credits_start, miss_until=excluded.miss_until
        WHERE miss_until>0 AND (excluded.miss_until=0 OR excluded.miss_until>miss_until)
    """, (new, old))
    conn.execute("DELETE FROM intro_online WHERE item_id=?", (old,))


def promote(conn) -> None:
    """刪掉主版本後，先把觀看紀錄交給留下來的影片，再清掉已不存在的項目資料。"""
    for old, new in conn.execute(
        "SELECT version_of,MIN(id) FROM items WHERE version_of IS NOT NULL "
        "AND version_of NOT IN (SELECT id FROM items) GROUP BY version_of"
    ).fetchall():
        conn.execute("UPDATE items SET version_of=CASE WHEN id<>? THEN ? END WHERE version_of=?", (new, new, old))
        _move_history(conn, old, new)


def _movies(conn):
    """先用 TMDb，只有 IMDb 的也可以對上同一部，對應多個 TMDb 時不猜。"""
    movies = []
    links = defaultdict(set)
    for row in conn.execute("SELECT id,library_id,path,name,year,provider_ids,version_of FROM items WHERE type='Movie' ORDER BY id"):
        key = _identity(row)
        if key and key[1] and key[2]:
            links[key[0], key[2]].add(key[1])
        movies.append((row["id"], row["version_of"], key))
    for item_id, previous, key in movies:
        group = None
        if key:
            scope, tmdb, imdb = key
            matches = links.get((scope, imdb))
            if not tmdb and matches and len(matches) == 1:
                tmdb = next(iter(matches))
            group = (scope, tmdb or imdb)
        yield item_id, previous, group


def _episodes(conn, series_id=None):
    sql = ("SELECT id,library_id,path,series_id,parent_index_number,index_number,version_of "
           "FROM items WHERE type='Episode'")
    if series_id is not None:
        sql += " AND series_id=?"
    for row in conn.execute(sql + " ORDER BY id", () if series_id is None else (series_id,)):
        series, season, episode = row["series_id"], row["parent_index_number"], row["index_number"]
        stem = os.path.splitext(os.path.basename(row["path"]))[0]
        group = None
        if (series is not None and season is not None and (episode or 0) > 0
                and not PART_RE.search(stem) and not MULTI_EP_RE.search(stem)):
            edition = EDITION_RE.search(stem)
            group = (row["library_id"], series, season, episode, normalized(edition.group()) if edition else "")
        yield row["id"], row["version_of"], group


def _group(conn, rows) -> None:
    first = {}
    changes = []
    for item_id, previous, group in rows:
        primary = None
        if group is not None:
            primary = first.get(group)
            if primary is None:
                first[group] = item_id
        if primary != previous:
            changes.append((primary, item_id))
            if primary:
                _move_history(conn, item_id, primary)
    conn.executemany("UPDATE items SET version_of=? WHERE id=?", changes)


def rebuild(conn, *, movies=True, series_ids=None) -> None:
    """啟動時重建全部版本。局部掃描只重算掃過的劇，不必遍歷整庫單集。"""
    if movies:
        _group(conn, _movies(conn))
    if series_ids is None:
        _group(conn, _episodes(conn))
    else:
        for series_id in series_ids:
            _group(conn, _episodes(conn, series_id))
