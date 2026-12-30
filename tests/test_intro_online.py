"""旁檔、手動、學習與線上快取共用解析。三個來源都用假回應。"""

import json
import threading
import time
from pathlib import Path

import httpx
import pytest

from embyserver.app import stop_workers
from embyserver.intro import TICK
from embyserver.intro_online import MISS_TTL, cooldown_until, parse_marks
from embyserver.mediainfo import sidecar_path
from test_intro import Player, build, episodes, markers


@pytest.fixture
def show(tmp_path, monkeypatch):
    app, c = build(tmp_path)
    st = app.state
    h = Player(app, c).h
    ids = episodes(c, h)
    st.config.mediainfo.on_demand = False
    st.config.intro_online.enabled = True
    st.db.execute("UPDATE items SET provider_ids=? WHERE type='Series'", (json.dumps({"Tmdb": "42", "Imdb": "tt01"}),))
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: pytest.fail("不該查線上庫"))
    return st, c, h, ids


def test_import_priority_all_endpoints(show, monkeypatch):
    st, c, h, (eid, *_) = show
    row = st.db.get_item(eid)
    path = Path(row["path"])
    original = [{"MarkerType": kind, "StartPositionTicks": sec * TICK}
                for kind, sec in [("Chapter", 0), ("IntroStart", 0), ("IntroEnd", 75), ("CreditsStart", 2300)]]
    sidecar_path(path).write_text(json.dumps([{"MediaSourceInfo": {"MediaStreams": []}, "Chapters": original}]))
    st.scanner.scan_paths([str(path)])
    queued = []
    monkeypatch.setattr(st.intro.online.queue, "submit", lambda *a, **kw: queued.append(a))

    def verify(start, end, tail):
        chapters = c.get(f"/Items/{eid}", headers=h).json()["Chapters"]
        assert chapters[0] == original[0]
        assert [(v["MarkerType"], v["StartPositionTicks"] / TICK) for v in chapters[1:]] == (
            ([] if start is None else [("IntroStart", start), ("IntroEnd", end)]) +
            ([] if tail is None else [("CreditsStart", tail)]))
        r = c.get(f"/Episode/{eid}/IntroTimestamps", headers=h)
        assert r.status_code == (404 if start is None else 200)
        both = c.get(f"/Episode/{eid}/Timestamps", headers=h).json()
        assert both["Introduction"]["Valid"] == (start is not None)
        if start is not None:
            assert r.json() == both["Introduction"]
            assert (r.json()["IntroStart"], r.json()["IntroEnd"]) == (start, end)
        assert both["Credits"]["Valid"] == (tail is not None)
        if tail is not None:
            assert both["Credits"]["IntroStart"] == tail
        parts = c.get(f"/MediaSegments/{eid}", headers=h).json()["Items"]
        assert [v["StartTicks"] / TICK for v in parts] == [v for v in (start, tail) if v is not None]

    verify(0, 75, 2300)
    st.db.execute("INSERT INTO intro_online(item_id,intro_start,intro_end,credits_start) VALUES(?,?,?,?)",
                  (eid, TICK, 20 * TICK, 2380 * TICK))
    verify(0, 75, 2300)
    st.intro._save(eid, "u", "intro", 10 * TICK, 90 * TICK)
    verify(10, 90, 2300)
    st.intro.set_manual(row["season_id"], "manual", 5, 60, "none")
    verify(5, 60, None)
    st.intro.set_manual(row["season_id"], "none", credits_mode="manual", credits_tail=45)
    verify(None, None, 2355)
    st.intro.set_manual(row["season_id"], "none", credits_mode="none")
    verify(None, None, None)
    st.intro.clear(include_online=True)
    st.db.execute("DELETE FROM media_info")
    assert markers(c, h, eid) == {}
    assert queued == []


def test_cascade_cache_prefetch_clear_and_prune(show, monkeypatch):
    st, c, h, ids = show
    cfg = st.config.intro_online
    cfg.theintrodb_key, cfg.skipdb_key, cfg.proxy = "a", "c", "http://proxy:123"
    calls = []
    replies = [httpx.Response(404), httpx.Response(200, json={"intro": None, "outro": None}),
               httpx.Response(200, json={"segments": {"intro": {"start_ms": 2500, "end_ms": 34000},
                                                      "outro": {"start_ms": 2300000}}})]

    def fake(url, **kwargs):
        calls.append((url, kwargs))
        return replies.pop(0)

    monkeypatch.setattr(httpx, "get", fake)
    url = "/Items?Fields=Chapters&Ids=" + ",".join(ids)
    c.get(url, headers=h)
    assert calls == [] and not st.intro.online.queue
    assert c.post(f"/Items/{ids[0]}/PlaybackInfo", headers=h).status_code == 200
    assert not st.intro.online.queue.workers.join(2)
    assert [u for u, _ in calls] == ["https://api.theintrodb.org/v4/media", "https://api.introdb.app/segments",
                                    "https://api.skipdb.tv/api/segments"]
    assert [kw["headers"] for _, kw in calls] == [{"Authorization": "Bearer a"}, {}, {"Authorization": "Bearer c"}]
    assert all(kw["proxy"] == cfg.proxy for _, kw in calls)
    assert [kw["params"] for _, kw in calls] == [
        {"tmdb_id": "42", "season": 1, "episode": 1, "duration_ms": 2400000},
        {"imdb_id": "tt01", "season": 1, "episode": 1},
        {"imdb_id": "tt01", "season": 1, "episode": 1, "duration": 2400}]
    assert markers(c, h, ids[0]) == {"IntroStart": 2.5, "IntroEnd": 34, "CreditsStart": 2300}
    assert len(c.get(url, headers=h).json()["Items"][0]["Chapters"]) == 3
    assert len(calls) == 3
    assert c.get("/web/api/intro/status", headers=h).json()["online"]["cached"] == 1
    sid = st.db.get_item(ids[0])["season_id"]
    clear = "/web/api/intro/clear"
    assert c.post(clear, json={"all": True}, headers=h).json()["removed"] == 0
    assert c.post(clear, json={"all": True, "include_online": "false"}, headers=h).status_code == 400
    assert c.post(clear, json={"season_id": sid, "include_online": True}, headers=h).json()["removed"] == 1
    st.db.execute("INSERT INTO intro_online(item_id) VALUES(123456)")
    st.intro.prune()
    assert st.db.scalar("SELECT COUNT(*) FROM intro_online") == 0


def test_source_shapes_and_rate_headers():
    assert parse_marks({"intro": [{"start_ms": None, "end_ms": 50000}], "credits": [{"start_ms": 90000}]},
                       100 * TICK) == {"intro": (0, 50 * TICK), "credits": 90 * TICK}
    assert parse_marks({"intro": {"start_sec": 1.2, "end_sec": 8}, "outro": None}, 0) == {"intro": (12000000, 8 * TICK)}
    assert parse_marks({"segments": {"intro": {"start_ms": 0, "end_ms": 0}, "outro": {"start_ms": 0}}}, 0) == {}
    now = 1700000000
    for headers, delta in [({"Retry-After": "23"}, 23), ({"X-RateLimit-Reset": str(now + 37)}, 37),
                           ({"X-UsageLimit-Reset": "900", "Retry-After": "60"}, 900),
                           ({"X-RateLimit-Reset": "2023-11-14T22:14:20Z"}, 60),
                           ({"Retry-After": "Tue, 14 Nov 2023 22:15:20 GMT"}, 120),
                           ({"Retry-After": "bad"}, 60),
                           ({"Retry-After": "12", "X-UsageLimit-Reset": "900", "X-UsageLimit-Remaining": "5"}, 12)]:
        assert cooldown_until(httpx.Response(429, headers=headers), now) == now + delta
    assert cooldown_until(httpx.Response(200, headers={"X-RateLimit-Reset": "10"}), now) == 0
    assert cooldown_until(httpx.Response(200, headers={"X-RateLimit-Reset": "10", "X-RateLimit-Remaining": "0"}), now) == now + 10


def test_rate_limit_auth_error_and_miss_expiration(show, monkeypatch):
    st, c, h, ids = show
    calls = []
    replies = [httpx.Response(429, headers={"Retry-After": "120"}), httpx.Response(401), httpx.Response(404)]

    def fake(url, **kw):
        calls.append(url)
        return replies.pop(0) if replies else httpx.Response(404)

    monkeypatch.setattr(httpx, "get", fake)
    queue = st.intro.online.queue

    def request(i):
        c.get(f"/Episode/{ids[i]}/Timestamps", headers=h)
        assert not queue.workers.join(2)

    request(0)
    status = st.intro.online.status()
    assert set(status["cooldowns"]) == {"theintrodb", "introdb"} and "401" in status["last_error"]
    request(1)
    assert len(calls) == 4 and "skipdb.tv" in calls[-1]
    assert st.db.scalar("SELECT COUNT(*) FROM intro_online") == 0
    st.intro.online.cooldowns.clear()
    request(2)
    assert st.db.scalar("SELECT miss_until FROM intro_online") >= int(time.time()) + MISS_TTL - 2
    request(2)
    assert len(calls) == 7
    st.db.execute("UPDATE intro_online SET miss_until=1")
    request(2)
    assert len(calls) == 10


def test_queued_once_while_network_blocked_and_stop(show, monkeypatch):
    st, c, h, ids = show
    started, finish = threading.Event(), threading.Event()
    calls = []

    def fake(url, **kw):
        calls.append(url)
        started.set()
        finish.wait(3)
        return httpx.Response(200, json={"intro": [{"end_ms": 30000}]})

    monkeypatch.setattr(httpx, "get", fake)
    q = st.intro.online.queue
    try:
        assert markers(c, h, ids[0]) == {}
        assert started.wait(1)
        assert c.get(f"/Episode/{ids[0]}/IntroTimestamps", headers=h).status_code == 404
        assert c.get(f"/MediaSegments/{ids[1]}", headers=h).json()["Items"] == []
        assert len(q) == 2
        for n in range(62):
            assert q.submit(1000 + n)
        assert not q.submit(9000)
        q.stop()
    finally:
        finish.set()
    stop_workers(c.app)
    assert not q and len(calls) == 1 and not q.submit(7)
