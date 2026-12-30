"""管理網頁的播放失敗清單。"""

from fastapi import APIRouter, Depends, HTTPException, Request

from ... import play_errors
from ...auth import AuthContext, require_admin
from ..common import q, q_bool, q_int, state
from .common import json_body

router = APIRouter(prefix="/web/api/play-errors")


@router.get("")
def failures(request: Request, ctx: AuthContext = Depends(require_admin)):
    group, reason = q(request, "group", "flat"), q(request, "reason", "")
    if group not in ("flat", "series") or reason and reason not in play_errors.REASONS:
        raise HTTPException(status_code=400, detail="不支援的分組或失敗原因")
    return play_errors.listing(state(request).db, reason, q(request, "q", ""), q_bool(request, "show_ignored"),
                               group == "series", max(0, q_int(request, "offset", 0)),
                               min(100, max(1, q_int(request, "limit", 30))))


@router.post("/{error_id}/ignore")
def ignore(error_id: int, request: Request, ctx: AuthContext = Depends(require_admin), body: dict = Depends(json_body)):
    ignored = body.get("ignored")
    if not isinstance(ignored, bool):
        raise HTTPException(status_code=400, detail="請指定是否忽略")
    if not state(request).db.execute("UPDATE play_errors SET ignored=? WHERE id=?", (ignored, error_id)).rowcount:
        raise HTTPException(status_code=404, detail="找不到這筆播放失敗紀錄")
    return {"ok": True, "ignored": ignored}


@router.post("/{error_id}/retry")
def retry(error_id: int, request: Request, ctx: AuthContext = Depends(require_admin)):
    st = state(request)
    error = st.db.one("SELECT * FROM play_errors WHERE id=?", (error_id,))
    if not error:
        raise HTTPException(status_code=404, detail="找不到這筆播放失敗紀錄")
    return play_errors.retry(st, error)


@router.post("/clear")
def clear(request: Request, ctx: AuthContext = Depends(require_admin), body: dict = Depends(json_body)):
    db = state(request).db
    if body.get("reason") in play_errors.REASONS:
        removed = db.execute("DELETE FROM play_errors WHERE reason_code=?", (body["reason"],)).rowcount
    elif body.get("all") is True:
        removed = db.execute("DELETE FROM play_errors").rowcount
    else:
        raise HTTPException(status_code=400, detail="請指定失敗原因或確認全部清除")
    return {"removed": removed}
