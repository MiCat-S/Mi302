"""設定體檢只查本機狀態，完整體檢才連到模擬的 MoviePilot、qBittorrent。"""

import json
import sys
import time

import httpx
import pytest

from embyserver import diagnostics, play_errors
from embyserver.moviepilot import PLUGIN_API, SYSTEM_ENV_API
from fakes import admin_headers, make_client
from test_qbittorrent import FakeQB


@pytest.fixture
def client(tmp_path):
    c = make_client(tmp_path, {
        "users": [{"name": "admin", "password": "pw", "admin": True}, {"name": "other", "password": "pw"}],
        "mediainfo": {"ffprobe": sys.executable},
        "p115": {"cookies": "UID=1", "strm": {"delete_stale": True, "tasks": [
            {"remote": "/影片", "local": str(tmp_path / "films")}]}},
        "libraries": [{"name": "電影", "paths": [str(tmp_path / "films")]}],
    })
    c.headers.update(admin_headers(c))
    return c


def report(c, online=False):
    res = c.post("/web/api/diagnostics/check") if online else c.get("/web/api/diagnostics")
    assert res.status_code == 200
    data = res.json()
    assert data["online_probed"] == online and data["checked_at"] > 0
    assert set(data["summary"]) == {"ok", "warn", "error", "off"}
    assert sum(data["summary"].values()) == len(data["items"]) == 9
    assert all(i["action_href"].startswith("#") and i["action_label"] and i["detail"] for i in data["items"])
    return {i["id"]: i for i in data["items"]}


def test_quick_local_issues_and_redaction(client, monkeypatch):
    st = client.app.state
    # 任何對外 HTTP 請求都會讓這個測試失敗。
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda *a, **kw: pytest.fail("快速體檢不可連外"))
    results = report(client)
    assert {k for k, v in results.items() if v["status"] == "off"} == {
        "moviepilot", "qbittorrent", "telegram", "intro_online"}
    for key in ("sync", "ffprobe", "p115", "health"):
        assert results[key]["status"] == "ok"
    st.config.libraries.clear()
    st.strm_sync._set_held(st.strm_sync.tasks[0], ["a.strm"])
    st.db.set_meta("p115_missed_sync", json.dumps({"items": [{"remote": "/missed"}], "error": ""}))
    st.p115.breaker.trip("token=hidden")
    st.config.telegram.enabled = True
    st.config.intro_online.enabled = True
    st.config.server.intro_skip = False
    st.intro.online.cooldowns["來源一"] = int(time.time()) + 50
    st.intro.online.last_error = "Bearer hidden"
    st.config.mediainfo.ffprobe = "/no/such/executable"
    st.config.problems.append("https://someone:hidden@host?api_key=hidden")
    for pc in ("a" * 17, "b" * 17):
        play_errors.record(st.db, None, pickcode=pc)
    st.db.execute("UPDATE play_errors SET ignored=1 WHERE pickcode=?", ("a" * 17,))
    results = report(client)
    assert "hidden" not in str(results)
    assert results["p115"]["status"] == "warn" and "限流" in results["p115"]["summary"]
    assert all(s in results["sync"]["detail"] for s in ("不在媒體庫", "待確認", "漏同步"))
    assert results["ffprobe"]["status"] == results["telegram"]["status"] == "error"
    assert "1 筆" in results["health"]["summary"]
    intro = results["intro_online"]
    assert intro["status"] == "warn" and "來源一" in intro["detail"] and "intro_skip" in intro["detail"]
    st.config.telegram.bot_token = "hidden"
    st.config.telegram.chat_id = "123"
    st.notify.last_error = "https://api.telegram.org/bothidden/sendMessage"
    tg = report(client)["telegram"]
    assert tg["status"] == "warn" and "hidden" not in tg["detail"]


def test_socks_dependency_and_proxy_formats(client, monkeypatch):
    cfg = client.app.state.config
    cfg.server.update_proxy = "socks5://user:hidden@localhost:1080"
    cfg.intro_online.proxy = "socks5h://localhost:1080"
    result = report(client)["proxy"]
    assert result["status"] == "ok" and "socksio" in result["detail"] and "hidden" not in str(result)
    monkeypatch.setattr(diagnostics, "find_spec", lambda _: None)
    assert report(client)["proxy"]["status"] == "error"
    cfg.server.update_github_proxy = "socks5://localhost:1080"
    cfg.server.update_proxy = "http://host:bad"
    cfg.telegram.proxy = "https://"
    cfg.intro_online.proxy = "bad://hidden"
    result = report(client)["proxy"]
    assert result["status"] == "error" and "hidden" not in str(result)
    assert all(key in result["detail"] for key in ("update_proxy", "update_github_proxy", "telegram.proxy", "intro_online.proxy"))


def test_online_probes_and_timeout(client, monkeypatch):
    st = client.app.state
    st.config.moviepilot.url = "http://mp.test"
    st.config.moviepilot.api_token = "secret"
    st.config.qbittorrent.url = "http://qb.test"
    st.config.qbittorrent.password = "password"
    qb = FakeQB([], password="password")
    st.qbittorrent._transport = httpx.MockTransport(qb)
    calls = []
    plugin = {"enabled": True}

    def moviepilot(request):
        calls.append(request.url.path)
        return httpx.Response(200, json=plugin if request.url.path == PLUGIN_API + "/status" else {})

    st.moviepilot._transport = httpx.MockTransport(moviepilot)
    report(client)
    assert not calls and not qb.calls
    results = report(client, True)
    assert results["moviepilot"]["status"] == results["qbittorrent"]["status"] == "ok"
    assert calls == [SYSTEM_ENV_API, PLUGIN_API + "/status"]
    assert "/api/v2/auth/login" in [p for p, _ in qb.calls] and "v5.2.2" in results["qbittorrent"]["detail"]
    plugin["self_test"] = ["token=secret"]
    qb.offline = True
    results = report(client, True)
    assert results["moviepilot"]["status"] == "warn" and "secret" not in str(results)
    assert results["qbittorrent"]["status"] == "error"
    monkeypatch.setattr(diagnostics, "PROBE_TIMEOUT", 0.02)
    monkeypatch.setattr(st.moviepilot, "reachable", lambda: time.sleep(0.15))
    assert "逾時" in report(client, True)["moviepilot"]["summary"]


def test_admin_only(client):
    guest = admin_headers(client, "other")
    for method, path in (("GET", "diagnostics"), ("POST", "diagnostics/check"), ("GET", "115/usage"),
                         ("POST", "115/usage/clear"), ("POST", "tracks/clear")):
        assert client.request(method, "/web/api/" + path, headers=guest).status_code == 403
