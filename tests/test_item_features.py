"""片名和編號共搜、NFO 篩選、續播顯示與補標同季已看。"""

from embyserver.db import Database
from embyserver.intro import TICK
from fakes import admin_headers
from test_intro import Player, build, episodes
from test_versions import library, movie, pair


def test_search_both_numeric_title_and_exact_tmdb_in_all_versions(tmp_path):
    folder = tmp_path / "movies"
    movie(folder, "A", "1917", "777")
    movie(folder, "B", "同號的電影", "1917")
    movie(folder, "C", "太長", "19170")
    movie(folder, "D", "主版本", "", "tt987")
    movie(folder, "E", "其他版本", "12", "tt987")
    movie(folder, "F", "不該找到", "123")
    c, h, _ = library(tmp_path, folder)

    def search(term):
        r = c.get("/Items", params={"SearchTerm": term, "IncludeItemTypes": "Movie", "Recursive": "true"}, headers=h)
        return {row["Name"] for row in r.json()["Items"]}

    assert search(" 1917 ") == {"1917", "同號的電影"}
    assert search("12") == {"主版本"}
    assert search("777") == {"1917"}
    assert search("其他版本") == {"主版本"}
    assert not search("-12")


def test_nfo_filters_and_removal(tmp_path):
    folder = tmp_path / "movies"
    film = movie(folder, "A")
    movie(folder, "B", "別部電影", "4")
    nfo = film.with_suffix(".nfo")
    nfo.write_text("<movie><title>A</title><tag> 動畫 </tag><tag>A%_B</tag><studio>Pixar</studio>"
                   "<studio>Studio B</studio><mpaa>PG-13</mpaa></movie>")
    c, h, _ = library(tmp_path, folder)

    def find(**params):
        return c.get("/Items", headers=h, params={"Recursive": "true", "IncludeItemTypes": "Movie", **params}).json()["Items"]

    row, = find(Tags="XYZ|動畫", Studios="Studio A,Pixar", OfficialRatings="PG-13|R")
    assert row["Tags"] == ["動畫", "A%_B"]
    assert [t["Name"] for t in row["TagItems"]] == row["Tags"]
    assert [s["Name"] for s in row["Studios"]] == ["Pixar", "Studio B"]
    assert row["OfficialRating"] == "PG-13"
    assert len(find(Tags="A%_B")) == 1
    assert not find(Studios="Pix") and not find(Tags="%") and not find(OfficialRatings="PG")
    assert not find(Tags="動畫", Studios="Missing")
    nfo.write_text("<movie><title>A</title></movie>")
    c.app.state.scanner.scan_paths([str(film)])
    assert not find(Tags="動畫") and not find(Studios="Pixar") and not find(OfficialRatings="PG-13")


def test_hide_from_resume_is_per_user_and_resets_on_start_or_progress(tmp_path):
    app, c = build(tmp_path)
    a, kid = Player(app, c), Player(app, c, "kid")
    uid = app.state.db.scalar("SELECT id FROM users WHERE name='admin'")
    eid = episodes(c, a.h)[0]
    hide = f"/Users/{uid}/Items/{eid}/HideFromResume"
    resume = f"/Users/{uid}/Items/Resume"

    def check(hidden):
        for path in (resume, "/Items?Recursive=true&Filters=IsResumable"):
            rows = c.get(path, headers=a.h).json()["Items"]
            assert [r["Id"] for r in rows] == ([] if hidden else [eid])
        data = c.get(f"/Items/{eid}", headers=a.h).json()["UserData"]
        assert data["HideFromResume"] is hidden and data["PlaybackPositionTicks"] == 35 * TICK
        assert not data["Played"]

    a.progress(eid, 35)
    kid.progress(eid, 15)
    assert c.post(hide, headers=kid.h).status_code == 403
    check(False)
    c.post(hide, headers=a.h)
    check(True)
    assert c.get("/Items?Recursive=true&Filters=IsResumable", headers=kid.h).json()["TotalRecordCount"] == 1
    c.post("/Sessions/Playing/Stopped", headers=a.h, json={"ItemId": eid})
    check(True)
    c.post(hide.lower(), headers=a.h, json={"hide": False})
    check(False)
    c.post(hide, headers=a.h, json={"Hide": True})
    check(True)
    c.post(hide + "?Hide=false", headers=a.h)
    check(False)
    c.post(hide, headers=a.h)
    c.post("/Sessions/Playing", headers=a.h, json={"ItemId": eid})
    check(False)
    c.post(hide, headers=a.h)
    a.progress(eid, 35)
    check(False)


def test_hide_shared_between_versions(tmp_path):
    c, h, uid, first, other = pair(tmp_path)
    c.post("/Sessions/Playing/Progress", json={"ItemId": first["id"], "PositionTicks": 8}, headers=h)
    c.post(f"/Users/{uid}/Items/{other['id']}/HideFromResume", headers=h)
    assert not c.get(f"/Users/{uid}/Items/Resume", headers=h).json()["Items"]
    c.post("/Sessions/Playing", json={"ItemId": other["id"]}, headers=h)
    assert c.get(f"/Users/{uid}/Items/Resume", headers=h).json()["Items"][0]["Id"] == str(first["id"])


def test_auto_mark_only_earlier_regular_episodes_at_stop(tmp_path):
    app, c = build(tmp_path)
    db = app.state.db
    a = Player(app, c)
    first, second, third = episodes(c, a.h)
    kid = admin_headers(c, "kid")
    uid = db.scalar("SELECT id FROM users WHERE name='admin'")
    series = db.get_item(first)["series_id"]
    db.executemany("INSERT INTO items(type,series_id,parent_index_number,index_number) VALUES('Episode',?,?,?)",
                   [(series, 0, 1), (series, 1, 0), (series, 2, 1), (series + 900, 1, 1), (series, 1, 4)])
    db.execute("INSERT INTO user_data(user_id,item_id,is_favorite,play_count,position_ticks) VALUES(?,?,1,3,987)", (uid, first))

    def played():
        return {str(r["item_id"]) for r in db.query("SELECT * FROM user_data WHERE played=1")}

    a.progress(third, 1500, stopped=True)
    assert not played()
    app.state.config.server.auto_mark_previous_watched = True
    app.state.config.server.auto_mark_previous_ratio = 0.6
    a.progress(third, 1800)
    a.progress(third, 1439, stopped=True)
    assert not played()
    db.execute("UPDATE items SET parent_index_number=0 WHERE id=?", (third,))
    a.progress(third, 1500, stopped=True)
    assert not played()
    db.execute("UPDATE items SET parent_index_number=1, runtime_ticks=NULL WHERE id=?", (third,))
    a.progress(third, 1900, stopped=True)
    assert not played()
    db.execute("UPDATE items SET runtime_ticks=? WHERE id=?", (2400 * TICK, third))
    a.progress(third, 1440, stopped=True)
    assert played() == {first, second}
    previous = db.one("SELECT * FROM user_data WHERE item_id=?", (first,))
    assert (previous["is_favorite"], previous["play_count"], previous["position_ticks"]) == (1, 3, 987)
    assert not c.get(f"/Items/{first}", headers=kid).json()["UserData"]["Played"]
    a.progress(third, 2300, stopped=True)
    assert played() == {first, second, third}
    assert db.scalar("SELECT play_count FROM user_data WHERE item_id=?", (first,)) == 3


def test_upgrade_existing_library(tmp_path):
    path = tmp_path / "library.db"
    db = Database(path)
    db.execute("INSERT INTO user_data(user_id,item_id,position_ticks) VALUES('u',42,120)")
    db.execute("ALTER TABLE user_data DROP COLUMN hide_from_resume")
    db.execute("ALTER TABLE items DROP COLUMN tags")
    db.execute("ALTER TABLE items DROP COLUMN studios")
    db.execute("DROP TABLE intro_online")
    db.close()
    db = Database(path)
    assert tuple(db.one("SELECT position_ticks,hide_from_resume FROM user_data")) == (120, 0)
    assert not db.query("SELECT tags,studios FROM items")
    assert not db.query("SELECT miss_until FROM intro_online")
