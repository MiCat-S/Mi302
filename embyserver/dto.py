"""把資料庫列轉成 Emby 的 BaseItemDto / UserDto JSON。"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import subtitles, tracks, versions
from .db import Database
from .mediainfo import MARKERS, default_audio_index, primary_video

VIDEO_TYPES = {"Movie", "Episode"}
HDR_ORDER = {"dolbyvision": 3, "dv": 3, "dovi": 3, "hdr10+": 2, "hdr10plus": 2,
             "hdr10": 1, "hdr": 1, "hlg": 1, "hyperloggamma": 1}
FOLDER_TYPES = {"CollectionFolder", "Series", "Season", "Folder"}


def image_tag(path: Optional[str]) -> Optional[str]:
    if not path:
        return None
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    return hashlib.md5(f"{path}:{mtime}".encode()).hexdigest()


def episode_fallback_image(series) -> Optional[str]:
    """單集沒有劇照時用的圖：劇的橫幅（thumb/landscape），沒有就用背景圖，兩者都是 16:9。"""
    if not series:
        return None
    return series["thumb_image"] or series["backdrop_image"]


def media_source_id(item: sqlite3.Row) -> str:
    return hashlib.md5(f"ms:{item['id']}:{item['path']}".encode()).hexdigest()


class Prefetch:
    """列表一次查好整頁要用的：使用者資料、所屬的劇和季、子項數、沒看過的集數。

    item_dto 帶著它就不必每個項目各查三五次（一頁 100 集原本要三四百次，資料庫是單一連線加鎖，
    查詢多了會卡住其他請求）。每種資料用 IN (...) 分批查，一批最多 CHUNK 個 id；結果和逐項查完全一樣。
    """

    CHUNK = 500

    def __init__(self, db: Database, rows: List[sqlite3.Row], user_id: Optional[str]):
        self.user_id = user_id
        by_type: Dict[str, List[int]] = {}
        for r in rows:
            by_type.setdefault(r["type"], []).append(r["id"])
        self._user_data: Dict[int, sqlite3.Row] = {}
        if user_id:
            for r in self.select(db, "SELECT * FROM user_data WHERE user_id=? AND item_id IN ({})",
                                  [versions.owner(r) for r in rows], (user_id,)):
                self._user_data[r["item_id"]] = r
        related = {r["series_id"] for r in rows if r["type"] in ("Season", "Episode") and r["series_id"]}
        related |= {r["season_id"] for r in rows if r["type"] == "Episode" and r["season_id"]}
        self._items = {r["id"]: r for r in self.select(db, "SELECT * FROM items WHERE id IN ({})", sorted(related))}
        # 子項數：劇、季數的是集；媒體庫和其他資料夾數直接放在底下的項目（和 _child_count 一樣）
        self._children: Dict[Tuple[str, int], int] = {}
        self._unplayed: Dict[Tuple[str, int], int] = {}
        for kind, col in (("Series", "series_id"), ("Season", "season_id")):
            ids = by_type.get(kind, [])
            for r in self.select(db, f"SELECT {col} AS k, COUNT(*) AS c FROM items WHERE type='Episode' AND {col} IN ({{}}) "
                                      f"AND version_of IS NULL GROUP BY {col}", ids):
                self._children[(kind, r["k"])] = r["c"]
            if user_id:
                for r in self.select(db, f"SELECT i.{col} AS k, COUNT(*) AS c FROM items i LEFT JOIN user_data u "
                                          f"ON u.item_id=i.id AND u.user_id=? WHERE i.{col} IN ({{}}) AND i.type='Episode' "
                                          f"AND i.version_of IS NULL AND COALESCE(u.played,0)=0 GROUP BY i.{col}", ids, (user_id,)):
                    self._unplayed[(kind, r["k"])] = r["c"]
        others = [i for kind, ids in by_type.items() if kind in FOLDER_TYPES - {"Series", "Season"} for i in ids]
        for r in self.select(db, "SELECT parent_id AS k, COUNT(*) AS c FROM items WHERE parent_id IN ({}) AND id<>parent_id AND version_of IS NULL "
                                  "GROUP BY parent_id", others):
            self._children[("", r["k"])] = r["c"]
        # 要 People、MediaSources、Chapters 時才查（load_extras）；None = 沒查，照舊逐項查
        self.people: Optional[Dict[int, List[sqlite3.Row]]] = None
        self.media: Optional[Dict[int, List[MediaFile]]] = None
        self.track_prefs: Dict[int, sqlite3.Row] = {}
        self._intro: Optional[tuple] = None

    def load_extras(self, db: Database, rows: List[sqlite3.Row], people: bool = False, media: bool = False,
                    intro: bool = False) -> None:
        """整頁的演職人員（含集、季借用的劇的）、媒體資訊、片頭片尾紀錄和手動設定也一次查好：
        之前每集要多查六次（自己的人員、劇的人員、媒體資訊、手動設定、自己的紀錄、同一季的紀錄）。"""
        if people:
            ids = {r["id"] for r in rows if r["type"] in ("Movie", "Series", "Season", "Episode")}
            ids |= {r["series_id"] for r in rows if r["type"] in ("Season", "Episode") and r["series_id"]}
            self.people = {}
            for r in self.select(db, "SELECT p.*, n.zh FROM people p LEFT JOIN person_names n ON n.tmdbid=p.tmdbid "
                                      "WHERE p.item_id IN ({}) ORDER BY p.item_id, p.ord", sorted(ids)):
                self.people.setdefault(r["item_id"], []).append(r)
        if media or intro:
            self.media = media_files(db, rows)
        if media and self.user_id:
            ids = {r["series_id"] for r in rows if r["type"] == "Episode" and r["series_id"]}
            self.track_prefs = {r["series_id"]: r for r in self.select(
                db, "SELECT * FROM user_track_prefs WHERE user_id=? AND series_id IN ({})", sorted(ids), (self.user_id,))}
        if intro:
            seasons = sorted({r["season_id"] for r in rows if r["type"] == "Episode" and r["season_id"]})
            obs: Dict[int, List[sqlite3.Row]] = {sid: [] for sid in seasons}
            for r in self.select(db, "SELECT o.item_id, o.kind, o.start_ticks, o.end_ticks, i.runtime_ticks, i.season_id "
                                      "FROM intro_obs o JOIN items i ON i.id=o.item_id WHERE i.season_id IN ({})", seasons):
                obs[r["season_id"]].append(r)
            manual = {r["season_id"]: r for r in self.select(db, "SELECT * FROM intro_manual WHERE season_id IN ({})",
                                                               seasons)}
            ids = [versions.owner(r) for r in rows if r["type"] == "Episode"]
            online = {r["item_id"]: r for r in self.select(db, "SELECT * FROM intro_online WHERE item_id IN ({})", ids)}
            self._intro = (obs, manual, online)

    def intro_season(self, item: sqlite3.Row) -> Optional[tuple]:
        """同季的觀察紀錄、手動設定與這一集的線上快取。"""
        if self._intro is None or item["season_id"] not in self._intro[0]:
            return None
        obs, manual, online = self._intro
        return obs[item["season_id"]], manual.get(item["season_id"]), online.get(versions.owner(item))

    @classmethod
    def select(cls, db: Database, sql: str, ids: List[int], before: Tuple = ()) -> List[sqlite3.Row]:
        out: List[sqlite3.Row] = []
        for i in range(0, len(ids), cls.CHUNK):
            chunk = ids[i:i + cls.CHUNK]
            out += db.query(sql.format(",".join("?" * len(chunk))), (*before, *chunk))
        return out

    def user_data(self, item_id: int) -> Optional[sqlite3.Row]:
        return self._user_data.get(item_id)

    def item(self, item_id: int) -> Optional[sqlite3.Row]:
        return self._items.get(item_id)

    def child_count(self, item: sqlite3.Row) -> int:
        kind = item["type"] if item["type"] in ("Series", "Season") else ""
        return self._children.get((kind, item["id"]), 0)

    def unplayed(self, item: sqlite3.Row) -> int:
        return self._unplayed.get((item["type"], item["id"]), 0)


def user_data_dto(db: Database, user_id: Optional[str], item: sqlite3.Row,
                  prefetch: Optional[Prefetch] = None) -> Dict[str, Any]:
    row = None
    if user_id:
        owner = versions.owner(item)
        row = prefetch.user_data(owner) if prefetch else db.one(
            "SELECT * FROM user_data WHERE user_id=? AND item_id=?", (user_id, owner)
        )
    data: Dict[str, Any] = {
        "PlaybackPositionTicks": row["position_ticks"] if row else 0,
        "PlayCount": row["play_count"] if row else 0,
        "HideFromResume": bool(row["hide_from_resume"]) if row else False,
        "IsFavorite": bool(row["is_favorite"]) if row else False,
        "Played": bool(row["played"]) if row else False,
        "Key": str(item["id"]),
    }
    if row and row["last_played"]:
        data["LastPlayedDate"] = row["last_played"]
    if item["type"] in ("Series", "Season") and user_id:
        data["UnplayedItemCount"] = unplayed = prefetch.unplayed(item) if prefetch else _unplayed_count(db, user_id, item)
        data["Played"] = unplayed == 0 and _child_count(db, item, prefetch) > 0
    return data


def _unplayed_count(db: Database, user_id: str, item: sqlite3.Row) -> int:
    col = "series_id" if item["type"] == "Series" else "season_id"
    return db.one(
        f"SELECT COUNT(*) AS c FROM items i LEFT JOIN user_data u "
        f"ON u.item_id=i.id AND u.user_id=? WHERE i.{col}=? AND i.type='Episode' "
        f"AND i.version_of IS NULL AND COALESCE(u.played,0)=0",
        (user_id, item["id"]),
    )["c"]


def _child_count(db: Database, item: sqlite3.Row, prefetch: Optional[Prefetch] = None) -> int:
    if prefetch:
        return prefetch.child_count(item)
    if item["type"] in ("Series", "Season"):
        col = "series_id" if item["type"] == "Series" else "season_id"
        return db.scalar(f"SELECT COUNT(*) FROM items WHERE {col}=? AND type='Episode' AND version_of IS NULL", (item["id"],))
    return db.one("SELECT COUNT(*) AS c FROM items WHERE parent_id=? AND id<>? AND version_of IS NULL", (item["id"], item["id"]))["c"]


@dataclass
class MediaFile:
    item: sqlite3.Row
    info: Optional[dict]
    name: str = ""
    size: Optional[int] = None
    order: tuple = ()

    def __post_init__(self):
        stem = Path(self.item["path"]).stem
        src = self.info["source"] if self.info else {}
        self.size = self.item["size"] or src.get("Size")
        q = versions.quality(self.info, stem)
        res = q["res"]
        hdr = HDR_ORDER.get((q["hdr"] or "").lower().replace(" ", ""), 0)
        self.order = (-(res or 0), -hdr, -int(src.get("Bitrate") or 0), -int(self.size or 0), self.item["id"])
        parts = []
        if res:
            parts.append("4K" if res == 2160 else f"{res}p")
        if q["hdr"]:
            parts.append("Dolby Vision" if q["hdr"] == "DolbyVision" else q["hdr"])
        if q["codec"]:
            parts.append(q["codec"])
        if self.size:
            parts.append(f"{self.size / 2**30:.1f} GB" if self.size >= 2**30 else f"{self.size / 2**20:.0f} MB")
        self.name = " · ".join(parts) if self.info and parts else stem


def media_files(db: Database, rows) -> Dict[int, List[MediaFile]]:
    """整頁一次查齊版本和媒體資訊。舊連結點到非主版本，仍然只播放指定的那支。"""
    groups = {r["id"]: [r] for r in rows if r["type"] in VIDEO_TYPES}
    for row in Prefetch.select(db, "SELECT * FROM items WHERE version_of IN ({}) ORDER BY id", list(groups)):
        groups[row["version_of"]].append(row)
    paths = [r["path"] for group in groups.values() for r in group]
    infos = {r["path"]: json.loads(r["data"]) for r in Prefetch.select(
        db, "SELECT path,data FROM media_info WHERE path IN ({})", paths)}
    result = {}
    for item_id, group in groups.items():
        files = [MediaFile(r, infos.get(r["path"])) for r in group]
        if len(files) > 1:
            files.sort(key=lambda f: f.order)
            names = Counter(f.name for f in files)
            for f in files:
                if names[f.name] > 1:
                    f.name += " · " + Path(f.item["path"]).stem
        result[item_id] = files
    return result


def source_item(db: Database, item, source_id: str):
    """指定版本必須屬於目前這部影片。串流、下載、字幕和刪除共用這個判斷。"""
    if not source_id or media_source_id(item) == source_id:
        return item
    if item["type"] in VIDEO_TYPES:
        for row in db.query("SELECT * FROM items WHERE version_of=?", (item["id"],)):
            if media_source_id(row) == source_id:
                return row
    return None


def media_sources(item, files, resolve_remote, token, *, external: bool) -> list:
    result = []
    for f in files:
        remote = resolve_remote(f.item) if resolve_remote else None
        ms = media_source_dto(f.item, remote, token, f.info)
        ms["Name"] = f.name
        ms["ItemId"] = str(f.item["id"])
        if external:
            ms["MediaStreams"] += subtitles.external(Path(f.item["path"]), item["id"], ms["Id"], ms["MediaStreams"], token)
        result.append(ms)
    return result


def media_source_dto(
    item: sqlite3.Row, remote_url: Optional[str], token: Optional[str], info: Optional[dict] = None
) -> Dict[str, Any]:
    """組 MediaSourceInfo。strm 以 Http + IsRemote 呈現，與 Emby 解析 strm 後的樣子一致。

    info 是媒體資訊（X-mediainfo.json）：有的話補上媒體流、碼率、大小、片長，播放器才看得到解析度、
    HDR、音軌和字幕軌。播放方式（Path、DirectStreamUrl、不轉碼）維持 302 直連不變。
    """
    msid = media_source_id(item)
    container = item["container"] or "mkv"
    is_remote = bool(remote_url and remote_url.startswith(("http://", "https://")))
    stream_url = f"/videos/{item['id']}/stream.{container}?Static=true&MediaSourceId={msid}"
    if token:
        stream_url += f"&api_key={token}"
    ms = {
        "Protocol": "Http" if is_remote else "File",
        "Id": msid,
        "Path": remote_url if is_remote else item["path"],
        "Type": "Default",
        "Container": container,
        "Size": item["size"],
        "Name": os.path.splitext(os.path.basename(item["path"]))[0],
        "IsRemote": is_remote,
        "HasMixedProtocols": False,
        "RunTimeTicks": item["runtime_ticks"],
        "SupportsTranscoding": False,
        "SupportsDirectStream": True,
        "SupportsDirectPlay": True,
        "IsInfiniteStream": False,
        "RequiresOpening": False,
        "RequiresClosing": False,
        "RequiresLooping": False,
        "SupportsProbing": False,
        "MediaStreams": [],
        "Formats": [],
        "RequiredHttpHeaders": {},
        "DirectStreamUrl": stream_url,
        "AddApiKeyToDirectStreamUrl": False,
        "ReadAtNativeFramerate": False,
    }
    if info:
        src = info["source"]
        ms["MediaStreams"] = [dict(s) for s in subtitles.internal(info)]
        if src.get("Container"):
            ms["Container"] = src["Container"]
        if src.get("IsoType"):
            ms["IsoType"] = src["IsoType"]
            ms["RunTimeTicks"] = src.get("RunTimeTicks") or ms["RunTimeTicks"]
            ms["Size"] = src.get("Size") or ms["Size"]
        for key in ("Bitrate", "Size", "RunTimeTicks"):
            if not ms.get(key) and src.get(key):
                ms[key] = src[key]
        audio = default_audio_index(info)
        if audio is not None:
            ms["DefaultAudioStreamIndex"] = audio
    return ms


# 項目本身的欄位（資料庫欄位 → Emby 的欄位），有值才給
OPTIONAL_FIELDS = (
    ("OriginalTitle", "original_title"),
    ("Overview", "overview"),
    ("ProductionYear", "year"),
    ("PremiereDate", "premiere_date"),
    ("CommunityRating", "community_rating"),
    ("OfficialRating", "official_rating"),
    ("IndexNumber", "index_number"),
    ("ParentIndexNumber", "parent_index_number"),
    ("RunTimeTicks", "runtime_ticks"),
    ("Container", "container"),
)


def item_dto(
    db: Database,
    server_id: str,
    item: sqlite3.Row,
    user_id: Optional[str] = None,
    token: Optional[str] = None,
    with_media_sources: bool = False,
    resolve_remote=None,
    people=None,
    with_people: bool = False,
    intro=None,
    with_chapters: bool = False,
    can_download: bool = True,
    prefetch: Optional[Prefetch] = None,
    can_delete: bool = False,
    preferred_zh_subtitle: str = "auto",
) -> Dict[str, Any]:
    """一個項目的 BaseItemDto。欄位照區塊組：基本資料 → 圖片 → 所屬的劇／季 → 資料夾 → 使用者資料 → 演職人員 → 媒體資訊。

    prefetch：列表端點先一次查好整頁的使用者資料、劇和季、子項數（見 Prefetch）；沒給就逐項查。
    """
    t = item["type"]
    get_item = prefetch.item if prefetch else db.get_item
    dto = _common_fields(server_id, item, can_download, can_delete)
    tags = _image_fields(dto, item)
    if t in ("Season", "Episode") and item["series_id"]:
        _series_fields(get_item(item["series_id"]), dto, item, tags)
    if t == "Episode" and item["season_id"]:
        _season_fields(get_item(item["season_id"]), dto)
    if t in FOLDER_TYPES:
        _folder_fields(db, dto, item, prefetch)

    dto["UserData"] = user_data_dto(db, user_id, item, prefetch)

    if with_people and people is not None and t in ("Movie", "Series", "Season", "Episode"):
        dto["People"] = people.for_item(item, prefetch.people if prefetch else None)

    if (with_media_sources or with_chapters) and t in VIDEO_TYPES:
        _media_fields(db, dto, item, token, with_media_sources, resolve_remote, intro, prefetch,
                      user_id, preferred_zh_subtitle)
    return {k: v for k, v in dto.items() if v is not None}


def _common_fields(server_id: str, item: sqlite3.Row, can_download: bool, can_delete: bool) -> Dict[str, Any]:
    """名稱、類型、父項目、有值的欄位、類型、外部 id、影片的路徑。"""
    t = item["type"]
    dto: Dict[str, Any] = {
        "Name": item["name"],
        "ServerId": server_id,
        "Id": str(item["id"]),
        "Etag": image_tag(item["path"]) if t in VIDEO_TYPES else None,
        "DateCreated": item["date_created"],
        "SortName": item["sort_name"],
        "Type": t,
        "IsFolder": t in FOLDER_TYPES,
        "LocationType": "FileSystem",
        "CanDelete": can_delete,
        "CanDownload": can_download and t in VIDEO_TYPES,
        "SupportsSync": False,
    }
    if item["collection_type"]:
        dto["CollectionType"] = item["collection_type"]
    if item["parent_id"]:
        dto["ParentId"] = str(item["parent_id"])
    for key, col in OPTIONAL_FIELDS:
        if item[col] is not None:
            dto[key] = item[col]
    dto["Genres"] = json.loads(item["genres"]) if item["genres"] else []
    dto["Tags"] = json.loads(item["tags"] or "[]")
    for key, values in (("GenreItems", dto["Genres"]), ("TagItems", dto["Tags"]), ("Studios", json.loads(item["studios"] or "[]"))):
        dto[key] = [{"Name": name, "Id": hashlib.md5(name.encode()).hexdigest()[:8]} for name in values]
    dto["ProviderIds"] = json.loads(item["provider_ids"]) if item["provider_ids"] else {}

    if t in VIDEO_TYPES:
        dto["MediaType"] = "Video"
        dto["VideoType"] = "VideoFile"
        dto["Path"] = item["path"]
        dto["HasSubtitles"] = False
    if t in ("CollectionFolder",):
        dto["Path"] = item["path"]
    return dto


def _image_fields(dto: Dict[str, Any], item: sqlite3.Row) -> Dict[str, str]:
    """項目自己的圖片；回傳 ImageTags（單集沒有劇照時，_series_fields 會補上劇的圖）。"""
    tags: Dict[str, str] = {}
    for key, col in (("Primary", "primary_image"), ("Thumb", "thumb_image"), ("Logo", "logo_image")):
        tag = image_tag(item[col])
        if tag:
            tags[key] = tag
    dto["ImageTags"] = tags
    backdrop = image_tag(item["backdrop_image"])
    dto["BackdropImageTags"] = [backdrop] if backdrop else []
    if tags.get("Primary"):
        dto["PrimaryImageAspectRatio"] = 16 / 9 if item["type"] == "Episode" else 2 / 3
    return tags


def _series_fields(series: Optional[sqlite3.Row], dto: Dict[str, Any], item: sqlite3.Row, tags: Dict[str, str]) -> None:
    """季、集所屬的劇：名稱，以及從劇借來的海報、背景、橫幅、標誌。"""
    if not series:
        return
    dto["SeriesId"] = str(series["id"])
    dto["SeriesName"] = series["name"]
    stag = image_tag(series["primary_image"])
    if stag:
        dto["SeriesPrimaryImageTag"] = stag
    btag = image_tag(series["backdrop_image"])
    if btag:
        dto["ParentBackdropItemId"] = str(series["id"])
        dto["ParentBackdropImageTags"] = [btag]
    ttag = image_tag(series["thumb_image"])
    if ttag:
        dto["ParentThumbItemId"] = str(series["id"])
        dto["ParentThumbImageTag"] = ttag
    if item["type"] == "Episode" and not tags.get("Primary"):
        # TMDB 沒有這集的劇照：用劇的橫幅圖頂上（/Images/Primary 也回同一張），播放器才不會一片空白
        ftag = image_tag(episode_fallback_image(series))
        if ftag:
            tags["Primary"] = ftag
            dto["PrimaryImageAspectRatio"] = 16 / 9
    ltag = image_tag(series["logo_image"])
    if ltag:
        dto["ParentLogoItemId"] = str(series["id"])
        dto["ParentLogoImageTag"] = ltag


def _season_fields(season: Optional[sqlite3.Row], dto: Dict[str, Any]) -> None:
    if season:
        dto["SeasonId"] = str(season["id"])
        dto["SeasonName"] = season["name"]


def _folder_fields(db: Database, dto: Dict[str, Any], item: sqlite3.Row, prefetch: Optional[Prefetch]) -> None:
    dto["ChildCount"] = _child_count(db, item, prefetch)
    if item["type"] == "Series":
        dto["RecursiveItemCount"] = dto["ChildCount"]
        # nfo 的 <status>（Continuing／Ended）掃描時沒有讀進資料庫，一律回 Continuing：
        # 播放器只拿它顯示「連載中」，不影響播放；要讀的話 scanner.parse_nfo 和 items 表都得加欄位
        dto["Status"] = "Continuing"


def _media_fields(db: Database, dto: Dict[str, Any], item: sqlite3.Row, token: Optional[str], with_media_sources: bool,
                  resolve_remote, intro, prefetch: Optional[Prefetch], user_id, preferred_zh_subtitle) -> None:
    """影片的 MediaSources、媒體流、解析度和章節（含學到的片頭片尾標記）。"""
    groups = prefetch.media if prefetch and prefetch.media is not None else media_files(db, [item])
    files = groups[item["id"]]
    info = files[0].info
    if info and info["source"].get("IsoType"):
        dto.update(Container="iso", VideoType="Iso", IsoType=info["source"]["IsoType"])
    if with_media_sources:
        sources = media_sources(item, files, resolve_remote, token, external=prefetch is None)
        pref = prefetch.track_prefs.get(item["series_id"]) if prefetch else tracks.preference(db, user_id, item)
        for source in sources:
            tracks.apply_preferences(source, pref, preferred_zh_subtitle)
        dto["MediaSources"] = sources
        dto["MediaStreams"] = sources[0]["MediaStreams"]
        dto["HasSubtitles"] = any(s.get("Type") == "Subtitle" for ms in sources for s in ms["MediaStreams"])
        video = primary_video(info)
        if video:
            dto["Width"], dto["Height"] = video.get("Width"), video.get("Height")
        if sources[0].get("RunTimeTicks"):
            dto["RunTimeTicks"] = sources[0]["RunTimeTicks"]
    # 保留一般章節。單集的三種跳過標記由 marks_for 統一決定，避免旁檔裡的舊標記蓋過手動設定。
    chapters = list((info or {}).get("chapters") or [])
    if intro is not None and item["type"] == "Episode":
        season = prefetch.intro_season(item) if prefetch else None
        marks = intro.chapters_for(item, season, files, demand=prefetch is None)
        chapters = [c for c in chapters if c.get("MarkerType") not in MARKERS] + marks
    if chapters or with_media_sources:
        dto["Chapters"] = chapters


def user_dto(user: dict, server_id: str, can_download: bool = True, can_delete: bool = False) -> Dict[str, Any]:
    is_admin = bool(user["is_admin"])
    return {
        "Name": user["name"],
        "ServerId": server_id,
        "Id": user["id"],
        "HasPassword": bool(user["password_hash"]),
        "HasConfiguredPassword": bool(user["password_hash"]),
        "HasConfiguredEasyPassword": False,
        "EnableAutoLogin": False,
        "LastLoginDate": user.get("last_login"),
        "LastActivityDate": user.get("last_activity"),
        "Configuration": {
            "PlayDefaultAudioTrack": True,
            "DisplayMissingEpisodes": False,
            "SubtitleMode": "Default",
            "EnableLocalPassword": False,
            "OrderedViews": [],
            "LatestItemsExcludes": [],
            "MyMediaExcludes": [],
            "HidePlayedInLatest": True,
            "RememberAudioSelections": True,
            "RememberSubtitleSelections": True,
            "EnableNextEpisodeAutoPlay": True,
        },
        "Policy": {
            "IsAdministrator": is_admin,
            "IsHidden": False,
            "IsHiddenRemotely": False,
            "IsDisabled": False,
            "EnableUserPreferenceAccess": True,
            "EnableRemoteControlOfOtherUsers": is_admin,
            "EnableSharedDeviceControl": True,
            "EnableRemoteAccess": True,
            "EnableLiveTvManagement": False,
            "EnableLiveTvAccess": False,
            "EnableMediaPlayback": True,
            "EnableAudioPlaybackTranscoding": False,
            "EnableVideoPlaybackTranscoding": False,
            "EnablePlaybackRemuxing": False,
            "EnableContentDeletion": can_delete,
            "EnableContentDownloading": can_download,
            "EnableSubtitleDownloading": False,
            "EnableSubtitleManagement": False,
            "EnableSyncTranscoding": False,
            "EnableMediaConversion": False,
            "EnableAllDevices": True,
            "EnableAllChannels": True,
            "EnableAllFolders": True,
            "EnablePublicSharing": False,
            "InvalidLoginAttemptCount": 0,
            "RemoteClientBitrateLimit": 0,
            "SimultaneousStreamLimit": 0,
            "AllowCameraUpload": False,
        },
    }


def query_result(items: List[Dict[str, Any]], total: int, start: int = 0) -> Dict[str, Any]:
    return {"Items": items, "TotalRecordCount": total, "StartIndex": start}
