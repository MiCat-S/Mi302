"""115 開放平台通道測試，115 端以 httpx.MockTransport 模擬。"""

import json
import time

import httpx
import pytest

from embyserver.db import Database
from embyserver.p115 import P115Error, P115Incomplete, P115Service
from embyserver.p115_open import P115OpenClient, P115OpenError, parse_download_url

from fakes import OPEN_CDN, OPEN_PC, FakeOpen115


def authorized_client():
    fake = FakeOpen115()
    client = P115OpenClient(Database(":memory:"), "app1", transport=httpx.MockTransport(fake))
    t = client.qrcode_start()
    assert t["uid"] == "u1" and "uid=u1" in t["qrcode_image"]
    assert client.qrcode_status("u1", "1", "s") == {"status": "success"}
    return client, fake


def test_pkce_authorization_and_download():
    client, fake = authorized_client()
    assert client.authorized
    assert client.download_url(OPEN_PC, "Infuse/8") == OPEN_CDN
    assert fake.calls[-1].headers["user-agent"] == "Infuse/8"


def test_expired_access_token_is_refreshed_and_retried():
    client, fake = authorized_client()
    fake.expire_next = True
    assert client.download_url(OPEN_PC) == OPEN_CDN
    assert any(c.url.path == "/open/refreshToken" for c in fake.calls)
    assert fake.calls[-1].headers["authorization"] == "Bearer at2"


def test_token_refreshed_before_expiry():
    client, fake = authorized_client()
    token = json.loads(client.db.get_meta("p115_open_token"))
    token["expires_at"] = int(time.time()) + 60  # 5 分鐘內到期
    client.db.set_meta("p115_open_token", json.dumps(token))
    client.download_url(OPEN_PC)
    assert json.loads(client.db.get_meta("p115_open_token"))["access_token"] == "at2"


def test_list_dir_and_dir_id():
    client, _ = authorized_client()
    assert client.dir_id("/影視") == 100
    items = client.list_dir(100)
    assert items[0] == {"name": "電影", "is_dir": True, "id": 101, "pickcode": "", "size": 0, "mtime": 0}
    assert items[1]["pickcode"] == OPEN_PC and items[1]["size"] == 1000 and not items[1]["is_dir"]


def test_parse_download_url_formats():
    assert parse_download_url(OPEN_CDN) == OPEN_CDN
    assert parse_download_url({"url": OPEN_CDN}) == OPEN_CDN
    assert parse_download_url({"url": {"url": OPEN_CDN}}) == OPEN_CDN
    assert parse_download_url({"9": {"url": {"url": OPEN_CDN}}}) == OPEN_CDN
    assert parse_download_url({"9": {"url": ""}}) is None


def test_service_prefers_open_and_falls_back_to_cookie(monkeypatch):
    svc = P115Service(Database(":memory:"), initial_cookies="UID=1", transport=httpx.MockTransport(FakeOpen115()))
    # 未授權開放平台：走 cookie
    monkeypatch.setattr(svc, "_cookie_download_url", lambda pc, ua: "https://cookie/" + pc)
    assert svc._fetch_download_url(OPEN_PC, "") == "https://cookie/" + OPEN_PC

    svc.open.default_app_id = "app1"
    svc.open.qrcode_start()
    svc.open.qrcode_status("u1", "1", "s")
    assert svc._fetch_download_url(OPEN_PC, "") == OPEN_CDN

    # 開放平台出錯時退回 cookie
    monkeypatch.setattr(svc.open, "download_url", lambda pc, ua: (_ for _ in ()).throw(httpx.ConnectError("x")))
    assert svc._fetch_download_url(OPEN_PC, "") == "https://cookie/" + OPEN_PC

    # 沒有 cookie 就回報錯誤
    svc.set_cookies("")
    with pytest.raises(P115Error):
        svc._fetch_download_url(OPEN_PC, "")


def test_expired_qrcode_is_reported():
    def fake(request):
        if request.url.path == "/get/status/":
            return httpx.Response(200, json={"state": 0, "message": "key invalid", "data": {}})
        return httpx.Response(404)

    client = P115OpenClient(Database(":memory:"), "app1", transport=httpx.MockTransport(fake))
    assert client.qrcode_status("u1", "1", "s") == {"status": "expired"}


def test_missing_dir_is_not_found_error():
    from embyserver.p115 import P115NotFound

    client, fake = authorized_client()
    with pytest.raises(P115NotFound):
        client.list_dir(555)  # 115 對不存在的 cid 靜默回根目錄


def test_error_code_in_errno_refreshes_the_token():
    """有的介面把錯誤碼放在 errno、code 是 0：token 過期一樣要續期再試（以前讀成 0，直接失敗）。"""
    client, fake = authorized_client()
    used = []

    def handler(request):
        if request.url.path == "/open/ufile/downurl":
            used.append(request.headers["authorization"])
            if used[-1] == "Bearer at1":
                return httpx.Response(200, json={"state": 0, "code": 0, "errno": 40140125, "error": "access_token 已過期"})
        return fake(request)

    client._client._transport = httpx.MockTransport(handler)
    assert client.download_url(OPEN_PC) == OPEN_CDN and used == ["Bearer at1", "Bearer at2"]


def refresh_fails(client, code, field="code"):
    client._client._transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"state": 0, field: code, "message": "x"}))
    with pytest.raises(P115OpenError):
        client.access_token(rejected=json.loads(client.db.get_meta("p115_open_token"))["access_token"])


@pytest.mark.parametrize("code", [40140116, 40140119, 40140120, 40140137])
def test_dead_refresh_token_asks_for_a_new_scan(code):
    client, _ = authorized_client()
    refresh_fails(client, code, "errno")
    assert not client.authorized


@pytest.mark.parametrize("code", [40140117, 40140118, 40140121, 0, "看不懂"])
def test_temporary_refresh_failure_keeps_the_authorization(code):
    client, _ = authorized_client()
    refresh_fails(client, code)
    assert client.authorized


def test_token_replaced_while_waiting_is_not_refreshed_again():
    """兩個執行緒拿著同一個被退回的 token：先到的換好了，後到的直接用新的（refresh_token 只能用一次）。"""
    client, fake = authorized_client()
    first = client.access_token()
    assert client.access_token(rejected=first) == "at2"
    assert client.access_token(rejected=first) == "at2" and fake.token_version == 2
    assert client.access_token(rejected="at2") == "at3"


@pytest.mark.parametrize("reply", [
    {"state": 0, "code": 40140119, "message": "x"},
    {"state": 1, "data": {"access_token": "late", "refresh_token": "rt-late"}},
])
def test_user_action_during_a_refresh_wins(reply):
    """等 115 回應續期的時候，使用者剛好重新掃碼、或取消授權：不管續期成不成，都照使用者的。"""
    client, _ = authorized_client()

    def rescan(request):
        client._store_token("app1", {"access_token": "new", "refresh_token": "rt-new"})
        return httpx.Response(200, json=reply)

    client._client._transport = httpx.MockTransport(rescan)
    try:
        assert client.access_token(rejected="at1") == "new"
    except P115OpenError:
        assert reply["state"] == 0
    assert client.authorized and client.access_token() == "new"

    def revoke(request):
        client.logout()
        return httpx.Response(200, json=reply)

    client._client._transport = httpx.MockTransport(revoke)
    with pytest.raises(P115OpenError):
        client.access_token(rejected="new")
    assert not client.authorized


@pytest.mark.parametrize("reply", [
    {"state": 0, "errno": 40140116}, {"state": 0, "errno": 40140117}, {"state": 0, "errno": 40140121}, {"state": 0},
    {"state": 1, "data": {}},  # 說成功，卻沒給 token
])
def test_refresh_failure_is_not_the_files_fault(reply):
    """續期失敗跟影片無關：不能把這支記成「取不到」，讓它一分鐘播不了。"""
    svc = P115Service(Database(":memory:"), transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json=reply)))
    svc.open._store_token("app1", {"access_token": "at", "refresh_token": "rt", "expires_in": 1})
    with pytest.raises(P115Error):
        svc.download_url(OPEN_PC)
    assert svc._bad == {}


def test_short_listing_is_incomplete():
    client, fake = authorized_client()

    def handler(request):
        if request.url.path == "/open/ufile/files" and int(request.url.params["offset"]) > 0:
            return httpx.Response(200, json={"state": True, "count": 5, "data": []})
        resp = fake(request)
        if request.url.path != "/open/ufile/files":
            return resp
        return httpx.Response(200, json={**resp.json(), "count": 5})

    client._client._transport = httpx.MockTransport(handler)
    with pytest.raises(P115Incomplete) as exc:
        client.list_dir(100)
    assert len(exc.value.entries) == 2
    with pytest.raises(P115Incomplete):
        list(client.iter_changed_files(100, 0))
