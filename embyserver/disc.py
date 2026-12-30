"""從 ISO 的藍光播放清單或 DVD 節目鏈讀取正片資訊。只取一小段影片交給 ffprobe。"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from struct import error as StructError, unpack_from

from .discfs import Disc, DiscError, DiscFile

log = logging.getLogger(__name__)

MAX_BYTES = 32 << 20
MAX_REQUESTS = 48
_WINDOW = 256 << 10
_SAMPLE = 6 << 20


def is_disc(head: bytes) -> bool:
    return any(head[i + 1:i + 6] in (b"CD001", b"NSR02", b"NSR03") for i in range(16 * 2048, 32 * 2048, 2048))


class Reader:
    """相鄰的目錄、描述區和播放清單一起讀。上限含已讀的檔頭和最後的樣本。"""

    def __init__(self, read: Callable[[int, int], bytes], size: int, head: bytes = b""):
        self.read = read
        self.size = size
        self.windows = [(0, head)] if head else []
        self.used = len(head)

    def __call__(self, offset: int, length: int) -> bytes:
        for start, data in reversed(self.windows):
            if start <= offset and offset + length <= start + len(data):
                return data[offset - start:offset - start + length]
        if len(self.windows) >= MAX_REQUESTS or self.used + length > MAX_BYTES:
            raise DiscError("ISO 探測超過單片上限（32 MiB 或 48 次讀取）")
        count = min(max(_WINDOW, length), self.size - offset, MAX_BYTES - self.used)
        data = self.read(offset, count)
        if len(data) != count:
            raise DiscError("ISO 分段讀取不完整")
        self.used += count
        self.windows.append((offset, data))
        return data[:length]


@dataclass
class _Title:
    duration: float
    chapters: list[float]
    streams: list[dict]
    sample: DiscFile
    offset: int = 0


def _u16(data: bytes, pos: int) -> int:
    return unpack_from(">H", data, pos)[0]


def _u32(data: bytes, pos: int) -> int:
    return unpack_from(">I", data, pos)[0]


def _language(stream: dict, code: bytes) -> None:
    if code.isalpha():
        stream["tags"] = {"language": code.decode("ascii").lower()}


# Blu-ray 播放清單的 PlayItem、STNTable、StreamAttributes、PlayListMark
# https://github.com/lw/BluRay/wiki/PlayItem
_VIDEO = {1: "mpeg1video", 2: "mpeg2video", 0x1B: "h264", 0x20: "h264", 0x24: "hevc", 0xEA: "vc1"}
_AUDIO = {
    3: "mp2", 4: "mp2", 0x80: "pcm_bluray", 0x81: "ac3", 0x82: "dts", 0x83: "truehd",
    0x84: "eac3", 0x85: "dts", 0x86: "dts",
}
_DIMENSIONS = {
    1: (720, 480), 2: (720, 576), 3: (720, 480), 4: (1920, 1080),
    5: (1280, 720), 6: (1920, 1080), 7: (720, 576), 8: (3840, 2160),
}
_RATES = {1: "24000/1001", 2: "24/1", 3: "25/1", 4: "30000/1001", 6: "50/1", 7: "60000/1001"}


def _bd_stream(attr: bytes, dolby: bool) -> dict | None:
    codec = attr[0]
    if codec in _VIDEO:
        fmt, rate = divmod(attr[1], 16)
        stream = {"codec_type": "video", "codec_name": _VIDEO[codec], "r_frame_rate": _RATES.get(rate)}
        if fmt in _DIMENSIONS:
            stream["width"], stream["height"] = _DIMENSIONS[fmt]
            stream["field_order"] = "interlaced" if fmt in (1, 2, 4) else "progressive"
        if codec == 0x24:
            if attr[2] >> 4 == 1:
                stream["color_transfer"] = "smpte2084"
            if dolby or attr[2] >> 4 == 2:
                stream["dolby_vision"] = True
        return stream
    if codec in _AUDIO:
        stream = {"codec_type": "audio", "codec_name": _AUDIO[codec]}
        if codec in (0x85, 0x86):
            stream["profile"] = "DTS-HD HRA" if codec == 0x85 else "DTS-HD MA"
        _language(stream, attr[2:5])
        return stream
    if codec in (0x90, 0x92):
        stream = {"codec_type": "subtitle", "codec_name": "hdmv_pgs_subtitle" if codec == 0x90 else "hdmv_text_subtitle"}
        _language(stream, attr[1:4] if codec == 0x90 else attr[2:5])
        return stream
    return None


def _bd_streams(item: bytes) -> list[dict]:
    pos = 32
    if item[10] & 0x10:  # 多角度只取第一個
        pos += 2 + 10 * (item[pos] - 1)
    table = item[pos:pos + 2 + _u16(item, pos)]
    if len(table) <= 2:
        return []
    streams = []
    pos = 16
    for _ in range(sum(table[4:7])):  # 主畫面、主音軌、字幕
        end = pos + 1 + table[pos]
        entry = table[pos + 1:end]
        pos = end + 1 + table[end]
        stream = _bd_stream(table[end + 1:pos], bool(table[11]))
        if stream:
            if entry[0] == 1:
                stream["id"] = hex(_u16(entry, 1))
            streams.append(stream)
    return streams


def _playlist(data: bytes, files: dict[str, DiscFile]) -> _Title:
    if not data.startswith(b"MPLS"):
        raise ValueError("缺少 MPLS 標頭")
    base, marks = unpack_from(">II", data, 8)
    pos = base + 10
    clips = []
    seen = set()
    duration = 0
    for _ in range(_u16(data, base + 6)):
        length = _u16(data, pos)
        item = data[pos + 2:pos + 2 + length]
        pos += 2 + length
        name = item[:5].decode("ascii") + ".m2ts"
        start, end = unpack_from(">II", item, 12)
        key = (name, start, end)
        if item[5:9] != b"M2TS" or name not in files or end <= start or key in seen:
            raise ValueError("片段缺失、重複或起訖時間不正確")
        seen.add(key)
        clips.append((end - start, name, item, duration - start))
        duration += end - start
    if not clips:
        raise ValueError("播放清單沒有片段")
    chapters = set()
    if marks:
        for mark in range(marks + 6, marks + 6 + 14 * _u16(data, marks + 4), 14):
            kind, index, stamp = unpack_from(">BHI", data, mark + 1)
            if kind == 1 and index < len(clips):
                length, _, item, shift = clips[index]
                if 0 <= stamp - _u32(item, 12) < length:
                    chapters.add((stamp + shift) / 45000)
    _, name, item, _ = max(clips, key=lambda clip: clip[0])
    return _Title(duration / 45000, sorted(chapters), _bd_streams(item), files[name])


def _bluray(playlists: dict[str, DiscFile], files: dict[str, DiscFile]) -> Iterator[_Title]:
    files = {name.lower(): file for name, file in files.items()}
    for name, playlist in sorted(playlists.items()):
        if name.lower().endswith(".mpls"):
            data = playlist.read(0, playlist.size)
            try:
                yield _playlist(data, files)
            except (StructError, IndexError, ValueError) as exc:
                log.debug("略過無法使用的播放清單 %s：%s", name, exc)


# DVD 的 VTSI_MAT、VTS_PGCI 及 PGC。https://dvd.sourceforge.net/dvdinfo/ifo.html
def _dvd_time(data: bytes, pos: int) -> float:
    hour, minute, second, frame = unpack_from("4B", data, pos)

    def bcd(value: int) -> int:
        return (value >> 4) * 10 + (value & 15)

    fps = 25 if frame >> 6 == 1 else 30000 / 1001
    return bcd(hour) * 3600 + bcd(minute) * 60 + bcd(second) + bcd(frame & 63) / fps


def _dvd_streams(data: bytes) -> list[dict]:
    fmt = data[0x201] >> 2 & 3
    height = 576 if data[0x200] & 0x10 else 480
    codec = "mpeg2video" if data[0x200] >> 6 else "mpeg1video"
    streams = [{"codec_type": "video", "codec_name": codec, "width": (720, 704, 352, 352)[fmt],
                "height": height // 2 if fmt == 3 else height}]
    audio = {0: "ac3", 2: "mp2", 3: "mp2", 4: "pcm_dvd", 6: "dts"}
    for i in range(min(8, _u16(data, 0x202))):
        pos = 0x204 + 8 * i
        stream = {"codec_type": "audio", "codec_name": audio.get(data[pos] >> 5), "channels": (data[pos + 1] & 7) + 1}
        _language(stream, data[pos + 2:pos + 4])
        streams.append(stream)
    for i in range(min(32, _u16(data, 0x254))):
        pos = 0x256 + 6 * i
        stream = {"codec_type": "subtitle", "codec_name": "dvd_subtitle"}
        _language(stream, data[pos + 2:pos + 4])
        streams.append(stream)
    return streams


def _dvd_chain(data: bytes, pgc: int, vobs: list[DiscFile]) -> _Title:
    duration = _dvd_time(data, pgc + 4)
    programs, cells = unpack_from("BB", data, pgc + 2)
    program_map, playback = unpack_from(">HH", data, pgc + 0xE6)
    if not (duration and programs and cells and program_map and playback):
        raise ValueError("節目鏈沒有正片")
    first_cells = set(data[pgc + program_map:pgc + program_map + programs])
    elapsed = 0
    chapters = []
    for i in range(cells):
        cell = pgc + playback + 24 * i
        if data[cell] & 0x30 == 0x10 and data[cell] >> 6 in (2, 3):
            continue  # 同一段的其他角度，不重複累計播放時間
        if i + 1 in first_cells and elapsed < duration:
            chapters.append(elapsed)
        elapsed += _dvd_time(data, cell + 4)
    offset = _u32(data, pgc + playback + 8) * 2048
    for vob in vobs:
        if offset < vob.size:
            return _Title(duration, chapters, _dvd_streams(data), vob, offset)
        offset -= vob.size
    raise ValueError("正片起點超出 VOB 範圍")


def _dvd(files: dict[str, DiscFile]) -> Iterator[_Title]:
    files = {name.upper(): file for name, file in files.items()}
    for name, ifo in sorted(files.items()):
        if not re.fullmatch(r"VTS_\d\d_0\.IFO", name):
            continue
        vobs = [files[v] for v in sorted(files) if re.fullmatch(name[:7] + r"[1-9]\.VOB", v)]
        data = ifo.read(0, ifo.size)
        if not vobs or not data.startswith(b"DVDVIDEO-VTS"):
            continue
        try:
            table = _u32(data, 0xCC) * 2048
            count = _u16(data, table)
        except StructError as exc:
            log.debug("略過不完整的 %s：%s", name, exc)
            continue
        for i in range(count):
            try:
                pgc = table + _u32(data, table + 12 + 8 * i)
                yield _dvd_chain(data, pgc, vobs)
            except (StructError, IndexError, ValueError) as exc:
                log.debug("略過 %s 第 %d 條節目鏈：%s", name, i + 1, exc)


def _merge_streams(metadata: list[dict], sampled: list[dict]) -> list[dict]:
    """用封包 ID 配對藍光音軌。DVD 的 IFO 依類型、軌道順序配對。保留樣本中沒出現的字幕。"""
    remaining = list(metadata)
    result = []
    for stream in sampled:
        kind = stream.get("codec_type")
        if kind not in ("video", "audio", "subtitle"):
            continue
        match = next((s for s in remaining if s["codec_type"] == kind
                      and (not s.get("id") or not stream.get("id") or s["id"] == stream["id"])), None)
        if match:
            remaining.remove(match)
            stream = {k: v for k, v in stream.items() if k not in match or v not in (0, None, "", "unknown", "0/0")}
            stream = {**match, **stream, "tags": {**stream.get("tags", {}), **match.get("tags", {})}}
        result.append(stream)
    index = max((s["index"] for s in result), default=-1) + 1
    result.extend(dict(s, index=i) for i, s in enumerate(remaining, index))
    return result


def probe(reader: Reader, sample: Callable[[bytes, str], list[dict]]) -> dict:
    disc = Disc(reader, reader.size)
    playlists = disc.listdir("BDMV/PLAYLIST")
    if playlists:
        iso_type, suffix = "BluRay", ".m2ts"
        titles = _bluray(playlists, disc.listdir("BDMV/STREAM"))
    else:
        iso_type, suffix = "Dvd", ".vob"
        titles = _dvd(disc.listdir("VIDEO_TS"))
    title = max(titles, key=lambda t: t.duration, default=None)
    if not title:
        raise DiscError("ISO 裡找不到可讀的藍光播放清單或 DVD 正片")
    data = title.sample.read(title.offset, _SAMPLE)
    try:
        sampled = sample(data, suffix)
    except RuntimeError as exc:
        if not any(s["codec_type"] == "video" for s in title.streams):
            raise
        log.warning("ISO 影片樣本無法分析，改用光碟記載的串流資訊：%s", exc)
        sampled = []
    streams = _merge_streams(title.streams, sampled)
    if not any(s["codec_type"] == "video" for s in streams):
        raise DiscError("ISO 正片讀不到影像軌")
    return {
        "format": {"format_name": "iso", "size": reader.size, "duration": title.duration},
        "iso_type": iso_type, "streams": streams, "chapters": [{"start_time": t} for t in title.chapters],
    }
