"""單集多版本：以劇、季、集和剪輯分組，播放和刪除仍能精確選檔。"""

from pathlib import Path

import pytest

from embyserver import versions
from embyserver.dto import MediaFile, media_source_id
from embyserver.intro import TICK
from embyserver.moviepilot import library_series
from embyserver.probe_select import ProbeFilter, missing_paths
from embyserver.scanner import Scanner
from embyserver.strm_sync import FULL
from fakes import admin_headers, make_client, touch
from test_library_delete import DELETE, ITEMS, PREVIEW, finished
from test_player_delete import build, item


@pytest.fixture
def show(tmp_path):
    tv = tmp_path / "tv"
    for n in (1, 2):
        for res in (1080, 2160):
            path = tv / "Dark" / f"Dark.S01E0{n}.{res}p.strm"
            touch(path, f"https://cdn.example.org/{n}-{res}.mkv")
            title = "另一個譯名" if n == 1 and res == 2160 else f"第 {n} 集"
            touch(path.with_suffix(".nfo"), f"<episodedetails><title>{title}</title><runtime>40</runtime></episodedetails>")
    c = make_client(tmp_path, {
        "users": [{"name": "admin", "password": "pw", "admin": True}],
        "server": {"auto_mark_previous_watched": True},
        "libraries": [{"name": "劇集", "type": "tvshows", "paths": [str(tv)]}],
        "mediainfo": {"on_demand": False},
    })
    st = c.app.state
    st.scanner.scan_all()
    c.headers.update(admin_headers(c))
    rows = st.db.query("SELECT * FROM items WHERE type='Episode' ORDER BY path")
    assert [r["version_of"] for r in rows] == [None, rows[0]["id"], None, rows[2]["id"]]
    return c, st, rows


def test_grouping_exclusions_and_partial_scan(show):
    c, st, (first, copy, *_) = show
    folder = Path(first["path"]).parent
    separate = ("S01E01.CD1", "S01E01.Part 2", "S01E01-E02", "S01E01E02", "E01-02", "S01E01-S01E02",
                "S01E01.導演剪輯版", "S01E01.未刪減版", "S01E00.A", "S01E00.B", "S02E01", "Bonus", "Extra")
    paths = [touch(folder / f"{stem}.mp4") for stem in separate]
    extended = [touch(folder / f"S01E01.加長版.{res}p.mp4") for res in (1080, 2160)]
    another = touch(folder.parent / "Other" / "S01E01.mp4")
    st.scanner.scan_paths([*paths, *extended, another])
    by_path = {r["path"]: r for r in st.db.query("SELECT * FROM items WHERE type='Episode'")}
    assert all(by_path[p]["version_of"] is None for p in [*paths, another, extended[0]])
    assert by_path[extended[1]]["version_of"] == by_path[extended[0]]["id"]
    assert by_path[copy["path"]]["version_of"] == first["id"]
    assert not versions.MULTI_EP_RE.search("Dark.S01E01-4K")
    assert not versions.MULTI_EP_RE.search("Dark.S01E01-720p")
    touch(Path(copy["path"]).with_suffix(".nfo"), "<episodedetails><episode>3</episode></episodedetails>")
    st.scanner.scan_paths([copy["path"]])
    assert st.db.get_item(copy["id"])["version_of"] is None


def test_missing_numbers_and_library_boundaries(show):
    _, st, (first, copy, *_) = show
    with st.db.transaction() as conn:
        for col, value in (("series_id", None), ("parent_index_number", None), ("index_number", None),
                           ("index_number", -1), ("library_id", 999)):
            conn.execute(f"UPDATE items SET {col}=? WHERE id=?", (value, copy["id"]))
            versions.rebuild(conn)
            assert conn.execute("SELECT version_of FROM items WHERE id=?", (copy["id"],)).fetchone()[0] is None
            conn.execute(f"UPDATE items SET {col}=? WHERE id=?", (first[col], copy["id"]))
        conn.execute("UPDATE items SET parent_index_number=0 WHERE type='Episode'")
        versions.rebuild(conn)
        assert conn.execute("SELECT version_of FROM items WHERE id=?", (copy["id"],)).fetchone()[0] == first["id"]


def test_episode_lists_counts_next_up_resume_and_played(show):
    c, st, (first, copy, second, other) = show
    series, season = first["series_id"], first["season_id"]
    uid = st.db.scalar("SELECT id FROM users")
    base = f"/Users/{uid}"
    url = f"/Shows/{series}/Episodes?SeasonId={season}&Fields=MediaSources"
    ids = [str(first["id"]), str(second["id"])]
    for path in (url, "/Items?Recursive=true&IncludeItemTypes=Episode&Fields=MediaSources"):
        result = c.get(path).json()
        assert result["TotalRecordCount"] == 2 and [e["Id"] for e in result["Items"]] == ids
        assert [len(e["MediaSources"]) for e in result["Items"]] == [2, 2]
        assert c.get(path + "&StartIndex=1&Limit=1").json()["Items"][0]["Id"] == ids[1]
    assert [e["Id"] for e in c.get(url + f"&Ids={copy['id']}").json()["Items"]] == [str(copy["id"])]
    assert c.get("/Items/Counts").json()["EpisodeCount"] == 2
    assert [e["Id"] for e in c.get("/Items?SearchTerm=另一个译名").json()["Items"]] == ids[:1]
    assert [e["Id"] for e in c.get(base + "/Items/Latest?IncludeItemTypes=Episode").json()] == [str(series)]
    assert library_series(st.db)[0][0]["seasons"][0]["count"] == 2
    assert set(missing_paths(st.db, ProbeFilter())) == {r["path"] for r in (first, copy, second, other)}

    for row in (first, copy):
        assert c.post("/Sessions/Playing/Progress", json={"ItemId": row["id"], "PositionTicks": 123}).status_code == 204
    assert [e["Id"] for e in c.get(base + "/Items/Resume").json()["Items"]] == ids[:1]
    old = c.get(f"/Items?Ids={copy['id']}&Filters=IsResumable&Fields=MediaSources").json()["Items"][0]
    assert [m["Id"] for m in old["MediaSources"]] == [media_source_id(copy)]
    assert c.post("/Sessions/Playing/Stopped", json={"ItemId": other["id"], "PositionTicks": 1300 * TICK}).status_code == 204
    assert not st.db.scalar("SELECT COUNT(*) FROM user_data WHERE item_id IN (?,?)", (copy["id"], other["id"]))
    assert [e["Id"] for e in c.get("/Shows/NextUp").json()["Items"]] == ids[1:]
    for row in [c.get(f"/Items/{i}").json() for i in (series, season)] + c.get(f"/Items?Ids={series},{season}").json()["Items"]:
        assert row["ChildCount"] == 2 and row["UserData"]["UnplayedItemCount"] == 1
    assert c.post(base + f"/PlayedItems/{season}").json()["Played"]
    assert [r["play_count"] for r in st.db.query("SELECT play_count FROM user_data")] == [1, 1]
    assert c.get(f"/Items/{series}").json()["UserData"]["UnplayedItemCount"] == 0


def test_default_stream_source_selection_and_file_errors(show):
    c, st, (first, copy, *_) = show
    base = f"/Items/{first['id']}"
    stream = f"/Videos/{first['id']}/stream.mkv"
    sources = c.get(base + "/PlaybackInfo").json()["MediaSources"]
    assert [s["Id"] for s in sources] == [media_source_id(copy), media_source_id(first)]
    assert c.get(stream, follow_redirects=False).headers["location"] == Path(copy["path"]).read_text()
    for row in (first, copy):
        params = {"MediaSourceId": media_source_id(row)}
        [selected] = c.post(base + "/PlaybackInfo", json=params).json()["MediaSources"]
        assert selected["ItemId"] == str(row["id"])
        for url in (stream, base + "/Download", selected["DirectStreamUrl"]):
            result = c.get(url, params=params, follow_redirects=False)
            assert result.headers["location"] == Path(row["path"]).read_text()
        touch(Path(row["path"]), "# 無效")
        assert c.get(stream, params=params).status_code == 404
    [failed] = c.get("/web/api/play-errors?group=series").json()["items"]
    assert failed["episode_count"] == 1 and failed["count"] == 2
    assert {r["item_id"] for r in failed["episodes"]} == {first["id"], copy["id"]}


def test_quality_order():
    def file(i, width, hdr, bitrate, size):
        video = {"Type": "Video", "Width": width, "ExtendedVideoType": hdr}
        return MediaFile({"id": i, "path": "test.mp4", "size": size}, {"source": {"MediaStreams": [video], "Bitrate": bitrate}})

    files = [file(1, 1920, "DolbyVision", 999, 999), file(2, 3840, "None", 999, 999),
             file(3, 3840, "Hdr10", 50, 10), file(4, 3840, "HyperLogGamma", 50, 20),
             file(5, 3840, "HDR", 60, 10), file(6, 3840, "Hdr10Plus", 5, 5),
             file(7, 3840, "DolbyVision", 1, 1), file(8, 3840, "HDR 10", 50, 10),
             MediaFile({"id": 9, "path": "Dark.S01E01.4k.HDR10+.mkv", "size": 1}, None),
             MediaFile({"id": 10, "path": "Dark.S01E01.4k.HLG.mkv", "size": 1}, None)]
    assert versions.quality(files[2].info, "S01E01.HDR10+")["hdr"] == "HDR10+"
    assert [f.item["id"] for f in sorted(files, key=lambda f: f.order)] == [7, 6, 9, 5, 4, 3, 8, 10, 2, 1]


def test_shared_intro_learning_online_and_imported_marks(show, monkeypatch):
    c, st, (first, copy, *_) = show
    st.config.intro_online.enabled = True
    queued = []
    monkeypatch.setattr(st.intro.online.queue, "submit", lambda key, unique: queued.append(key))
    assert not st.intro.marks_for(copy, demand=True)
    assert queued == [first["id"]]
    st.intro.online._save(copy["id"], "test", {"intro": (TICK, 30 * TICK)}, 0)
    assert st.db.scalar("SELECT item_id FROM intro_online") == first["id"]
    ids = f"{first['id']},{copy['id']}"
    for row in c.get(f"/Items?Ids={ids}&Fields=Chapters").json()["Items"]:
        assert [ch["StartPositionTicks"] for ch in row["Chapters"]] == [TICK, 30 * TICK]

    chapters = [{"MarkerType": kind, "StartPositionTicks": sec * TICK} for kind, sec in (("IntroStart", 0), ("IntroEnd", 60))]
    st.scanner.media_info.put(first["path"], {"source": {}, "chapters": chapters}, 0, "test")
    for row in (first, copy):
        assert c.get(f"/Episode/{row['id']}/IntroTimestamps").json()["IntroEnd"] == 60
        assert c.get(f"/Items/{row['id']}").json()["Chapters"][1]["StartPositionTicks"] == 60 * TICK

    for row, pos, event in ((first, 5, "Progress"), (copy, 90, "Progress"), (copy, 2300, "Stopped")):
        assert c.post("/Sessions/Playing/" + event, json={"ItemId": row["id"], "PositionTicks": pos * TICK}).status_code == 204
    assert [r["item_id"] for r in st.db.query("SELECT item_id FROM intro_obs")] == [first["id"]] * 2
    for row in (first, copy):
        parts = c.get(f"/MediaSegments/{row['id']}").json()["Items"]
        assert [p["StartTicks"] for p in parts] == [5 * TICK, 2300 * TICK]
    [season] = c.get("/web/api/intro/seasons").json()["items"]
    assert (season["episodes"], season["learned"]) == (2, 1)


@pytest.mark.parametrize("unknown", [0, 1])
def test_credits_when_only_one_version_has_runtime(show, unknown):
    c, st, rows = show
    st.db.execute("UPDATE items SET runtime_ticks=NULL WHERE id=?", (rows[unknown]["id"],))
    assert c.post("/Sessions/Playing/Stopped", json={"ItemId": rows[unknown]["id"], "PositionTicks": 2300 * TICK}).status_code == 204
    for row in rows[:2]:
        credits = c.get(f"/Episode/{row['id']}/Timestamps").json()["Credits"]
        assert credits["Valid"] and credits["IntroStart"] == 2300 and credits["IntroEnd"] == 2400
        [segment] = c.get(f"/MediaSegments/{row['id']}").json()["Items"]
        assert segment["EndTicks"] == 2400 * TICK


def test_upgrade_merges_history_and_rescan_promotes(show):
    c, st, (first, copy, *_) = show
    db = st.db
    uid = db.scalar("SELECT id FROM users")
    db.execute("UPDATE items SET version_of=NULL")
    for n, row in enumerate((first, copy), 1):
        db.execute("INSERT INTO user_data(user_id,item_id,play_count,position_ticks,last_played) VALUES(?,?,?,?,?)",
                   (uid, row["id"], n, 10 * n, str(n)))
        db.execute("INSERT INTO intro_obs VALUES(?,?,'intro',0,?,?)", (row["id"], uid, n * TICK, n))
    db.execute("INSERT INTO intro_online(item_id,miss_until) VALUES(?,123)", (first["id"],))
    st.intro.online._save(copy["id"], "test", {"credits": 2300 * TICK}, 0)
    scanner = Scanner(db, st.config)
    for row in (first, copy):
        if row is copy:
            Path(first["path"]).unlink()
            scanner.scan_all()
        assert db.get_item(row["id"])["version_of"] is None
        [history] = db.query("SELECT item_id,play_count,position_ticks FROM user_data")
        assert tuple(history) == (row["id"], 3, 20)
        [obs] = db.query("SELECT item_id,end_ticks FROM intro_obs")
        assert tuple(obs) == (row["id"], 2 * TICK)
        [online] = db.query("SELECT item_id,credits_start FROM intro_online")
        assert tuple(online) == (row["id"], 2300 * TICK)


@pytest.mark.parametrize("mode", ["player", "web", "episode", "season", "series"])
def test_delete_one_version_or_whole_card(tmp_path, mode):
    c, fake, h = build(tmp_path)
    c.headers.update(h)
    st = c.app.state
    first = item(c, "Episode")
    fake.files.append(dict(fake.file(2), fid=77, n="Dark.S01E01.2160p.mkv", pc="e" * 17))
    assert not st.strm_sync.run(FULL).errors
    st.scanner.scan_all()
    copy = st.db.one("SELECT * FROM items WHERE version_of=?", (first["id"],))
    [series] = c.get(ITEMS + "?type=Series").json()["items"]
    assert series["episodes"] == 3 and series["deletable"]
    season, _ = c.get(ITEMS + "/" + series["id"]).json()["seasons"]
    episode, single = season["episodes"]
    assert "versions" not in single and episode["deletable"]
    assert [v["id"] for v in episode["versions"]] == [str(copy["id"]), str(first["id"])]
    assert all(set(v) == {"id", "name", "file", "size", "deletable", "reason"} and v["deletable"]
               for v in episode["versions"])
    url = "/Items/" + episode["id"]
    assert len(c.get(url + "/DeleteInfo").json()["Paths"]) == 2
    assert c.delete(url, params={"MediaSourceId": "old"}).status_code == 409 and not fake.deleted
    assert c.post("/Sessions/Playing/Progress", json={"ItemId": copy["id"], "PositionTicks": 123}).status_code == 204
    if mode == "player":
        params = {"MediaSourceId": media_source_id(copy)}
        assert len(c.get(url + "/DeleteInfo", params=params).json()["Paths"]) == 1
        assert c.delete(url, params=params).status_code == 204
        assert fake.deleted == ["77"]
        kept = first
    elif mode == "web":
        selected = c.post(PREVIEW, json={"versionIds": [episode["id"]]}).json()
        assert selected["count"] == 1 and selected["paths"][0].endswith("/Dark.S01E01.mkv")
        assert c.post(DELETE, json=selected).status_code == 200
        assert finished(c, h)["deleted"] == 1 and fake.deleted == ["2"]
        kept = copy
    else:
        target = {"episode": episode, "season": season, "series": series}[mode]
        expected = {"episode": {"2", "77"}, "season": {"2", "3", "77"}, "series": {"2", "3", "77", "500"}}[mode]
        selection = {"ids": [target["id"], episode["id"]], "versionIds": [episode["id"], copy["id"]]}
        assert c.post(PREVIEW, json=selection).json()["count"] == len(expected)
        assert c.delete("/Items/" + target["id"]).status_code == 204
        assert sorted(fid for fid in fake.deleted if fid not in {"103", "104", "105"}) == sorted(expected)
        assert not st.db.get_item(first["id"]) and not st.db.get_item(copy["id"])
        return
    assert st.db.get_item(kept["id"])["version_of"] is None
    assert c.get(f"/Items/{kept['id']}").json()["UserData"]["PlaybackPositionTicks"] == 123
    assert st.db.scalar("SELECT COUNT(*) FROM user_data") == 1


def test_local_version_blocks_whole_episode_but_not_selected_file(tmp_path):
    c, fake, h = build(tmp_path)
    c.headers.update(h)
    first = item(c, "Episode")
    local = Path(first["path"]).with_name("Dark.S01E01.720p.mp4")
    touch(local)
    c.app.state.scanner.scan_paths([str(local)])
    season = c.get(f"{ITEMS}/{first['series_id']}").json()["seasons"][0]
    episode = season["episodes"][0]
    assert not season["deletable"] and not episode["deletable"] and "展開" in episode["reason"]
    assert {v["id"] for v in episode["versions"] if v["deletable"]} == {str(first["id"])}
    assert c.post(PREVIEW, json={"ids": [episode["id"]]}).status_code == 409
    url = f"/Items/{first['id']}"
    assert not c.get(url).json()["CanDelete"]
    assert c.delete(url).status_code == 409 and not fake.deleted
    assert c.delete(url, params={"MediaSourceId": media_source_id(first)}).status_code == 204
    assert fake.deleted == ["2"] and local.exists()
