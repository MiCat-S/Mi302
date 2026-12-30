"""媒體庫、項目查詢、使用者資料、圖片。"""

from __future__ import annotations

import base64
import binascii
import json
import logging
from typing import Any, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse, RedirectResponse

from .. import player_delete, versions
from ..auth import AuthContext, now_iso, require_admin, require_user
from ..dto import VIDEO_TYPES, Prefetch, episode_fallback_image, item_dto, query_result, source_item, user_data_dto
from ..p115 import P115Busy, P115Error, P115NotFound
from ..reorganize import ReorgError
from ..scanner import image_ext
from .common import SHELF_LIMIT, as_user, delete_targets, paging, q, q_bool, q_int, q_list, set_user_data, state

log = logging.getLogger(__name__)
MAX_IMAGE_BYTES = 30 * 1024 * 1024
# 季和集合成一個數字（季 × 100000 + 集），讓 SQL 能直接比大小、找「下一集」
SEASON_KEY_BASE = 100000

router = APIRouter()

SORT_COLUMNS = {
    "sortname": "i.sort_name",
    "name": "i.sort_name",
    "datecreated": "i.date_created",
    "datelastcontentadded": "i.date_modified",
    "premieredate": "COALESCE(i.premiere_date, i.year)",
    "productionyear": "i.year",
    "communityrating": "i.community_rating",
    "criticrating": "i.community_rating",
    "runtime": "i.runtime_ticks",
    "random": "RANDOM()",
    "dateplayed": "u.last_played",
    "playcount": "u.play_count",
    "indexnumber": "i.index_number",
    "parentindexnumber": "i.parent_index_number",
    "airedepisodeorder": "i.sort_name",
}


def _dtos(request: Request, ctx: AuthContext, rows, full: bool = False) -> List[dict]:
    """列表：整頁的使用者資料、所屬的劇和季、子項數先一次查好，再一項一項組（見 dto.Prefetch）。"""
    st = state(request)
    prefetch = Prefetch(st.db, rows, ctx.user_id)
    fields = {f.lower() for f in q_list(request, "Fields")}
    media = full or "mediasources" in fields or "chapters" in fields  # 章節要媒體資訊和片頭片尾紀錄
    prefetch.load_extras(st.db, rows, people=full or "people" in fields, media=media, intro=media and st.intro.enabled)
    deletable = player_delete.selections(st.strm_sync, rows) if player_delete.allowed(st, ctx.user, ctx.via_api_key) else {}
    return [_dto(request, ctx, r, full, prefetch, r["id"] in deletable) for r in rows]


def _dto(request: Request, ctx: AuthContext, row, full: bool = False, prefetch: Optional[Prefetch] = None,
         can_delete: Optional[bool] = None) -> dict:
    st = state(request)
    if can_delete is None:
        can_delete = player_delete.allowed(st, ctx.user, ctx.via_api_key) and bool(player_delete.selections(st.strm_sync, [row]))
    fields = {f.lower() for f in q_list(request, "Fields")}
    return item_dto(
        st.db,
        st.server_id,
        row,
        user_id=ctx.user_id,
        token=ctx.token,
        with_media_sources=full or "mediasources" in fields,
        resolve_remote=lambda it: st.redirector.display_target(it, str(request.base_url)),
        people=st.people,
        with_people=full or "people" in fields,
        intro=st.intro,
        with_chapters="chapters" in fields,
        can_download=st.config.server.allow_download,
        preferred_zh_subtitle=st.config.server.preferred_zh_subtitle,
        can_delete=can_delete,
        prefetch=prefetch,
    )


def _libraries(request: Request) -> List[Any]:
    return state(request).db.query(
        "SELECT * FROM items WHERE type='CollectionFolder' ORDER BY id"
    )


def _query_user(request: Request, ctx: AuthContext) -> AuthContext:
    """沒有 /Users/{id} 的端點：UserId 參數指定的使用者（見 as_user）。"""
    return as_user(request, ctx, q(request, "UserId"))


# ---------------- 媒體庫 ----------------


@router.get("/users/{user_id}/views")
def user_views(user_id: str, request: Request, ctx: AuthContext = Depends(require_user)):
    items = _dtos(request, as_user(request, ctx, user_id), _libraries(request))
    return query_result(items, len(items))


@router.get("/library/mediafolders")
def media_folders(request: Request, ctx: AuthContext = Depends(require_user)):
    items = _dtos(request, ctx, _libraries(request))
    return query_result(items, len(items))


def _virtual_folders(request: Request) -> List[dict]:
    st = state(request)
    out = []
    for lib in _libraries(request):
        conf = next((l for l in st.config.libraries if l.name == lib["name"]), None)
        paths = conf.paths if conf else []
        out.append(
            {
                "Name": lib["name"],
                "Locations": paths,
                "CollectionType": lib["collection_type"],
                "ItemId": str(lib["id"]),
                "Id": str(lib["id"]),
                "LibraryOptions": {"PathInfos": [{"Path": p} for p in paths]},
            }
        )
    return out


@router.get("/library/virtualfolders")
def virtual_folders(request: Request, ctx: AuthContext = Depends(require_user)):
    return _virtual_folders(request)


# MoviePilot 等工具把 Mi302 當 Emby 媒體伺服器時會用到下面幾個端點


@router.get("/library/virtualfolders/query")
def virtual_folders_query(request: Request, ctx: AuthContext = Depends(require_user)):
    items = _virtual_folders(request)
    return {"Items": items, "TotalRecordCount": len(items)}


@router.get("/library/selectablemediafolders")
def selectable_media_folders(request: Request, ctx: AuthContext = Depends(require_user)):
    return [
        {
            "Name": f["Name"],
            "Id": f["Id"],
            "Guid": f["Id"],
            "SubFolders": [
                {"Name": p.rstrip("/").rsplit("/", 1)[-1] or p, "Id": f"{f['Id']}-{i}", "Path": p}
                for i, p in enumerate(f["Locations"])
            ],
        }
        for f in _virtual_folders(request)
    ]


@router.get("/items/counts")
def item_counts(request: Request, ctx: AuthContext = Depends(require_user)):
    rows = state(request).db.query("SELECT type, COUNT(*) AS c FROM items WHERE version_of IS NULL GROUP BY type")
    counts = {r["type"]: r["c"] for r in rows}
    return {
        "MovieCount": counts.get("Movie", 0),
        "SeriesCount": counts.get("Series", 0),
        "EpisodeCount": counts.get("Episode", 0),
        "ItemCount": sum(counts.get(t, 0) for t in ("Movie", "Series", "Episode")),
        **{k: 0 for k in (
            "GameCount", "ArtistCount", "ProgramCount", "GameSystemCount", "TrailerCount", "SongCount",
            "AlbumCount", "MusicVideoCount", "BoxSetCount", "BookCount",
        )},
    }


def _background(scanner, job, *args) -> Response:
    scanner.in_background(job, *args)
    return Response(status_code=204)


@router.post("/items/{item_id}/refresh")
def item_refresh(item_id: str, request: Request, ctx: AuthContext = Depends(require_admin)):
    """只重新掃描這個項目：一部片、一部劇（季、集也是重掃整部劇），媒體庫則掃整個媒體庫。"""
    st = state(request)
    row = st.db.get_item(item_id)
    if not row:
        raise HTTPException(status_code=404, detail="Item not found")
    if row["type"] == "CollectionFolder":
        return _background(st.scanner, st.scanner.scan_libraries, [row["name"]])
    return _background(st.scanner, st.scanner.scan_paths, [row["path"].split("#", 1)[0]])


@router.post("/library/media/updated")
async def library_media_updated(request: Request, ctx: AuthContext = Depends(require_admin)):
    """MoviePilot 等工具整理完檔案後通知：{"Updates": [{"Path": "...", "UpdateType": "Created"}]}，只掃那些路徑。"""
    st = state(request)
    try:
        body = json.loads(await request.body() or b"{}")
    except ValueError:
        body = {}
    updates = body.get("Updates") if isinstance(body, dict) else None
    paths = [st.moviepilot.unmap_path(str(u["Path"])) for u in updates or [] if isinstance(u, dict) and u.get("Path")]
    if not paths:
        return _background(st.scanner, st.scanner.scan_all)
    if st.p115.logged_in and st.strm_sync.tasks:
        pending = [path for path in paths if st.strm_sync.needs_sync(path)]
        if pending:
            st.strm_sync.notify_paths(pending)
    return _background(st.scanner, st.scanner.scan_paths, paths)


# ---------------- 項目查詢 ----------------


def _query_items(request: Request, ctx: AuthContext) -> dict:
    """/Items 查詢：範圍（ParentId、Ids）→ 篩選 → 排序 → 分頁；IncludeItemTypes 有 Person 時搜到的人接在後面。"""
    st = state(request)
    types = [t.lower() for t in q_list(request, "IncludeItemTypes")]
    scope = _scope(request, st, types)
    if scope is None:
        return query_result([], 0)
    where, params = scope
    _person_filter(request, st, where, params)
    persons = []
    if "person" in types:
        # 搜尋時一併找人：搜到的人接在項目後面
        types = [t for t in types if t != "person"]
        if term := q(request, "SearchTerm"):
            persons = [d for d in (st.people.person_dto(pid, st.server_id) for pid in st.people.search(term)) if d]
        if not types:
            return query_result(persons, len(persons))
    _item_filters(request, types, where, params)
    _user_filters(request, where, params)

    sql_where = " AND ".join(where)
    base = (
        "FROM items i LEFT JOIN user_data u ON u.item_id=COALESCE(i.version_of,i.id) AND u.user_id=? "
        f"WHERE {sql_where}"
    )
    all_params = [ctx.user_id or ""] + params
    total = st.db.one(f"SELECT COUNT(*) AS c {base}", all_params)["c"]
    sql = f"SELECT i.* {base} ORDER BY {_order_by(request)}"
    start, limit = paging(request)  # 沒給 Limit 就是全部，和 Emby 一樣（播放器同步整個媒體庫時會這樣要）
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        all_params += [limit, start]
    elif start:
        sql += " LIMIT -1 OFFSET ?"
        all_params.append(start)
    rows = st.db.query(sql, all_params)
    return query_result(_dtos(request, ctx, rows) + persons, total + len(persons), start)


def _version_scope(ids: List[str]) -> Tuple[List[str], List[Any]]:
    """清單預設只列主項目。明確指定 Ids 時也能查到舊連結的單一版本。"""
    if ids:
        return [f"i.id IN ({','.join('?' for _ in ids)})"], [int(x) if x.isdecimal() else -1 for x in ids]
    return ["i.version_of IS NULL"], []


def _scope(request: Request, st, types: List[str]) -> Optional[Tuple[List[str], List[Any]]]:
    """查哪些項目：Ids、某個媒體庫／劇／季底下、媒體庫本身；ParentId 找不到時回傳 None（回空的結果）。"""
    ids = q_list(request, "Ids")
    where, params = _version_scope(ids)
    if ids:
        return where, params
    parent_id = q(request, "ParentId")
    recursive = bool(q_bool(request, "Recursive"))
    if parent_id:
        parent = st.db.get_item(parent_id)
        if not parent:
            return None
        if parent["type"] == "CollectionFolder":
            if recursive:
                where.append("i.library_id=? AND i.type<>'CollectionFolder'")
            else:
                where.append("i.parent_id=? AND i.type<>'CollectionFolder'")
        elif parent["type"] == "Series":
            where.append("i.series_id=?" if recursive else "i.parent_id=?")
        else:
            where.append("i.parent_id=?")
        params.append(parent["id"])
    elif not recursive and not types and not q(request, "SearchTerm"):
        # 沒有 ParentId 又非遞迴：回傳媒體庫本身（Emby 的根目錄行為）
        where.append("i.type='CollectionFolder'")
    else:
        where.append("i.type<>'CollectionFolder'")
    return where, params


def _person_filter(request: Request, st, where: List[str], params: List[Any]) -> None:
    """某個人參與的作品：PersonIds（人物 id）或 Person（名稱）。"""
    person_ids = q_list(request, "PersonIds")
    if not person_ids and q(request, "Person"):
        person_ids = [st.people.by_name(q(request, "Person")) or "-"]
    if person_ids:
        item_ids = st.people.item_ids(person_ids) or [-1]
        where.append(f"i.id IN ({','.join('?' for _ in item_ids)})")
        params += item_ids


def _item_filters(request: Request, types: List[str], where: List[str], params: List[Any]) -> None:
    """類型、資料夾與否、搜尋、開頭字母、年份、類型標籤。"""
    exclude = [t.lower() for t in q_list(request, "ExcludeItemTypes")]
    if types:
        where.append(f"lower(i.type) IN ({','.join('?' for _ in types)})")
        params += types
    if exclude:
        where.append(f"lower(i.type) NOT IN ({','.join('?' for _ in exclude)})")
        params += exclude
    if q_bool(request, "IsFolder") is not None:
        folder_types = "('CollectionFolder','Series','Season','Folder')"
        where.append(("i.type IN " if q_bool(request, "IsFolder") else "i.type NOT IN ") + folder_types)
    term = q(request, "SearchTerm")
    if term:
        sql, more = versions.title_filter(term)
        where.append(sql)
        params += more
    starts = q(request, "NameStartsWith")
    if starts:
        where.append("i.sort_name LIKE ?")
        params.append(starts.lower() + "%")
    years = [int(y) for y in q_list(request, "Years") if y.isdecimal()]
    if years:
        where.append(f"i.year IN ({','.join('?' for _ in years)})")
        params += years
    _metadata_filters(request, where, params)
    for genre in q_list(request, "Genres"):
        where.append("i.genres LIKE ?")
        params.append(f'%"{genre}"%')


def _metadata_filters(request: Request, where: List[str], params: List[Any]) -> None:
    """同一欄選多個時符合任一個就算，跨欄位則要同時符合。"""
    for name, column in (("Tags", "tags"), ("Studios", "studios"), ("OfficialRatings", "official_rating")):
        values = q_list(request, name)
        if not values:
            continue
        choices = ",".join("?" for _ in values)
        if column == "official_rating":
            where.append(f"i.official_rating COLLATE NOCASE IN ({choices})")
        else:
            where.append(f"EXISTS (SELECT 1 FROM json_each(i.{column}) WHERE value COLLATE NOCASE IN ({choices}))")
        params.extend(values)


def _user_filters(request: Request, where: List[str], params: List[Any]) -> None:
    """看過沒看過、收藏、看到一半（查詢的使用者的 user_data，別名 u）。"""
    filters = {f.lower() for f in q_list(request, "Filters")}
    is_played = q_bool(request, "IsPlayed")
    if "isplayed" in filters:
        is_played = True
    if "isunplayed" in filters:
        is_played = False
    if is_played is not None:
        where.append("COALESCE(u.played,0)=?")
        params.append(int(is_played))
    if q_bool(request, "IsFavorite") or "isfavorite" in filters:
        where.append("COALESCE(u.is_favorite,0)=1")
    if "isresumable" in filters:
        where.append("u.position_ticks>0 AND u.played=0 AND u.hide_from_resume=0")


def _order_by(request: Request) -> str:
    """SortBy、SortOrder 換成 ORDER BY；不認得的排序鍵略過，最後一定照 id 排，分頁才穩定。"""
    sort_by = [s.lower() for s in q_list(request, "SortBy")] or ["sortname"]
    orders = [o.lower() for o in q_list(request, "SortOrder")] or ["ascending"]
    order_parts = []
    for idx, key in enumerate(sort_by):
        col = SORT_COLUMNS.get(key)
        if not col:
            continue
        direction = orders[min(idx, len(orders) - 1)]
        order_parts.append(f"{col} {'DESC' if direction.startswith('desc') else 'ASC'}")
    order_parts.append("i.id ASC")
    return ", ".join(order_parts)


@router.get("/users/{user_id}/items")
def user_items(user_id: str, request: Request, ctx: AuthContext = Depends(require_user)):
    return _query_items(request, as_user(request, ctx, user_id))


@router.get("/items")
def items(request: Request, ctx: AuthContext = Depends(require_user)):
    return _query_items(request, _query_user(request, ctx))


@router.get("/users/{user_id}/items/latest")
def latest(user_id: str, request: Request, ctx: AuthContext = Depends(require_user)):
    st = state(request)
    ctx = as_user(request, ctx, user_id)
    limit = paging(request, 20, SHELF_LIMIT)[1]
    parent_id = q(request, "ParentId")
    params: List[Any] = []
    where = "i.version_of IS NULL AND i.type IN ('Movie','Series')"
    if parent_id:
        where += " AND i.library_id=?"
        params.append(int(parent_id) if parent_id.isdecimal() else -1)
    types = [t.lower() for t in q_list(request, "IncludeItemTypes")]
    if types:
        # 要求 Episode 時仍以劇集為單位回傳（與 Emby 的分組行為相近）
        mapped = {"series" if t == "episode" else t for t in types}
        where += f" AND lower(i.type) IN ({','.join('?' for _ in mapped)})"
        params += list(mapped)
    rows = st.db.query(
        f"SELECT i.* FROM items i WHERE {where} "
        "ORDER BY COALESCE(i.date_modified, i.date_created) DESC LIMIT ?",
        params + [limit],
    )
    return _dtos(request, ctx, rows)


@router.get("/users/{user_id}/items/resume")
def resume(user_id: str, request: Request, ctx: AuthContext = Depends(require_user)):
    st = state(request)
    ctx = as_user(request, ctx, user_id)
    limit = paging(request, 20, SHELF_LIMIT)[1]
    rows = st.db.query(
        "SELECT i.* FROM items i JOIN user_data u ON u.item_id=i.id AND u.user_id=? "
        "WHERE i.version_of IS NULL AND u.position_ticks>0 AND u.played=0 AND u.hide_from_resume=0 AND i.type IN ('Movie','Episode') "
        "ORDER BY u.last_played DESC LIMIT ?",
        (ctx.user_id, limit),
    )
    items = _dtos(request, ctx, rows)
    return query_result(items, len(items))


@router.get("/users/{user_id}/items/{item_id}")
def user_item(user_id: str, item_id: str, request: Request, ctx: AuthContext = Depends(require_user)):
    st = state(request)
    ctx = as_user(request, ctx, user_id)
    if item_id[:1].lower() == "p":  # 人物（p{tmdbid} 或 pn{名稱雜湊}）
        person = st.people.person_dto(item_id, st.server_id)
        if not person:
            raise HTTPException(status_code=404, detail="Person not found")
        return person
    row = st.db.get_item(item_id)
    if not row:
        raise HTTPException(status_code=404, detail="Item not found")
    if row["type"] in ("Movie", "Episode") and row["is_strm"]:
        st.prober.enqueue(row["path"])  # 打開即探測：排進背景（已有媒體資訊的會直接略過），不等
    return _dto(request, ctx, row, full=True)


@router.get("/persons")
def persons(request: Request, ctx: AuthContext = Depends(require_user)):
    """搜尋人物（原名、中文名都認）。"""
    st = state(request)
    term = q(request, "SearchTerm") or q(request, "NameStartsWith") or ""
    limit = paging(request, 50, SHELF_LIMIT)[1] or 50
    out = [d for d in (st.people.person_dto(pid, st.server_id) for pid in st.people.search(term, limit)) if d] if term else []
    return query_result(out, len(out))


@router.get("/persons/{name}")
def person_by_name(name: str, request: Request, ctx: AuthContext = Depends(require_user)):
    st = state(request)
    pid = st.people.by_name(name)
    person = st.people.person_dto(pid, st.server_id) if pid else None
    if not person:
        raise HTTPException(status_code=404, detail="Person not found")
    return person


@router.api_route("/persons/{name}/images/{image_type}", methods=["GET", "HEAD"])
def person_image_by_name(name: str, image_type: str, request: Request):
    st = state(request)
    pid = st.people.by_name(name)
    return _person_image(st, pid or "")


def _person_image(st, pid: str):
    person = st.people.person(pid) if pid else None
    if not person or not person["thumb"] or not person["thumb"].startswith(("http://", "https://")):
        raise HTTPException(status_code=404, detail="Image not found")
    return RedirectResponse(url=person["thumb"], status_code=302)  # nfo 裡的 TMDB 頭像網址


@router.get("/items/{item_id}")
def item_get(item_id: str, request: Request, ctx: AuthContext = Depends(require_user)):
    return user_item(q(request, "UserId") or "", item_id, request, ctx)


def _player_delete(request: Request, ctx: AuthContext, ids: List[str], preview: bool = False):
    st = state(request)
    if not player_delete.allowed(st, ctx.user, ctx.via_api_key):
        raise HTTPException(status_code=403, detail="請用管理員帳號登入、開啟播放器刪除並確認 115 掃碼登入有效")
    items = delete_targets(st.db, ids)
    source_id = q(request, "MediaSourceId")
    if source_id:
        selected = source_item(st.db, items[0], source_id) if len(items) == 1 else None
        if not selected or selected["type"] not in VIDEO_TYPES:
            raise HTTPException(status_code=409, detail="找不到指定的影片版本，請重新整理")
        items = [dict(selected, type="VideoFile")]
    try:
        if preview:
            files, _ = player_delete.verified(st.strm_sync, items)
            return {"Paths": ["115:" + f["path"] for f in files]}
        st.reorganizer.delete_from_player(items)
    except (ReorgError, player_delete.DeleteConflict, P115Busy, P115NotFound) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except P115Error as exc:
        raise HTTPException(status_code=502, detail=f"115 聯動刪除失敗：{exc}") from exc
    return Response(status_code=204)


@router.get("/items/{item_id}/deleteinfo")
def delete_info(item_id: str, request: Request, ctx: AuthContext = Depends(require_admin)):
    return _player_delete(request, ctx, [item_id], preview=True)


@router.delete("/items/{item_id}")
@router.post("/items/{item_id}/delete")
def delete_item(item_id: str, request: Request, ctx: AuthContext = Depends(require_admin)):
    return _player_delete(request, ctx, [item_id])


@router.delete("/items")
@router.post("/items/delete")
def delete_items(request: Request, ctx: AuthContext = Depends(require_admin)):
    return _player_delete(request, ctx, q_list(request, "Ids"))


@router.get("/items/{item_id}/ancestors")
def ancestors(item_id: str, request: Request, ctx: AuthContext = Depends(require_user)):
    st = state(request)
    ctx = _query_user(request, ctx)
    rows = []
    row = st.db.get_item(item_id)
    while row and row["parent_id"] and row["parent_id"] != row["id"]:
        row = st.db.get_item(row["parent_id"])
        if row:
            rows.append(row)
    return _dtos(request, ctx, rows)


# ---------------- 劇集 ----------------


@router.get("/shows/{series_id}/seasons")
def seasons(series_id: str, request: Request, ctx: AuthContext = Depends(require_user)):
    st = state(request)
    ctx = _query_user(request, ctx)
    rows = st.db.query(
        "SELECT * FROM items WHERE type='Season' AND series_id=? ORDER BY index_number",
        (int(series_id) if series_id.isdecimal() else -1,),
    )
    items = _dtos(request, ctx, rows)
    return query_result(items, len(items))


@router.get("/shows/{series_id}/episodes")
def episodes(series_id: str, request: Request, ctx: AuthContext = Depends(require_user)):
    st = state(request)
    ctx = _query_user(request, ctx)
    conditions, params = _version_scope(q_list(request, "Ids"))
    conditions.append("i.type='Episode' AND i.series_id=?")
    params.append(int(series_id) if series_id.isdecimal() else -1)
    season_id = q(request, "SeasonId")
    season_no = q_int(request, "Season")
    if season_id:
        conditions.append("i.season_id=?")
        params.append(int(season_id) if season_id.isdecimal() else -1)
    elif season_no is not None:
        conditions.append("i.parent_index_number=?")
        params.append(season_no)
    start, limit = paging(request)
    where = " AND ".join(conditions)
    total = st.db.scalar(f"SELECT COUNT(*) FROM items i WHERE {where}", params)
    # 分頁交給 SQLite：Limit=20 不必先把整部劇幾百集都拿出來（LIMIT -1 是不限）
    rows = st.db.query(
        f"SELECT * FROM items i WHERE {where} ORDER BY parent_index_number, index_number, sort_name, id LIMIT ? OFFSET ?",
        [*params, -1 if limit is None else limit, start],
    )
    fields = {f.lower() for f in q_list(request, "Fields")}
    items = _dtos(request, ctx, rows, full="mediasources" in fields)
    return query_result(items, total, start)


@router.get("/shows/nextup")
def next_up(request: Request, ctx: AuthContext = Depends(require_user)):
    st = state(request)
    ctx = _query_user(request, ctx)
    limit = paging(request, 20, SHELF_LIMIT)[1]
    series_filter = q(request, "SeriesId")
    params: List[Any] = [ctx.user_id]
    extra = ""
    if series_filter and series_filter.isdecimal():
        extra = " AND i.series_id=?"
        params.append(int(series_filter))
    # 每部劇取最後看過的集數，下一集即為「接著看」。一個查詢做完：之前逐劇查下一集，看完的劇很多時要查幾百次
    key = f"parent_index_number*{SEASON_KEY_BASE} + COALESCE(index_number,0)"
    rows = st.db.query(
        "SELECT n.* FROM ("
        f"  SELECT i.series_id, MAX(i.{key}) AS k, MAX(u.last_played) AS lp "
        "  FROM items i JOIN user_data u ON u.item_id=i.id AND u.user_id=? "
        f"  WHERE i.type='Episode' AND i.version_of IS NULL AND u.played=1{extra} GROUP BY i.series_id) l "
        "JOIN items n ON n.id=(SELECT e.id FROM items e WHERE e.type='Episode' AND e.version_of IS NULL AND e.series_id=l.series_id "
        f"  AND e.{key} > l.k ORDER BY e.parent_index_number, e.index_number LIMIT 1) "
        "ORDER BY l.lp DESC LIMIT ?",
        [*params, limit],
    )
    out = _dtos(request, ctx, rows)
    return query_result(out, len(out))


# ---------------- 使用者資料 ----------------


def mark_played(request: Request, ctx: AuthContext, item_id: str, played: bool) -> dict:
    st = state(request)
    row = st.db.get_item(item_id)
    if not row:
        raise HTTPException(status_code=404, detail="Item not found")
    targets = [row]
    if row["type"] in ("Series", "Season"):
        col = "series_id" if row["type"] == "Series" else "season_id"
        targets = st.db.query(f"SELECT * FROM items WHERE {col}=? AND type='Episode' AND version_of IS NULL", (row["id"],))
    # 整部劇、整季一個交易寫完：之前每集三次 commit，標到一半失敗會留下一半看過
    with st.db.transaction() as conn:
        if played:
            conn.executemany(
                "INSERT INTO user_data(user_id, item_id, played, position_ticks, last_played, play_count) "
                "VALUES(?,?,1,0,?,1) ON CONFLICT(user_id, item_id) DO UPDATE SET played=1, position_ticks=0, "
                "last_played=excluded.last_played, play_count=COALESCE(user_data.play_count,0)+1",
                [(ctx.user_id, versions.owner(t), now_iso()) for t in targets],
            )
        else:  # 播放次數、最後播放時間照舊
            conn.executemany(
                "INSERT INTO user_data(user_id, item_id, played, position_ticks) VALUES(?,?,0,0) "
                "ON CONFLICT(user_id, item_id) DO UPDATE SET played=0, position_ticks=0",
                [(ctx.user_id, versions.owner(t)) for t in targets],
            )
    return user_data_dto(st.db, ctx.user_id, row)


@router.post("/users/{user_id}/playeditems/{item_id}")
def played_add(user_id: str, item_id: str, request: Request, ctx: AuthContext = Depends(require_user)):
    return mark_played(request, as_user(request, ctx, user_id), item_id, True)


@router.delete("/users/{user_id}/playeditems/{item_id}")
@router.post("/users/{user_id}/playeditems/{item_id}/delete")
def played_remove(user_id: str, item_id: str, request: Request, ctx: AuthContext = Depends(require_user)):
    return mark_played(request, as_user(request, ctx, user_id), item_id, False)


@router.post("/users/{user_id}/items/{item_id}/hidefromresume")
def hide_from_resume(user_id: str, item_id: str, request: Request, body: Optional[dict] = None,
                     ctx: AuthContext = Depends(require_user)):
    hide = q_bool(request, "Hide")
    if hide is None:
        hide = next((v for k, v in (body or {}).items() if k.lower() == "hide"), True)
        if not isinstance(hide, bool):
            raise HTTPException(status_code=400, detail="Hide 要是布林值")
    return set_user_data(request, as_user(request, ctx, user_id), item_id, hide_from_resume=int(hide))


@router.post("/users/{user_id}/favoriteitems/{item_id}")
def fav_add(user_id: str, item_id: str, request: Request, ctx: AuthContext = Depends(require_user)):
    return set_user_data(request, as_user(request, ctx, user_id), item_id, is_favorite=1)


@router.delete("/users/{user_id}/favoriteitems/{item_id}")
@router.post("/users/{user_id}/favoriteitems/{item_id}/delete")
def fav_remove(user_id: str, item_id: str, request: Request, ctx: AuthContext = Depends(require_user)):
    return set_user_data(request, as_user(request, ctx, user_id), item_id, is_favorite=0)


# ---------------- 空結果的周邊端點 ----------------


@router.get("/users/{user_id}/items/{item_id}/intros")
@router.get("/items/{item_id}/similar")
@router.get("/movies/{item_id}/similar")
@router.get("/shows/{item_id}/similar")
@router.get("/videos/{item_id}/additionalparts")
@router.get("/items/{item_id}/criticreviews")
def empty_query(request: Request):
    return query_result([], 0)


@router.get("/users/{user_id}/items/{item_id}/localtrailers")
@router.get("/users/{user_id}/items/{item_id}/specialfeatures")
@router.get("/items/{item_id}/specialfeatures")
def empty_list():
    return []


@router.get("/items/{item_id}/remoteimages")
def remote_images():
    """遠端（TMDB 等）圖片清單：Mi302 不向外查圖，回空的。MoviePilot 收到空的會改用 /Items/{id}/Images/{類型}。"""
    return {"Images": [], "TotalRecordCount": 0, "Providers": []}


@router.get("/items/{item_id}/thememedia")
def theme_media():
    empty = {"OwnerId": "0", "Items": [], "TotalRecordCount": 0}
    return {"ThemeVideosResult": empty, "ThemeSongsResult": empty, "SoundtrackSongsResult": empty}


@router.get("/genres")
def genres(request: Request, ctx: AuthContext = Depends(require_user)):
    st = state(request)
    names = set()
    for r in st.db.query("SELECT genres FROM items WHERE genres IS NOT NULL"):
        names.update(json.loads(r["genres"]))
    items = [{"Name": n, "Id": n, "Type": "Genre", "ServerId": st.server_id} for n in sorted(names)]
    return query_result(items, len(items))


# ---------------- 圖片 ----------------

IMAGE_COLUMNS = {
    "primary": "primary_image",
    "backdrop": "backdrop_image",
    "thumb": "thumb_image",
    "logo": "logo_image",
    "art": "logo_image",
}


@router.api_route("/items/{item_id}/images/{image_type}", methods=["GET", "HEAD"])
@router.api_route("/items/{item_id}/images/{image_type}/{index}", methods=["GET", "HEAD"])
def item_image(item_id: str, image_type: str, request: Request):
    """{index} 是 Emby 的第幾張圖（背景圖可以有好幾張）；這裡每種只有一張，不看它。"""
    st = state(request)
    if item_id[:1].lower() == "p":
        return _person_image(st, item_id)
    row = st.db.get_item(item_id)
    col = IMAGE_COLUMNS.get(image_type.lower())
    if not row or not col:
        raise HTTPException(status_code=404, detail="Image not found")
    path = row[col]
    if not path and row["series_id"]:
        series = st.db.get_item(row["series_id"])
        if image_type.lower() != "primary":
            path = series[col] if series else None
        elif row["type"] == "Episode":
            path = episode_fallback_image(series)  # 沒有劇照的集，和 ImageTags 給的是同一張
    if not path:
        raise HTTPException(status_code=404, detail="Image not found")
    return FileResponse(path, headers={"Cache-Control": "public, max-age=31536000"})


def _image_body(body: bytes) -> bytes:
    """Emby 的上傳圖片 API 收 base64 文字；也接受直接傳圖片檔。"""
    data = body.strip()
    if data.startswith(b"data:"):
        data = data.split(b",", 1)[-1]
    if image_ext(data):
        return data
    try:
        return base64.b64decode(data)
    except (ValueError, binascii.Error):
        raise HTTPException(status_code=400, detail="圖片內容無法解讀")


async def _raw_body(request: Request) -> bytes:
    return await request.body()


@router.post("/items/{item_id}/images/{image_type}")
@router.post("/items/{item_id}/images/{image_type}/{index}")
def upload_image(item_id: str, image_type: str, request: Request, ctx: AuthContext = Depends(require_admin),
                 body: bytes = Depends(_raw_body)):
    """上傳圖片（例如 MoviePilot 的媒體庫封面插件）。存在資料夾 data/images，重新掃描時不會被蓋掉。

    解 base64、寫檔、寫資料庫都在執行緒池裡做（一般 def），不佔住處理其他請求的事件迴圈。
    """
    st = state(request)
    row = st.db.get_item(item_id)
    col = IMAGE_COLUMNS.get(image_type.lower())
    if not row or not col:
        raise HTTPException(status_code=404, detail="Item not found")
    data = _image_body(body)
    if len(data) > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail="圖片太大")
    try:
        st.scanner.save_custom_image(row["id"], col, data)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    log.info("已更新「%s」的 %s 圖片（%s KB）", row["name"], image_type, len(data) // 1024)
    return Response(status_code=204)


@router.delete("/items/{item_id}/images/{image_type}")
@router.delete("/items/{item_id}/images/{image_type}/{index}")
def delete_image(item_id: str, image_type: str, request: Request, ctx: AuthContext = Depends(require_admin)):
    """刪掉上傳的圖片，改回媒體資料夾裡的圖。"""
    st = state(request)
    row = st.db.get_item(item_id)
    col = IMAGE_COLUMNS.get(image_type.lower())
    if not row or not col:
        raise HTTPException(status_code=404, detail="Item not found")
    st.scanner.remove_custom_image(row["id"], col)
    if row["type"] == "CollectionFolder":
        lib = next((l for l in st.config.libraries if l.name == row["name"]), None)
        cover = st.scanner.library_cover(lib, row["id"]) if lib else None
        st.db.execute("UPDATE items SET primary_image=? WHERE id=?", (cover, row["id"]))
        return Response(status_code=204)
    st.db.execute(f"UPDATE items SET {col}=NULL WHERE id=?", (row["id"],))
    return _background(st.scanner, st.scanner.scan_paths, [row["path"].split("#", 1)[0]])


@router.api_route("/users/{user_id}/images/{image_type}", methods=["GET", "HEAD"])
def user_image(user_id: str, image_type: str):
    return Response(status_code=404)
