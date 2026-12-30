"""管理網頁的媒體庫清單、整批預覽和聯動刪除。

詳細說明見 docs/modules.md 的「embyserver/routes/web/library.py」。
"""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request

from ... import player_delete, versions
from ...auth import require_admin
from ...dto import VIDEO_TYPES, media_files
from ...p115 import P115Busy, P115Error
from ...reorganize import ReorgError
from ..common import delete_targets, q, q_int, state
from .common import json_body

router = APIRouter(prefix="/web/api/library", dependencies=[Depends(require_admin)])


def _choices(sync, rows) -> dict:
    """清單只查本機。整部劇不能刪時仍能勾選其中有對照的集。"""
    unavailable = player_delete.unavailable(sync)
    valid = {} if unavailable else player_delete.file_selections(sync, rows)
    choices = {}
    for row in rows:
        reason = unavailable
        if not reason and row["id"] not in valid:
            reason = ("含有無法對應到 115 原檔的集，請展開挑選" if row["type"] in ("Series", "Season")
                      else "沒有唯一的 115 同步紀錄，只能刪除由 Mi302 同步的影片")
        choices[row["id"]] = {"id": str(row["id"]), "name": row["name"], "deletable": not reason, "reason": reason}
    return choices


def _version_choices(st, rows) -> dict:
    """電影和單集共用版本選單。整張卡片可刪的前提是每一份都能核對。"""
    groups = media_files(st.db, rows)
    files = [f.item for group in groups.values() for f in group]
    choices = _choices(st.strm_sync, [r for r in rows if r["type"] not in VIDEO_TYPES] + files)
    for item_id, group in groups.items():
        if len(group) < 2:
            continue
        options = [{**choices[f.item["id"]], "name": f.name, "file": Path(f.item["path"]).name,
                    "size": f.size} for f in group]
        entry = choices[item_id]
        entry["versions"] = options
        if not all(v["deletable"] for v in options):
            entry.update(deletable=False, reason=player_delete.unavailable(st.strm_sync)
                         or "有版本無法對應到 115 原檔，請展開挑選")
    return choices


@router.get("/items")
def library_items(request: Request):
    st = state(request)
    where = ["i.version_of IS NULL", "i.type IN ('Movie','Series')"]
    params = []
    kind = q(request, "type")
    if kind:
        where.append("i.type=?")
        params.append(kind.capitalize())
    if library := q(request, "library"):
        where.append("i.library_id=?")
        params.append(library)
    if term := q(request, "q"):
        match, values = versions.title_filter(term)
        where.append(match)
        params += values
    condition = " AND ".join(where)
    total = st.db.scalar(f"SELECT COUNT(*) FROM items i WHERE {condition}", params)
    limit = min(max(q_int(request, "limit", 50), 1), 200)
    offset = max(q_int(request, "offset", 0), 0)
    rows = st.db.query(
        "SELECT i.id, i.type, i.name, i.year, i.path, i.size, l.name AS library, "
        "(SELECT COUNT(*) FROM items e WHERE e.series_id=i.id AND e.type='Episode' AND e.version_of IS NULL) AS episodes "
        f"FROM items i JOIN items l ON l.id=i.library_id WHERE {condition} ORDER BY i.sort_name,i.id LIMIT ? OFFSET ?",
        [*params, limit, offset])
    libraries = st.db.query("SELECT id,name FROM items WHERE type='CollectionFolder' ORDER BY id")
    choices = _version_choices(st, rows)
    titles = [{**choices[r["id"]], "type": r["type"], "year": r["year"], "library": r["library"],
               "episodes": r["episodes"]} for r in rows]
    return {"total": total, "items": titles,
            "libraries": [{"id": str(r["id"]), "name": r["name"]} for r in libraries]}


@router.get("/items/{series_id}")
def series_items(series_id: str, request: Request):
    st = state(request)
    series = st.db.get_item(series_id)
    if not series or series["type"] != "Series":
        raise HTTPException(status_code=404, detail="找不到這部劇，請重新整理")
    rows = st.db.query("SELECT id,type,name,index_number,season_id,path,size FROM items WHERE series_id=? "
                       "AND version_of IS NULL AND type IN ('Season','Episode') ORDER BY index_number,id", (series["id"],))
    choices = _version_choices(st, rows)
    seasons = {}
    for row in rows:
        entry = choices[row["id"]]
        entry["index"] = row["index_number"]
        if row["type"] == "Season":
            seasons[row["id"]] = {**entry, "episodes": []}
    for row in rows:
        if row["type"] == "Episode":
            seasons[row["season_id"]]["episodes"].append(choices[row["id"]])
    return {"seasons": list(seasons.values())}


@router.post("/delete/preview")
def preview(request: Request, body: dict = Depends(json_body)):
    st = state(request)
    if reason := player_delete.unavailable(st.strm_sync):
        raise HTTPException(status_code=409, detail=reason)
    try:
        items = delete_targets(st.db, body.get("ids", []), body.get("versionIds", []))
        return st.reorganizer.preview_delete(items)
    except (ReorgError, player_delete.DeleteConflict, P115Busy) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except P115Error as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/delete")
def confirm(request: Request, body: dict = Depends(json_body)):
    st = state(request)
    try:
        st.reorganizer.start_delete(body.get("preview"))
    except ReorgError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return delete_status(request)


@router.get("/delete")
def delete_status(request: Request):
    return asdict(state(request).reorganizer.delete_job)


@router.post("/delete/stop")
def stop_delete(request: Request):
    state(request).reorganizer.stop_delete()
    return delete_status(request)
