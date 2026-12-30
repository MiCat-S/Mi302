"""PlaybackInfo、串流（strm 302）與播放進度回報。"""

from __future__ import annotations

import json
import logging
import mimetypes
import subprocess
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from .. import logs, play_errors, subtitles, tracks, usage, versions
from ..auth import AuthContext, now_iso, require_user
from ..dto import media_files, media_source_id, media_sources, source_item
from ..mediainfo import MediaInfoStore
from ..p115 import P115Error, extract_pickcode
from .common import as_user, q, q_int, set_user_data, state

log = logging.getLogger(__name__)
router = APIRouter()

WATCHED_RATIO = 0.9  # 停下來時播到片長的九成以上，算看完了

# 這些路徑名稱不是影片本體，不能被當成串流處理
NON_MEDIA_NAMES = {
    "additionalparts", "subtitles", "similar", "thememedia", "themevideos",
    "themesongs", "specialfeatures", "linkeditems", "playbackinfo",
}


def _index(value, minimum: int):
    if isinstance(value, str):
        try:
            value = int(value)
        except ValueError:
            return None
    return value if type(value) is int and value >= minimum else None


def _selection(request: Request, body: dict):
    return (
        q(request, "MediaSourceId") or body.get("mediasourceid"),
        _index(q(request, "AudioStreamIndex", body.get("audiostreamindex")), 0),
        _index(q(request, "SubtitleStreamIndex", body.get("subtitlestreamindex")), -1),
    )


async def _playback_selection(request: Request):
    body = await _json_body(request) if request.method == "POST" else {}
    return _selection(request, {k.lower(): v for k, v in body.items()})


@router.api_route("/items/{item_id}/playbackinfo", methods=["GET", "POST"])
def playback_info(item_id: str, request: Request, ctx: AuthContext = Depends(require_user), selection=Depends(_playback_selection)):
    st = state(request)
    source_id, audio, sub = selection
    row = st.db.get_item(item_id)
    if not row or row["type"] not in ("Movie", "Episode"):
        raise HTTPException(status_code=404, detail="Item not found")
    files = media_files(st.db, [row])[row["id"]]
    if st.config.intro_online.enabled:
        st.intro.marks_for(row, files=files, demand=True)
    if source_id:
        selected = [f for f in files if media_source_id(f.item) == source_id]
        if not selected:
            log.debug("PlaybackInfo 的 MediaSourceId 已過期，使用預設版本：%s", source_id)
        else:
            files = selected
    for f in files:
        if not f.info and f.item["is_strm"]:
            st.prober.enqueue(f.item["path"])
    base = str(request.base_url)
    sources = media_sources(row, files, lambda r: st.redirector.display_target(r, base), ctx.token, external=True)
    if (audio is not None or sub is not None) and (not source_id or source_id == sources[0]["Id"]):
        tracks.remember(st.db, ctx.user_id, row, sources[0]["MediaStreams"], audio, sub)
    pref = tracks.preference(st.db, ctx.user_id, row)
    for source in sources:
        tracks.apply_preferences(source, pref, st.config.server.preferred_zh_subtitle)
    return {
        "MediaSources": sources,
        "PlaySessionId": f"{item_id}-{ctx.user_id[:8]}",
    }


@usage.module("playback")
def _stream(item_id: str, name: str, request: Request):
    if name.split(".", 1)[0] in NON_MEDIA_NAMES:
        raise HTTPException(status_code=404, detail="Not found")
    st = state(request)
    ctx = require_user(request) if st.config.redirect.require_auth else st.auth.resolve(request)
    row = st.db.get_item(item_id)
    if not row or row["type"] not in ("Movie", "Episode"):
        raise HTTPException(status_code=404, detail="Item not found")

    response = _stream_response(st, row, request)
    st.usage.mark_playback(f"{ctx.user_id}:{versions.owner(row)}")
    return response


def _stream_response(st, row, request: Request):
    source_id = q(request, "MediaSourceId")
    if source_id:
        selected = source_item(st.db, row, source_id)
        if selected:
            row = selected
        else:
            log.debug("串流的 MediaSourceId 已過期，使用預設版本：%s", source_id)
            source_id = None
    if not source_id and not row["version_of"]:
        row = media_files(st.db, [row])[row["id"]][0].item
    if row["is_strm"]:
        headers = {k.lower(): v for k, v in request.headers.items()}
        target = st.redirector.strm_target(row)
        pickcode = extract_pickcode(target)
        try:
            url = st.redirector.final_url(row, headers, target=target) if target else None
        except P115Error as exc:
            message = play_errors.record(st.db, exc, row, pickcode)
            log.warning("播放 %s 失敗：%s", Path(row["path"]).name, message)
            raise HTTPException(status_code=502, detail=message)
        if url:
            log.info(
                "播放 %s：302 到 %s（%s）",
                Path(row["path"]).name, urlsplit(url).netloc or url[:60], request.headers.get("user-agent", "")[:60],
            )
            log.debug("302 完整網址：%s", logs.redact(url))
            play_errors.resolved(st.db, row["id"], pickcode)
            return RedirectResponse(url=url, status_code=302)
        # strm 裡寫的是本機路徑：直接送檔
        if target and Path(target).is_file():
            play_errors.resolved(st.db, row["id"])
            return _file(target)
        message = play_errors.record(st.db, P115Error("尚未登入 115") if pickcode else None, row, pickcode)
        raise HTTPException(status_code=404, detail=message)
    return _file(row["path"])


def _file(path: str) -> FileResponse:
    media_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
    return FileResponse(path, media_type=media_type)


@router.api_route("/videos/{item_id}/{name}", methods=["GET", "HEAD"])
def video_stream(item_id: str, name: str, request: Request):
    return _stream(item_id, name, request)


@router.api_route("/items/{item_id}/download", methods=["GET", "HEAD"])
@router.api_route("/items/{item_id}/file", methods=["GET", "HEAD"])
def item_download(item_id: str, request: Request, ctx: AuthContext = Depends(require_user)):
    # 下載要登入，也可以整個關掉（server.allow_download）
    if not state(request).config.server.allow_download:
        raise HTTPException(status_code=403, detail="下載功能已關閉")
    return _stream(item_id, "stream", request)


@router.api_route("/videos/{item_id}/{source_id}/subtitles/{index}/stream.{fmt}", methods=["GET", "HEAD"])
@router.api_route("/items/{item_id}/{source_id}/subtitles/{index}/stream.{fmt}", methods=["GET", "HEAD"])
@router.api_route("/videos/{item_id}/{source_id}/subtitles/{index}/{start_ticks}/stream.{fmt}", methods=["GET", "HEAD"])
@router.api_route("/items/{item_id}/{source_id}/subtitles/{index}/{start_ticks}/stream.{fmt}", methods=["GET", "HEAD"])
def subtitle_stream(item_id: str, source_id: str, index: int, fmt: str, request: Request,
                    start_ticks: int = 0, ctx: AuthContext = Depends(require_user)):
    """路徑只接受項目、來源和軌號，再依影片所在位置找字幕。不能由請求直接指定檔案路徑。"""
    st = state(request)
    item = st.db.get_item(item_id)
    if not item or item["type"] not in ("Movie", "Episode") or fmt not in subtitles.FORMATS:
        raise HTTPException(status_code=404, detail="Subtitle not found")
    row = source_item(st.db, item, source_id)
    if not row:
        raise HTTPException(status_code=404, detail="Media source not found")
    streams = subtitles.internal(MediaInfoStore(st.db).get(row["path"]))
    path = dict(subtitles.tracks(Path(row["path"]), streams)).get(index)
    if not path:
        raise HTTPException(status_code=404, detail="Subtitle not found")
    start = start_ticks or q_int(request, "StartPositionTicks", 0)
    if start < 0:
        raise HTTPException(status_code=400, detail="StartPositionTicks 不可為負值")
    if not start and path.suffix[1:].lower() == fmt:
        return FileResponse(path, media_type=subtitles.MIME[fmt])
    try:
        data = subtitles.convert(path, fmt, start, st.config.mediainfo)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=503, detail=f"找不到 {exc.filename}，轉換字幕需要 ffmpeg") from exc
    except (ValueError, subprocess.TimeoutExpired) as exc:
        raise HTTPException(status_code=422, detail=f"字幕轉換失敗：{exc}") from exc
    return Response(data, media_type=subtitles.MIME[fmt])


# ---------------- 播放進度 ----------------


async def _json_body(request: Request) -> dict:
    raw = await request.body()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _ticks(value) -> Optional[int]:
    """播放器回報裡的片長；不是數字（字串、Infinity）就當成沒給，不能讓回報變成 500。"""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _mark_previous(conn, server, user_id, row, runtime, pos) -> None:
    season, episode = row["parent_index_number"], row["index_number"]
    if not (server.auto_mark_previous_watched and row["type"] == "Episode" and runtime and runtime > 0
            and pos >= runtime * server.auto_mark_previous_ratio and (season or 0) > 0 and (episode or 0) > 1):
        return
    conn.execute(
        "INSERT INTO user_data(user_id,item_id,played) SELECT ?,id,1 FROM items "
        "WHERE type='Episode' AND version_of IS NULL AND series_id=? AND parent_index_number=? AND index_number>0 AND index_number<? "
        "ON CONFLICT(user_id,item_id) DO UPDATE SET played=1 WHERE COALESCE(played,0)=0",
        (user_id, row["series_id"], season, episode),
    )


def _report_tracks(st, user_id, row, selected, audio, sub):
    if row["type"] != "Episode" or not row["series_id"] or (audio is None and sub is None):
        return
    if selected:
        playing = selected
        info = MediaInfoStore(st.db).get(playing["path"])
    else:
        # 和 PlaybackInfo 一樣，沒指定版本就用排在最前面的檔案。
        first = media_files(st.db, [row])[row["id"]][0]
        playing, info = first.item, first.info
    streams = subtitles.internal(info)
    if sub is not None and sub >= 1000:
        streams += subtitles.external(Path(playing["path"]), row["id"], media_source_id(playing), streams, None)
    tracks.remember(st.db, user_id, row, streams, audio, sub)


def _report(request: Request, ctx: AuthContext, body: dict, stopped: bool) -> Response:
    lb = {k.lower(): v for k, v in body.items()}
    item_id = lb.get("itemid") or q(request, "ItemId")
    if not item_id:
        return Response(status_code=204)
    st = state(request)
    row = st.db.get_item(item_id)
    if not row:
        return Response(status_code=204)
    st.usage.mark_playback(f"{ctx.user_id}:{versions.owner(row)}", active=not stopped)
    source_id, audio, sub = _selection(request, lb)
    selected = source_item(st.db, row, source_id) if source_id else None
    if not source_id or selected:
        _report_tracks(st, ctx.user_id, row, selected, audio, sub)
    pos = lb.get("positionticks")
    if pos is None:
        pos = q_int(request, "PositionTicks")
    try:
        pos = int(pos)
    except (TypeError, ValueError, OverflowError):
        # 沒帶位置（舊版 API 的開始播放一定不帶）：不知道播到哪，只記最後播放時間，不能把續播點清成 0，
        # 也不拿去學片頭（會把「從 0 跳到續播點」當成跳過片頭）
        fields = {"last_played": now_iso()}
        if not stopped:
            fields["hide_from_resume"] = 0
        set_user_data(request, ctx, item_id, **fields)
        return Response(status_code=204)
    playing = selected if source_id else row
    runtime = (playing["runtime_ticks"] if playing else None) or _ticks(lb.get("runtimeticks"))
    st.intro.report(ctx.user_id, playing or row, pos, stopped, runtime)  # 從播放行為學片頭片尾
    finished = bool(stopped and runtime and pos >= runtime * WATCHED_RATIO)
    with st.db.transaction() as conn:
        conn.execute(
            "INSERT INTO user_data(user_id,item_id,last_played,position_ticks,played,play_count) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(user_id,item_id) DO UPDATE SET last_played=excluded.last_played, "
            "position_ticks=excluded.position_ticks, hide_from_resume=0, played=MAX(played,excluded.played), "
            "play_count=play_count+excluded.play_count",
            (ctx.user_id, versions.owner(row), now_iso(), 0 if finished else pos, int(finished), int(finished)),
        )
        if stopped:
            _mark_previous(conn, st.config.server, ctx.user_id, row, runtime, pos)
    return Response(status_code=204)


@router.post("/sessions/playing")
async def playing_start(request: Request, ctx: AuthContext = Depends(require_user)):
    body = await _json_body(request)
    return await run_in_threadpool(_report, request, ctx, body, stopped=False)


@router.post("/sessions/playing/progress")
async def playing_progress(request: Request, ctx: AuthContext = Depends(require_user)):
    body = await _json_body(request)
    return await run_in_threadpool(_report, request, ctx, body, stopped=False)


@router.post("/sessions/playing/stopped")
async def playing_stopped(request: Request, ctx: AuthContext = Depends(require_user)):
    body = await _json_body(request)
    return await run_in_threadpool(_report, request, ctx, body, stopped=True)


# ---------------- 片頭片尾（Jellyfin Intro Skipper 外掛、Jellyfin 10.10 媒體片段的格式） ----------------


def _episode(request: Request, item_id: str):
    row = state(request).db.get_item(item_id)
    if not row or row["type"] != "Episode":
        raise HTTPException(status_code=404, detail="Episode not found")
    return row


@router.get("/episode/{item_id}/introtimestamps")
@router.get("/episode/{item_id}/introtimestamps/v1")
def intro_timestamps(item_id: str, request: Request, ctx: AuthContext = Depends(require_user)):
    row = _episode(request, item_id)
    intro = state(request).intro.skipper_for(row)["Introduction"]
    if not intro["Valid"]:
        raise HTTPException(status_code=404, detail="No intro")  # 外掛沒有片頭時也是 404
    return intro


@router.get("/episode/{item_id}/timestamps")
def episode_timestamps(item_id: str, request: Request, ctx: AuthContext = Depends(require_user)):
    return state(request).intro.skipper_for(_episode(request, item_id))


@router.get("/mediasegments/{item_id}")
def media_segments(item_id: str, request: Request, ctx: AuthContext = Depends(require_user)):
    row = state(request).db.get_item(item_id)
    items = state(request).intro.segments_for(row) if row else []
    return {"Items": items, "TotalRecordCount": len(items), "StartIndex": 0}


@router.post("/sessions/playing/ping")
def playing_ping(request: Request, body: dict = Depends(_json_body)):
    st = state(request)
    lb = {k.lower(): v for k, v in body.items()}
    session = q(request, "PlaySessionId") or lb.get("playsessionid") or ""
    item_id = q(request, "ItemId") or lb.get("itemid") or str(session).partition("-")[0]
    if item_id:
        ctx = st.auth.resolve(request)
        row = st.db.get_item(item_id)
        if row:
            st.usage.mark_playback(f"{ctx.user_id}:{versions.owner(row)}")
    return Response(status_code=204)


# 舊版 API：/Users/{uid}/PlayingItems/{id}
@router.post("/users/{user_id}/playingitems/{item_id}")
def legacy_start(user_id: str, item_id: str, request: Request, ctx: AuthContext = Depends(require_user)):
    return _report(request, as_user(request, ctx, user_id), {"ItemId": item_id}, stopped=False)


@router.post("/users/{user_id}/playingitems/{item_id}/progress")
def legacy_progress(user_id: str, item_id: str, request: Request, ctx: AuthContext = Depends(require_user)):
    return _report(request, as_user(request, ctx, user_id), {"ItemId": item_id}, stopped=False)


@router.delete("/users/{user_id}/playingitems/{item_id}")
@router.post("/users/{user_id}/playingitems/{item_id}/delete")
def legacy_stop(user_id: str, item_id: str, request: Request, ctx: AuthContext = Depends(require_user)):
    return _report(request, as_user(request, ctx, user_id), {"ItemId": item_id}, stopped=True)
