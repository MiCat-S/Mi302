"""管理網頁從媒體庫預覽、確認和停止刪除。與播放器測試共用假 115 和兩個測試媒體庫。"""

import threading
from pathlib import Path

import httpx
import pytest

from fakes import touch
from test_player_delete import build, item

ITEMS = "/web/api/library/items"
DELETE = "/web/api/library/delete"
PREVIEW = DELETE + "/preview"


def preview(c, h, *items):
    r = c.post(PREVIEW, headers=h, json={"ids": [str(i["id"]) for i in items]})
    assert r.status_code == 200, r.text
    return r.json()


def finished(c, h):
    assert not c.app.state.reorganizer.workers.join(5)
    status = c.get(DELETE, headers=h).json()
    assert not status["running"] and not status["stopping"] and status["finished"]
    return status


def test_web_library_search_filters_and_partial_seasons(tmp_path):
    c, fake, h = build(tmp_path, enabled=False)
    series = item(c, "Series")
    extra = Path(series["path"]) / "S01E07.strm"
    touch(extra, "https://other/episode.mp4")
    c.app.state.scanner.scan_all()
    result = c.get(ITEMS + "?limit=1", headers=h).json()
    assert result["total"] == 2 and len(result["items"]) == 1
    assert result["items"] != c.get(ITEMS + "?limit=1&offset=1", headers=h).json()["items"]
    libraries = {r["name"]: r["id"] for r in result["libraries"]}
    assert set(libraries) == {"電影", "劇集"}
    movies = c.get(ITEMS, params={"library": libraries["電影"], "q": "old", "type": "Movie"}, headers=h).json()
    assert movies["total"] == 1 and movies["items"][0]["deletable"]
    assert movies["items"][0]["year"] == 2001 and movies["items"][0]["library"] == "電影"
    assert c.get(ITEMS + "?q=old&type=Series", headers=h).json()["total"] == 0
    show = c.get(ITEMS + "?q=dark", headers=h).json()["items"][0]
    assert show["id"] == str(series["id"]) and show["episodes"] == 4
    assert not show["deletable"] and show["reason"]
    seasons = c.get(ITEMS + "/" + show["id"], headers=h).json()["seasons"]
    assert [(s["index"], s["deletable"]) for s in seasons] == [(1, False), (2, True)]
    assert [(e["index"], e["deletable"]) for e in seasons[0]["episodes"]] == [(1, True), (2, True), (7, False)]
    assert c.get(ITEMS + "/" + movies["items"][0]["id"], headers=h).status_code == 404
    assert not fake.calls
    assert c.post(PREVIEW, headers=h, json={"ids": [show["id"]]}).status_code == 409
    assert preview(c, h, seasons[0]["episodes"][0])["count"] == 1 and not fake.deleted


def test_web_delete_admin_only_and_login(tmp_path):
    c, fake, h = build(tmp_path, enabled=False)
    kid = c.post("/Users/AuthenticateByName", json={"Username": "kid", "Pw": "pw"}).json()["AccessToken"]
    for method, url in ((c.get, ITEMS), (c.get, ITEMS + "/1"), (c.post, PREVIEW),
                        (c.post, DELETE), (c.get, DELETE), (c.post, DELETE + "/stop")):
        assert method(url).status_code == 401
        for token in (kid, "integration"):
            assert method(url, headers={"X-Emby-Token": token}).status_code == 403
    for ids, status in (([], 400), ("1", 400), (["x"], 400), (["999999"], 404)):
        assert c.post(PREVIEW, headers=h, json={"ids": ids}).status_code == status
    assert not fake.calls
    c.app.state.p115.logout()
    result = c.post(PREVIEW, headers=h, json={"ids": [item(c, "Movie")["id"]]})
    assert result.status_code == 409 and result.text.startswith("尚未登入 115")
    assert not c.get(ITEMS, headers=h).json()["items"][0]["deletable"]


def test_web_preview_single_use_and_delete_with_player_disabled(tmp_path):
    c, fake, h = build(tmp_path, enabled=False)
    job = c.get(DELETE, headers=h).json()
    assert not job["running"] and job["finished"] is None and job["total"] == 0
    movie, season, episode = (item(c, k) for k in ("Movie", "Season", "Episode"))
    old = preview(c, h, movie)
    selected = preview(c, h, movie, season, episode, movie)
    assert not fake.deleted and selected["count"] == 3
    assert selected["size"] == sum(fake.file(i)["s"] for i in (1, 2, 3))
    assert len(selected["paths"]) == 3 and "/影視/電影/Old Movie (2001).mkv" in selected["paths"]
    assert c.post(DELETE, headers=h, json=old).status_code == 409
    assert c.post(DELETE, headers=h, json={"ids": [movie["id"]]}).status_code == 409
    assert not fake.deleted
    assert c.post(DELETE, headers=h, json={"preview": selected["preview"]}).status_code == 200
    job = finished(c, h)
    assert not job["error"] and not job["stopped"]
    assert job["checked"] == job["deleted"] == job["total"] == 3 and job["freed"] == selected["size"]
    assert set(fake.deleted) == {"1", "2", "3", "104"} and not Path(movie["path"]).exists()
    assert c.get("/web/api/deleted?source=library", headers=h).json()["total"] == 4
    assert c.get(ITEMS, headers=h).json()["items"][0]["episodes"] == 1
    assert c.post(DELETE, headers=h, json=selected).status_code == 409


@pytest.mark.parametrize("change", ["size", "pickcode", "logout"])
def test_web_revalidates_before_first_batch(tmp_path, change):
    c, fake, h = build(tmp_path)
    selected = preview(c, h, item(c, "Movie"), item(c, "Series"))
    if change == "size":
        fake.file(500)["s"] += 1
    elif change == "pickcode":
        fake.file(500)["pc"] = "x" * 17
    else:
        c.app.state.p115.logout()
    assert c.post(DELETE, headers=h, json=selected).status_code == 200
    job = finished(c, h)
    assert job["error"] and not job["deleted"] and not fake.deleted
    assert Path(item(c, "Movie")["path"]).exists()


def test_web_stop_keeps_confirmed_batch(tmp_path):
    c, fake, h = build(tmp_path, count=101)
    season = item(c, "Season")
    selected = preview(c, h, season)
    sent, reply = threading.Event(), threading.Event()

    def pause(req):
        if req.url.path == "/rb/delete":
            sent.set()
            assert reply.wait(5)
        return fake.handler(req)

    st = c.app.state
    st.p115._client._transport = httpx.MockTransport(pause)
    try:
        assert c.post(DELETE, headers=h, json=selected).status_code == 200 and sent.wait(5)
        assert c.post(PREVIEW, headers=h, json={"ids": [season["id"]]}).status_code == 409
        assert c.delete(f"/Items/{season['id']}", headers=h).status_code == 409
        status = c.post(DELETE + "/stop", headers=h).json()
        assert status["running"] and status["stopping"] and status["checked"] == 101
    finally:
        reply.set()
    status = finished(c, h)
    assert status["stopped"] and not status["error"]
    assert status["deleted"] == len(fake.deleted) == 100 and status["freed"] == fake.file(500)["s"] * 100
    assert st.db.scalar("SELECT COUNT(*) FROM items WHERE season_id=?", (season["id"],)) == 1
    assert preview(c, h, season)["count"] == 1
