"""外掛字幕的版本歸屬、Emby 軌號和實際下載。"""

import shutil
from pathlib import Path

import pytest

from embyserver import subtitles
from fakes import admin_headers, make_client, touch
from test_player_delete import item
from test_versions import library, movie, pair

SRT = "1\n00:00:02,000 --> 00:00:03,500\n第一句\n\n2\n00:00:05,000 --> 00:00:06,250\n第二句\n"


def test_subtitle_tracks_per_source_and_authenticated_delivery(tmp_path):
    c, h, _, first, second = pair(tmp_path)
    folder = Path(first["path"]).parent
    touch(folder / "A.1080p.zh-Hans.forced.srt", SRT)
    touch(folder / "Subs" / "A.1080p.eng.sdh.vtt", "WEBVTT\n")
    touch(folder / "Subtitles" / "B.2160p.cht.default.ASS", "繁體")
    touch(folder / "B.2160p.commentary.ssa", "導演")
    touch(folder / "A.1080p.sup")
    touch(folder / "A.1080p2.srt")
    touch(folder / "unrelated.zh.srt")
    video = {"Type": "Video", "Index": 0, "Width": 1920}
    embedded = {"Type": "Subtitle", "Index": 5, "Language": "eng", "IsExternal": False}
    stale = {"Type": "Subtitle", "Index": 6, "IsExternal": True, "Path": "/old/sub.srt"}
    c.app.state.scanner.media_info.put(first["path"], {"source": {"MediaStreams": [video, embedded, stale]}}, 0, "test")
    url = f"/Items/{first['id']}"
    details = c.get(url, headers=h).json()
    assert details["HasSubtitles"]
    sources = c.get(url + "/PlaybackInfo", headers=h).json()["MediaSources"]
    assert sources == details["MediaSources"]
    high, low = sources
    assert [s["Index"] for s in low["MediaStreams"]] == [0, 5, 1000, 1001]
    assert low["MediaStreams"][:2] == [video, embedded]
    eng, chs = low["MediaStreams"][2:]
    assert eng["Language"] == "eng" and eng["IsHearingImpaired"]
    assert chs["Language"] == "chi" and chs["IsForced"] and "简体中文" in chs["DisplayTitle"]
    assert chs["IsExternal"] and chs["DeliveryMethod"] == "External" and chs["IsTextSubtitleStream"]
    cht, unknown = high["MediaStreams"]
    assert "繁體中文" in cht["DisplayTitle"] and cht["IsDefault"] and cht["Index"] == 1000
    assert "commentary" in unknown["DisplayTitle"]
    for track, content in ((cht, "繁體"), (unknown, "導演"), (eng, "WEBVTT\n"), (chs, SRT)):
        path = track["DeliveryUrl"]
        assert c.get(path).text == content
        bare = path.split("?")[0]
        assert c.get(bare).status_code == 401
        assert c.head("/emby" + bare, headers=h).status_code == 200
        assert c.get(bare.replace("/Videos/", "/Items/"), headers=h).text == content
    assert c.get(chs["DeliveryUrl"].replace(low["Id"], "other")).status_code == 404
    assert c.get(chs["DeliveryUrl"].replace("/1001/", "/5/")).status_code == 404
    assert c.get(chs["DeliveryUrl"].replace(".srt", ".nfo")).status_code == 404
    (folder / "A.1080p.zh-Hans.forced.srt").unlink()
    assert c.get(chs["DeliveryUrl"]).status_code == 404


def test_longer_stem_and_no_directory_listing_for_lists(tmp_path, monkeypatch):
    root = tmp_path / "movie"
    movie(root, "Film")
    movie(root, "Film.4K")
    touch(root / "Film.srt", "first")
    touch(root / "Film.4K.zh-TW.ass", "second")
    c, h, _ = library(tmp_path, root)
    with monkeypatch.context() as patch:
        patch.setattr(subtitles, "_files", lambda _: pytest.fail("列表不應列字幕資料夾"))
        r = c.get("/Items?Recursive=true&IncludeItemTypes=Movie&Fields=MediaSources", headers=h).json()
        assert len(r["Items"][0]["MediaSources"]) == 2
        assert not any(ms["MediaStreams"] for ms in r["Items"][0]["MediaSources"])
    row = r["Items"][0]
    sources = c.get(f"/Items/{row['Id']}/PlaybackInfo", headers=h).json()["MediaSources"]
    assert [len(s["MediaStreams"]) for s in sources] == [1, 1]
    assert [c.get(s["MediaStreams"][0]["DeliveryUrl"]).text for s in sources] == ["second", "first"]


def test_episode_subtitles_and_no_ffmpeg_needed_for_native(tmp_path):
    show = tmp_path / "tv" / "Show"
    touch(show / "Show.S01E01.mp4")
    touch(show / "Show.S01E01.jpn.srt", SRT)
    c = make_client(tmp_path, {"libraries": [{"name": "TV", "paths": [str(show.parent)], "type": "tvshows"}],
                               "users": [{"name": "admin", "password": "pw", "admin": True}],
                               "mediainfo": {"ffprobe": str(tmp_path / "missing" / "ffprobe")}})
    c.app.state.scanner.scan_all()
    h = admin_headers(c)
    episode = item(c, "Episode")
    detail = c.get(f"/Items/{episode['id']}", headers=h).json()
    assert detail["HasSubtitles"] and detail["MediaStreams"][0]["Language"] == "jpn"
    url = detail["MediaStreams"][0]["DeliveryUrl"]
    assert c.get(url).text == SRT
    result = c.get(url.replace(".srt", ".vtt"))
    assert result.status_code == 503 and "ffmpeg" in result.text


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="格式轉換需要 ffmpeg")
def test_subtitle_conversion_and_start_ticks(tmp_path):
    root = tmp_path / "movie"
    movie(root, "Film")
    touch(root / "Film.srt", SRT)
    c, h, _ = library(tmp_path, root)
    url = c.get(f"/Items/{item(c, 'Movie')['id']}", headers=h).json()["MediaStreams"][0]["DeliveryUrl"]
    vtt = url.replace(".srt", ".vtt")
    r = c.get(vtt)
    assert r.status_code == 200 and r.text.startswith("WEBVTT") and "00:02.000" in r.text and "第二句" in r.text
    shifted = c.get(vtt + "&StartPositionTicks=10000000")
    assert "00:01.000 --> 00:02.500" in shifted.text
    assert c.get(vtt.replace("/Stream", "/10000000/Stream")).text == shifted.text
    assert c.get(vtt + "&StartPositionTicks=-1").status_code == 400


def test_first_play_url_survives_media_probe(tmp_path):
    root = tmp_path / "movies"
    path = movie(root, "Film")
    touch(root / "Film.zh_CN-forced.srt", SRT)
    c, h, _ = library(tmp_path, root)
    movie_id = item(c, "Movie")["id"]
    url = f"/Items/{movie_id}/PlaybackInfo"
    track = c.get(url, headers=h).json()["MediaSources"][0]["MediaStreams"][0]
    assert track["IsForced"] and "简体中文" in track["DisplayTitle"]
    info = {"source": {"MediaStreams": [{"Type": "Video", "Index": 0}, {"Type": "Subtitle", "Index": 1}]}}
    c.app.state.scanner.media_info.put(str(path), info, 0, "test")
    assert c.get(track["DeliveryUrl"]).text == SRT
    assert c.get(url, headers=h).json()["MediaSources"][0]["MediaStreams"][-1]["Index"] == track["Index"]


def test_sync_preserves_moves_and_removes_the_matching_subtitle(tmp_path):
    from embyserver.p115 import LIFE_RENAME, LIFE_UPLOAD
    from embyserver.strm_sync import FULL, INCREMENTAL
    from fakes import Fake115, make

    fake = Fake115()
    fake.event(LIFE_UPLOAD, 1)
    sync = make(tmp_path, fake, delete_stale=True)
    sync.run(FULL)
    folder = tmp_path / "media" / "電影"
    original = folder / "Subs" / "Old Movie (2001).zh.srt"
    touch(original, SRT)
    extra = folder / "Subs" / "Old Movie (2001).4K.en.srt"
    touch(extra)
    touch(folder / "Old Movie (2001).4K.mp4")
    sync.run(FULL)
    assert original.exists() and extra.exists()
    fake.file(1)["n"] = "New Movie.mkv"
    fake.event(LIFE_RENAME, 1)
    assert not sync.run(INCREMENTAL).errors
    renamed = original.with_name("New Movie.zh.srt")
    assert not original.exists() and renamed.read_text() == SRT and extra.exists()
    sync.remove_local([1])
    assert not renamed.exists() and extra.exists()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="格式轉換需要 ffmpeg")
@pytest.mark.parametrize("codec,tag,text", [("gbk", "chs", "简体字幕"), ("big5", "zh-TW", "繁體字幕"),
                                          ("utf-16", "eng", "Welcome")])
def test_conversion_of_legacy_text_subtitles(tmp_path, codec, tag, text):
    root = tmp_path / "movie"
    movie(root, "Film")
    raw = SRT.replace("第一句", text).encode(codec)
    (root / f"Film.{tag}.srt").write_bytes(raw)
    c, h, _ = library(tmp_path, root)
    url = c.get(f"/Items/{item(c, 'Movie')['id']}", headers=h).json()["MediaStreams"][0]["DeliveryUrl"]
    assert c.get(url).content == raw
    assert text in c.get(url.replace(".srt", ".vtt")).text
