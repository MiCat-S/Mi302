"""115 開放平台（open.115.com）通道。

詳細說明見 docs/modules.md 的「embyserver/p115_open.py」。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import threading
import time
from typing import Callable, Dict, Iterator, List, Optional, Tuple

import httpx

from .db import Database
from .usage import Usage
from .http_util import GuardedClient, header_value
from .p115_common import ListTally, P115NotFound, error_code, state_ok

log = logging.getLogger(__name__)

OPEN_BASE = "https://proapi.115.com"
AUTH_DEVICE_CODE = "https://passportapi.115.com/open/authDeviceCode"
DEVICE_CODE_TO_TOKEN = "https://passportapi.115.com/open/deviceCodeToToken"
REFRESH_TOKEN = "https://passportapi.115.com/open/refreshToken"
QRCODE_STATUS = "https://qrcodeapi.115.com/get/status/"
QRCODE_IMAGE = "https://qrcodeapi.115.com/api/1.0/web/1.0/qrcode"
OPEN_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
TOKEN_META_KEY = "p115_open_token"
REFRESH_LEAD = 300  # 過期前 5 分鐘續期

# access_token 失效，刷新後重試
AUTH_EXPIRED_CODES = {40140124, 40140125, 40140126}
# refresh_token 失效（解除授權、過期、驗證失敗…），需要重新掃碼。40140117（刷新太頻繁）、40140118、40140121（刷新失敗）
# 是暫時的，不在裡面：授權留著，之後再試
REFRESH_DEAD_CODES = {40140116, 40140119, 40140120, 40140137}
NOT_AUTHORIZED_CODE = 40140116


class P115OpenError(Exception):
    def __init__(self, message: str, code: int = 0):
        super().__init__(message)
        self.code = code


class P115OpenAuthError(P115OpenError):
    """沒授權，或 token 續期不成（包括暫時的：太頻繁、連不上）。和要做的事（例如哪個 pickcode）無關。"""


def _pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def parse_download_url(data) -> Optional[str]:
    """downurl 回傳格式不一：字串、{url: …}、{url: {url: …}}、{file_id: {url: {url: …}}}。"""
    if isinstance(data, str):
        return data if data.startswith("http") else None
    if isinstance(data, dict):
        url = data.get("url")
        if isinstance(url, str) and url.startswith("http"):
            return url
        if isinstance(url, dict) and str(url.get("url", "")).startswith("http"):
            return url["url"]
        for value in data.values():
            found = parse_download_url(value)
            if found:
                return found
    return None


def _token(app_id: str, data: dict, old_refresh: str = "") -> dict:
    """授權、續期的回應整理成存起來的 token；續期時沒給新的 refresh_token 就沿用舊的。"""
    return {
        "app_id": app_id,
        "access_token": data["access_token"],
        "refresh_token": data.get("refresh_token") or old_refresh,
        "expires_at": int(time.time()) + int(data.get("expires_in") or 7200),
    }


def _page(body: dict) -> Tuple[List[dict], object]:
    """列檔案的一頁：(項目, 總數)。部分回應把清單包在 data.list。"""
    items, count = body.get("data"), body.get("count")
    if isinstance(items, dict):
        count = items.get("count", count)
        items = items.get("list")
    return items or [], count


class P115OpenClient:
    def __init__(self, db: Database, app_id: str = "", timeout: float = 15.0, transport=None, usage: Usage | None = None):
        self.db = db
        self.on_alert: Optional[Callable[[str], None]] = None
        self.default_app_id = app_id
        self.usage = usage or Usage(db)
        self._client = GuardedClient(P115OpenError, timeout=timeout, transport=transport,
                                     event_hooks={"request": [self.usage.request]})
        self._sessions: Dict[str, tuple[str, str]] = {}  # uid -> (app_id, verifier)
        self._refresh_lock = threading.Lock()
        self._token_lock = threading.Lock()  # 比對、寫入存著的 token：續期途中可能重新掃碼或取消授權

    def set_timeout(self, seconds: float) -> None:
        self._client.timeout = seconds  # 之後的請求就用新的逾時

    def close(self) -> None:
        self._client.close()

    # ---------------- token ----------------

    def _load(self) -> Optional[dict]:
        raw = self.db.get_meta(TOKEN_META_KEY)
        return json.loads(raw) if raw else None

    def _save(self, token: Optional[dict]) -> None:
        self.db.set_meta(TOKEN_META_KEY, json.dumps(token) if token else "")

    @property
    def authorized(self) -> bool:
        token = self._load()
        return bool(token and token.get("refresh_token"))

    def status(self) -> dict:
        token = self._load() or {}
        return {
            "authorized": self.authorized,
            "app_id": token.get("app_id") or self.default_app_id,
            "expires_at": token.get("expires_at"),
        }

    def logout(self) -> None:
        with self._token_lock:
            self._save(None)

    def _store_token(self, app_id: str, data: dict) -> None:
        with self._token_lock:
            self._save(_token(app_id, data))

    def _replace_token(self, old: dict, new: Optional[dict]) -> bool:
        """續期的結果：存著的還是續期前那一份才換。等 115 回應時重新掃碼或取消授權了的，照使用者的，不蓋掉。"""
        with self._token_lock:
            if (self._load() or {}).get("refresh_token") != old["refresh_token"]:
                return False
            self._save(new)
            return True

    def access_token(self, rejected: str = "") -> str:
        """現在能用的 access_token，快過期就先續期。

        rejected 是剛被 115 退回的那個：存著的還是它才續期；等鎖的時候別的執行緒已經換過新的，就直接用新的
        （refresh_token 用一次就作廢，兩個執行緒各續一次，後面那次會失敗）。
        """

        def usable(token: dict) -> bool:
            return (bool(token.get("access_token")) and token["access_token"] != rejected
                    and (token.get("expires_at") or 0) - REFRESH_LEAD > time.time())

        def current() -> dict:
            token = self._load()
            if not token or not token.get("refresh_token"):
                raise P115OpenAuthError("尚未授權 115 開放平台", NOT_AUTHORIZED_CODE)
            return token

        token = current()
        if usable(token):
            return token["access_token"]
        with self._refresh_lock:
            latest = current()
            if usable(latest):
                return latest["access_token"]
            try:
                data = self._post_form(REFRESH_TOKEN, {"refresh_token": latest["refresh_token"]})
            except P115OpenError as exc:
                if exc.code in REFRESH_DEAD_CODES:
                    if self._replace_token(latest, None) and self.on_alert:
                        self.on_alert("115 開放平台授權失效，請重新掃碼授權。")
                    raise P115OpenAuthError("開放平台授權已失效，請重新掃碼", exc.code) from exc
                raise P115OpenAuthError(f"開放平台 token 續期失敗：{exc}", exc.code) from exc
            if not data.get("access_token"):
                raise P115OpenAuthError("開放平台 token 續期失敗：回應沒有 access_token")
            renewed = _token(latest.get("app_id", ""), data, latest["refresh_token"])
            if not self._replace_token(latest, renewed):
                return current()["access_token"]  # 剛重新掃碼的用新的；取消授權了丟「尚未授權」
            log.info("115 開放平台 token 已續期")
            return renewed["access_token"]

    # ---------------- HTTP ----------------

    def _envelope(self, resp: httpx.Response):
        if resp.status_code == 401:
            raise P115OpenError("HTTP 401 未授權", 40140124)
        try:
            body = resp.json()
        except ValueError as exc:
            raise P115OpenError(f"115 開放平台回應不是 JSON：HTTP {resp.status_code}") from exc
        if not state_ok(body.get("state")):
            raise P115OpenError(body.get("message") or body.get("error") or "未知錯誤", error_code(body))
        return body

    def _post_form(self, url: str, form: dict) -> dict:
        resp = self._client.post(url, data=form, headers={"User-Agent": OPEN_UA})
        return self._envelope(resp).get("data") or {}

    def _call(self, method: str, path: str, params=None, form=None, user_agent: str = "") -> dict:
        """呼叫開放平台 API。access_token 被退回時換一個、再送一次；第二次還失敗就丟出去。"""

        def send(token: str) -> dict:
            resp = self._client.request(
                method,
                OPEN_BASE + path,
                params=params,
                data=form,
                headers={"Authorization": f"Bearer {token}", "User-Agent": header_value(user_agent or OPEN_UA)},
            )
            return self._envelope(resp)

        token = self.access_token()
        try:
            return send(token)
        except P115OpenError as exc:
            if exc.code not in AUTH_EXPIRED_CODES:
                raise
        return send(self.access_token(rejected=token))

    # ---------------- 掃碼授權 ----------------

    def qrcode_start(self, app_id: str = "") -> dict:
        app_id = (app_id or self.default_app_id or (self._load() or {}).get("app_id") or "").strip()
        if not app_id:
            raise P115OpenError("請先填寫 115 開放平台的 AppID")
        verifier, challenge = _pkce_pair()
        data = self._post_form(
            AUTH_DEVICE_CODE,
            {"client_id": app_id, "code_challenge": challenge, "code_challenge_method": "sha256"},
        )
        uid = data.get("uid")
        if not uid:
            raise P115OpenError("取得授權二維碼失敗，AppID 可能無效")
        self._sessions[str(uid)] = (app_id, verifier)
        return {
            "uid": str(uid),
            "time": str(data.get("time", "")),
            "sign": str(data.get("sign", "")),
            "qrcode_image": f"{QRCODE_IMAGE}?uid={uid}",
        }

    def qrcode_status(self, uid: str, time_: str, sign: str) -> dict:
        resp = self._client.get(
            QRCODE_STATUS, params={"uid": uid, "time": time_, "sign": sign}, headers={"User-Agent": OPEN_UA}
        )
        try:
            body = resp.json()
        except ValueError:
            return {"status": "waiting"}
        code = (body.get("data") or {}).get("status")
        if code in (None, 0):
            if body.get("message") == "key invalid":
                return {"status": "expired"}  # 二維碼過期；不回報的話網頁會一直「等待掃描」
            return {"status": "waiting"}
        if code == 1:
            return {"status": "scanned"}
        if code == 2:
            session = self._sessions.pop(uid, None)
            if not session:
                raise P115OpenError("授權會話已失效，請重新產生二維碼")
            app_id, verifier = session
            data = self._post_form(DEVICE_CODE_TO_TOKEN, {"uid": uid, "code_verifier": verifier})
            if not data.get("access_token"):
                raise P115OpenError("換取 token 失敗：回應沒有 access_token")
            self._store_token(app_id, data)
            log.info("115 開放平台授權成功")
            return {"status": "success"}
        self._sessions.pop(uid, None)
        return {"status": "canceled" if code == -2 else "expired"}

    # ---------------- 檔案 ----------------

    def download_url(self, pickcode: str, user_agent: str = "") -> str:
        body = self._call("POST", "/open/ufile/downurl", form={"pick_code": pickcode}, user_agent=user_agent)
        url = parse_download_url(body.get("data"))
        if not url:
            raise P115OpenError(f"開放平台沒有回傳下載網址：{pickcode}")
        return url

    def dir_id(self, path: str) -> int:
        path = "/" + path.strip("/")
        if path == "/":
            return 0
        body = self._call("GET", "/open/folder/get_info", params={"path": path})
        data = body.get("data") or {}
        cid = int(data.get("file_id") or data.get("fid") or 0)
        if not cid:
            raise P115OpenError(f"115 上找不到目錄：{path}")
        return cid

    def user_info(self) -> dict:
        return self._call("GET", "/open/user/info").get("data") or {}

    def dir_ancestors(self, cid: int) -> List[Tuple[int, str]]:
        from .p115 import ancestor_chain

        body = self._call("GET", "/open/ufile/files", params={"cid": cid, "limit": 1, "show_dir": 1, "cur": 1})
        return ancestor_chain(body.get("path"), cid)

    def iter_changed_files(self, cid: int, since: float) -> Iterator[dict]:
        tally = ListTally()
        while True:
            body = self._call(
                "GET", "/open/ufile/files",
                params={
                    "cid": cid, "cur": 0, "show_dir": 0, "o": "user_utime", "asc": 0,
                    "custom_order": 2, "limit": 1000, "offset": tally.offset,
                },
            )
            items, count = _page(body)
            more = tally.page((info.get("fid") or info.get("file_id") for info in items), count)
            newer = 0
            for info in items:
                if str(info.get("fc", info.get("file_category", "1"))) == "0":
                    continue
                mtime = int(float(info.get("upt") or info.get("uet") or info.get("te") or 0))
                if mtime < since:
                    continue
                newer += 1
                yield {
                    "name": info.get("fn") or info.get("file_name") or "",
                    "id": int(info.get("fid") or info.get("file_id") or 0),
                    "parent_id": int(info.get("pid") or info.get("parent_id") or info.get("cid") or 0),
                    "pickcode": info.get("pc") or info.get("pick_code") or "",
                    "size": int(info.get("fs") or info.get("size") or 0),
                    "mtime": mtime,
                    "sha1": str(info.get("sha1") or info.get("sha") or "").upper(),
                }
            if not more or since > 0 and not newer:
                break
        if since <= 0:
            tally.check(cid)

    def recycle_bin(self, offset: int, limit: int) -> dict:
        """回收站的一頁（原始回應，p115.parse_recycle_bin 解析）。"""
        return self._call("GET", "/open/rb/list", params={"limit": limit, "offset": offset})

    def recycle_bin_clean(self) -> None:
        """清空回收站（不帶 tid 就是全部）；開放平台不用安全密鑰。"""
        self._call("POST", "/open/rb/del", form={})

    def list_dir(self, cid: int) -> List[dict]:
        out: List[dict] = []
        tally = ListTally()
        while True:
            body = self._call(
                "GET", "/open/ufile/files",
                params={"cid": cid, "limit": 1000, "offset": tally.offset, "show_dir": 1, "cur": 1},
            )
            items, count = _page(body)
            # cid 失效時 115 會靜默回傳根目錄
            path = body.get("path") or []
            if cid != 0 and path and str(path[-1].get("cid", cid)) != str(cid):
                raise P115NotFound(f"115 目錄不存在：{cid}")
            for info in items:
                is_dir = str(info.get("fc", info.get("file_category", "1"))) == "0"
                out.append(
                    {
                        "name": info.get("fn") or info.get("file_name") or "",
                        "is_dir": is_dir,
                        "id": int(info.get("fid") or info.get("file_id") or 0),
                        "pickcode": info.get("pc") or info.get("pick_code") or info.get("pickcode") or "",
                        "size": int(info.get("fs") or info.get("s") or info.get("size") or 0),
                        "mtime": int(info.get("upt") or info.get("te") or 0),
                    }
                )
            if not tally.page((info.get("fid") or info.get("file_id") for info in items), count):
                break
        tally.check(cid, out)
        return out
