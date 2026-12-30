"""播放讓路、實際 115 請求與各模組讀取量。"""

from datetime import date, timedelta

import httpx
import pytest

from embyserver import usage
from embyserver.app import stop_workers
from embyserver.db import Database
from embyserver.p115 import P115Error, P115Service
from fakes import OPEN_CDN, OPEN_PC, Fake115, FakeOpen115, admin_headers, make_client, wait
from fakes import make as make_sync
from test_prober import _admin, make, strm


def test_yield_and_resume_from_player_reports(tmp_path):
    app, prober, links, _ = make(tmp_path)
    c, h = _admin(app)
    c.headers.update(h)
    path = strm(tmp_path, "Film", "http://mi302/d/abcdefghijklmnopq.mkv")
    st = app.state
    st.scanner.scan_all()
    item = st.db.scalar("SELECT id FROM items WHERE type='Movie'")
    body = {"ItemId": str(item)}
    assert c.get(f"/Videos/{item}/stream.mkv", follow_redirects=False).status_code == 302
    assert st.usage.active_playbacks() == 1
    assert c.post("/Sessions/Playing", json=body).status_code == 204
    assert c.post("/Sessions/Playing/Progress", json=body).status_code == 204
    assert st.usage.active_playbacks() == 1
    assert prober.run_in_background([str(path)], "manual")
    wait(lambda: prober.result.yielding)
    assert c.get("/web/api/mediainfo/status").json()["result"]["yielding"]
    report = c.get("/web/api/115/usage").json()
    assert report["yield_enabled"] and report["yielding"] and report["active_playbacks"] == 1
    assert len(links) == 1 and not prober.cdn.requests
    assert c.post("/Sessions/Playing/Stopped", json=body).status_code == 204
    assert not st.usage.is_playback_active()
    wait(lambda: not prober.busy())
    assert (prober.result.done, prober.result.failed, prober.result.yielding) == (1, 0, False)
    assert c.post("/Sessions/Playing/Ping", params={"PlaySessionId": f"{item}-abcd"}).status_code == 204
    assert st.usage.active_playbacks() == 1
    today = c.get("/web/api/115/usage").json()["today"]
    assert today["by_module"]["prober"]["bytes_read"] == prober.cdn.size


def test_cancel_yield_and_disable(tmp_path):
    app, prober, links, _ = make(tmp_path)
    path = strm(tmp_path, "Movie", "http://mi302/d/abcdefghijklmnopq.mkv")
    app.state.usage.mark_playback("user:1")
    assert prober.run_in_background([str(path)], "sync")
    wait(lambda: prober.result.yielding)
    assert prober.cancel_batch()
    wait(lambda: not prober.busy())
    assert prober.result.stopped and not prober.result.yielding
    assert prober.result.failed == 0 and not links
    app.state.config.server.yield_to_playback = False
    assert prober.run([str(path)], "manual").done == 1


def test_open_cookie_requests_cache_and_modules(tmp_path):
    fake = FakeOpen115()
    svc = P115Service(Database(tmp_path / "usage.db"), open_app_id="app1", transport=httpx.MockTransport(fake))
    svc.open.qrcode_start()
    svc.open.qrcode_status("u1", "1", "s")
    with usage.module("playback"):
        fake.expire_next = True
        assert svc.download_url(OPEN_PC) == OPEN_CDN
        assert svc.download_url(OPEN_PC) == OPEN_CDN
    with usage.module("webdav"):
        assert svc.dir_id("/影視") == 100
    today = svc.usage.history(1)[0]
    assert today["requests"] == len(fake.calls)
    assert today["by_module"]["playback"] == dict(requests=3, direct_links=2, bytes_read=0)
    assert today["by_module"]["webdav"]["requests"] == 1
    assert today["by_module"]["other"]["requests"] == 3
    svc.close()
    cookie = P115Service(svc.db, initial_cookies="UID=1", transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"state": False, "error": "檔案不存在"})))
    cookie.open.logout()
    with usage.module("tools"), pytest.raises(P115Error):
        cookie.download_url(OPEN_PC)
    assert cookie.usage.history(1)[0]["by_module"]["tools"] == dict(requests=1, direct_links=1, bytes_read=0)
    cookie.close()


def test_sync_and_non_115_bytes(tmp_path):
    sync = make_sync(tmp_path, Fake115())
    sync.run()
    sync._fetch_to("https://cdn.115.test/nfo", tmp_path / "file.nfo")
    counts = sync.p115.usage.history(1)[0]["by_module"]
    assert list(counts) == ["sync"]
    assert counts["sync"]["requests"] > 0 and counts["sync"]["bytes_read"] >= len(b"<nfo>")
    app, prober, _, _ = make(tmp_path)
    path = strm(tmp_path, "Other", "https://example.org/movie.mkv")
    assert prober.run([str(path)], "manual").done == 1
    assert app.state.usage.history(1)[0]["bytes_read"] == 0


def test_history_retention_restart_clear_and_ttl(tmp_path, monkeypatch):
    c = make_client(tmp_path, {"users": [{"name": "admin", "password": "pw", "admin": True}]})
    st = c.app.state
    ledger = st.usage
    for age in (34, 35):
        st.db.execute("INSERT INTO p115_usage VALUES (?, 'sync', 2, 1, 42)", ((date.today() - timedelta(days=age)).isoformat(),))
    ledger.mark_playback("old", ttl=-1)
    assert not ledger.is_playback_active()
    c.headers.update(admin_headers(c))
    monkeypatch.setattr(st.p115, "download_url", lambda pc, ua: OPEN_CDN)
    assert c.get(f"/d/{OPEN_PC}.mkv", follow_redirects=False).status_code == 302
    assert ledger.active_playbacks() == 1
    ledger.record("disc", requests=1, direct_links=1, bytes_read=20)
    ledger.record("disc", bytes_read=7)
    ledger.record("sync", requests=2, bytes_read=100)
    stop_workers(c.app)
    db = Database(st.db.path)
    assert db.scalar("SELECT COUNT(*) FROM p115_usage") == 3
    assert usage.Usage(db).history(35)[-1]["requests"] == 2
    report = c.get("/web/api/115/usage").json()
    assert len(report["days"]) == 7 and report["days"][0] == report["today"]
    assert report["today"]["bytes_read"] == 127 and report["today"]["requests"] == 3
    assert report["hourly"]["used"] == 0
    for days in (0, 36):
        assert c.get(f"/web/api/115/usage?days={days}").status_code == 422
    ledger.record("tools", requests=1)
    assert c.post("/web/api/115/usage/clear").json() == {"removed": 4}
    assert not ledger.history(1)[0]["by_module"]
    assert db.scalar("SELECT COUNT(*) FROM p115_usage") == 0
