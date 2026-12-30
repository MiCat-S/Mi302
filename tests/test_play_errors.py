"""播放失敗：短連結和媒體項目合併、分組、重試和自動清除。"""

import sqlite3
from pathlib import Path
from unittest.mock import Mock

import pytest

from embyserver import play_errors
from embyserver.db import Database
from embyserver.p115 import PLAIN_UA, P115Error, P115NotFound, P115Throttled
from fakes import admin_headers, make_client, touch

URL = "/web/api/play-errors"
CDN = "https://cdn.example.test/test.mkv"
PC1, PC2, PC3 = "a" * 17, "b" * 17, "c" * 17


@pytest.fixture
def library(tmp_path, monkeypatch):
    tv = tmp_path / "tv"
    for n, pc in enumerate((PC1, PC2), 1):
        touch(tv / f"Dark/Dark.S01E{n:02}.strm", f"http://testserver/d/{pc}.mkv")
    touch(tmp_path / "movies/Film.strm", "# 沒有網址")
    c = make_client(tmp_path, {
        "users": [{"name": "admin", "password": "pw", "admin": True}, {"name": "kid", "password": "pw"}],
        "libraries": [{"name": "劇集", "type": "tvshows", "paths": [str(tv)]},
                      {"name": "電影", "type": "movies", "paths": [str(tmp_path / "movies")]}],
        "p115": {"cookies": "UID=1"}, "mediainfo": {"enabled": False},
    })
    st = c.app.state
    st.scanner.scan_all()
    fetch = Mock(side_effect=P115NotFound("文件不存在 api_key=secret"))
    monkeypatch.setattr(st.p115, "_fetch_download_url", fetch)
    c.headers.update(admin_headers(c))
    return c, st, fetch


@pytest.mark.parametrize("exc,reason", [
    (P115Throttled("115 登入失效"), "auth"), (P115Error("尚未登入 115"), "auth"),
    (P115Throttled("HTTP 429"), "throttled"), (P115Error("115 限流"), "throttled"),
    (P115Error("文件不存在"), "not_found"), (P115NotFound("已移除"), "not_found"),
    (P115Error("pickcode 無效"), "not_found"), (P115Error("網路逾時"), "other"),
])
def test_reason(exc, reason):
    assert play_errors.reason_code(exc) == reason


def test_short_link_merges_ignores_and_success_clears(library, monkeypatch):
    c, st, fetch = library
    assert c.get(f"/d/{PC1}.mkv").status_code == 502
    [first] = c.get(URL).json()["items"]
    assert first["series_name"] == "Dark" and first["item_id"] and first["path"].endswith("Dark.S01E01.strm")
    assert first["message"] == "文件不存在 api_key=***" and first["reason_code"] == "not_found"
    assert first["count"] == 1 and first["first_at"] == first["last_at"]
    url = f"{URL}/{first['id']}/ignore"
    assert c.post(url, json={"ignored": True}).json()["ignored"]
    stream = f"/videos/{first['item_id']}/stream.mkv"
    monkeypatch.setattr(st.p115, "download_url", Mock(side_effect=P115Error("尚未登入 115")))
    assert c.get(stream).status_code == 502
    hidden = c.get(URL).json()
    assert hidden["total"] == 0 and hidden["counts"]["ignored"] == 1
    [again] = c.get(URL + "?show_ignored=true").json()["items"]
    assert (again["count"], again["id"], again["reason_code"], again["ignored"]) == (2, first["id"], "auth", 1)
    assert again["first_at"] == first["first_at"]
    assert c.post(url, json={"ignored": False}).status_code == 200
    assert c.get(URL).json()["counts"]["by_reason"]["auth"] == 1
    monkeypatch.setattr(st.p115, "download_url", Mock(return_value=CDN))
    assert c.get(stream, follow_redirects=False).status_code == 302
    assert c.get(URL).json()["total"] == 0
    assert c.post(url, json={"ignored": False}).status_code == 404
    assert c.post(f"{URL}/{first['id']}/retry").status_code == 404


def test_search_series_and_clear(library):
    c, st, fetch = library
    movie = st.db.scalar("SELECT id FROM items WHERE type='Movie'")
    assert c.get(f"/videos/{movie}/stream.mkv").status_code == 404
    for pc in (PC1, PC1, PC2, PC3):
        assert c.get(f"/d/{pc}.mkv").status_code == 502
    flat = c.get(URL).json()
    assert flat["total"] == 4 and flat["counts"] == {
        "total": 4, "ignored": 0,
        "by_reason": {"not_found": 3, "auth": 0, "throttled": 0, "strm_invalid": 1, "other": 0}}
    assert c.get(URL + "?reason=not_found&limit=1&offset=1").json()["items"] == [flat["items"][1]]
    assert c.get(URL + "?q=s01e02").json()["total"] == 1
    assert c.get(URL + "?q=film").json()["items"][0]["reason_code"] == "strm_invalid"
    assert c.get(URL + "?q=" + PC3.upper()).json()["items"][0]["item_id"] is None
    series = c.get(URL + "?group=series").json()
    assert series["total"] == 3
    [show] = c.get(URL + "?q=dark&group=series&limit=1").json()["items"]
    assert show["episode_count"] == 2 and show["count"] == 3
    assert {e["pickcode"] for e in show["episodes"]} == {PC1, PC2}
    assert c.post(URL + "/clear", json={"reason": "not_found"}).json() == {"removed": 3}
    assert c.post(URL + "/clear", json={"all": True}).json() == {"removed": 1}
    assert c.get(URL).json()["total"] == 0


def test_retry_checks_breaker_and_really_fetches(library):
    c, st, fetch = library
    assert c.get(f"/d/{PC1}").status_code == 502
    [first] = c.get(URL).json()["items"]
    retry = f"{URL}/{first['id']}/retry"
    st.p115.breaker.trip("登入失效", login=True)
    assert not c.post(retry).json()["ok"]
    assert fetch.call_count == 1 and c.get(URL).json()["items"][0]["reason_code"] == "auth"
    st.p115.breaker.login_renewed()
    fetch.side_effect = P115Error("檔案無效 token=secret")
    assert c.post(retry).json() == {"ok": False, "message": "檔案無效 token=***"}
    fetch.assert_called_with(PC1, PLAIN_UA)
    assert c.get(URL).json()["items"][0]["count"] == 3
    fetch.side_effect, fetch.return_value = None, CDN
    assert c.post(retry).json()["ok"] and fetch.call_count == 3
    assert c.get(URL).json()["total"] == 0


def test_invalid_strm_repair_and_scan_cleanup(library):
    c, st, fetch = library
    movie = st.db.one("SELECT * FROM items WHERE type='Movie'")
    assert c.get(f"/videos/{movie['id']}/stream.mkv").status_code == 404
    [first] = c.get(URL).json()["items"]
    retry = f"{URL}/{first['id']}/retry"
    assert not c.post(retry).json()["ok"] and not fetch.called
    Path(movie["path"]).write_text("115://" + PC3)
    fetch.side_effect, fetch.return_value = None, CDN
    assert c.post(retry).json()["ok"]
    fetch.assert_called_once_with(PC3, PLAIN_UA)
    fetch.side_effect = P115Error("檔案不存在")
    assert c.get(f"/d/{PC1}").status_code == 502
    assert c.get(f"/d/{'d' * 17}").status_code == 502
    [item] = c.get(URL + "?q=dark").json()["items"]
    Path(item["path"]).unlink()
    st.scanner.scan_paths([item["path"]])
    [unknown] = c.get(URL).json()["items"]
    assert unknown["item_id"] is None and unknown["pickcode"] == "d" * 17
    st.p115.set_cookies("UID=2")
    fetch.side_effect = None
    assert c.get(f"/d/{unknown['pickcode']}", follow_redirects=False).status_code == 302
    assert c.get(URL).json()["total"] == 0


def test_play_errors_need_admin(library):
    c, st, fetch = library
    kid = admin_headers(c, "kid")
    assert c.get(URL, headers=kid).status_code == 403
    for endpoint in ("1/ignore", "1/retry", "clear"):
        assert c.post(f"{URL}/{endpoint}", headers=kid).status_code == 403


def test_database_upgrade(tmp_path):
    path = tmp_path / "old.db"
    db = Database(path)
    db.execute("INSERT INTO items(name, path) VALUES('舊影片', 'old.strm')")
    db.close()
    with sqlite3.connect(path) as conn:
        conn.executescript("DROP TABLE play_errors; "
                           "DROP INDEX idx_items_pickcode; ALTER TABLE items DROP COLUMN pickcode;")
    conn.close()
    upgraded = Database(path)
    assert upgraded.scalar("SELECT name FROM items WHERE pickcode IS NULL") == "舊影片"
    assert upgraded.scalar("SELECT COUNT(*) FROM play_errors") == 0
