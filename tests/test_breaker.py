"""115 熔斷：被限流或登入失效時停下背景工作，播放照常。"""

import json
import time
from pathlib import Path

import httpx
import pytest

from embyserver.db import Database
from embyserver.p115 import BREAKER_META_KEY, LIFE_DELETE, LIFE_UPLOAD, P115Error, P115Service, P115Throttled
from embyserver.p115_open import TOKEN_META_KEY
from embyserver.strm_sync import FULL, INCREMENTAL

from fakes import T0, Fake115, make


def service(handler) -> P115Service:
    return P115Service(Database(":memory:"), initial_cookies="UID=1", transport=httpx.MockTransport(handler))


def test_http_405_trips_and_cools_down():
    svc = service(lambda r: httpx.Response(405, text="<html>405 Not Allowed</html>"))
    with pytest.raises(P115Throttled):
        svc._webapi_get("/files", {"cid": 0})
    assert svc.breaker.tripped and svc.breaker.status()["until"]
    with pytest.raises(P115Throttled, match="約 \\d+ 分鐘後再試"):
        svc.breaker.check()
    # 重新啟動（同一個資料庫）：冷卻期還沒過就繼續停著，不會一啟動又去打 115
    again = P115Service(svc.db, transport=httpx.MockTransport(lambda r: httpx.Response(405)))
    assert again.breaker.tripped and again.breaker.reason == "HTTP 405"
    svc.breaker.tripped_at = time.time() - svc.breaker.cooldown - 1  # 冷卻期滿自動恢復
    assert not svc.breaker.tripped
    svc.breaker.check()
    assert not P115Service(svc.db, transport=httpx.MockTransport(lambda r: httpx.Response(405))).breaker.tripped


def test_errno_and_messages_trip():
    svc = service(lambda r: httpx.Response(200, json={"state": False, "errno": 770004, "error": "访问上限"}))
    with pytest.raises(P115Error):
        svc._webapi_get("/files", {"cid": 0})
    assert svc.breaker.tripped and not svc.breaker.login_bad

    # 一般錯誤（例如目錄不存在）不算限流
    svc2 = service(lambda r: httpx.Response(200, json={"state": False, "errno": 20004, "error": "参数错误"}))
    with pytest.raises(P115Error):
        svc2._webapi_get("/files", {"cid": 0})
    assert not svc2.breaker.tripped


def test_login_invalid_stays_until_new_cookie():
    svc = service(lambda r: httpx.Response(200, json={"state": False, "errno": 990001, "error": "登录超时，请重新登录"}))
    with pytest.raises(P115Error):
        svc._webapi_post("/files/export_dir", {"file_ids": 1})
    assert svc.breaker.login_bad
    svc.breaker.tripped_at = time.time() - svc.breaker.cooldown - 1
    assert svc.breaker.tripped  # 登入失效不會自己好
    assert "重新掃碼" in svc.breaker.status()["message"]
    svc.set_cookies("UID=2")
    assert not svc.breaker.tripped


def test_new_login_does_not_end_the_cooldown():
    """限流的冷卻期中重新掃碼：登入失效解除，45 分鐘照算（重新登入不會讓 115 早點放行）。"""
    svc = service(lambda r: httpx.Response(405))
    svc.breaker.trip("HTTP 405")
    svc.breaker.trip("登录超时", login=True)
    svc.set_cookies("UID=2")
    assert svc.breaker.tripped and not svc.breaker.login_bad and "限流" in svc.breaker.message()


def test_playback_link_is_not_blocked():
    svc = service(lambda r: httpx.Response(405))
    svc.breaker.trip("HTTP 405")
    svc._fetch_download_url = lambda pc, ua: "https://cdn.115.test/x"
    assert svc.download_url("a" * 17, "Infuse") == "https://cdn.115.test/x"


def test_sync_waits_while_tripped(tmp_path: Path):
    fake = Fake115()
    sync = make(tmp_path, fake)
    sync.p115.breaker.trip("HTTP 405")
    r = sync.run(FULL)
    assert r.strm_created == 0 and not r.errors and "不同步" in r.notes[0]
    assert fake.calls == []  # 一個請求都沒打


def test_throttled_during_sync_does_not_fall_back_to_walk(tmp_path: Path):
    fake = Fake115()
    sync = make(tmp_path, fake)
    real = fake.handler

    def throttled(request):
        if request.url.path == "/files" and request.url.params.get("cur") == "0":
            return httpx.Response(405, text="<html>405</html>")  # 列檔案時被限流
        return real(request)

    sync.p115._client._transport = httpx.MockTransport(throttled)
    r = sync.run(FULL)
    assert sync.p115.breaker.tripped
    assert r.errors and "限流" in r.errors[0]
    # 沒有改成逐層列目錄，免得打得更多
    assert not [c for c in fake.calls if c[0] == "/files" and c[1].get("cur") == "1" and c[1].get("limit") != "1"]


def test_status_api_reports_breaker(tmp_path: Path):
    from fastapi.testclient import TestClient

    from embyserver.app import create_app
    from embyserver.config import config_from_dict

    app = create_app(config_from_dict({
        "server": {"data_dir": str(tmp_path / "data")},
        "users": [{"name": "admin", "password": "pw", "admin": True}],
    }), scan_on_start=False)
    c = TestClient(app)
    token = c.post("/Users/AuthenticateByName", json={"Username": "admin", "Pw": "pw"}).json()["AccessToken"]
    app.state.p115.breaker.trip("errno 770004")
    s = c.get("/p115/status", headers={"X-Emby-Token": token}).json()
    assert s["breaker"]["tripped"] and "限流" in s["breaker"]["message"]


def test_error_reply_with_empty_data_is_not_an_empty_listing(tmp_path: Path):
    """115 回錯誤時常常帶著 data: []，不能當成「資料夾是空的」，否則 delete_stale 會把本機 strm 全刪掉。"""
    fake = Fake115()
    sync = make(tmp_path, fake, delete_stale=True)
    assert sync.run(FULL).strm_created == 2
    strm = tmp_path / "media" / "電影" / "Old Movie (2001).strm"
    fake.export_ok = False  # 導出目錄樹不行，改成逐層列目錄
    real = fake.handler

    def expired(request):
        if request.url.path == "/files" and request.url.params.get("cur") == "1":
            return httpx.Response(200, json={"state": False, "errNo": 990001, "error": "登录超时，请重新登录", "data": []})
        return real(request)

    sync.p115._client._transport = httpx.MockTransport(expired)
    r = sync.run(FULL)
    assert r.errors and "登入失效" in r.errors[0] and r.removed == 0
    assert strm.exists() and sync.p115.breaker.login_bad

    # 一般錯誤（不是限流、不是登入）帶著 data: [] 也一樣是錯誤
    sync.p115.breaker.login_renewed()

    def broken(request):
        if request.url.path == "/files" and request.url.params.get("cur") == "1":
            return httpx.Response(200, json={"state": False, "errNo": 20004, "error": "参数错误", "data": []})
        return real(request)

    sync.p115._client._transport = httpx.MockTransport(broken)
    r = sync.run(FULL)
    assert r.errors and r.removed == 0 and strm.exists()


def test_json_throttle_does_not_fall_back_to_walk(tmp_path: Path):
    """限流不只 HTTP 405：JSON 裡的 errno 770004 也要停下，不能改成逐層列目錄。"""
    fake = Fake115()
    sync = make(tmp_path, fake)
    real = fake.handler

    def capped(request):
        if request.url.path == "/files/export_dir" and request.method == "POST":
            return httpx.Response(200, json={"state": False, "errno": 770004, "error": "访问上限"})
        return real(request)

    sync.p115._client._transport = httpx.MockTransport(capped)
    r = sync.run(FULL)
    assert sync.p115.breaker.tripped and r.errors and "限流" in r.errors[0]
    assert not [c for c in fake.calls if c[0] == "/files" and c[1].get("cur") == "1"]


def test_throttled_tree_download_stops_retrying(tmp_path: Path):
    fake = Fake115()
    sync = make(tmp_path, fake)
    real = fake.handler
    cdn = []

    def throttled(request):
        if request.url.host == "cdn.115.test":
            cdn.append(1)
            return httpx.Response(405)
        return real(request)

    sync.p115._client._transport = httpx.MockTransport(throttled)
    r = sync.run(FULL)
    assert len(cdn) == 1 and r.errors and "限流" in r.errors[0]
    assert not [c for c in fake.calls if c[0] == "/files" and c[1].get("cur") == "1"]

    # 下載中繼資料時被限流：剩下的 nfo 不再一個一個去撞 115，strm 照常產生，下次全量再補
    fake = Fake115()
    fake.files += [{"fid": 500 + i, "cid": 101, "n": f"m{i}.nfo", "pc": f"{i:017d}", "s": 5, "te": 1} for i in range(30)]
    sync = make(tmp_path / "meta", fake)
    asked = []
    sync._http = httpx.Client(transport=httpx.MockTransport(lambda req: (asked.append(1), httpx.Response(405))[1]))
    r = sync.run(FULL)
    assert len(asked) == 1 and sync.p115.breaker.tripped  # 以前是 30 次
    assert (r.strm_created, r.metadata_downloaded, r.metadata_skipped) == (2, 0, 30)
    assert not r.errors and any("先不下載" in n for n in r.notes)
    assert not list((tmp_path / "meta").rglob("*.part"))


def test_non_ascii_cookie_is_rejected():
    svc = service(lambda r: httpx.Response(200, json={"state": True}))
    with pytest.raises(P115Error, match="重新複製"):
        svc.set_cookies("UID=1; CID=中文")
    with pytest.raises(P115Error):
        svc.set_cookies("UID=1\nCID=2")
    assert svc.cookies == "UID=1"


def test_failed_link_fetch_releases_its_lock():
    svc = service(lambda r: httpx.Response(405))
    with pytest.raises(P115Error):
        svc.download_url("a" * 17, "UA")
    assert svc._key_locks == {}
    # 115 明說取不到的 pickcode，一分鐘內不再問（/d/ 不用登入，壞掉的 pickcode 被反覆打時不能每次都問 115）；
    # 限流、連不上是暫時的，不記
    asked = []
    replies = [httpx.Response(200, json={"state": False, "msg": "文件不存在"}), httpx.Response(405)]
    svc = service(lambda r: (asked.append(1), replies[0])[1])
    for ua in ("UA", "UA", "另一個".encode().decode("latin-1")):
        with pytest.raises(P115Error, match="文件不存在"):
            svc.download_url("a" * 17, ua)
    assert len(asked) == 1
    replies[0] = replies[1]
    for _ in range(2):
        with pytest.raises(P115Throttled):
            svc.download_url("b" * 17, "UA")
    assert len(asked) == 3


def test_self_pointing_strm_fails_fast_when_115_fails(tmp_path: Path):
    """自己產生的 strm 指回本機；115 取不到直鏈時不能再轉回自己（會再向 115 失敗一次），要直接回錯。"""
    from embyserver.config import RedirectConfig
    from embyserver.redirect import Redirector

    svc = service(lambda r: httpx.Response(200, json={"state": False, "errno": 20004, "error": "参数错误"}))
    rd = Redirector(RedirectConfig(), svc)
    own = tmp_path / "own.strm"
    own.write_text(f"http://mi302.local:8096/d/{'a' * 17}.mkv")
    item = {"id": 1, "is_strm": 1, "path": str(own), "container": "mkv"}
    with pytest.raises(P115Error):
        rd.final_url(item, {"host": "mi302.local:8096", "user-agent": "Infuse"})
    # 別台工具的 strm（例如 P115StrmHelper）：115 失敗時仍改用原網址
    other = tmp_path / "other.strm"
    other.write_text(f"http://nas.local:3000/api/v1/plugin/p115strmhelper/redirect_url?pickcode={'a' * 17}")
    item["path"] = str(other)
    assert rd.final_url(item, {"host": "mi302.local:8096", "user-agent": "Infuse"}).startswith("http://nas.local:3000/")


def with_open(sync, fake) -> list:
    """授權開放平台；它的請求照假 115 的檔案回。回傳開放平台收到的請求路徑。"""
    sync.p115.db.set_meta(TOKEN_META_KEY, json.dumps({"access_token": "at", "refresh_token": "rt", "app_id": "a",
                                                     "expires_at": time.time() + 7200}))
    calls = []

    def handler(request):
        if request.url.host != "proapi.115.com":
            return fake.handler(request)
        calls.append(request.url.path)
        if request.url.path == "/open/folder/get_info":
            return httpx.Response(200, json={"state": True, "data": {"file_id": "100"}})
        body = fake.handler(httpx.Request("GET", request.url.copy_with(host="webapi.115.com", path="/files"))).json()
        body["data"] = [{"fid": i["fid"], "pid": i["cid"], "fn": i["n"], "fc": "1", "pc": i["pc"], "fs": i["s"], "upt": i["te"]}
                        if "fid" in i else {"fid": i["cid"], "fn": i["n"], "fc": "0"} for i in body["data"]]
        return httpx.Response(200, json=body)

    for client in (sync.p115._client, sync.p115.open._client):
        client._transport = httpx.MockTransport(handler)
    return calls


def test_dead_cookie_does_not_stop_the_open_platform(tmp_path: Path):
    """cookie 失效、開放平台還能用：增量同步照樣補抓新檔案，只有要用 cookie 的停下；重新登入後刪除再跟上。"""
    fake = Fake115()
    sync = make(tmp_path, fake, delete_stale=True)
    fake.event(LIFE_UPLOAD, 1)
    sync.run(FULL)
    svc, calls = sync.p115, with_open(sync, fake)
    svc.breaker.trip("990001 登录超时", login=True)
    fake.calls.clear()
    fake.files.append({"fid": 5, "cid": 101, "n": "New (2020).mkv", "pc": "n" * 17, "s": 900_000_000, "te": T0 + 9999})
    fake.event(LIFE_DELETE, 2)
    fake.files = [f for f in fake.files if f["fid"] != 2]
    r = sync.run(INCREMENTAL)
    media = tmp_path / "media"
    assert (media / "電影" / "New (2020).strm").exists() and not r.errors and calls
    assert any("cookie 失效" in n for n in r.notes) and r.events == 0 and (media / "劇集" / "Dark" / "Dark.S01E01.strm").exists()

    status = svc.breaker.status()
    assert not status["tripped"] and status["login_bad"] and "重新掃碼" in status["message"]
    fake.calls.clear()
    for cookie_only in (lambda: svc.export_tree(100, "/影視"), lambda: svc.delete_files([1]), lambda: svc.make_dir(0, "x")):
        with pytest.raises(P115Throttled, match="重新掃碼"):
            cookie_only()
    assert fake.calls == []  # 一個請求都沒打
    sync.cfg.full_interval = 1
    assert not sync._full_due(time.time() + 999999)  # 不自動改成一個資料夾一個資料夾列
    svc._client._transport = httpx.MockTransport(lambda request: pytest.fail("cookie 失效了，不該再用它"))
    svc.open.list_dir = lambda cid: (_ for _ in ()).throw(httpx.ConnectError("x"))
    with pytest.raises(P115Error, match="開放平台"):
        svc.list_dir(100)

    with_open(sync, fake)
    svc.set_cookies("UID=2")
    sync.run(INCREMENTAL)
    assert not (media / "劇集" / "Dark" / "Dark.S01E01.strm").exists()


def test_throttling_still_stops_everything_with_a_dead_cookie(tmp_path: Path):
    fake = Fake115()
    sync = make(tmp_path, fake)
    with_open(sync, fake)
    br = sync.p115.breaker
    br.trip("登录超时", login=True)
    br.trip("HTTP 405")
    assert br.tripped and "限流" in br.message() and br.status()["until"]
    br.tripped_at = time.time() - br.cooldown - 1
    assert not br.tripped and br.login_bad and "登入失效" in br.message()  # 限流過了，cookie 還是失效
    sync.p115.open.logout()
    assert br.tripped  # 沒有開放平台可以用：照舊停下


def test_old_saved_login_state_is_understood():
    """舊版把登入失效和限流記在同一個時間、原因裡。"""
    db = Database(":memory:")
    db.set_meta(BREAKER_META_KEY, json.dumps({"tripped_at": time.time(), "reason": "登录超时", "login_bad": True}))
    br = P115Service(db).breaker
    assert br.login_bad and br.login_reason == "登录超时" and br.tripped_at is None and br.tripped
