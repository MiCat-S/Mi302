"""設定體檢、115 用量與按劇選軌記憶。"""

from fastapi import APIRouter, Depends, Query, Request

from ...auth import require_admin
from ...diagnostics import diagnose
from ...usage import KEEP_DAYS
from ..common import state

router = APIRouter(prefix="/web/api", dependencies=[Depends(require_admin)])


@router.get("/115/usage")
def usage(request: Request, days: int = Query(7, ge=1, le=KEEP_DAYS)):
    st = state(request)
    history = st.usage.history(days)
    hourly = st.prober.usage()
    return {
        "yield_enabled": st.config.server.yield_to_playback,
        "yielding": st.prober.result.yielding,
        "active_playbacks": st.usage.active_playbacks(),
        "today": history[0], "days": history,
        "hourly": {k: hourly[k] for k in ("used", "limit", "slowdown", "waiting_until")},
    }


@router.post("/115/usage/clear")
def clear_usage(request: Request):
    return {"removed": state(request).usage.clear()}


@router.post("/tracks/clear")
def clear_tracks(request: Request):
    return {"removed": state(request).db.execute("DELETE FROM user_track_prefs").rowcount}


@router.get("/diagnostics")
async def quick(request: Request):
    return await diagnose(state(request))


@router.post("/diagnostics/check")
async def complete(request: Request):
    return await diagnose(state(request), online=True)
