"""Telegram 通知佇列、115 告警、儲存前測試與設定遮罩。"""

import html
import threading
from pathlib import Path

import httpx
import pytest

from embyserver import logs
from embyserver.config import StrmTask, load_config
from embyserver.p115_open import P115OpenAuthError
from embyserver.strm_sync import SyncResult
from fakes import admin_headers, make_client, touch
from test_config_file import base, start, write_yaml


@pytest.fixture
def telegram(tmp_path, monkeypatch):
    raw = {
        "users": [{"name": "admin", "password": "pw", "admin": True}, {"name": "kid", "password": "pw"}],
        "telegram": {"enabled": True, "bot_token": "1:saved", "chat_id": -88},
        "libraries": [{"name": "電影", "type": "movies", "paths": [str(tmp_path / "movies")]},
                      {"name": "劇集", "type": "tvshows", "paths": [str(tmp_path / "tv")]}],
    }
    calls = []

    def post(url, **kw):
        if kw["files"]:
            kw["image"] = kw["files"]["photo"].read()
        calls.append((url, kw))
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(httpx, "post", post)
    c = make_client(tmp_path, raw)
    return c.app.state, c, admin_headers(c), calls


def test_admin_test_overrides_and_redaction(telegram, monkeypatch, caplog):
    st, c, h, calls = telegram
    url = "/web/api/notify/test"
    status = "/web/api/notify/status"
    st.config.server.update_proxy = "http://update:7890"
    st.config.telegram.enabled = False
    assert c.get(status).status_code == 401
    assert c.post(url, headers=admin_headers(c, "kid")).status_code == 403
    assert not c.post(url, headers=h, json={"proxy": "bad"}).json()["ok"]
    assert c.post(url, headers=h, json={"bot_token": "2:temp", "chat_id": 123, "proxy": "https://temp"}).json()["ok"]
    assert c.post(url, headers=h).json()["ok"]
    assert [u for u, _ in calls] == [f"https://api.telegram.org/bot{k}/sendMessage" for k in ("2:temp", "1:saved")]
    assert [kw["data"]["chat_id"] for _, kw in calls] == ["123", "-88"]
    assert [kw["proxy"] for _, kw in calls] == ["https://temp", "http://update:7890"]
    state = c.get(status, headers=h).json()
    assert state["sent"] == 2 and state["last_sent_at"] and state["configured"] and not state["enabled"]
    assert st.config.telegram.bot_token == "1:saved" and not st.config.telegram.proxy

    def fail(url, **kw):
        raise httpx.ConnectError(url)

    monkeypatch.setattr(httpx, "post", fail)
    result = c.post(url, headers=h, json={"bot_token": "********"}).json()
    state = c.get(status, headers=h).json()
    assert state["failed"] == 1 and not result["ok"] and result["message"] == state["last_error"]
    assert "1:saved" not in str(state) + caplog.text
    assert "saved" not in logs.redact(calls[1][0] + "?introdb_key=saved&bot_token=saved Bearer saved")


def test_only_new_alerts(telegram, tmp_path, monkeypatch):
    st, c, h, calls = telegram
    breaker = st.p115.breaker
    for _ in range(2):
        breaker.inspect(status=429)
        breaker.inspect(data={"error": "请重新登录"})
    breaker.login_renewed()
    breaker.inspect(data={"error": "请重新登录"})
    op = st.p115.open
    op._store_token("app", {"access_token": "a", "refresh_token": "r"})
    monkeypatch.setattr(op._client, "post", lambda *a, **kw: httpx.Response(200, json={"state": 0, "code": 40140119}))
    for _ in range(2):
        with pytest.raises(P115OpenAuthError):
            op.access_token(rejected="a")
    task = StrmTask("/remote", str(tmp_path))
    st.strm_sync._set_held(task, ["1", "2"])
    st.strm_sync._set_held(task, ["2", "1"], total=99)
    st.strm_sync._set_held(task, ["3"])
    assert not st.notify.queue.workers.join(2)
    texts = [kw["data"]["text"] for _, kw in calls]
    assert len(texts) == 6
    assert [sum(key in t for t in texts) for key in ("限流", "Cookie", "開放平台", "待確認刪除")] == [1, 2, 1, 2]
    st.config.telegram.notify_alerts = False
    st.strm_sync._set_held(task, ["4"])
    assert not st.notify.queue and len(calls) == 6


def test_sync_groups_series_favorites_and_photo(telegram, tmp_path, monkeypatch):
    st, c, h, calls = telegram
    waits = []
    monkeypatch.setattr(st.notify.queue.workers, "wait", lambda seconds: waits.append(seconds))
    show = tmp_path / "tv" / "Show"
    touch(show / "tvshow.nfo", "<tvshow><title>A &amp; B &lt;新&gt;</title></tvshow>")
    touch(show / "poster.jpg", "fake image")
    paths = [touch(show / f"S01E{n:02d}.strm", "http://x/a") for n in (5, 6, 7, 8, 10)]
    paths += [touch(show / "S02E01.strm"), touch(tmp_path / "tv" / "Other" / "S01E01.strm")]
    paths += [touch(tmp_path / "movies" / f"Film.{n}.strm") for n in (1080, 2160)]
    for path in paths[-2:]:
        touch(Path(path).with_suffix(".nfo"), "<movie><title>Film</title><tmdbid>9</tmdbid></movie>")
    st.scanner.scan_all()
    kid = st.db.scalar("SELECT id FROM users WHERE name='kid'")
    st.db.execute("INSERT INTO user_data(user_id,item_id,is_favorite) SELECT ?,id,1 FROM items WHERE path=?", (kid, str(show)))
    st.config.telegram.added_favorites_only = True
    st.config.telegram.notify_sync_summary = True
    st.strm_sync.on_done(SyncResult(new_files=paths, changed=paths, errors=["bad"]))
    assert not st.notify.queue.workers.join(2)
    assert len(calls) == 3 and waits == [3]
    caption = next(kw for url, kw in calls if url.endswith("/sendPhoto"))
    assert caption["image"] == b"fake image"
    assert "A &amp; B &lt;新&gt;" in caption["data"]["caption"]
    assert "S01E05–E08、S01E10、S02E01" in caption["data"]["caption"]
    texts = [kw["data"].get("text", "") for _, kw in calls]
    assert any("新增 9" in t and "錯誤 1" in t for t in texts)
    assert sum("Film" in t for t in texts) == 1
    st.config.telegram.added_favorites_only = False
    st.config.telegram.notify_sync_summary = False
    st.strm_sync.on_done(SyncResult(new_files=paths[6:7]))
    assert not st.notify.queue.workers.join(2)
    assert "Other" in calls[-1][1]["data"]["text"]
    st.config.telegram.notify_sync_summary = True
    st.strm_sync.on_done(SyncResult())
    st.strm_sync.on_done(SyncResult(errors=["bad"]))
    assert not st.notify.queue.workers.join(2)
    assert len(calls) == 5 and "新增 0" in calls[-1][1]["data"]["text"]


def test_photo_fallback_nonblocking_and_failure(telegram, tmp_path, monkeypatch):
    st, c, h, calls = telegram
    path = touch(tmp_path / "movies" / "X.strm")
    touch(tmp_path / "movies" / "X-poster.jpg")
    touch(tmp_path / "movies" / "X.nfo", "<movie><title>" + "圖" * 2000 + "</title></movie>")
    started, release = threading.Event(), threading.Event()

    def fake(url, **kw):
        calls.append((url, kw))
        started.set()
        release.wait(3)
        return httpx.Response(400 if kw["files"] else 200, json={"ok": True})

    monkeypatch.setattr(httpx, "post", fake)
    try:
        st.strm_sync.on_done(SyncResult(new_files=[path], changed=[path]))
        assert started.wait(1) and len(st.notify.queue) == 1
    finally:
        release.set()
    assert not st.notify.queue.workers.join(2)
    assert [u.split("/")[-1] for u, _ in calls] == ["sendPhoto", "sendMessage"]
    assert len(html.unescape(calls[0][1]["data"]["caption"])) == 1024
    assert st.notify.status()["sent"] == 1 and not st.notify.status()["failed"]
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: httpx.Response(401))
    st.notify.alert("告警")
    assert not st.notify.queue.workers.join(2)
    assert st.notify.status()["failed"] == 1 and "401" in st.notify.status()["last_error"]


def test_settings_hot_reload_mask_and_validation(tmp_path):
    path = tmp_path / "config.yaml"
    write_yaml(path, base(tmp_path))
    c = start(path)
    h = admin_headers(c)
    url = "/web/api/settings"
    values = {"server": {"auto_mark_previous_watched": True, "auto_mark_previous_ratio": 0.8},
              "intro_online": {"enabled": True, "theintrodb_key": "a", "introdb_key": "b", "skipdb_key": "c"},
              "telegram": {"bot_token": "1:private", "enabled": True, "chat_id": "-21", "proxy": "http://user:private@p:1"}}
    r = c.put(url, headers=h, json=values)
    assert r.status_code == 200
    view = c.get(url, headers=h).json()
    assert view["telegram"]["bot_token"] == view["telegram"]["proxy"] == "********" and ":private" not in r.text
    assert all(view["intro_online"][key] == "********" for key in ("theintrodb_key", "introdb_key", "skipdb_key"))
    assert c.put(url, headers=h, json=view).status_code == 200
    saved = load_config(str(path))
    assert saved.telegram.proxy == "http://user:private@p:1"
    assert saved.telegram.bot_token == "1:private" and saved.intro_online.introdb_key == "b"
    assert saved.server.auto_mark_previous_ratio == 0.8 and saved.server.auto_mark_previous_watched
    assert c.app.state.notify.status()["enabled"] and c.app.state.intro.online.status()["enabled"]
    for bad in ({"telegram": {"proxy": "bad"}}, {"intro_online": {"proxy": "ftp://host"}},
                {"server": {"auto_mark_previous_ratio": 0.09}}, {"server": {"auto_mark_previous_ratio": 0.96}}):
        assert c.put(url, headers=h, json=bad).status_code == 400
    c.put(url, headers=h, json={"telegram": {"bot_token": ""}})
    assert not c.app.state.notify.status()["configured"]
