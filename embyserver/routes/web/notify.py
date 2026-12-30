"""Telegram 通知狀態與儲存前測試。"""

from fastapi import APIRouter, Depends, Request

from ...auth import AuthContext, require_admin
from ..common import state
from .common import json_body

router = APIRouter()


@router.get("/web/api/notify/status")
def notify_status(request: Request, ctx: AuthContext = Depends(require_admin)):
    return state(request).notify.status()


@router.post("/web/api/notify/test")
def notify_test(request: Request, ctx: AuthContext = Depends(require_admin), body: dict = Depends(json_body)):
    return state(request).notify.test(body)
