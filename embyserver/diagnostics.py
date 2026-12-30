"""管理網頁的設定體檢。快速模式只讀本機，完整模式額外測試已設定的服務。"""

from __future__ import annotations

import asyncio
import re
import time
from importlib.util import find_spec
from urllib.parse import urlsplit

from starlette.concurrency import run_in_threadpool

from . import logs, settings
from .strm_sync import library_coverage

PROBE_TIMEOUT = 8.0
CHECKS = {
    "p115": ("115 帳號與熔斷", "#115/acct", "前往 115 帳號"),
    "sync": ("115 同步任務", "#115/sync", "查看同步任務"),
    "ffprobe": ("媒體資訊與 ffprobe", "#libraries/mi", "設定媒體資訊"),
    "moviepilot": ("MoviePilot", "#moviepilot/conn", "設定 MoviePilot"),
    "qbittorrent": ("qBittorrent", "#moviepilot/qb", "設定 qBittorrent"),
    "telegram": ("Telegram 通知", "#settings/notify", "設定通知"),
    "intro_online": ("線上片頭片尾庫", "#libraries/intro", "設定片頭片尾"),
    "proxy": ("代理與 SOCKS5 支援", "#settings/general", "查看一般設定"),
    "health": ("設定檔與播放失敗", "#libraries/playerr", "查看播放失敗"),
}


def _account(st):
    service = st.p115
    breaker = service.breaker.status()
    cookie = "失效" if breaker["login_bad"] else "已設定" if service.cookies else "未設定"
    detail = f"Cookie {cookie}，開放平台{'已授權' if service.open.authorized else '未授權'}"
    if breaker["tripped"] or breaker["login_bad"]:
        return "warn", "115 限流或登入失效", detail + "。" + breaker["message"]
    if not service.logged_in:
        return "warn", "尚未登入 115", detail
    return "ok", "已登入，未觸發熔斷", detail


def _sync(st):
    sync = st.strm_sync
    if not sync.tasks:
        return "off", "尚未設定同步任務", "可在 115 同步頁面加入任務"
    covered = library_coverage(st.config.libraries)
    outside = sum(not covered(task.local) for task in sync.tasks)
    held = sync.held_status()
    missed = sync.missed_status()
    notes = []
    if outside:
        notes.append(f"{outside} 個本機路徑不在媒體庫內")
    if held:
        notes.append(f"{len(held)} 個任務有待確認的刪除")
    if missed["items"]:
        notes.append(f"{len(missed['items'])} 個資料夾可能漏同步")
    if missed["error"]:
        notes.append("漏同步檢查失敗：" + missed["error"])
    return ("warn" if notes else "ok", f"已設定 {len(sync.tasks)} 個同步任務",
            "。".join(notes) or "本機路徑與媒體庫相符，目前沒有待處理的提醒")


def _ffprobe(st):
    cfg = st.config.mediainfo
    found = st.prober.available()
    detail = f"批次探測{'已開啟' if cfg.enabled else '已關閉'}，打開即探測{'已開啟' if cfg.on_demand else '已關閉'}"
    if not cfg.enabled and not cfg.on_demand:
        return "off", "未開啟探測", detail + ("，已找到 ffprobe" if found else "，找不到 ffprobe")
    if not found:
        return "error", "找不到可執行的 ffprobe", detail + "。請安裝 ffmpeg 或檢查路徑"
    return "ok", "已找到 ffprobe", detail


def _moviepilot(st):
    mp = st.moviepilot
    if not mp.reachable():
        return "error", "無法連線 MoviePilot", "請檢查網址與服務狀態"
    if not mp.cfg.rename_plugin:
        return "ok", "MoviePilot 有回應", "未啟用整理助手外掛"
    if not mp.rename_plugin_ready(refresh=True):
        return "warn", "MoviePilot 有回應，整理助手無法使用", "請確認登入設定，並檢查外掛是否已安裝與啟用"
    if mp.plugin_problems:
        return "warn", "整理助手自我檢查異常", "。".join(mp.plugin_problems)
    return "ok", "MoviePilot 有回應", "整理助手外掛已啟用"


def _qbittorrent(st):
    result = st.qbittorrent.test()
    if result["ok"]:
        return "ok", "qBittorrent 連線成功", result["message"]
    return "error", "qBittorrent 連線失敗", result["message"]


def _telegram(st):
    status = st.notify.status()
    if not status["enabled"]:
        return "off", "尚未開啟通知", "未傳送測試訊息"
    if not status["configured"]:
        return "error", "通知設定不完整", "請填寫 Bot Token 和 Chat ID"
    if status["last_error"]:
        return "warn", "最近一次通知失敗", status["last_error"]
    return "ok", "通知設定完整", "已填寫 Bot Token 和 Chat ID，未傳送測試訊息"


def _intro(st):
    status = st.intro.online.status()
    if not status["enabled"]:
        return "off", "未開啟線上查詢", "不會向線上片頭片尾庫查詢"
    notes = []
    if not st.config.server.intro_skip:
        notes.append("請先開啟跳過片頭片尾（server.intro_skip）")
    if status["cooldowns"]:
        notes.append("冷卻中的來源：" + "、".join(status["cooldowns"]))
    if status["last_error"]:
        notes.append(status["last_error"])
    return ("warn" if notes else "ok", "已開啟線上查詢", "。".join(notes) or "目前沒有來源在冷卻中")


def _valid_proxy(value: str, schemes) -> bool:
    try:
        url = urlsplit(value)
        return (value.lower().startswith(schemes) and bool(url.hostname) and not any(c.isspace() for c in value)
                and url.port != 0)
    except ValueError:  # IPv6 括號或埠號不合法
        return False


def _proxy(st):
    cfg = st.config
    proxies = [(f"server.{key}", getattr(cfg.server, key), schemes) for key, _, schemes, _ in settings.UPDATE_PROXIES]
    proxies.extend((f"{name}.proxy", getattr(cfg, name).proxy, settings.PROXY_SCHEMES) for name in settings.SECRET_FIELDS)
    invalid = [key for key, value, schemes in proxies if value and not _valid_proxy(value, schemes)]
    # 啟動時格式不對的更新代理已經停用，檢查記錄裡的欄位名，避免把代理帳密送出去。
    invalid += [key for key, value, _ in proxies if not value and any(key in p for p in cfg.problems)]
    installed = find_spec("socksio") is not None
    socks = "已安裝 socksio，支援 SOCKS5" if installed else "缺少 socksio，無法使用 SOCKS5"
    if invalid:
        return "error", "代理格式不正確", "、".join(invalid) + "。" + socks
    if not installed:
        using = any(value and value.lower().startswith("socks") for _, value, _ in proxies)
        return "error" if using else "warn", "不支援 SOCKS5", socks
    return "ok", "代理格式正常" if any(v for _, v, _ in proxies) else "未設定代理", socks


def _health(st):
    problems = st.config.problems
    failures = st.db.scalar("SELECT COUNT(*) FROM play_errors WHERE ignored=0")
    return ("error" if problems else "warn" if failures else "ok",
            f"{len(problems)} 個設定問題，{failures} 筆未忽略的播放失敗",
            "。".join(problems) or "設定檔檢查通過")


def _local(st):
    result = {"p115": _account(st), "sync": _sync(st), "ffprobe": _ffprobe(st), "telegram": _telegram(st),
              "intro_online": _intro(st), "proxy": _proxy(st), "health": _health(st)}
    for key in ("moviepilot", "qbittorrent"):
        service = getattr(st, key)
        if service.enabled:
            result[key] = "ok", "已設定，尚未測試連線", "執行完整體檢可測試連線"
        elif service.cfg.url:
            result[key] = "error", "登入設定不完整", "請填寫 API 令牌或帳號密碼"
        else:
            result[key] = "off", "尚未設定", "未填寫服務網址"
    return result


async def _probe(st, check):
    try:
        return await asyncio.wait_for(run_in_threadpool(check, st), PROBE_TIMEOUT)
    except asyncio.TimeoutError:
        return "error", "連線逾時", f"未能在 {PROBE_TIMEOUT:g} 秒內完成檢查"


def _item(key, status, summary, detail):
    name, href, label = CHECKS[key]
    values = dict(id=key, name=name, status=status, summary=summary, detail=detail, action_href=href, action_label=label)
    return {k: logs.redact(re.sub(r"(://)[^/\s@]+@", r"\1***@", v)) for k, v in values.items()}


async def diagnose(st, online: bool = False) -> dict:
    result = await run_in_threadpool(_local, st)
    if online:
        checks = {k: fn for k, fn in (("moviepilot", _moviepilot), ("qbittorrent", _qbittorrent)) if getattr(st, k).enabled}
        outcomes = await asyncio.gather(*(_probe(st, fn) for fn in checks.values()))
        result.update(zip(checks, outcomes))
    items = [_item(key, *result[key]) for key in CHECKS]
    summary = {status: sum(i["status"] == status for i in items) for status in ("ok", "warn", "error", "off")}
    return dict(checked_at=int(time.time()), online_probed=online, summary=summary, items=items)
