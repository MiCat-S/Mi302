"""115 網盤：掃碼登入與依 pickcode 取下載直鏈。

流程參考 DDSRem-Dev/MoviePilot-Plugins 的 p115strmhelper：
- 掃碼登入：qrcodeapi.115.com 取 token → 輪詢狀態 → 換取 cookie
- 取直鏈：proapi.115.com/android/2.0/ufile/download，請求與回應以 115 的 RSA 方案加解密。
  直鏈通常綁定取得時的 User-Agent（115 沒有文件；OpenList 等工具都這樣處理），所以用播放器自己的 UA 去取，並依 (pickcode, UA) 快取。
"""

from __future__ import annotations

import json
import logging
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from typing import Callable, Dict, Iterator, List, Optional, Tuple
from urllib.parse import parse_qs, parse_qsl, unquote, urlsplit

import httpx

from .db import Database
from .http_util import GuardedClient, header_value
from .usage import Usage
from .p115_common import (  # noqa: F401  其他模組都從這裡拿 115 的錯誤類別
    LifeEventGap, ListTally, P115Busy, P115Error, P115Incomplete, P115NotFound, P115Throttled, state_ok,
)
from .p115_open import AUTH_EXPIRED_CODES, REFRESH_DEAD_CODES, P115OpenAuthError, P115OpenClient, P115OpenError

log = logging.getLogger(__name__)

QRCODE_API = "https://qrcodeapi.115.com"
LOGIN_DEVICES_API = f"{QRCODE_API}/app/1.0/web/1.0/login_log/login_devices"
# 帶著 cookie 送：一定要 https，cookie 不能走明文（這個介面 http、https 都收）
DOWNLOAD_API = "https://proapi.115.com/android/2.0/ufile/download"
USER_INFO_API = "https://my.115.com/?ct=ajax&ac=nav"
ACCOUNT_API = "https://my.115.com/?ct=ajax&ac=get_user_aq"
WEBAPI = "https://webapi.115.com"
# webapi 需要像瀏覽器的 UA，否則容易被擋
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 115Browser/27.0"
)
# 自己下載 115 上的檔案（目錄樹、nfo、海報）時用的 UA。直鏈通常綁定取得時的 UA；115 的 CDN 對自稱 115Browser 的
# 請求會要求 cookie（回 403 no cookie value），一般瀏覽器 UA 就不會，所以先用這個，失敗再換
PLAIN_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
DOWNLOAD_UAS = (PLAIN_UA, BROWSER_UA)
COOKIE_DOMAINS = ("115.com", "115cdn.net", "115cdn.com")  # 自己下載 115 檔案時可以帶 cookie 的網域（只走 https）
EXPORT_FETCH_ATTEMPTS = 4
LIST_PAGE_SIZE = 1150
# 導出目錄樹：檔案先放在 115 根目錄，讀完就刪掉；115 同時只能跑一個導出任務
EXPORT_TARGET = "U_1_0"
EXPORT_TIMEOUT = 900
EXPORT_POLL_SECONDS = 2.0
# 115 說還有別的導出任務在跑：每 EXPORT_BUSY_POLLS 次輪詢的時間（30 秒）再送一次，最多 EXPORT_BUSY_TRIES 次
EXPORT_BUSY_POLLS = 15
EXPORT_BUSY_TRIES = 10
EXPORT_BUSY_ERRNOS = ("990005",)  # 你的账号有类似任务正在处理，请稍后再试！
EXPORT_BUSY_WORDS = ("类似任务", "正在处理", "正在导出", "已有导出")
TREE_LINE_RE = re.compile(r"^((?:\| )+)\|-(.*)$")
TREE_ROOT_RE = re.compile(r"^\|[—-]{2}(.*)$")
PICKCODE_RE = re.compile(r"^[a-zA-Z0-9]{17}$")
SHORT_LINK_RE = re.compile(r"/d/([a-zA-Z0-9]{17})(?:\.[A-Za-z0-9]{1,5})?(?:/[^/]*)?$")
COOKIE_META_KEY = "p115_cookies"
LOGIN_META_KEY = "p115_login"  # 怎麼登入的：{"method": "qrcode"/"cookie"/"config", "app": ..., "at": 時間}
ACCOUNT_CACHE_SECONDS = 60
BREAKER_META_KEY = "p115_breaker"  # 熔斷狀態存資料庫：重新啟動（更新、當掉後自動重啟）不會把冷卻期歸零
# 115 說取不到直鏈的 pickcode（不存在、已刪除），這段時間內不再問 115：/d/{pickcode} 不用登入，
# 同一個壞掉的 pickcode 被反覆打（播放器重試、有人亂打）時，每次都問 115 會把帳號打到限流
BAD_PICKCODE_SECONDS = 60
BAD_PICKCODE_MAX = 5000
OPEN_AUTH_CODES = AUTH_EXPIRED_CODES | REFRESH_DEAD_CODES  # 開放平台 token 的問題，和 pickcode 無關
LIFE_OPTION_API = "https://life.115.com/api/1.0/web/1.0/calendar/setoption"
# 生活事件類型：會改變檔案位置或內容的才處理，瀏覽、星標、標籤等略過
LIFE_UPLOAD_IMAGE, LIFE_UPLOAD, LIFE_MOVE_IMAGE, LIFE_MOVE = 1, 2, 5, 6
LIFE_RECEIVE, LIFE_NEW_FOLDER, LIFE_COPY_FOLDER, LIFE_FOLDER_RENAME = 14, 17, 18, 20
LIFE_DELETE, LIFE_COPY, LIFE_RENAME = 22, 23, 24
LIFE_TYPES = {
    LIFE_UPLOAD_IMAGE, LIFE_UPLOAD, LIFE_MOVE_IMAGE, LIFE_MOVE, LIFE_RECEIVE, LIFE_NEW_FOLDER,
    LIFE_COPY_FOLDER, LIFE_FOLDER_RENAME, LIFE_DELETE, LIFE_COPY, LIFE_RENAME,
}


# 熔斷：115 的 WAF 很敏感，被限流後還繼續打只會封更久。判定規則參考 xiao-vvv/emby-mediainfo（MIT）。
BREAKER_COOLDOWN = 45 * 60
THROTTLE_ERRNOS = {770004}
THROTTLE_WORDS = ("访问上限", "访问被阻断", "操作太频繁", "请求过于频繁", "登录异常", "Too Many Requests")
LOGIN_ERRNOS = {99, 990001}
LOGIN_WORDS = ("请重新登录", "请重新登陆", "登录失效", "登陆失效", "登录已过期", "登录超时", "登陆超时")


class Breaker:
    """115 被限流時停下背景工作 45 分鐘，期滿自動再試；cookie 登入失效要等換 cookie 才恢復。
    狀態存在資料庫（給了 db 的話），重新啟動後冷卻期照算。

    限流和登入失效分開記：限流是整個帳號的事，全部停下；登入失效只是 cookie 不能用，授權了開放平台的（has_open）
    背景工作改走它，只有非用 cookie 不可的（check_cookie：導出目錄樹、刪除…）才停。
    只擋同步、探測這類背景工作；播放時取直鏈照常，不因為背景工作被限流就讓人看不了片。
    """

    def __init__(self, cooldown: float = BREAKER_COOLDOWN, db: Optional[Database] = None,
                 has_open: Callable[[], bool] = lambda: False):
        self.on_alert: Optional[Callable[[str], None]] = None
        self.cooldown = cooldown
        self.has_open = has_open
        self.tripped_at: Optional[float] = None  # 被限流的時間
        self.recovered_at: Optional[float] = None  # 冷卻期滿的時間；之後一小時背景工作先放慢
        self.reason = ""
        self.login_bad = False
        self.login_reason = ""
        self._lock = threading.Lock()
        self._db = db
        self._load()

    def _load(self) -> None:
        """啟動時接上上次的狀態：冷卻期還沒過就繼續停著，不然一重新啟動背景工作馬上又去打 115。"""
        if self._db is None:
            return
        try:
            saved = json.loads(self._db.get_meta(BREAKER_META_KEY) or "{}")
        except ValueError:
            return
        if not isinstance(saved, dict):
            return
        self.tripped_at = saved.get("tripped_at") or None
        self.recovered_at = saved.get("recovered_at") or None
        self.reason = str(saved.get("reason") or "")
        self.login_bad = bool(saved.get("login_bad"))
        self.login_reason = str(saved.get("login_reason") or "")
        if self.login_bad and not self.login_reason:  # 舊版兩種共用一個時間和原因
            self.login_reason, self.tripped_at, self.reason = self.reason, None, ""

    def _save(self) -> None:
        """狀態變了就存（呼叫的人拿著 _lock）。存不進去只記警告：熔斷本身照常作用，只是重新啟動後記不得。"""
        if self._db is None:
            return
        try:
            self._db.set_meta(BREAKER_META_KEY, json.dumps({
                "tripped_at": self.tripped_at, "recovered_at": self.recovered_at, "reason": self.reason,
                "login_bad": self.login_bad, "login_reason": self.login_reason}, ensure_ascii=False))
        except Exception:
            log.warning("115 熔斷狀態存不進資料庫", exc_info=True)

    def trip(self, reason: str, login: bool = False) -> None:
        with self._lock:
            first = not self.login_bad if login else self.tripped_at is None
            if first:
                log.error("115 熔斷%s：%s", "（登入失效）" if login else "", reason)
            if login:
                self.login_bad, self.login_reason = True, reason[:200]
            else:
                self.tripped_at, self.reason = time.time(), reason[:200]
            self._save()
        if first and self.on_alert:
            self.on_alert("115 Cookie 登入失效，請重新掃碼登入。" if login else "115 觸發限流，背景工作已暫停。")

    def login_renewed(self) -> None:
        """換了 cookie：登入失效解除。限流是整個帳號、整個網路的事，重新登入不會好，冷卻期照算。"""
        with self._lock:
            self.login_bad, self.login_reason = False, ""
            self._save()

    @property
    def tripped(self) -> bool:
        """背景工作要不要停：被限流，或 cookie 失效又沒有開放平台可以用。"""
        return self.throttled or self.login_bad and not self.has_open()

    @property
    def throttled(self) -> bool:
        with self._lock:
            if self.tripped_at is None:
                return False
            if time.time() - self.tripped_at > self.cooldown:
                log.warning("115 熔斷冷卻期滿，恢復背景工作（先放慢）：%s", self.reason)
                # 記冷卻期滿的那一刻，不是現在：停機好幾天之後才啟動的，不必再放慢一小時
                self.recovered_at = self.tripped_at + self.cooldown
                self.tripped_at, self.reason = None, ""
                self._save()
                return False
            return True

    def slowdown(self) -> int:
        """熔斷剛恢復時背景工作放慢的倍數：30 分鐘內 4 倍、再 30 分鐘 2 倍，之後恢復正常。"""
        if not self.recovered_at:
            return 1
        since = time.time() - self.recovered_at
        return 4 if since < 1800 else 2 if since < 3600 else 1

    def check(self) -> None:
        if self.tripped:
            raise P115Throttled(self.message())

    @property
    def cookie_blocked(self) -> bool:
        """非用 cookie 不可的工作（導出目錄樹、刪除、轉存…）要不要停：cookie 失效就停，不管有沒有開放平台。"""
        return self.login_bad or self.throttled

    def check_cookie(self) -> None:
        if self.cookie_blocked:
            raise P115Throttled(self.message())

    def message(self) -> str:
        if self.login_bad and not self.throttled:
            return f"115 登入失效，請重新掃碼登入（{self.login_reason}）"
        left = max(0, int((self.tripped_at or time.time()) + self.cooldown - time.time()) // 60)
        return f"115 限流，背景同步暫停中，約 {left} 分鐘後再試（{self.reason}）"

    def status(self) -> dict:
        tripped, tripped_at = self.tripped, self.tripped_at
        return {
            "tripped": tripped, "reason": self.reason or self.login_reason, "login_bad": self.login_bad,
            "until": int(tripped_at + self.cooldown) if tripped_at else None,
            "message": self.message() if tripped or self.login_bad else "",
        }

    def inspect(self, status: Optional[int] = None, data: Optional[dict] = None) -> bool:
        """看 115 的回應是不是限流或登入失效，是就熔斷並回傳 True。"""
        if status in (405, 429):
            self.trip(f"HTTP {status}")
            return True
        if not isinstance(data, dict):
            return False
        try:
            errno = int(data.get("errno") or data.get("errNo") or data.get("code") or 0) or None
        except (TypeError, ValueError):
            errno = None
        text = str(data.get("error") or data.get("error_msg") or data.get("message") or data.get("msg") or "")
        brief = f"{errno or ''} {text}".strip() or str(data)[:120]
        if errno in LOGIN_ERRNOS or any(w in text for w in LOGIN_WORDS):
            self.trip(brief, login=True)
            return True
        if errno in THROTTLE_ERRNOS or any(w in text for w in THROTTLE_WORDS):
            self.trip(brief)
            return True
        return False


def extract_pickcode(url: str) -> Optional[str]:
    """從 strm 內容取出 pickcode。

    本伺服器產生的格式是 `/d/{pickcode}.mkv`；另外也認得其他工具產生的 strm：
    `.../d/{pickcode}`（115-station 等）、`?pickcode=xxx`（P115StrmHelper 等）、`115://xxx`。
    """
    if not url:
        return None
    m = SHORT_LINK_RE.search(url.split("?", 1)[0])
    if m:
        return m.group(1).lower()
    if url.startswith("115://"):
        code = url[len("115://"):].split("/", 1)[0].split("?", 1)[0]
        return code.lower() if PICKCODE_RE.match(code) else None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    values = parse_qs(parts.query).get("pickcode") or parse_qs(parts.query).get("pick_code")
    if values and PICKCODE_RE.match(values[0]):
        return values[0].lower()
    return None


class P115Service:
    def __init__(
        self,
        db: Database,
        initial_cookies: str = "",
        app: str = "alipaymini",
        timeout: float = 15.0,
        transport: Optional[httpx.BaseTransport] = None,
        open_app_id: str = "",
    ):
        self.db = db
        self.usage = Usage(db)
        self.open = P115OpenClient(db, open_app_id, timeout, transport=transport, usage=self.usage)
        self.breaker = Breaker(db=db, has_open=lambda: self.open.authorized)
        self.app = app
        self._client = GuardedClient(P115Error, timeout=timeout, follow_redirects=False, transport=transport,
                                     event_hooks={"request": [self.usage.request]})
        self._cache: Dict[Tuple[str, str], Tuple[str, float]] = {}
        self._cache_lock = threading.Lock()
        self._key_locks: Dict[Tuple[str, str], threading.Lock] = {}
        self._bad: Dict[str, Tuple[str, float]] = {}  # 取不到直鏈的 pickcode → (115 的說明, 記到什麼時候)
        self._account_cache: Optional[Tuple[dict, float]] = None
        self.export_poll = EXPORT_POLL_SECONDS
        self._export_lock = threading.Lock()  # 115 同時只能跑一個導出任務：同步、找空資料夾要排隊
        if initial_cookies and not self.cookies:
            try:
                self.set_cookies(initial_cookies, source="config")
            except P115Error as exc:
                log.warning("設定檔裡的 115 cookie 不能用：%s", exc)

    def set_timeout(self, seconds: float) -> None:
        """設定檔的 p115.timeout 改了：之後的請求（含開放平台）就用新的逾時，不必重新啟動。"""
        self._client.timeout = seconds
        self.open.set_timeout(seconds)

    def close(self) -> None:
        """程式結束時關掉連線池。"""
        self._client.close()
        self.open.close()

    # ---------------- cookie ----------------

    @property
    def cookies(self) -> str:
        return self.db.get_meta(COOKIE_META_KEY) or ""

    def set_cookies(self, cookies: str, source: str = "cookie") -> None:
        cookies = cookies.strip()
        if not cookies.isascii() or "\n" in cookies or "\r" in cookies:
            # HTTP 標頭只能是 ASCII；貼上時多了中文、省略號或換行，之後每個請求都會在送出前炸掉
            raise P115Error("cookie 裡有中文、省略號或換行，請從瀏覽器重新複製一次")
        self.db.set_meta(COOKIE_META_KEY, cookies)
        login = {"method": source, "at": int(time.time())} if cookies else {}
        if source == "qrcode":
            login["app"] = self.app
        self.db.set_meta(LOGIN_META_KEY, json.dumps(login))
        self._account_cache = None
        self.breaker.login_renewed()
        with self._cache_lock:
            self._cache.clear()
            self._bad.clear()  # 換了帳號，之前取不到的現在可能取得到

    def logout(self) -> None:
        self.set_cookies("")

    @property
    def login_record(self) -> dict:
        try:
            return json.loads(self.db.get_meta(LOGIN_META_KEY) or "{}")
        except ValueError:
            return {}

    @property
    def logged_in(self) -> bool:
        return bool(self.cookies) or self.open.authorized

    @property
    def cookie_usable(self) -> bool:
        """有 cookie，而且 115 沒說它失效。"""
        return bool(self.cookies) and not self.breaker.login_bad

    # ---------------- 通道分派：開放平台優先，cookie 備援 ----------------

    def _dispatch(self, action: str, open_call, cookie_call):
        if self.open.authorized:
            try:
                return open_call()
            except (P115OpenError, httpx.HTTPError) as exc:
                if not self.cookie_usable:
                    raise P115Error(f"開放平台{action}失敗：{exc}") from exc
                log.warning("開放平台%s失敗，改用 cookie：%s", action, exc)
        if not self.cookies:
            raise P115Error("尚未登入 115")
        return cookie_call()

    def dir_id(self, path: str) -> int:
        return self._dispatch("查詢目錄", lambda: self.open.dir_id(path), lambda: self._cookie_dir_id(path))

    def list_dir(self, cid: int, partial: bool = False) -> List[dict]:
        """資料夾裡的項目。115 沒列完整時再列一次，還是不完整就丟 P115Incomplete；partial（只拿來顯示的）照給列到的那些。"""
        def listing() -> List[dict]:
            return self._dispatch("列目錄", lambda: self.open.list_dir(cid), lambda: self._cookie_list_dir(cid))

        try:
            return listing()
        except P115Incomplete as exc:
            log.info("%s，再列一次", exc)
        try:
            return listing()
        except P115Incomplete as exc:
            log.warning("%s", exc)
            if partial:
                return exc.entries
            raise

    def dir_ancestors(self, cid: int) -> List[Tuple[int, str]]:
        """由根往下到這個目錄本身，每一層的 (id, 名稱)，不含根目錄；只要一次請求。"""
        if not cid:
            return []
        return self._dispatch(
            "查詢目錄路徑", lambda: self.open.dir_ancestors(cid), lambda: self._cookie_dir_ancestors(cid)
        )

    def make_dir(self, pid: int, name: str, path: str = "") -> int:
        """在 pid 底下建一個資料夾，回傳新的 id。用 cookie 的 POST /files/add（沒實測）：新 id 在回應的 cid 或 file_id
        （也看 data 裡）；都沒有就照 path 查一次。state 假（多半是同名的已經有了）照樣丟 P115Error。"""
        self.breaker.check_cookie()
        body = self._webapi_post("/files/add", {"pid": str(pid), "cname": name})
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        for value in (body.get("cid"), body.get("file_id"), data.get("cid"), data.get("file_id")):
            if str(value if value is not None else "").strip().isdecimal() and _int(value):
                return _int(value)
        if not path:
            raise P115Error(f"115 建好資料夾「{name}」，但沒有回傳它的 id")
        log.info("115 建資料夾的回應裡沒有新資料夾的 id，改用路徑查：%s", path)
        return self.dir_id(path)

    def folder_for_delete(self, path: str) -> Tuple[int, List[dict]]:
        """核對原檔和清理空目錄都用執行刪除的 cookie，不能拿另一個開放平台帳號的清單。"""
        self.breaker.check_cookie()
        cid = self._cookie_dir_id(path)
        return cid, self._cookie_list_dir(cid)

    def delete_files(self, file_ids: List[int]) -> None:
        """把 115 上的這些檔案送進回收站（可以在 115 還原）。要用掃碼或 cookie 登入。"""
        if not self.cookies:
            raise P115Error("刪除 115 上的檔案要用掃碼登入（cookie）")
        self.breaker.check_cookie()
        data = {f"fid[{i}]": str(fid) for i, fid in enumerate(file_ids)}
        data["ignore_warn"] = "1"
        result = self._webapi_post("/rb/delete", data)
        if result.get("state") is None:  # _webapi_body 已經擋下失敗，送回收站還要 115 明說成功
            raise P115Error("115 沒有確認移到回收站，請先檢查回收站再決定要不要重試")

    # ---------------- 回收站 ----------------

    def recycle_bin(self, offset: int = 0, limit: int = 50) -> dict:
        """115 回收站的一頁：{count, items: [{id, name, size, dtime, parent}]}。"""
        self.breaker.check()
        return self._dispatch(
            "列回收站",
            lambda: parse_recycle_bin(self.open.recycle_bin(offset, limit)),
            lambda: parse_recycle_bin(self._webapi_get("/rb", {"aid": 7, "cid": 0, "limit": limit, "offset": offset})),
        )

    def recycle_bin_clean(self, password: str = "") -> str:
        """清空 115 回收站：永久刪除，在 115 也救不回來。回傳用了哪個通道（open / cookie）。

        開放平台不用安全密鑰。cookie 要 115 的安全密鑰（6 位數字）；在 115「帳號安全 → 安全密鑰」
        關掉清空回收站要密鑰的話，不填也可以（照 115 網頁的做法送 000000）。
        """
        password = (password or "").strip()
        if password and not re.fullmatch(r"\d{6}", password):
            raise P115Error("安全密鑰是 6 位數字")
        self.breaker.check()
        if self.open.authorized:
            try:
                self.open.recycle_bin_clean()
                return "open"
            except (P115OpenError, httpx.HTTPError) as exc:
                if not self.cookie_usable:
                    raise P115Error(f"開放平台清空回收站失敗：{exc}") from exc
                log.warning("開放平台清空回收站失敗，改用 cookie：%s", exc)
        if not self.cookies:
            raise P115Error("尚未登入 115")
        self._webapi_post("/rb/secret_del", {"tid": "", "password": password or "000000"})
        return "cookie"

    def iter_changed_files(self, cid: int, since: float) -> Iterator[dict]:
        """cid 底下（含所有子目錄）修改時間不早於 since 的檔案，由新到舊。

        回傳 {name, id, parent_id, pickcode, size, mtime, sha1}。增量同步用它找出新增、改名、移入的檔案。
        since 是 0（全部都要）而 115 沒列完整時，給完列到的那些才丟 P115Incomplete：沒列到的不能當成已經刪掉。
        """
        if self.open.authorized:
            try:
                yield from self.open.iter_changed_files(cid, since)
                return
            except (P115OpenError, httpx.HTTPError) as exc:
                if not self.cookie_usable:
                    raise P115Error(f"開放平台列出新檔案失敗：{exc}") from exc
                log.warning("開放平台列出新檔案失敗，改用 cookie：%s", exc)
        if not self.cookies:
            raise P115Error("尚未登入 115")
        yield from self._cookie_changed_files(cid, since)

    def _fetch_download_url(self, pickcode: str, user_agent: str) -> str:
        return self._dispatch(
            "取直鏈",
            lambda: self.open.download_url(pickcode, user_agent),
            lambda: self._cookie_download_url(pickcode, user_agent),
        )

    def user_info(self) -> Optional[dict]:
        """用目前的 cookie 取得 115 帳號資訊，cookie 失效時回傳 None。"""
        if not self.cookies:
            return None
        try:
            resp = self._client.get(USER_INFO_API, headers={"Cookie": self.cookies})
            data = resp.json()
        except Exception:
            log.warning("取得 115 帳號資訊失敗", exc_info=True)
            return None
        if not data.get("state"):
            self.breaker.inspect(data=data)
            return None
        info = data.get("data") or {}
        return {"user_id": info.get("user_id"), "user_name": info.get("user_name"), "vip": info.get("vip")}

    # ---------------- 帳號狀態 ----------------

    def account_info(self, refresh: bool = False) -> dict:
        """網頁顯示用的完整帳號狀態：帳號、VIP、空間、登入方式與裝置、開放平台授權。

        查一次要打好幾個 115 API，彼此無關的同時發出；預設快取一分鐘。
        """
        cached = self._account_cache
        if cached and not refresh and time.time() - cached[1] < ACCOUNT_CACHE_SECONDS:
            return cached[0]
        jobs: Dict[str, Callable[[], Optional[dict]]] = {}
        if self.cookies:
            jobs["cookie"] = self._cookie_account
        if self.open.authorized:
            jobs["open"] = self._open_account
        found = _parallel(jobs)
        info: dict = {
            "logged_in": self.logged_in,
            "checked_at": int(time.time()),
            "login": self.login_record if self.cookies else {},
            "cookie": found.get("cookie"),
            "open": found.get("open"),
        }
        # 帳號資料以 cookie 為主，沒有 cookie 時用開放平台的
        main = info["cookie"] if info["cookie"] and info["cookie"].get("valid") else info["open"]
        info["account"] = {k: main.get(k) for k in ("user_id", "user_name", "avatar", "vip", "space")} if main else None
        self._account_cache = (info, time.time())
        return info

    def _cookie_headers(self) -> dict:
        return {"Cookie": self.cookies, "User-Agent": BROWSER_UA}

    def _cookie_account(self) -> dict:
        # 帳號、空間、登入裝置是三個不相關的請求，同時查，網頁不必等三倍時間
        found = _parallel({"profile": self._cookie_profile, "space": self._cookie_space, "devices": self._login_devices})
        out = found["profile"]
        if out.get("valid"):
            out.update(found["space"])
            out["devices"] = found["devices"]
        return out

    def _cookie_profile(self) -> dict:
        out: dict = {"valid": False}
        try:
            data = _json(self._client.get(ACCOUNT_API, headers=self._cookie_headers()))
        except P115Error as exc:
            out["error"] = str(exc)
            return out
        if not data.get("state") or not isinstance(data.get("data"), dict):
            self.breaker.inspect(data=data)
            out["error"] = data.get("message") or data.get("error") or "cookie 已失效，請重新掃碼登入"
            return out
        d = data["data"]
        vip = d.get("vip") if isinstance(d.get("vip"), dict) else {}
        face = d.get("face") if isinstance(d.get("face"), dict) else {}
        out.update(
            valid=True,
            user_id=str(d.get("uid") or d.get("user_id") or _cookie_uid(self.cookies) or ""),
            user_name=d.get("uname") or d.get("user_name") or "",
            avatar=face.get("face_m") or face.get("face_l") or face.get("face_s") or "",
            vip={
                "is_vip": bool(_int(vip.get("is_vip"))),
                "is_forever": bool(_int(vip.get("is_forever"))),
                "expire": vip.get("expire_str") or _date(vip.get("expire")),
                "level": vip.get("level_name") or vip.get("vip_name") or "",
            },
        )
        return out

    def _cookie_space(self) -> dict:
        try:
            space = self._webapi_get("/files/index_info", {"count_space_nums": 0})
            return {"space": parse_space((space.get("data") or {}).get("space_info"))}
        except P115Error as exc:
            return {"space": None, "space_error": str(exc)}

    def _login_devices(self) -> Optional[List[dict]]:
        """目前登入這個帳號的裝置；格式不符預期時回傳 None，網頁就不顯示這一段。"""
        try:
            data = self._client.get(LOGIN_DEVICES_API, headers=self._cookie_headers()).json()
            items = (data.get("data") or {}).get("list") if data.get("state") else None
        except (P115Error, ValueError, AttributeError):
            return None
        if not isinstance(items, list):
            return None
        out = []
        for it in items:
            if not isinstance(it, dict):
                continue
            out.append(
                {
                    "name": it.get("name") or it.get("device") or it.get("ssoent") or "",
                    "app": it.get("ssoent") or it.get("app") or "",
                    "ip": it.get("ip") or "",
                    "city": it.get("city") or "",
                    "time": _int(it.get("utime") or it.get("login_time") or it.get("time")) or None,
                    "current": bool(it.get("is_current")),
                }
            )
        return out

    def _open_account(self) -> dict:
        out: dict = {"valid": False, **self.open.status()}
        try:
            d = self.open.user_info()
        except (P115OpenError, httpx.HTTPError) as exc:
            out["error"] = str(exc)
            return out
        vip = d.get("vip_info") if isinstance(d.get("vip_info"), dict) else {}
        out.update(
            valid=True,
            user_id=str(d.get("user_id") or ""),
            user_name=d.get("user_name") or "",
            avatar=d.get("user_face_m") or d.get("user_face_l") or d.get("user_face_s") or "",
            vip={
                "is_vip": bool(vip.get("level_name")) and "非" not in str(vip.get("level_name")),
                "is_forever": "永久" in str(vip.get("level_name") or ""),
                "expire": _date(vip.get("expire")),
                "level": vip.get("level_name") or "",
            },
            space=parse_space(d.get("rt_space_info")),
        )
        return out

    # ---------------- 掃碼登入 ----------------

    def qrcode_token(self) -> dict:
        resp = self._client.get(f"{QRCODE_API}/api/1.0/web/1.0/token/")
        data = _json(resp)
        info = data.get("data") or {}
        if not (info.get("uid") and info.get("time") and info.get("sign")):
            raise P115Error(f"取得二維碼失敗：{data}")
        return {
            "uid": str(info["uid"]),
            "time": str(info["time"]),
            "sign": str(info["sign"]),
            "qrcode_image": f"{QRCODE_API}/api/1.0/web/1.0/qrcode?uid={info['uid']}",
        }

    def qrcode_status(self, uid: str, time_: str, sign: str) -> dict:
        """回傳 status：waiting / scanned / success / expired / canceled。成功時保存 cookie。"""
        resp = self._client.get(
            f"{QRCODE_API}/get/status/", params={"uid": uid, "time": time_, "sign": sign}
        )
        data = _json(resp)
        code = (data.get("data") or {}).get("status")
        if code in (None, 0):
            if data.get("message") == "key invalid":
                return {"status": "expired"}
            return {"status": "waiting"}
        if code == 1:
            return {"status": "scanned"}
        if code == -1:
            return {"status": "expired"}
        if code == -2:
            return {"status": "canceled"}
        if code == 2:
            self._finish_login(uid)
            return {"status": "success", "user": self.user_info()}
        return {"status": "unknown", "code": code}

    def _finish_login(self, uid: str) -> None:
        resp = self._client.post(
            f"{QRCODE_API}/app/1.0/{self.app}/1.0/login/qrcode/", data={"account": uid}
        )
        data = _json(resp)
        cookie = (data.get("data") or {}).get("cookie")
        if not data.get("state") or not isinstance(cookie, dict):
            raise P115Error(f"換取 cookie 失敗：{data.get('message') or data.get('error') or data}")
        self.set_cookies("; ".join(f"{k}={v}" for k, v in cookie.items() if k and v), source="qrcode")
        log.info("115 掃碼登入成功")

    # ---------------- 目錄 ----------------

    def _api_json(self, resp: httpx.Response) -> dict:
        """115 API 的回應：被限流（405/429、errno 770004…）或登入失效時先熔斷，再照常回報錯誤。"""
        if resp.status_code in (405, 429):
            self.breaker.inspect(status=resp.status_code)
            raise P115Throttled(f"115 限流（HTTP {resp.status_code}），背景同步暫停 {BREAKER_COOLDOWN // 60} 分鐘")
        data = _json(resp)
        if not state_ok(data.get("state")) and self.breaker.inspect(data=data):
            # 限流或登入失效：丟 P115Throttled，同步才不會改成逐層列目錄、越打越多
            raise P115Throttled(self.breaker.message())
        return data

    def _webapi_get(self, path: str, params: dict) -> dict:
        if not self.cookies:
            raise P115Error("尚未登入 115")
        resp = self._client.get(f"{WEBAPI}{path}", params=params, headers=self._cookie_headers())
        return self._webapi_body(resp)

    def _webapi_post(self, path: str, data: dict) -> dict:
        if not self.cookies:
            raise P115Error("尚未登入 115")
        resp = self._client.post(f"{WEBAPI}{path}", data=data, headers=self._cookie_headers())
        return self._webapi_body(resp)

    def _webapi_body(self, resp: httpx.Response) -> dict:
        """state 為假就是錯誤，就算旁邊帶著空的 data 也一樣（當成空清單會把本機 strm 全刪掉）。"""
        body = self._api_json(resp)
        if not state_ok(body.get("state")):
            raise P115Error(f"115 webapi 錯誤：{body.get('error') or body.get('errNo') or body}")
        return body

    def _cookie_dir_id(self, path: str) -> int:
        """由 115 路徑取目錄 id；根目錄為 0。"""
        path = "/" + path.strip("/")
        if path == "/":
            return 0
        data = self._webapi_get("/files/getid", {"path": path})
        cid = int(data.get("id") or 0)
        if cid == 0:
            raise P115Error(f"115 上找不到目錄：{path}")
        return cid

    def _cookie_list_dir(self, cid: int) -> List[dict]:
        """列出目錄的直接子項，回傳 {name, is_dir, id, pickcode, size, mtime}。"""
        out: List[dict] = []
        tally = ListTally()
        while True:
            data = self._webapi_get(
                "/files",
                {
                    "cid": cid, "limit": LIST_PAGE_SIZE, "offset": tally.offset, "show_dir": 1,
                    "cur": 1, "aid": 1, "count_folders": 1, "record_open_time": 0,
                },
            )
            # cid 不存在時 115 會回傳根目錄，要擋掉
            if cid != 0 and str((data.get("path") or [{}])[-1].get("cid", cid)) != str(cid):
                raise P115NotFound(f"115 目錄不存在：{cid}")
            items = data.get("data") or []
            for info in items:
                is_dir = "fid" not in info
                out.append(
                    {
                        "name": info.get("n") or "",
                        "is_dir": is_dir,
                        "id": _int(info["cid"] if is_dir else info["fid"]),
                        "pickcode": info.get("pc") or "",
                        "size": _int(info.get("s")),
                        "mtime": _int(info.get("te") or info.get("tp")),
                    }
                )
            if not tally.page((info.get("fid") or info.get("cid") for info in items), data.get("count")):
                break
        tally.check(cid, out)
        return out

    def _cookie_dir_ancestors(self, cid: int) -> List[Tuple[int, str]]:
        data = self._webapi_get(
            "/files", {"cid": cid, "limit": 1, "show_dir": 1, "cur": 1, "aid": 1, "record_open_time": 0}
        )
        return ancestor_chain(data.get("path"), cid)

    def _cookie_changed_files(self, cid: int, since: float) -> Iterator[dict]:
        tally = ListTally()
        while True:
            data = self._webapi_get(
                "/files",
                {
                    "cid": cid, "cur": 0, "show_dir": 0, "o": "user_utime", "asc": 0, "custom_order": 2,
                    "limit": LIST_PAGE_SIZE, "offset": tally.offset, "aid": 1, "count_folders": 0,
                    "record_open_time": 0,
                },
            )
            items = data.get("data") or []
            newer = 0
            for info in items:
                if "fid" not in info:
                    continue
                mtime = _int(info.get("te") or info.get("tp"))
                if mtime < since:
                    continue
                newer += 1
                yield {
                    "name": info.get("n") or "",
                    "id": int(info["fid"]),
                    "parent_id": int(info.get("cid") or 0),
                    "pickcode": info.get("pc") or "",
                    "size": _int(info.get("s")),
                    "mtime": mtime,
                    "sha1": str(info.get("sha") or "").upper(),  # 檔案內容的 SHA1，找重複用
                }
            more = tally.page((info.get("fid") or info.get("cid") for info in items), data.get("count"))
            # 依修改時間由新到舊排序，整頁都比 since 舊就不用再往下翻
            if not more or since > 0 and not newer:
                break
        if since <= 0:
            tally.check(cid)

    def walk(
        self, cid: int, rel: str = "", delay: float = 0.0, dirs: bool = False, incomplete: Optional[List[str]] = None
    ) -> Iterator[Tuple[str, dict]]:
        """遞迴遍歷，產生 (相對路徑, 檔案資訊)；dirs=True 時資料夾也會產生（在它的內容之前）。
        115 沒列完整的資料夾：給了 incomplete 就把路徑記進去、照列到的往下走；沒給就丟 P115Incomplete。"""
        self.breaker.check()
        try:
            entries = self.list_dir(cid)
        except P115Incomplete as exc:
            if incomplete is None:
                raise
            incomplete.append(rel)
            entries = exc.entries
        for entry in entries:
            child = f"{rel}/{entry['name']}" if rel else entry["name"]
            if entry["is_dir"]:
                if dirs:
                    yield child, entry
                if delay:
                    time.sleep(delay)
                yield from self.walk(entry["id"], child, delay, dirs, incomplete)
            else:
                yield child, entry

    # ---------------- 導出目錄樹 ----------------

    def export_tree(self, cid: int, remote: str, timeout: float = EXPORT_TIMEOUT) -> List[Tuple[str, ...]]:
        """用 115 的「導出目錄樹」一次拿到 cid 底下所有資料夾和檔案的路徑。

        115 在背景產生一個文字檔（只有名稱，沒有 id 和 pickcode），這裡等它完成、下載、解析後刪掉。
        回傳每個項目相對於 cid 的路徑（各層名稱）；分不出是資料夾還是空的檔案。需要 cookie 登入。
        115 同時只能跑一個導出任務，所以一次只導出一個：同步和找空資料夾同時要導出時，後來的等前一個做完。
        """
        self.breaker.check_cookie()
        with self._export_lock:
            return self._export_tree(cid, remote, timeout)

    def _start_export(self, cid: int) -> dict:
        """送出導出任務。115 說還有別的導出任務在跑（例如上次逾時沒等完的）就隔一陣子再送；一直不行丟 P115Busy，
        呼叫的人不要因此改成逐層列目錄（那要一個資料夾一個資料夾問 115，容易被限流）。"""
        for attempt in range(EXPORT_BUSY_TRIES):
            try:
                return self._webapi_post("/files/export_dir", {"file_ids": cid, "target": EXPORT_TARGET})
            except P115Throttled:
                raise
            except P115Error as exc:
                if not _export_busy(exc):
                    raise
                if attempt + 1 == EXPORT_BUSY_TRIES:
                    raise P115Busy(f"115 還有別的導出目錄樹任務在跑，等了幾分鐘還是不讓導出（{exc}）") from exc
                wait = self.export_poll * EXPORT_BUSY_POLLS
                log.info("115 還有別的導出目錄樹任務在跑，%.0f 秒後再試：%s", wait, exc)
                time.sleep(wait)
        raise P115Busy("115 不讓導出目錄樹")  # 不會到這裡（EXPORT_BUSY_TRIES 至少 1）

    def _export_tree(self, cid: int, remote: str, timeout: float) -> List[Tuple[str, ...]]:
        data = self._start_export(cid)
        body = data.get("data")
        export_id = str(body.get("export_id") or "") if isinstance(body, dict) else ""
        if not export_id:
            raise P115Error(f"115 沒有接受導出目錄樹：{data.get('error') or data}")
        deadline = time.time() + timeout
        while True:
            try:
                status = self._webapi_get("/files/export_dir", {"export_id": export_id})
            except P115Throttled:
                raise
            except P115Error as exc:
                raise P115Error(f"115 導出目錄樹失敗：{exc}") from exc  # 任務失敗或被取消：不能一直等到超時
            result = status.get("data")
            if isinstance(result, dict) and result.get("pick_code"):
                break
            if time.time() >= deadline:
                raise P115Error(f"115 導出目錄樹超過 {int(timeout)} 秒還沒完成")
            time.sleep(self.export_poll)
        try:
            content = self._fetch_export_file(str(result["pick_code"]))
        finally:
            self._delete_export(result)
        nodes = parse_export_tree(content)
        log.info("115 導出目錄樹：%s 有 %s 個項目", remote, len(nodes))
        try:
            if not nodes:
                raise P115Error("看不懂 115 導出的目錄樹：沒有解析到任何項目")
            return tree_relative(nodes, remote)
        except P115Error:
            # 格式跟預期不同時，留下開頭幾行方便對照
            log.warning("115 導出目錄樹的開頭：%r", _decode_tree(content)[:300])
            raise

    def file_headers(self, url: str, user_agent: str = PLAIN_UA) -> dict:
        """自己下載 115 檔案時的標頭：直鏈通常綁定 UA，要用取得時的 UA 下載。cookie 只給 https 的 115 網域
        （115.com、115cdn.net、115cdn.com 和它們的子網域）：明文 http 的直鏈不帶，用一般瀏覽器 UA 下載本來就不需要。"""
        headers = {"User-Agent": user_agent}
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if self.cookies and parts.scheme == "https" and any(host == d or host.endswith("." + d) for d in COOKIE_DOMAINS):
            headers["Cookie"] = self.cookies
        return headers

    def _fetch_export_file(self, pick_code: str) -> bytes:
        """下載剛導出的目錄樹檔。

        直鏈通常綁定取得時的 User-Agent；檔案剛建立，CDN 可能還沒同步；115Browser 的 UA 沒帶 cookie 會被拒絕。
        所以失敗時換 UA、稍等再試，並把 115 回了什麼記下來，方便對照。
        """
        reasons: List[str] = []
        for attempt in range(EXPORT_FETCH_ATTEMPTS):
            ua = DOWNLOAD_UAS[attempt % len(DOWNLOAD_UAS)]
            try:
                url = self.download_url(pick_code, ua)
                resp = self._client.get(url, headers=self.file_headers(url, ua), follow_redirects=True,
                                        extensions={"p115_file": True})
                if resp.status_code == 200:
                    self.usage.record(bytes_read=len(resp.content))
                    return resp.content
                if resp.status_code in (405, 429):
                    self.breaker.inspect(status=resp.status_code)
                    raise P115Throttled(self.breaker.message())
                reason = f"HTTP {resp.status_code} {_snippet(resp)}".rstrip()
            except P115Throttled:
                raise  # 被限流了，再試只會更糟
            except P115Error as exc:
                reason = str(exc)
            reasons.append(reason)
            log.warning("下載目錄樹失敗（第 %s 次，UA %s…）：%s", attempt + 1, ua[:24], reason)
            if attempt + 1 < EXPORT_FETCH_ATTEMPTS:
                time.sleep(self.export_poll)
        raise P115Error("下載目錄樹失敗：" + "；".join(dict.fromkeys(reasons)))

    def _delete_export(self, result: dict) -> None:
        try:
            self._webapi_post("/rb/delete", {"fid[0]": result.get("file_id"), "ignore_warn": 1})
        except P115Error as exc:
            log.warning("刪除 115 根目錄的目錄樹檔案 %s 失敗，可以自己刪掉：%s", result.get("file_name"), exc)

    # ---------------- 生活事件（115 的操作紀錄） ----------------

    def enable_life(self) -> None:
        """打開 115 生活的「最近記錄」；關閉時 115 不會記錄操作事件。失敗不影響同步。"""
        try:
            self._client.post(LIFE_OPTION_API, data={"locus": 1, "open_life": 1}, headers=self._cookie_headers())
        except P115Error as exc:
            log.warning("無法開啟 115 生活的最近記錄：%s", exc)

    def latest_life_event(self) -> Tuple[int, int]:
        """最新一筆生活事件的 (id, 時間)；還沒有任何事件時是 (0, 0)。"""
        items = _life_body(self._webapi_get("/behavior/detail", {"type": "", "limit": 1, "offset": 0})).get("list") or []
        if not items:
            return 0, 0
        return _int(items[0].get("id")), _int(items[0].get("update_time"))

    def life_events(self, after_id: int, after_time: int = 0) -> List[dict]:
        """after_id 之後的生活事件，由舊到新。

        回傳 {id, type, file_id, parent_id, name, is_dir, pickcode, size, mtime}；
        115 由新到舊給，讀到 after_id（含）以前的事件就停。翻完了還沒讀到：事件太多或太久沒同步，中間可能有漏的，
        丟 LifeEventGap。
        """
        if not self.cookies:
            raise P115Error("讀取生活事件需要掃碼或 cookie 登入")
        # 上次讀到的事件在今天（北京時間）時只查今天，115 的回應會快很多；今天的清單裡找不到它（那筆紀錄被清掉了、
        # 清單沒給完整）再不分日期找一次
        day = _life_day(after_time)
        found = self._life_events_after(after_id, day) if day else None
        if found is None:
            found = self._life_events_after(after_id, "")
        if found is None:
            raise LifeEventGap("上次同步之後的生活事件超過 115 保留的範圍")
        return found

    def _life_events_after(self, after_id: int, day: str) -> Optional[List[dict]]:
        """day 那天（空的是不分日期）after_id 之後的事件，由舊到新；翻完了還沒讀到 after_id 回傳 None。"""
        params = {"type": "", "limit": 64, "offset": 0}
        if day:
            params["date"] = day
        out: List[dict] = []
        while True:
            body = _life_body(self._webapi_get("/behavior/detail", params))
            items = body.get("list") or []
            for ev in items:
                if _int(ev.get("id")) <= after_id:
                    if day and _int(ev.get("id")) != after_id:
                        return None  # 今天的清單跳過了它：可能還跳過別的
                    out.reverse()
                    return out
                if _int(ev.get("type")) in LIFE_TYPES:
                    out.append(_life_event(ev))
            params["offset"] += len(items)
            if not items or params["offset"] >= _int(body.get("count")):
                break
            params["limit"] = 1000
        if after_id:
            return None
        out.reverse()
        return out

    # ---------------- 下載直鏈 ----------------

    def download_url(self, pickcode: str, user_agent: str = "") -> str:
        if not self.logged_in:
            raise P115Error("尚未登入 115")
        pickcode = pickcode.lower()
        key = (pickcode, user_agent or "NoUA")
        cached = self._cached(key)
        if cached:
            return cached
        self._check_bad(pickcode)
        with self._cache_lock:
            lock = self._key_locks.setdefault(key, threading.Lock())
        # 同一檔案同一 UA 的並發請求只向 115 取一次
        with lock:
            cached = self._cached(key)
            if cached:
                return cached
            try:
                self._check_bad(pickcode)  # 等鎖的時候，前一個請求已經問過、確定取不到
                url = self._fetch_download_url(pickcode, user_agent)
                expires = _expire_ts(url)
                with self._cache_lock:
                    now = time.time()
                    self._cache = {k: v for k, v in self._cache.items() if v[1] > now}
                    self._cache[key] = (url, expires)
            except P115Error as exc:
                self._remember_bad(pickcode, exc)
                raise
            finally:
                with self._cache_lock:
                    self._key_locks.pop(key, None)
            log.info("從 115 取得直鏈：%s %s", pickcode, unquote(urlsplit(url).path.rpartition("/")[-1]))
            return url

    def retry_download(self, pickcode: str) -> str:
        """管理員重試要真的問一次 115，不沿用上次播放失敗或探測成功的快取。"""
        self.breaker.check()
        with self._cache_lock:
            self._bad.pop(pickcode, None)
            self._cache.pop((pickcode, PLAIN_UA), None)
        return self.download_url(pickcode, PLAIN_UA)

    def _check_bad(self, pickcode: str) -> None:
        with self._cache_lock:
            hit = self._bad.get(pickcode)
            if hit and hit[1] > time.time():
                raise P115Error(hit[0])

    def _remember_bad(self, pickcode: str, exc: P115Error) -> None:
        """115 明確說取不到的才記；限流、連不上、開放平台授權的問題是暫時的，不記（不然網路斷一下就一分鐘播不了）。"""
        if not _definitive(exc):
            return
        now = time.time()
        with self._cache_lock:
            if len(self._bad) >= BAD_PICKCODE_MAX:
                self._bad = {k: v for k, v in self._bad.items() if v[1] > now}
            if len(self._bad) < BAD_PICKCODE_MAX:
                self._bad[pickcode] = (str(exc), now + BAD_PICKCODE_SECONDS)

    def cached_download_url(self, pickcode: str, user_agent: str = "") -> Optional[str]:
        """快取裡還沒過期的直鏈（剛播過的）；沒有就回傳 None，不向 115 要。"""
        return self._cached((pickcode.lower(), user_agent or "NoUA"))

    def _cached(self, key: Tuple[str, str]) -> Optional[str]:
        with self._cache_lock:
            hit = self._cache.get(key)
            if hit and hit[1] > time.time():
                return hit[0]
        return None

    def _cookie_download_url(self, pickcode: str, user_agent: str) -> str:
        from p115cipher import rsa_encrypt

        payload = json.dumps({"pick_code": pickcode}, separators=(",", ":")).encode()
        resp = self._client.post(
            DOWNLOAD_API,
            data={"data": rsa_encrypt(payload).decode()},
            headers={"User-Agent": header_value(user_agent), "Cookie": self.cookies},
        )
        data = self._api_json(resp)  # 播放不被熔斷擋住，但取直鏈被限流時一樣要讓背景工作停下
        if not data.get("state"):
            raise P115Error(f"115 取直鏈失敗：{data.get('error') or data.get('msg') or data}")
        try:
            detail = json.loads(rsa_decrypt(data["data"]))
        except (ValueError, TypeError, KeyError) as exc:
            raise P115Error(f"無法解析 115 回傳的直鏈：{exc}") from exc
        url = detail.get("url")
        if isinstance(url, dict):
            url = url.get("url")
        if not url:
            raise P115Error(f"115 回傳內容沒有網址：{detail}")
        return url


def _export_busy(exc: P115Error) -> bool:
    """115 不讓導出目錄樹，是因為這個帳號還有別的導出任務在跑。"""
    text = str(exc)
    return any(w in text for w in EXPORT_BUSY_WORDS) or any(e in text for e in EXPORT_BUSY_ERRNOS)


def _definitive(exc: P115Error) -> bool:
    """115 明確回答「這個 pickcode 取不到」。限流、連不上（GuardedClient 把 httpx 的錯誤掛在 __cause__）、
    回應看不懂、開放平台的 token 過期或授權失效都不算。"""
    if isinstance(exc, P115Throttled):
        return False
    cause = exc.__cause__
    if cause is None:
        return True
    if isinstance(cause, P115OpenError):
        return cause.__cause__ is None and not isinstance(cause, P115OpenAuthError) and cause.code not in OPEN_AUTH_CODES
    return False


def _p115cipher_on_py310() -> None:
    """p115cipher 用了 Python 3.11 才有的預設參數：int.from_bytes／int.to_bytes 不給 byteorder（3.11 起預設 big）、
    to_bytes 不給長度（預設 1）。3.10 上用 cookie 取直鏈會丟 TypeError，播不了；它都是透過模組裡的別名呼叫，
    換成帶 3.11 預設值的版本就好。3.11 以上不動。"""
    if sys.version_info >= (3, 11):
        return
    import p115cipher
    from p115cipher import aes, util

    def from_bytes(data, byteorder="big", *, signed=False):
        return int.from_bytes(data, byteorder, signed=signed)

    def to_bytes(n, length=1, byteorder="big", *, signed=False):
        return n.to_bytes(length, byteorder, signed=signed)

    for mod in (p115cipher, util):
        mod.from_bytes, mod.to_bytes = from_bytes, to_bytes
    aes.int_from_bytes = from_bytes


_p115cipher_on_py310()


def rsa_decrypt(cipher_data) -> bytes:
    """解開 115 回傳的 RSA 加密內容。

    p115cipher 0.0.5.x 的 rsa_decrypt 對反轉後的 memoryview 再做 cast，會丟出
    「memoryview: casts are restricted to C-contiguous views」，所以這裡照同樣的演算法自己做，
    反轉前先轉成 bytes。
    """
    from base64 import b64decode

    from p115cipher import RSA_KEY
    from p115cipher.util import rsa_decrypt_with_pubkey, rsa_gen_key, xor

    data = bytes(rsa_decrypt_with_pubkey(b64decode(cipher_data)))
    key_l = rsa_gen_key(data[:16], 12)
    tmp = bytes(xor(data[16:], key_l))[::-1]
    return bytes(xor(tmp, RSA_KEY))


def _parallel(jobs: Dict[str, Callable[[], object]]) -> Dict[str, object]:
    """同時執行幾個互不相關的查詢（各自處理自己的錯誤），回傳 {名稱: 結果}。"""
    if len(jobs) <= 1:
        return {name: job() for name, job in jobs.items()}
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = {name: pool.submit(copy_context().run, job) for name, job in jobs.items()}
        return {name: future.result() for name, future in futures.items()}


def parse_recycle_bin(body: dict) -> dict:
    """回收站清單：cookie 的 data 是清單；開放平台的 data 是以 "0"、"1"… 為鍵的物件，旁邊帶著 count。"""
    data = body.get("data")
    count = body.get("count")
    if isinstance(data, dict):
        count = data.get("count", count)
        raw = [v for v in data.values() if isinstance(v, dict)]
    else:
        raw = [v for v in data or [] if isinstance(v, dict)]
    items = [
        {
            "id": str(i.get("id") or i.get("rid") or ""),
            "name": str(i.get("file_name") or i.get("fn") or i.get("n") or ""),
            "size": _int(i.get("file_size") or i.get("fs") or i.get("s")),
            "dtime": _int(i.get("dtime") or i.get("utime")),
            "parent": str(i.get("parent_name") or ""),
        }
        for i in raw
    ]
    return {"count": _int(count) if count is not None else len(items), "items": items}


def _int(value) -> int:
    # 115 的 id 有 19 位數，先轉成浮點數會失準，所以先試整數
    try:
        return int(value)
    except (TypeError, ValueError):
        pass
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def _date(ts) -> str:
    ts = _int(ts)
    return time.strftime("%Y-%m-%d", time.localtime(ts)) if ts > 0 else ""


def _life_day(after_time: int) -> str:
    """after_time 是今天（北京時間）而且離午夜超過一小時，回傳今天的日期，否則空字串。"""
    if not after_time:
        return ""
    tz8 = 8 * 3600
    today = int(time.time() + tz8) // 86400
    if int(after_time + tz8) // 86400 != today or (after_time + tz8) % 86400 < 3600:
        return ""
    return time.strftime("%Y-%m-%d", time.gmtime(after_time + tz8))


def _life_body(data: dict) -> dict:
    body = data.get("data") or {}
    if not isinstance(body, dict) or data.get("state") is False:
        raise P115Error(f"115 生活事件回應異常：{data.get('error') or data.get('message') or data}")
    return body


def _life_event(ev: dict) -> dict:
    return {
        "id": _int(ev.get("id")),
        "type": _int(ev.get("type")),
        "file_id": _int(ev.get("file_id")),
        "parent_id": _int(ev.get("parent_id")),
        "name": str(ev.get("file_name") or ""),
        "is_dir": str(ev.get("file_category", "1")) == "0",
        "pickcode": str(ev.get("pick_code") or ""),
        "size": _int(ev.get("file_size")),
        "mtime": _int(ev.get("update_time")),
    }


def _cookie_uid(cookies: str) -> str:
    m = re.search(r"(?:^|;\s*)UID=(\d+)", cookies or "")
    return m.group(1) if m else ""


def parse_space(raw) -> Optional[dict]:
    """115 的空間資訊 {all_total: {size, size_format}, all_use, all_remain} 轉成位元組數。"""
    if not isinstance(raw, dict):
        return None

    def size(key):
        v = raw.get(key)
        return _int(v.get("size") if isinstance(v, dict) else v)

    total, used, remain = size("all_total"), size("all_use"), size("all_remain")
    if not total and not used:
        return None
    return {"total": total, "used": used, "remain": remain or max(total - used, 0)}


def ancestor_chain(ancestors, cid: int) -> List[Tuple[int, str]]:
    """115 列目錄回應裡的 path（由根到自己的祖先清單）轉成 [(id, 名稱)]，不含根目錄。"""
    if not isinstance(ancestors, list) or not ancestors:
        raise P115Error(f"115 沒有回傳目錄 {cid} 的路徑")
    last = ancestors[-1]
    last_id = last.get("cid", last.get("file_id"))
    if str(last_id) != str(cid):
        raise P115NotFound(f"115 目錄不存在：{cid}")
    chain = [(_int(a.get("cid", a.get("file_id", 0))), str(a.get("name") or a.get("file_name") or "")) for a in ancestors]
    return [(i, n) for i, n in chain if i and n]


def _decode_tree(content: bytes) -> str:
    """導出的目錄樹是 UTF-16（有 BOM）；也接受 UTF-8。"""
    if content.startswith((b"\xff\xfe", b"\xfe\xff")):
        return content.decode("utf-16", errors="replace")
    if content.startswith(b"\xef\xbb\xbf"):
        return content[3:].decode("utf-8", errors="replace")
    if content[1:2] == b"\x00":
        return content.decode("utf-16-le", errors="replace")
    return content.decode("utf-8", errors="replace")


def parse_export_tree(content: bytes) -> List[Tuple[str, ...]]:
    """解析 115 導出的目錄樹，回傳每個項目的路徑（各層名稱，不含最上面的「根目录」）。

    格式是每行一個項目，前面每一層一個「| 」，再接「|-名稱」；第一行是「|——根目录」。
    名稱裡有換行時會接在下一行。115 有時把名稱裡的 ' 寫成 \\'。
    """
    entries: List[List] = []
    for line in _decode_tree(content).split("\n"):
        line = line.rstrip("\r")
        m = TREE_LINE_RE.match(line)
        if m:
            entries.append([len(m.group(1)) // 2, m.group(2)])
        elif not entries and TREE_ROOT_RE.match(line):
            entries.append([0, TREE_ROOT_RE.match(line).group(1)])
        elif entries and line:
            entries[-1][1] += "\n" + line
    out: List[Tuple[str, ...]] = []
    stack: List[str] = []
    for depth, name in entries:
        if depth == 0:
            stack = []
            continue
        if depth - 1 > len(stack):
            continue  # 格式不對的行
        del stack[depth - 1:]
        stack.append(name.replace("\\'", "'"))
        out.append(tuple(stack))
    return out


def tree_relative(nodes: List[Tuple[str, ...]], remote: str) -> List[Tuple[str, ...]]:
    """目錄樹最上層是導出的資料夾本身（或它的完整路徑），換成相對於它的路徑。"""
    root = tuple(p for p in remote.split("/") if p)
    if not root or not nodes:
        return nodes
    single_top = len(nodes[0]) == 1 and all(n[:1] == nodes[0] for n in nodes)
    if single_top and nodes[0] == root[-1:]:
        prefix = nodes[0]
    elif root in set(nodes):
        prefix = root  # 帶著上層資料夾
    elif single_top:
        prefix = nodes[0]  # 名稱寫法不同（例如特殊符號），但只有一個最上層
    else:
        raise P115Error(f"看不懂 115 導出的目錄樹：開頭是「{'/'.join(nodes[0])}」，不是 {remote}")
    k = len(prefix)
    return [n[k:] for n in nodes if len(n) > k and n[:k] == prefix]


def _snippet(resp: httpx.Response) -> str:
    """回應正文的摘要（去掉 HTML 標籤），錯誤訊息裡看得出 115 拒絕的原因。"""
    try:
        text = re.sub(r"<[^>]+>", " ", resp.text[:2000])
    except Exception:
        return ""
    return " ".join(text.split())[:120]


def _json(resp: httpx.Response) -> dict:
    try:
        data = resp.json()
    except ValueError as exc:
        raise P115Error(f"115 回應不是 JSON：HTTP {resp.status_code}") from exc
    if not isinstance(data, dict):
        raise P115Error(f"115 回應格式異常：{data}")
    return data


def _expire_ts(url: str) -> float:
    """115 直鏈的 t 參數是到期時間，提前 5 分鐘失效；取不到就快取 10 分鐘。"""
    for k, v in parse_qsl(urlsplit(url).query):
        if k == "t" and v.isdecimal():
            return int(v) - 300
    return time.time() + 600
