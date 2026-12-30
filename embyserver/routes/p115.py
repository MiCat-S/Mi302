"""115 掃碼登入與 strm 同步的管理 API，以及 pickcode 302 端點。"""

from __future__ import annotations

import json
import os
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from starlette.concurrency import run_in_threadpool

import httpx

from ..auth import AuthContext, require_admin
from .. import play_errors, settings
from ..p115 import PICKCODE_RE, P115Error
from ..p115_open import P115OpenError
from ..settings import SettingsError
from ..strm_sync import FULL, INCREMENTAL
from .common import q, q_int, state
from .web.common import json_body, require_sync_tasks

router = APIRouter()


@router.get("/p115/status")
def p115_status(request: Request, ctx: AuthContext = Depends(require_admin)):
    st = state(request)
    svc = st.p115
    # 管理員從哪個網址開這個頁面，播放器通常也連得到，拿來當 strm 裡的伺服器位址
    st.strm_sync.remember_base_url(str(request.base_url))
    account = svc.account_info(refresh=q(request, "refresh") in ("1", "true"))
    cookie = account.get("cookie") or {}
    return {
        **account,
        "cookie": bool(svc.cookies),
        "cookie_info": account.get("cookie"),
        # 舊欄位：cookie 有效時的帳號
        "user": {"user_id": cookie.get("user_id"), "user_name": cookie.get("user_name")} if cookie.get("valid") else None,
        "open": {**svc.open.status(), **(account.get("open") or {})},
        # 115 限流或登入失效時背景同步暫停；網頁顯示原因和恢復時間
        "breaker": svc.breaker.status(),
    }


@router.post("/p115/open/qrcode")
async def p115_open_qrcode(request: Request, ctx: AuthContext = Depends(require_admin)):
    try:
        body = json.loads(await request.body() or b"{}")
    except ValueError:
        body = {}
    try:
        # 會連 115，不能在事件迴圈裡等
        return await run_in_threadpool(state(request).p115.open.qrcode_start, str(body.get("app_id") or ""))
    except (P115OpenError, httpx.HTTPError) as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@router.get("/p115/open/qrcode/status")
def p115_open_qrcode_status(request: Request, ctx: AuthContext = Depends(require_admin)):
    uid, time_, sign = q(request, "uid"), q(request, "time"), q(request, "sign")
    if not uid:
        raise HTTPException(status_code=400, detail="缺少 uid")
    try:
        return state(request).p115.open.qrcode_status(uid, time_ or "", sign or "")
    except (P115OpenError, httpx.HTTPError) as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@router.post("/p115/open/logout")
def p115_open_logout(request: Request, ctx: AuthContext = Depends(require_admin)):
    state(request).p115.open.logout()
    return Response(status_code=204)


@router.post("/p115/qrcode")
def p115_qrcode(request: Request, ctx: AuthContext = Depends(require_admin)):
    try:
        return state(request).p115.qrcode_token()
    except P115Error as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@router.get("/p115/qrcode/status")
def p115_qrcode_status(request: Request, ctx: AuthContext = Depends(require_admin)):
    uid, time_, sign = q(request, "uid"), q(request, "time"), q(request, "sign")
    if not (uid and time_ and sign):
        raise HTTPException(status_code=400, detail="缺少 uid、time 或 sign")
    try:
        return state(request).p115.qrcode_status(uid, time_, sign)
    except P115Error as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@router.post("/p115/cookies")
async def p115_set_cookies(request: Request, ctx: AuthContext = Depends(require_admin)):
    try:
        body = json.loads(await request.body() or b"{}")
    except ValueError:
        body = {}
    cookies = (body.get("cookies") or "").strip() if isinstance(body, dict) else ""
    if not cookies:
        raise HTTPException(status_code=400, detail="cookies 不可為空")
    svc = state(request).p115

    def apply():
        svc.set_cookies(cookies)
        return svc.user_info()  # 會連 115

    try:
        return {"logged_in": True, "user": await run_in_threadpool(apply)}
    except P115Error as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/p115/logout")
def p115_logout(request: Request, ctx: AuthContext = Depends(require_admin)):
    state(request).p115.logout()
    return Response(status_code=204)


def _tasks_view(st) -> list:
    # 只整理路徑字串，不碰檔案系統：媒體庫常在網路磁碟上，resolve() 會讓每次輪詢都等它
    def norm(p: str) -> Path:
        return Path(os.path.normpath(os.path.expanduser(str(p))))

    libs = [norm(p) for lib in st.config.libraries for p in lib.paths]

    def in_library(local: str) -> bool:
        path = norm(local)
        return any(path == lib or lib in path.parents or path in lib.parents for lib in libs)

    return [
        {"remote": t.remote, "local": t.local, "in_library": in_library(t.local), "state": state_}
        for t, state_ in zip(st.strm_sync.tasks, st.strm_sync.task_states())
    ]


@router.post("/p115/strm/notify")
def p115_strm_notify(request: Request, ctx: AuthContext = Depends(require_admin), body: dict = Depends(json_body)):
    st = state(request)
    require_sync_tasks(st)
    mode = body.get("mode", "auto")
    paths = body.get("paths", [])
    if mode not in ("auto", INCREMENTAL) or not isinstance(paths, list):
        raise HTTPException(status_code=400, detail="mode 請填 auto 或 incremental，paths 請填路徑清單")
    if "path" in body:
        paths.append(body["path"])
    if not all(isinstance(path, str) for path in paths):
        raise HTTPException(status_code=400, detail="路徑必須是字串")
    return st.strm_sync.notify_paths(paths, mode)


@router.get("/p115/strm/held/{held_id}/folders")
def p115_held_folders(held_id: str, request: Request, ctx: AuthContext = Depends(require_admin)):
    offset = max(0, q_int(request, "offset", 0))
    limit = min(200, max(1, q_int(request, "limit", 50)))
    page = state(request).strm_sync.held_folders(held_id, q(request, "q", ""), offset, limit)
    if page is None:
        raise HTTPException(status_code=404, detail="找不到這份待確認刪除清單")
    return page


@router.post("/p115/strm/sync")
def p115_strm_sync(request: Request, ctx: AuthContext = Depends(require_admin)):
    st = state(request)
    require_sync_tasks(st)
    st.strm_sync.remember_base_url(str(request.base_url))
    mode = INCREMENTAL if (q(request, "mode") or "").lower().startswith("inc") else FULL
    started = st.strm_sync.run_in_background(mode)
    return {"started": started, "result": st.strm_sync.result.as_dict()}


@router.post("/p115/strm/stop")
def p115_strm_stop(request: Request, ctx: AuthContext = Depends(require_admin)):
    """停止這一次同步：在兩個檔案之間停下，進度不存、不刪 strm，下次同步再補；定時同步照舊。"""
    st = state(request)
    return {"stopped": st.strm_sync.cancel(), "result": st.strm_sync.result.as_dict()}


@router.get("/p115/strm/status")
def p115_strm_status(request: Request, ctx: AuthContext = Depends(require_admin)):
    st = state(request)
    try:
        settings.refresh(st)  # 手動改過設定檔的同步任務也要看得到
    except SettingsError:
        pass  # 設定頁會顯示錯誤
    return {
        "tasks": _tasks_view(st),
        "libraries": [{"name": lib.name, "type": lib.type, "paths": lib.paths} for lib in st.config.libraries],
        "base_url": st.strm_sync.base_url,
        "result": st.strm_sync.result.as_dict(),
        "held": st.strm_sync.held_status(),  # 115 上找不到了、但一次太多先沒刪的 strm，等使用者確認
        "rewrite": st.strm_sync.rewrite_result.as_dict(),
    }


@router.post("/p115/strm/held/confirm")
async def p115_strm_held_confirm(request: Request, ctx: AuthContext = Depends(require_admin)):
    """使用者看過清單、確認要刪：{id: status 的 held 裡那一筆的 id}。先全量同步那個任務，115 上還是找不到的才刪。"""
    st = state(request)
    body = await json_body(request)
    if not st.p115.logged_in:
        raise HTTPException(status_code=400, detail="尚未登入 115")
    if not st.config.p115.strm.delete_stale:
        raise HTTPException(status_code=409, detail="「跟著刪」已經關掉了，不會刪")
    try:
        started = await run_in_threadpool(st.strm_sync.confirm_held, str(body.get("id") or ""))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    if not started:
        raise HTTPException(status_code=409, detail="115 正在同步，等它做完再確認")
    return {"started": True, "result": st.strm_sync.result.as_dict()}


@router.post("/p115/strm/rewrite")
def p115_strm_rewrite(request: Request, ctx: AuthContext = Depends(require_admin)):
    """把現有的 strm 改成目前的伺服器網址（只改本機檔案，不連 115），在背景做。"""
    st = state(request)
    return {"started": st.strm_sync.rewrite_in_background(), "rewrite": st.strm_sync.rewrite_result.as_dict()}


@router.post("/p115/strm/rewrite/stop")
def p115_strm_rewrite_stop(request: Request, ctx: AuthContext = Depends(require_admin)):
    """停止改寫 strm：在兩個檔案之間停下，改好的留著；再改一次會接著改剩下的。"""
    st = state(request)
    return {"stopped": st.strm_sync.cancel_rewrite(), "rewrite": st.strm_sync.rewrite_result.as_dict()}


@router.put("/p115/strm/tasks")
async def p115_strm_tasks(request: Request, ctx: AuthContext = Depends(require_admin)):
    try:
        body = json.loads(await request.body() or b"[]")
    except ValueError:
        raise HTTPException(status_code=400, detail="格式錯誤")
    if not isinstance(body, list):
        # 送錯格式就當成「沒有任務」會把全部任務和對照表刪掉
        raise HTTPException(status_code=400, detail="要送任務清單（JSON 陣列）")
    st = state(request)

    def apply():
        settings.save(st.db, st.config, {"p115": {"strm": {"tasks": body}}})
        st.strm_sync.prune_index()
        return _tasks_view(st)

    try:
        return {"tasks": await run_in_threadpool(apply)}  # 寫設定檔、動資料庫，不佔事件迴圈
    except SettingsError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


def _redirect(request: Request, pickcode: str) -> Response:
    """不用登入就能打（strm 裡的網址，播放器不帶 token）。每個沒快取的 pickcode 都要向 115 問一次，
    所以取不到的次數有上限：亂打 pickcode 的來源先回 429，不讓它把 115 帳號打到限流（背景同步會停 45 分鐘）。"""
    if not PICKCODE_RE.match(pickcode):
        raise HTTPException(status_code=400, detail=f"Bad pickcode: {pickcode}")
    st = state(request)
    ua = request.headers.get("user-agent", "")
    url = st.p115.cached_download_url(pickcode, ua)  # 剛取過的直接給，不算次數
    if not url:
        source = request.client.host if request.client else ""
        wait = st.link_guard.retry_after(source)
        if wait > 0:
            raise HTTPException(status_code=429, detail="取不到直鏈的請求太多，等一下再試",
                                headers={"Retry-After": str(int(wait) + 1)})
        try:
            url = st.p115.download_url(pickcode, ua)
        except P115Error as exc:
            st.link_guard.failed(source)
            message = play_errors.record(st.db, exc, pickcode=pickcode)
            raise HTTPException(status_code=502, detail=message)
    play_errors.resolved(st.db, pickcode=pickcode)
    return RedirectResponse(url=url, status_code=302)


# 本伺服器產生的 strm：/d/{pickcode}.mkv（可再帶 ?/原檔名 或 /原檔名，會被忽略）
@router.api_route("/d/{code}", methods=["GET", "HEAD"])
@router.api_route("/d/{code}/{name:path}", methods=["GET", "HEAD"])
def p115_short_link(code: str, request: Request):
    return _redirect(request, code.split(".", 1)[0])


# 相容其他工具產生的 strm（例如 P115StrmHelper），換個主機即可沿用
@router.api_route("/p115/redirect", methods=["GET", "HEAD"])
@router.api_route("/api/v1/plugin/p115strmhelper/redirect_url", methods=["GET", "HEAD"])
def p115_redirect(request: Request):
    return _redirect(request, q(request, "pickcode") or q(request, "pick_code") or "")
