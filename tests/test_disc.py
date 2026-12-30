"""用自建的光碟目錄、播放清單和節目鏈驗證本機及 115 的探測。"""

import json
import shutil
import subprocess
from pathlib import Path
from struct import pack, pack_into

import pytest

from embyserver import disc
from embyserver.mediainfo import load_sidecar
from test_discfs import B, _iso_record
from test_prober import FakeCDN, _admin, _wait, make, strm


def _track(pid, attributes):
    return pack(">BBHB", 3, 1, pid, len(attributes)) + attributes


def _playlist(clips, marks=(), dv=False):
    stn = bytearray(16)
    stn[4:7] = bytes((1, 1, 1))
    stn[11] = int(dv)
    stn += _track(0x1011, b"\x24\x81\x12\0\0")
    stn += _track(0x1100, b"\x83\x61eng")
    stn += _track(0x1200, b"\x90zho\0")
    pack_into(">H", stn, 0, len(stn) - 2)
    body = bytearray(pack(">IHHH", 0, 0, len(clips), 0))
    for name, start, duration in clips:
        item = bytearray(32)
        item[:9] = f"{name:05}M2TS".encode()
        pack_into(">II", item, 12, start * 45000, (start + duration) * 45000)
        body += pack(">H", len(item) + len(stn)) + item + stn
    pack_into(">I", body, 0, len(body) - 4)
    entries = b"".join(pack(">BBHIHI", 0, 1, i, stamp * 45000, 0xFFFF, 0) for i, stamp in marks)
    return pack(">8sII24x", b"MPLS0300", 40, 40 + len(body)) + body + pack(">IH", len(entries) + 2, len(marks)) + entries


def _ifo():
    data = bytearray(2 * B)
    data[:12] = b"DVDVIDEO-VTS"
    pack_into(">I", data, 0xCC, 1)
    data[0x200] = 0x50  # MPEG-2 PAL
    pack_into(">HBB2s", data, 0x202, 1, 4, 5, b"en")
    pack_into(">HBB2s", data, 0x254, 1, 1, 0, b"zh")
    pack_into(">H10xI", data, B, 1, 16)
    pgc = B + 16
    pack_into(">2xBB4B", data, pgc, 2, 3, 1, 0x20, 0, 0x40)
    pack_into(">HH", data, pgc + 0xE6, 240, 244)
    data[pgc + 240:pgc + 242] = bytes((1, 3))
    for i, minute in enumerate((0x20, 0x25, 0x35)):
        pack_into(">4x4B", data, pgc + 244 + i * 24, 0, minute, 0, 0x40)
    pack_into(">I", data, pgc + 244 + 8, 1)
    return data


def _image(dvd=False, sample=b"selected", dv=False):
    image = bytearray(40 * B)
    image[16 * B:16 * B + 7] = b"\1CD001\1"
    pack_into("<H", image, 16 * B + 128, B)
    image[16 * B + 156:16 * B + 190] = _iso_record(b"\0", 20, B, 2)

    def directory(block, *entries):
        data = b"".join(_iso_record(name.encode(), pos, size or B, 0 if size else 2) for name, pos, size in entries)
        image[block * B:block * B + len(data)] = data

    if dvd:
        directory(20, ("VIDEO_TS", 21, 0))
        directory(21, ("VTS_01_0.IFO;1", 24, 2 * B), ("VTS_01_1.VOB;1", 28, B + len(sample)))
        image[24 * B:26 * B] = _ifo()
        image[29 * B:29 * B + len(sample)] = sample
    else:
        directory(20, ("BDMV", 21, 0))
        directory(21, ("PLAYLIST", 22, 0), ("STREAM", 23, 0))
        playlists = [
            b"MPLS",
            _playlist([(1, 0, 90)]),
            _playlist([(1, 10, 200), (2, 30, 4000)], [(0, 10), (1, 40), (1, 42), (1, 42), (1, 0)], dv),
            _playlist([(1, 0, 3000)] * 2),
        ]
        directory(22, *((f"{i:05}.MPLS;1", 24 + i, len(p)) for i, p in enumerate(playlists)))
        directory(23, ("00001.M2TS;1", 30, 5), ("00002.M2TS;1", 4096, len(sample)))
        for i, playlist in enumerate(playlists):
            image[(24 + i) * B:(24 + i) * B + len(playlist)] = playlist
    return {0: bytes(image), **({} if dvd else {4096 * B: sample})}


def _unreadable(cmd, **kwargs):
    return subprocess.CompletedProcess(cmd, 1, b"", b"invalid sample")


def test_remote_bluray_uses_full_size_title_time_and_clip_chapters(tmp_path):
    app, prober, links, cmds = make(tmp_path)
    size = 50 << 30
    prober.cdn = FakeCDN(size=size, parts=_image(), content_type="application/octet-stream")
    path = strm(tmp_path, "Movie", "http://mi302/d/abcdefghijklmnopq")
    path.with_suffix(".nfo").write_text("<movie><runtime>99</runtime></movie>")
    app.state.scanner.scan_all()
    assert app.state.db.scalar("SELECT runtime_ticks FROM items WHERE type='Movie'") == 99 * 60 * 10_000_000

    def runner(cmd, **kwargs):
        cmds.append(cmd)
        assert Path(cmd[-1]).read_bytes() == b"selected"
        streams = [{"index": 0, "id": "0x1011", "codec_type": "video", "codec_name": "hevc", "pix_fmt": "yuv420p10le",
                    "width": 0, "height": 0, "color_transfer": "unknown"},
                   {"index": 2, "id": "0x1100", "codec_type": "audio", "codec_name": "truehd", "channels": 8}]
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"streams": streams, "format": {"duration": 1}}).encode(), b"")

    prober.runner = runner
    result = prober.run(None, "manual")
    assert result.done == 1, result.errors
    assert app.state.db.scalar("SELECT runtime_ticks FROM items WHERE type='Movie'") == 4200 * 10_000_000
    app.state.scanner.scan_all()
    assert app.state.db.scalar("SELECT runtime_ticks FROM items WHERE type='Movie'") == 4200 * 10_000_000
    assert len(links) == len(cmds) == 1
    assert not Path(cmds[0][-1]).exists()
    assert 1 < len(prober.cdn.requests) <= 5
    # 短連結沒有 .iso，檔頭讀完才認出是光碟，連同第一段都要算在 disc。
    usage = app.state.usage.history(1)[0]["by_module"]
    assert list(usage) == ["disc"] and usage["disc"]["bytes_read"] > 6 << 20
    assert all(r.headers["cookie"] == "UID=1" for r in prober.cdn.requests)
    info = load_sidecar(path)
    assert [c["StartPositionTicks"] / 1e7 for c in info["chapters"]] == [0, 210, 212]
    c, h = _admin(app)
    mid = app.state.db.one("SELECT id FROM items WHERE type='Movie'")["id"]
    item = c.get(f"/Items/{mid}", headers=h).json()
    assert (item["VideoType"], item["IsoType"], item["Container"]) == ("Iso", "BluRay", "iso")
    ms = c.post(f"/Items/{mid}/PlaybackInfo", headers=h).json()["MediaSources"][0]
    assert (ms["Container"], ms["IsoType"], ms["Size"]) == ("iso", "BluRay", size)
    assert ms["RunTimeTicks"] == 4200 * 10_000_000 and ms["Bitrate"] == size * 8 // 4200
    video, audio, sub = ms["MediaStreams"]
    assert (video["Width"], video["Height"], video["BitDepth"], video["VideoRange"]) == (3840, 2160, 10, "HDR 10")
    assert audio["Channels"] == 8 and audio["Language"] == "eng"
    assert (sub["Codec"], sub["Language"], sub["Index"]) == ("PGSSUB", "zho", 3)
    assert c.get(ms["DirectStreamUrl"], headers=h, follow_redirects=False).status_code == 302
    assert len(cmds) == 1


@pytest.mark.parametrize("dvd", [False, True])
def test_local_disc_metadata_when_sample_unreadable(tmp_path, dvd):
    _, prober, links, _ = make(tmp_path, logged_in=False)
    prober.runner = _unreadable
    path = tmp_path / "film.ISO"
    with path.open("wb") as image:
        for offset, data in _image(dvd, dv=True).items():
            image.seek(offset)
            image.write(data)
    info = prober.probe_one(path)
    assert not links
    src = info["source"]
    assert src["Container"] == "iso" and src["Size"] == path.stat().st_size
    video, audio, sub = src["MediaStreams"]
    if dvd:
        assert src["IsoType"] == "Dvd" and src["RunTimeTicks"] == 4800 * 10_000_000
        assert [c["StartPositionTicks"] / 1e7 for c in info["chapters"]] == [0, 2700]
        assert video["Height"] == 576 and audio["Channels"] == 6 and sub["Language"] == "zh"
    else:
        assert video["VideoRange"] == "DolbyVision" and audio["Codec"] == "truehd"
        assert "Profile" not in video and sub["Codec"] == "PGSSUB"


def test_dvd_alternate_angle_does_not_lengthen_chapters():
    data = _ifo()
    data[0x201] = 0x14  # 704 畫素，固定位元率
    pgc = B + 16
    data[pgc + 244] = 0x50
    data[pgc + 244 + 24] = 0xD0
    data[pgc + 244 + 24 + 5] = 0x20
    vob = disc.DiscFile([(None, 0, 3 * B)])
    title = disc._dvd_chain(data, pgc, [vob])
    assert title.offset == B and title.chapters == [0, 20 * 60]
    streams = disc._merge_streams(title.streams, [{"index": 0, "codec_type": "audio", "channels": 0}])
    assert streams[0]["channels"] == 6 and streams[1]["width"] == 704


def test_iso_requires_range_and_cools_down_on_error(tmp_path):
    app, prober, _, cmds = make(tmp_path)
    path = strm(tmp_path, "Movie", "http://example.test/video?file_name=Film%2EISO")
    prober.cdn = FakeCDN(ranged=False)
    assert prober.enqueue(str(path))
    assert _wait(lambda: prober.queue_size() == 0)
    c, h = _admin(app)
    od = c.get("/web/api/mediainfo/status", headers=h).json()["on_demand"]
    assert od["failed"] == 1 and "分段讀取" in od["last_error"]
    assert not prober.enqueue(str(path))
    assert not cmds and len(prober.cdn.requests) == 1 and not load_sidecar(path)
    result = prober.run([str(path)], "manual")
    assert result.failed == 1 and "分段讀取" in result.errors[0]


def test_iso_later_range_throttling_stops_batch(tmp_path):
    app, prober, _, cmds = make(tmp_path)
    cdn = FakeCDN(size=50 << 30, parts=_image())

    def throttle(request):
        if len(cdn.requests) == 1:
            cdn.status = 429
        return cdn(request)

    prober.cdn = throttle
    path = strm(tmp_path, "Movie", "http://mi302/d/abcdefghijklmnopq.iso")
    result = prober.run([str(path)], "manual")
    assert result.errors and app.state.p115.breaker.status()["tripped"]
    assert not cmds and len(cdn.requests) == 2 and not load_sidecar(path)


def test_read_budget_counts_header_sample_and_windows():
    requests = []

    def read(pos, length):
        requests.append((pos, length))
        return bytes(length)

    reader = disc.Reader(read, 50 << 30, bytes(6 << 20))
    assert reader(10000, 40) == bytes(40) and not requests
    with pytest.raises(disc.DiscError, match="上限"):
        reader(8 << 20, 27 << 20)
    assert not requests
    for i in range(47):
        reader((8 + i) << 20, 1)
        reader(((8 + i) << 20) + 2048, 50)
    with pytest.raises(disc.DiscError, match="上限"):
        reader(56 << 20, 1)
    assert len(requests) == 47


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="需要 ffmpeg 和 ffprobe")
def test_real_ffprobe_on_disc_sample(tmp_path):
    sample = tmp_path / "silent.m2ts"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=size=320x240:rate=25",
                    "-t", "1", "-c:v", "mpeg2video", "-mpegts_m2ts_mode", "1", str(sample)], check=True)
    _, prober, _, _ = make(tmp_path)
    prober.runner = subprocess.run
    prober.cfg.ffprobe = shutil.which("ffprobe")
    prober.cdn = FakeCDN(size=50 << 30, parts=_image(sample=sample.read_bytes()))
    path = strm(tmp_path, "Movie", "http://mi302/d/abcdefghijklmnopq.iso")
    src = prober.probe_one(path)["source"]
    video = src["MediaStreams"][0]
    assert video["Codec"] == "mpeg2video" and video["Width"] == 320 and video["Height"] == 240
    assert src["Container"] == "iso" and src["RunTimeTicks"] == 4200 * 10_000_000
