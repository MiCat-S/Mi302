"""播放器明確選過的軌道才記住。下一集、不同版本依特徵選，並保留原始媒體資訊。"""

from pathlib import Path

import pytest

from embyserver import tracks
from embyserver.dto import media_source_id
from fakes import admin_headers, make_client, touch


@pytest.fixture
def series(tmp_path):
    root = tmp_path / "tv"
    for episode in ("01", "02"):
        for version in ("1080p", "2160p"):
            video = root / "Show" / f"Show.S01E{episode}.{version}.mp4"
            touch(video)
            touch(video.with_suffix(".chs.srt"))
            touch(video.with_suffix(".cht.srt"))
    c = make_client(tmp_path, {
        "users": [{"name": "admin", "password": "pw", "admin": True}, {"name": "guest", "password": "pw"}],
        "libraries": [{"name": "劇集", "paths": [str(root)], "type": "tvshows"}],
        "server": {"preferred_zh_subtitle": "chs"},
    })
    c.headers.update(admin_headers(c))
    st = c.app.state
    st.scanner.scan_all()
    rows = st.db.query("SELECT * FROM items WHERE type='Episode' ORDER BY path")
    for i, row in enumerate(rows):
        streams = [
            {"Index": 0, "Type": "Video"},
            {"Index": 1, "Type": "Audio", "Language": "eng", "Codec": "aac", "IsDefault": True},
            {"Index": 2 + i, "Type": "Audio", "Language": "jpn", "Title": "原音", "Codec": "ac3"},
            {"Index": 6, "Type": "Audio", "Language": "jpn", "Title": "講評", "Codec": "ac3"},
            {"Index": 7, "Type": "Subtitle", "Language": "eng", "IsDefault": True},
            {"Index": 8, "Type": "Subtitle", "Language": "chi", "DisplayTitle": "繁體中文"},
        ]
        st.scanner.media_info.put(row["path"], {"source": {"MediaStreams": streams}}, 0, "test")
    return c, st, rows


def test_version_external_track_and_partial_reports(series):
    c, st, (first, copy, second, _) = series
    # 先選主版本的音軌，預設排序第一的另一個版本沒有這個軌號。
    path = f"/Items/{first['id']}/PlaybackInfo"
    result = c.post(path, json={"MediaSourceId": media_source_id(first), "AudioStreamIndex": 2}).json()
    assert result["MediaSources"][0]["DefaultAudioStreamIndex"] == 2
    # 進度回報只改字幕。外掛在下一集多了一支，軌號跟著變。
    assert c.post("/Sessions/Playing/Progress", json={
        "ItemId": first["id"], "MediaSourceId": media_source_id(copy), "SubtitleStreamIndex": 1001,
    }).status_code == 204
    touch(Path(second["path"]).with_suffix(".aaa.srt"))
    url = f"/Items/{second['id']}/PlaybackInfo"
    sources = c.get(url).json()["MediaSources"]
    assert [s["DefaultAudioStreamIndex"] for s in sources] == [5, 4]
    assert [s["DefaultSubtitleStreamIndex"] for s in sources] == [1001, 1002]
    assert all(s["IsDefault"] == (s["Index"] == 1002) for s in sources[1]["MediaStreams"] if s["Type"] == "Subtitle")
    pref = st.db.one("SELECT * FROM user_track_prefs")
    assert pref["audio_lang"] == "jpn" and pref["sub_external"] == 1
    original = st.scanner.media_info.get(second["path"])["source"]["MediaStreams"]
    assert original[4]["IsDefault"] is True
    guest = admin_headers(c, "guest")
    other = c.get(url, headers=guest).json()["MediaSources"][1]
    assert other["DefaultAudioStreamIndex"] == 1 and other["DefaultSubtitleStreamIndex"] == 1001
    assert c.post("/web/api/tracks/clear", headers=guest).status_code == 403
    assert c.post("/web/api/tracks/clear").json() == {"removed": 1}
    assert c.get(url).json()["MediaSources"][1]["DefaultSubtitleStreamIndex"] == 1001


def test_subtitle_off_and_explicit_indices(series):
    c, st, (first, _, second, _) = series
    url = f"/Items/{first['id']}/PlaybackInfo"
    c.post(url, json={"AudioStreamIndex": True, "SubtitleStreamIndex": -1.2})
    c.get(url, params={"SubtitleStreamIndex": 90, "AudioStreamIndex": -1})
    c.get(url, params={"MediaSourceId": "stale", "SubtitleStreamIndex": -1})
    assert st.db.scalar("SELECT COUNT(*) FROM user_track_prefs") == 0
    c.post("/Sessions/Playing/Stopped", json={"ItemId": first["id"], "SubtitleStreamIndex": -1})
    c.post("/Sessions/Playing", json={"ItemId": first["id"], "AudioStreamIndex": 3})
    detail = c.get(f"/Items/{second['id']}").json()
    for ms in detail["MediaSources"]:
        assert "DefaultSubtitleStreamIndex" not in ms
        assert all(not s["IsDefault"] for s in ms["MediaStreams"] if s["Type"] == "Subtitle")
    assert detail["MediaSources"][0]["DefaultAudioStreamIndex"] == 5
    enabled = c.post(url + "?subtitlestreamindex=7").json()["MediaSources"][0]
    assert enabled["DefaultSubtitleStreamIndex"] == 7
    assert st.db.scalar("SELECT sub_off FROM user_track_prefs") == 0


def test_list_prefetch_and_audio_fallback(series, monkeypatch):
    c, st, (first, _, second, _) = series
    c.get(f"/Items/{first['id']}/PlaybackInfo?AudioStreamIndex=3&SubtitleStreamIndex=8")
    calls = []
    original = st.db.query

    def query(sql, *args):
        if "user_track_prefs" in sql:
            calls.append(sql)
        return original(sql, *args)

    monkeypatch.setattr(st.db, "query", query)
    page = c.get(f"/Shows/{first['series_id']}/Episodes?Fields=MediaSources").json()
    assert len(calls) == 1
    assert [r["MediaSources"][0]["DefaultAudioStreamIndex"] for r in page["Items"]] == [3, 5]
    assert all(r["MediaSources"][0]["DefaultSubtitleStreamIndex"] == 8 for r in page["Items"])
    st.db.execute("UPDATE user_track_prefs SET audio_lang='kor', audio_title='韓語'")
    assert c.get(f"/Items/{second['id']}").json()["MediaSources"][0]["DefaultAudioStreamIndex"] == 1


@pytest.mark.parametrize("preferred, expected", [("auto", None), ("chs", 2), ("cht", 3), ("bilingual", 4)])
def test_chinese_subtitles_movie(tmp_path, preferred, expected):
    root = tmp_path / "films"
    touch(root / "Film (2020).mkv")
    c = make_client(tmp_path, {"users": [{"name": "admin", "password": "pw", "admin": True}],
                               "libraries": [{"name": "電影", "paths": [str(root)]}],
                               "server": {"preferred_zh_subtitle": preferred}})
    st = c.app.state
    st.scanner.scan_all()
    row = st.db.one("SELECT * FROM items WHERE type='Movie'")
    streams = [{"Index": 1, "Type": "Subtitle", "Language": "eng", "IsDefault": True},
               {"Index": 2, "Type": "Subtitle", "Language": "zh-Hans"},
               {"Index": 3, "Type": "Subtitle", "DisplayTitle": "繁體中文"},
               {"Index": 4, "Type": "Subtitle", "Language": "chi", "Title": "简英双语"}]
    st.scanner.media_info.put(row["path"], {"source": {"MediaStreams": streams}}, 0, "test")
    result = c.post(f"/Items/{row['id']}/PlaybackInfo", headers=admin_headers(c), json={"SubtitleStreamIndex": -1})
    source = result.json()["MediaSources"][0]
    assert source.get("DefaultSubtitleStreamIndex") == expected
    assert [s["Index"] for s in source["MediaStreams"] if s.get("IsDefault")] == [expected or 1]
    assert st.db.scalar("SELECT COUNT(*) FROM user_track_prefs") == 0


def test_bilingual_path_and_short_tags():
    streams = [{"Type": "Subtitle", "Index": i, "Title": "中文", "Path": f"Film.{tag}.srt"}
               for i, tag in enumerate(("sc", "tc", "chs.eng"))]
    for index, label in enumerate(("chs", "cht", "bilingual")):
        source = {"MediaStreams": streams}
        tracks.apply_preferences(source, None, label)
        assert source["DefaultSubtitleStreamIndex"] == index


def test_settings_save_and_reject_invalid_value(series):
    c, st, _ = series
    path = "/web/api/settings"
    settings = {"preferred_zh_subtitle": "bilingual", "yield_to_playback": False}
    response = c.put(path, json={"server": settings}).json()["server"]
    assert settings.items() <= response.items()
    assert c.put(path, json={"server": {"preferred_zh_subtitle": "de"}}).status_code == 400
    assert st.config.server.preferred_zh_subtitle == "bilingual"
