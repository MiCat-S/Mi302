"""管理員從播放器把影片移到 115 回收站。所有請求都交給假 115。"""

from pathlib import Path

import httpx
import pytest

from embyserver.config_file import render
from embyserver.p115 import P115Error, P115Service
from embyserver.strm_sync import FULL
from fakes import Fake115, admin_headers, make_client, touch


def build(tmp_path, enabled=True, count=2):
    fake = Fake115()
    media = tmp_path / "media"
    fake.dirs.update({104: ("Season 1", 103), 105: ("Season 2", 103)})
    fake.files[1]["cid"] = 104
    for n in range(2, count + 1):
        fake.files.append(dict(fake.file(2), fid=n + 1, n=f"Dark.S01E{n:02d}.mkv", pc=f"{n:017d}"))
    fake.files.append(dict(fake.file(2), cid=105, fid=500, n="Dark.S02E01.mkv", pc="d" * 17))
    fake.export_ok = False
    c = make_client(tmp_path, {
        "server": {"allow_player_delete": True} if enabled else {},
        "users": [{"name": "admin", "password": "pw", "admin": True}, {"name": "kid", "password": "pw"}],
        "api_keys": ["integration"],
        "libraries": [{"name": "劇集", "type": "tvshows", "paths": [str(media / "劇集")]},
                      {"name": "電影", "type": "movies", "paths": [str(media / "電影")]}],
        "p115": {"strm": {"tasks": [{"remote": "/影視", "local": str(media)}], "request_delay": 0,
                          "scan_after_sync": False, "download_metadata": False}},
    })
    st = c.app.state
    st.p115.close()
    st.p115 = st.strm_sync.p115 = P115Service(st.db, initial_cookies="UID=1", transport=httpx.MockTransport(fake.handler))
    assert not st.strm_sync.run(FULL).errors
    st.scanner.scan_all()
    fake.calls.clear()
    return c, fake, admin_headers(c)


def item(c, kind, n=0):
    return c.app.state.db.query("SELECT * FROM items WHERE type=? ORDER BY path", (kind,))[n]


def test_switch_and_admin_only(tmp_path: Path):
    c, fake, h = build(tmp_path, enabled=False)
    st = c.app.state
    url = f"/emby/Items/{item(c, 'Movie')['id']}"
    assert c.delete(url).status_code == 401
    assert not c.get(url, headers=h).json()["CanDelete"]
    assert c.delete(url, headers=h).status_code == 403
    assert "allow_player_delete: false" in render(st.config)
    r = c.put("/web/api/settings", headers=h, json={"server": {"allow_player_delete": True}})
    assert r.json()["server"]["allow_player_delete"] and "allow_player_delete: true" in render(st.config)
    for who, permitted in (("admin", True), ("kid", False)):
        login = c.post("/Users/AuthenticateByName", json={"Username": who, "Pw": "pw"}).json()
        auth = {"X-Emby-Token": login["AccessToken"]}
        user = login["User"]
        assert user["Policy"]["EnableContentDeletion"] is permitted
        assert c.get("/Users/" + user["Id"], headers=auth).json()["Policy"]["EnableContentDeletion"] is permitted
        assert c.get(url, headers=auth).json()["CanDelete"] is permitted
        if not permitted:
            assert c.delete(url, headers=auth).status_code == 403
    key = {"X-Emby-Token": "integration"}
    assert not c.get(url, headers=key).json()["CanDelete"]
    assert c.post(url + "/Delete", headers=key).status_code == 403
    assert c.get(url + "/DeleteInfo", headers=key).status_code == 403
    assert c.get(f"/Items/{item(c, 'CollectionFolder')['id']}", headers=h).json()["CanDelete"] is False
    st.p115.logout()
    assert not c.get(url, headers=h).json()["CanDelete"]
    assert c.delete(url, headers=h).status_code == 403
    assert not fake.calls


def test_movie_info_delete_last_item_and_log(tmp_path: Path):
    c, fake, h = build(tmp_path)
    st = c.app.state
    movie = item(c, "Movie")
    path = Path(movie["path"])
    for suffix in (".nfo", ".zh.srt", "-mediainfo.json"):
        touch(path.parent / (path.stem + suffix))
    url = f"/emby/Items/{movie['id']}"
    info = c.get(url + "/DeleteInfo", headers=h)
    assert info.json()["Paths"] == ["115:/影視/電影/Old Movie (2001).mkv"]
    assert path.is_file() and not fake.deleted
    assert c.delete(url + "?MediaSourceId=wrong", headers=h).status_code == 409
    source_id = c.get(url, headers=h).json()["MediaSources"][0]["Id"]
    r = c.delete(url, params={"MediaSourceId": source_id}, headers=h)
    assert r.status_code == 204, r.text
    assert fake.deleted == ["1"] and path.parent.is_dir() and not list(path.parent.iterdir())
    assert st.db.get_item(movie["id"]) is None and c.delete(url, headers=h).status_code == 404
    assert st.db.one("SELECT * FROM p115_index WHERE file_id=1") is None
    log = c.get("/web/api/deleted?source=player", headers=h).json()
    assert log["total"] == 1 and log["items"][0]["path"] == "/影視/電影/Old Movie (2001).mkv"


def test_season_and_series_only_listed_videos(tmp_path: Path):
    c, fake, h = build(tmp_path)
    st = c.app.state
    series = item(c, "Series")
    season = item(c, "Season")
    special = dict(fake.file(2), fid=777, n="Bonus.mkv", pc="e" * 17)
    fake.files.append(special)  # 115 新增、還沒同步的影片不能跟著刪
    touch(Path(series["path"]) / "tvshow.nfo")
    for kind in ("Series", "Season", "Movie", "Episode"):
        rows = c.get("/Items", params={"Recursive": "true", "IncludeItemTypes": kind}, headers=h).json()["Items"]
        assert rows and all(r["CanDelete"] for r in rows)
    assert not fake.calls  # 逛媒體庫不該請求 115
    r = c.post(f"/Items/{season['id']}/Delete", headers=h)
    assert r.status_code == 204, r.text
    assert set(fake.deleted) == {"2", "3"} and st.db.get_item(season["id"]) is None
    assert st.db.get_item(series["id"]) and item(c, "Episode")["parent_index_number"] == 2
    assert c.delete(f"/Items/{series['id']}", headers=h).status_code == 204
    assert set(fake.deleted) == {"2", "3", "500", "105"}
    assert special in fake.files and st.db.get_item(series["id"]) is None
    st.scanner.scan_all()
    assert not st.db.query("SELECT * FROM items WHERE type IN ('Series','Season','Episode')")


def test_invalid_batch_and_foreign_episode(tmp_path: Path):
    c, fake, h = build(tmp_path)
    st = c.app.state
    series = item(c, "Series")
    movie = item(c, "Movie")
    extra = Path(series["path"]) / "S01E07.strm"
    touch(extra, "http://other/S01E07.mp4")
    st.scanner.scan_all()
    assert not c.get(f"/Items/{series['id']}", headers=h).json()["CanDelete"]
    assert c.delete("/Items", headers=h).status_code == 400
    for bad, status in (("oops", 400), ("999999", 404), (str(series["id"]), 409)):
        assert c.post(f"/Items/Delete?Ids={movie['id']},{bad}", headers=h).status_code == status
    assert not fake.deleted and extra.exists() and Path(movie["path"]).exists()


@pytest.mark.parametrize("change", ["moved", "renamed", "pickcode", "strm", "missing", "ambiguous"])
def test_no_partial_delete_on_stale_selection(tmp_path, change):
    c, fake, h = build(tmp_path)
    st = c.app.state
    episode = item(c, "Episode", 1)
    path = Path(episode["path"])
    if change == "strm":
        path.write_text("http://127.0.0.1:8096/d/" + "z" * 17 + ".mkv")
    elif change == "missing":
        path.unlink()
    elif change == "ambiguous":
        st.db.execute("INSERT INTO p115_index SELECT task,888,0,path FROM p115_index WHERE file_id=3")
    else:
        fake.file(3).update({"moved": {"cid": 105}, "renamed": {"n": "Other.mkv"}, "pickcode": {"pc": "x" * 17}}[change])
    result = c.delete(f"/Items/{item(c, 'Series')['id']}", headers=h)
    assert result.status_code == 409 and not fake.deleted
    assert Path(item(c, "Episode")["path"]).is_file()
    assert st.db.get_item(episode["id"]) and st.db.scalar("SELECT COUNT(*) FROM deleted_log") == 0


def test_upstream_failure_and_lock_release(tmp_path):
    c, fake, h = build(tmp_path)
    st = c.app.state
    episode = item(c, "Episode")
    url = f"/Items/{episode['id']}"
    assert st.reorganizer.hold()
    assert c.delete(url, headers=h).status_code == 409
    st.reorganizer.release()
    st.strm_sync.result.running = True
    assert c.delete(url, headers=h).status_code == 409
    st.strm_sync.result.running = False
    for body in ({"state": False, "error": "拒絕"}, {"state": "0"}, {"state": None}, {}, None):
        def fail(req):
            assert not st.strm_sync._begin(FULL)
            if req.url.path != "/rb/delete":
                return fake.handler(req)
            if body is None:
                raise httpx.ReadTimeout("timeout", request=req)
            return httpx.Response(200, json=body)
        st.p115._client._transport = httpx.MockTransport(fail)
        assert c.delete(url, headers=h).status_code == 502
        assert Path(episode["path"]).exists() and st.db.get_item(episode["id"]) and not fake.deleted

    def success(req):
        response = fake.handler(req)
        return httpx.Response(200, json={"state": "1"}) if req.url.path == "/rb/delete" else response

    st.p115._client._transport = httpx.MockTransport(success)
    assert c.delete(url, headers=h).status_code == 204 and fake.deleted == ["2"]


def test_large_selection_deduplicated_before_batches_and_optional_cleanup_failure(tmp_path):
    c, fake, h = build(tmp_path, count=101)
    season = item(c, "Season")
    episode = item(c, "Episode")
    p115 = c.app.state.p115
    original = p115.folder_for_delete

    def reject_cleanup(path):
        if fake.deleted:
            raise P115Error("列清單失敗")
        return original(path)

    p115.folder_for_delete = reject_cleanup
    result = c.delete(f"/Items?Ids={season['id']},{episode['id']},{season['id']}", headers=h)
    assert result.status_code == 204, result.text
    assert len(fake.deleted) == 101 and len(set(fake.deleted)) == 101
    assert sum(p == "/rb/delete" for p, _ in fake.calls) == 2
    assert not c.app.state.db.get_item(season["id"])


def test_second_batch_fails_only_confirmed_files_removed(tmp_path):
    c, fake, h = build(tmp_path, count=101)
    st = c.app.state
    season = item(c, "Season")
    url = f"/Items/{season['id']}"

    def reject_second(req):
        if req.url.path == "/rb/delete" and fake.deleted:
            return httpx.Response(200, json={"state": False, "error": "拒絕"})
        return fake.handler(req)

    st.p115._client._transport = httpx.MockTransport(reject_second)
    response = c.delete(url, headers=h)
    assert response.status_code == 502 and "100 支" in response.text
    assert len(fake.deleted) == 100 and st.db.scalar("SELECT COUNT(*) FROM deleted_log") == 100
    remaining = st.db.query("SELECT path FROM items WHERE season_id=?", (season["id"],))
    assert len(remaining) == 1 and Path(remaining[0]["path"]).is_file()
    assert st.db.get_item(season["id"])
    st.p115._client._transport = httpx.MockTransport(fake.handler)
    assert c.delete(url, headers=h).status_code == 204 and not st.db.get_item(season["id"])


def test_recycle_only_verified_media_folder_and_keep_other_files(tmp_path):
    c, fake, h = build(tmp_path)
    season = item(c, "Season")
    folder = Path(item(c, "Episode")["path"]).parent
    touch(folder / "poster.jpg")
    fake.files.append(dict(fake.file(2), fid=700, n="poster.jpg"))
    assert c.delete(f"/Items/{season['id']}", headers=h).status_code == 204
    assert set(fake.deleted) == {"2", "3", "104"} and not folder.exists()
    rows = c.get("/web/api/deleted?source=player", headers=h).json()["items"]
    assert rows[0]["is_dir"] and rows[0]["path"] == "/影視/劇集/Dark/Season 1"
    fake.files.append(dict(fake.file(500), fid=701, n="notes.txt"))
    assert c.delete(f"/Items/{item(c, 'Series')['id']}", headers=h).status_code == 204
    assert fake.deleted[-1] == "500" and "105" not in fake.deleted and "103" not in fake.deleted


@pytest.mark.parametrize("change", ["moved", "login"])
def test_moved_folder_after_delete_and_new_login_during_verification(tmp_path, change):
    c, fake, h = build(tmp_path)
    st = c.app.state
    url = f"/Items/{item(c, 'Season')['id']}"
    listing = st.p115.folder_for_delete

    def switched(path):
        result = listing(path)
        st.p115.set_cookies("UID=2")
        return result

    st.p115.folder_for_delete = switched
    assert c.delete(url, headers=h).status_code == 409 and not fake.deleted
    st.p115.set_cookies("UID=1")

    def changed_during_cleanup(path):
        if fake.deleted:
            if change == "login":
                return switched(path)
            fake.dirs[104] = ("Moved", 103)
            fake.dirs[211] = ("Season 1", 103)
        return listing(path)

    st.p115.folder_for_delete = changed_during_cleanup
    assert c.delete(url, headers=h).status_code == 204
    assert set(fake.deleted) == {"2", "3"}


def test_shared_source_in_two_tasks_cannot_remove_another_local_copy(tmp_path):
    c, fake, h = build(tmp_path)
    st = c.app.state
    st.db.execute("INSERT INTO p115_index VALUES(?,1,0,'other.strm')", ("/影視\n" + str(tmp_path / "other"),))
    url = f"/Items/{item(c, 'Movie')['id']}"
    assert not c.get(url, headers=h).json()["CanDelete"]
    assert c.delete(url, headers=h).status_code == 409 and not fake.deleted


@pytest.mark.parametrize("version", ["", "-4K"])
def test_movie_version_and_unrelated_local_sidecars_survive(tmp_path, version):
    c, fake, h = build(tmp_path)
    movie = item(c, "Movie")
    path = Path(movie["path"])
    local = path.parent / (path.stem + version + ".mkv")
    touch(local)
    touch(local.with_suffix(".nfo"))
    touch(path.with_suffix(".nfo"))
    assert c.delete(f"/Items/{movie['id']}", headers=h).status_code == 204
    assert fake.deleted == ["1"] and not path.exists()
    assert path.with_suffix(".nfo").exists() is (not version)
    assert local.exists() and local.with_suffix(".nfo").exists()


@pytest.mark.parametrize("when", ["before", "cleanup"])
def test_partial_115_listing_never_authorizes_cleanup(tmp_path, when):
    c, fake, h = build(tmp_path)
    st = c.app.state
    season = item(c, "Season")
    url = f"/Items/{season['id']}"

    def partial(req):
        if req.url.path == "/files" and bool(fake.deleted) == (when == "cleanup"):
            result = fake.handler(req).json()
            result["count"] += 1
            return httpx.Response(200, json=result)
        return fake.handler(req)

    st.p115._client._transport = httpx.MockTransport(partial)
    result = c.delete(url, headers=h)
    if when == "before":
        assert result.status_code == 502 and not fake.deleted and st.db.get_item(season["id"])
    else:
        assert result.status_code == 204 and set(fake.deleted) == {"2", "3"} and not st.db.get_item(season["id"])
    assert st.db.one("SELECT * FROM p115_index WHERE file_id=104 AND is_dir=1")


def test_player_delete_removes_the_path_from_the_saved_confirmation(tmp_path):
    c, fake, h = build(tmp_path)
    sync = c.app.state.strm_sync
    task = sync.tasks[0]
    movie = item(c, "Movie")
    rel = Path(movie["path"]).relative_to(task.local).as_posix()
    sync._set_held(task, {rel}, 4)
    assert c.delete(f"/Items/{movie['id']}", headers=h).status_code == 204
    assert fake.deleted == ["1"] and not sync._load_held()
