"""電影合併版本、播放指定來源、共用觀看紀錄和選擇性刪除。"""

from pathlib import Path

import pytest

from embyserver.db import Database
from embyserver.dto import media_source_id
from embyserver.scanner import Scanner
from embyserver.strm_sync import FULL
from fakes import admin_headers, make_client, touch
from test_library_delete import DELETE, ITEMS, PREVIEW, finished
from test_player_delete import build, item


def movie(folder, name, title="同部電影", tmdb="123", imdb=""):
    path = folder / (name + ".strm")
    touch(path, "http://cdn.example.org/" + name.replace(" ", "_") + ".mkv")
    touch(path.with_suffix(".nfo"), f"<movie><title>{title}</title><year>2020</year>"
          f"<tmdbid>{tmdb}</tmdbid><imdbid>{imdb}</imdbid></movie>")
    return path


def library(tmp_path, *folders):
    c = make_client(tmp_path, {
        "mediainfo": {"on_demand": False},
        "users": [{"name": "admin", "password": "pw", "admin": True}],
        "libraries": [{"name": d.name, "type": "movies", "paths": [str(d)]} for d in folders],
    })
    c.app.state.scanner.scan_all()
    h = admin_headers(c)
    uid = c.app.state.db.scalar("SELECT id FROM users")
    return c, h, uid


def pair(tmp_path):
    folder = tmp_path / "movies"
    movie(folder, "A.1080p", imdb="tt123")
    movie(folder, "B.2160p", "另一個譯名", "", "tt123")
    c, h, uid = library(tmp_path, folder)
    first, second = (item(c, "Movie", n) for n in (0, 1))
    assert second["version_of"] == first["id"]
    return c, h, uid, first, second


def test_cards_paging_search_counts_and_old_ids(tmp_path):
    c, h, uid, first, second = pair(tmp_path)
    url = "/Items?Recursive=true&IncludeItemTypes=Movie&Fields=MediaSources"
    result = c.get(url, headers=h).json()
    assert result["TotalRecordCount"] == len(result["Items"]) == 1
    row = result["Items"][0]
    assert row["Id"] == str(first["id"]) and len(row["MediaSources"]) == 2
    assert [m["Name"] for m in row["MediaSources"]] == ["B.2160p", "A.1080p"]
    assert not c.get(url + "&StartIndex=1&Limit=1", headers=h).json()["Items"]
    assert c.get(url + "&SearchTerm=另一个译名", headers=h).json()["Items"][0]["Id"] == row["Id"]
    assert c.get(ITEMS + "?q=另一个译名", headers=h).json()["total"] == 1
    assert c.get("/Items/Counts", headers=h).json()["MovieCount"] == 1
    assert c.get("/web/api/scan", headers=h).json()["libraries"][0]["count"] == 1
    assert c.get(f"/Users/{uid}/Views", headers=h).json()["Items"][0]["ChildCount"] == 1
    assert len(c.get(f"/Users/{uid}/Items/Latest", headers=h).json()) == 1
    old = c.get(f"/Items/{second['id']}", headers=h).json()
    assert [m["Id"] for m in old["MediaSources"]] == [media_source_id(second)]
    assert c.get(f"/Items?Ids={second['id']}", headers=h).json()["Items"][0]["Id"] == old["Id"]


def test_select_media_source_stream_and_download(tmp_path):
    c, h, uid, first, second = pair(tmp_path)
    base = f"/Items/{first['id']}"
    for row, width in ((first, 1920), (second, 3840)):
        info = {"source": {"MediaStreams": [{"Type": "Video", "Index": 0, "Width": width, "Codec": "hevc",
                                             "ExtendedVideoType": "DolbyVision"}], "Size": 4 << 30}}
        c.app.state.scanner.media_info.put(row["path"], info, 0, "test")
    sources = c.get(base, headers=h).json()["MediaSources"]
    assert [m["Name"] for m in sources] == ["4K · Dolby Vision · HEVC · 4.0 GB", "1080p · Dolby Vision · HEVC · 4.0 GB"]
    assert c.post(base + "/PlaybackInfo", json={}, headers=h).json()["MediaSources"] == sources
    for row in (first, second):
        key = media_source_id(row)
        selected = {"MediaSourceId": key}
        for result in (c.post(base + "/PlaybackInfo", json=selected, headers=h),
                       c.get(base + "/PlaybackInfo", params=selected, headers=h)):
            assert [m["Id"] for m in result.json()["MediaSources"]] == [key]
        ms = result.json()["MediaSources"][0]
        for url in (ms["DirectStreamUrl"], base + "/Download?MediaSourceId=" + key,
                    f"/Videos/{first['id']}/Stream.mkv?MediaSourceId={key}"):
            r = c.get(url, headers=h, follow_redirects=False)
            assert r.status_code == 302 and r.headers["location"] == Path(row["path"]).read_text()
    for key in ("", "previous-id-before-rename"):
        params = {"MediaSourceId": key}
        assert c.get(base + "/PlaybackInfo", params=params, headers=h).json()["MediaSources"][0]["Id"] == media_source_id(second)
        for url in (base + "/Download", f"/Videos/{first['id']}/stream", f"/Videos/{second['id']}/stream"):
            result = c.get(url, params=params, headers=h, follow_redirects=False)
            assert result.headers["location"] == Path(second["path"]).read_text()


def test_editions_parts_libraries_and_fallback(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    for name in ("Film", "Film.4k", "Film.Extended", "Film.Disc1", "Film.Disc2"):
        movie(a, name)
    movie(b, "Film")
    for folder in (a / "same", a / "other"):
        for name in ("One.720p", "One.1080p"):
            movie(folder, name, "One", "")
    c, h, _ = library(tmp_path, a, b)
    assert c.get("/Items/Counts", headers=h).json()["MovieCount"] == 7
    assert c.app.state.db.scalar("SELECT COUNT(*) FROM items WHERE version_of IS NOT NULL") == 3


def test_shared_progress_favorites_and_partial_scan(tmp_path):
    c, h, uid, first, second = pair(tmp_path)
    api = f"/Users/{uid}"
    assert c.post(api + f"/FavoriteItems/{second['id']}", headers=h).json()["IsFavorite"]
    progress = {"ItemId": str(second["id"]), "PositionTicks": 1234}
    assert c.post("/Sessions/Playing/Progress", json=progress, headers=h).status_code == 204
    current = c.get(api + "/Items/Resume", headers=h).json()["Items"]
    assert len(current) == 1 and current[0]["Id"] == str(first["id"])
    assert current[0]["UserData"]["IsFavorite"] and current[0]["UserData"]["PlaybackPositionTicks"] == 1234
    st = c.app.state
    st.scanner.scan_all()
    assert st.db.scalar("SELECT COUNT(*) FROM user_data") == 1
    assert c.post(api + f"/PlayedItems/{second['id']}", headers=h).json()["Played"]
    assert c.get(f"/Items/{first['id']}", headers=h).json()["UserData"]["PlayCount"] == 1
    assert c.delete(api + f"/PlayedItems/{first['id']}", headers=h).status_code == 200
    c.post("/Sessions/Playing/Stopped", json={**progress, "RunTimeTicks": 1300}, headers=h)
    assert c.get(f"/Items/{second['id']}", headers=h).json()["UserData"]["PlayCount"] == 2
    movie(Path(second["path"]).parent, "B.2160p", "另一個譯名", "999")
    st.scanner.scan_paths([second["path"]])
    assert c.get("/Items/Counts", headers=h).json()["MovieCount"] == 2
    assert st.db.get_item(second["id"])["version_of"] is None
    assert c.get(f"/Items/{second['id']}/PlaybackInfo", headers=h).json()["MediaSources"][0]["Path"].endswith("B.2160p.mkv")


def test_upgrade_preserves_users_and_promotes_after_rescan(tmp_path):
    c, h, uid, first, second = pair(tmp_path)
    st = c.app.state
    db = st.db
    db.execute("DROP INDEX idx_items_version")
    db.execute("ALTER TABLE items DROP COLUMN version_of")
    db.executemany("INSERT INTO user_data(user_id,item_id,play_count,is_favorite,position_ticks,last_played) VALUES(?,?,?,?,?,?)",
                   [(uid, first["id"], 3, 1, 20, "2025"), (uid, second["id"], 2, 0, 30, "2026"),
                    ("other", second["id"], 1, 0, 54, "2024")])
    upgraded = Database(db.path)
    try:
        scanner = Scanner(upgraded, st.config)
        assert upgraded.get_item(second["id"])["version_of"] == first["id"]
        scanner.scan_all()
        Path(first["path"]).unlink()
        scanner.scan_all()
        assert upgraded.get_item(second["id"])["version_of"] is None
        data = upgraded.one("SELECT * FROM user_data WHERE user_id=?", (uid,))
        assert (data["item_id"], data["play_count"], data["position_ticks"], data["is_favorite"]) == (second["id"], 5, 30, 1)
        assert upgraded.scalar("SELECT position_ticks FROM user_data WHERE user_id='other' AND item_id=?", (second["id"],)) == 54
    finally:
        upgraded.close()


@pytest.mark.parametrize("mode", ["player", "web", "all", "changed"])
def test_delete_picked_or_whole_movie(tmp_path, mode):
    c, fake, h = build(tmp_path)
    st = c.app.state
    fake.files.append(dict(fake.file(1), fid=77, n="Old Movie (2001).4K.mkv", pc="e" * 17))
    assert not st.strm_sync.run(FULL).errors
    st.scanner.scan_all()
    first, second = (item(c, "Movie", n) for n in (0, 1))
    assert {first["version_of"], second["version_of"]} == {None, min(first["id"], second["id"])}
    if first["version_of"]:
        first, second = second, first
    uid = st.db.scalar("SELECT id FROM users WHERE name='admin'")
    st.db.execute("INSERT INTO user_data(user_id,item_id,position_ticks,is_favorite) VALUES(?,?,99,1)", (uid, first["id"]))
    url = f"/Items/{first['id']}"
    assert len(c.get(url + "/DeleteInfo", headers=h).json()["Paths"]) == 2
    choice = {"MediaSourceId": media_source_id(first)}
    assert len(c.get(url + "/DeleteInfo", params=choice, headers=h).json()["Paths"]) == 1
    row = c.get(ITEMS + "?type=Movie", headers=h).json()["items"][0]
    assert {v["id"] for v in row["versions"]} == {str(first["id"]), str(second["id"])}
    assert row["deletable"] and all(v["deletable"] for v in row["versions"])
    assert c.post(PREVIEW, json={"versionIds": [item(c, "Episode")["id"]]}, headers=h).status_code == 400
    both = {"ids": [row["id"]], "versionIds": [row["id"]]}
    assert c.post(PREVIEW, json=both, headers=h).json()["count"] == 2
    if mode == "player":
        assert c.delete(url, params=choice, headers=h).status_code == 204
    elif mode == "all":
        assert c.delete(url, headers=h).status_code == 204
        assert set(fake.deleted) == {"1", "77"} and not st.db.get_item(second["id"])
        return
    else:
        selected = c.post(PREVIEW, json=both if mode == "changed" else {"versionIds": [row["id"]]}, headers=h).json()
        if mode == "changed":
            other = Path(second["path"])
            touch(other.with_suffix(".nfo"), "<movie><tmdbid>99</tmdbid></movie>")
            st.scanner.scan_all()
        assert c.post(DELETE, headers=h, json=selected).status_code == 200
        status = finished(c, h)
        if mode == "changed":
            assert status["error"] and not fake.deleted
            return
        assert status["deleted"] == 1
    assert fake.deleted == ["1"] and st.db.get_item(second["id"])["version_of"] is None
    data = c.get(f"/Items/{second['id']}", headers=h).json()["UserData"]
    assert data["IsFavorite"] and data["PlaybackPositionTicks"] == 99


def test_duplicate_cleanup_preserves_one_copy_of_history(tmp_path):
    root = tmp_path / "movies"
    paths = [movie(root, name) for name in ("A", "B", "C")]
    c, h, uid = library(tmp_path, root)
    st = c.app.state
    rows = st.db.query("SELECT * FROM items WHERE type='Movie' ORDER BY id")
    st.db.execute("INSERT INTO user_data(user_id,item_id,played,play_count) VALUES(?,?,1,4)", (uid, rows[0]["id"]))
    copy = {"file_id": 3, "name": "C", "path": "C", "mtime": 1, "keep": 1, "local": str(paths[-1])}
    assert st.dupes._member(copy)["watched"]
    st.dupes._move_user_data(str(paths[0]), str(paths[-1]))
    paths[0].unlink()
    st.scanner.scan_paths([str(paths[0])])
    history = st.db.query("SELECT item_id,play_count FROM user_data")
    assert [tuple(r) for r in history] == [(rows[1]["id"], 4)]
    assert c.get(f"/Items/{rows[2]['id']}", headers=h).json()["UserData"]["Played"]


def test_same_quality_keeps_distinct_labels_and_mixed_card_requires_a_choice(tmp_path):
    c, fake, h = build(tmp_path)
    st = c.app.state
    original = item(c, "Movie")
    local = Path(original["path"]).with_name("Old Movie (2001).1080p.mp4")
    touch(local, "x" * 256)
    st.scanner.scan_all()
    info = {"source": {"Size": 256, "MediaStreams": [{"Type": "Video", "Width": 1920, "Index": 0}]}}
    for path in (original["path"], str(local)):
        st.scanner.media_info.put(path, info, 0, "test")
    row = c.get(ITEMS + "?type=Movie", headers=h).json()["items"][0]
    assert not row["deletable"] and row["reason"]
    assert sorted(v["deletable"] for v in row["versions"]) == [False, True]
    assert len({v["name"] for v in row["versions"]}) == 2
    url = f"/Items/{original['id']}"
    assert not c.get(url, headers=h).json()["CanDelete"]
    assert c.delete(url, headers=h).status_code == 409
    assert c.delete(url, params={"MediaSourceId": "obsolete"}, headers=h).status_code == 409
    assert not fake.deleted
    assert c.delete(url, params={"MediaSourceId": media_source_id(original)}, headers=h).status_code == 204
    assert fake.deleted == ["1"] and local.exists()
