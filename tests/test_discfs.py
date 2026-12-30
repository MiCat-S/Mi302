"""在記憶體組出光碟上的描述與區段，只讀要求的位元組，不需要掛載映像。"""

from struct import pack, pack_into

import pytest

from embyserver.discfs import Disc, DiscError

B = 2048
PART = 300


def _disc(image, reads=None):
    def read(pos, n):
        assert 0 <= pos <= pos + n <= len(image)
        if reads is not None:
            reads.append((pos, n))
        return bytes(image[pos:pos + n])

    return Disc(read, len(image))


def _iso_record(name, block, size, flags=0):
    rec = bytearray(33 + len(name) + (len(name) % 2 == 0))
    rec[0] = len(rec)
    pack_into("<I", rec, 2, block)
    pack_into("<I", rec, 10, size)
    rec[25] = flags
    rec[32] = len(name)
    rec[33:33 + len(name)] = name
    return rec


def _iso():
    image = bytearray(36 * B)
    image[16 * B:16 * B + 7] = b"\0CD001\1"  # 開機描述在主磁碟區描述之前
    image[17 * B:17 * B + 7] = b"\1CD001\1"
    pack_into("<H", image, 17 * B + 128, B)
    root = _iso_record(b"\0", 20, B, 2)
    image[17 * B + 156:17 * B + 190] = root
    entries = root + _iso_record(b"VIDEO_TS", 22, 2 * B, 2)
    image[20 * B:20 * B + len(entries)] = entries
    first = _iso_record(b"SUBDIR", 24, B, 2) + _iso_record(b"VTS_01_1.VOB;1", 28, B, 128)
    second = _iso_record(b"VTS_01_1.VOB;1", 32, 3)
    image[22 * B:22 * B + len(first)] = first
    image[23 * B:23 * B + len(second)] = second
    image[29 * B - 3:29 * B] = b"end"
    image[32 * B:32 * B + 3] = b"DVD"
    return image


def test_iso_skips_sector_padding_and_joins_file_sections():
    reads = []
    disc = _disc(_iso(), reads)
    assert disc.listdir("BDMV/PLAYLIST") == {}
    files = disc.listdir("video_ts")
    assert list(files) == ["VTS_01_1.VOB"]
    vob = files["VTS_01_1.VOB"]
    assert vob.size == B + 3
    assert all(start < 28 * B for start, _ in reads)
    assert vob.read(B - 3, 100) == b"endDVD"
    assert reads[-2:] == [(29 * B - 3, 3), (32 * B, 3)]
    assert vob.read(vob.size + 1, 5) == b""


def _fid(name, block, partition, flags=0, *, wide=False):
    raw = b"\x10" + name.encode("utf-16-be") if wide else b"\x08" + name.encode("latin1")
    data = bytearray((38 + len(raw) + 3) & ~3)
    pack_into("<H", data, 0, 257)
    pack_into("<BBIIH", data, 18, flags, len(raw), B, block, partition)
    data[38:38 + len(raw)] = raw
    return bytes(data)


def _entry(data, file_type, mode, ads, size, *, extended=True):
    pack_into("<H", data, 0, 266 if extended else 261)
    data[27] = file_type
    data[34] = mode
    pack_into("<Q", data, 56, size)
    start = 216 if extended else 176
    pack_into("<II", data, start - 8, 4, len(ads))
    data[start + 4:start + 4 + len(ads)] = ads


def _udf(revision):
    image = bytearray(560 * B)
    meta = int(revision >= 0x250)

    def sector(n):
        return memoryview(image)[n * B:(n + 1) * B]

    def logical(n):
        # 兩段中繼資料分隔 32 塊，目錄和檔案項目分布在兩段上。
        return sector(PART + n + (32 if n < 32 else 64) * meta)

    sector(16)[:7] = b"\1CD001\1"  # 混合卷的 ISO 目錄不含影片，應優先使用 UDF。
    sector(17)[:7] = b"\xffCD001\1"
    sector(18)[1:6] = b"BEA01"
    sector(19)[1:6] = b"NSR03" if meta else b"NSR02"
    sector(20)[1:6] = b"TEA01"
    pack_into("<HH8xIII", sector(256), 0, 2, 3, 256, 16 * B, 32)
    pack_into("<H20xH", sector(32), 0, 5, 7)  # 實體分割區 7 在對照表的索引是 0
    pack_into("<II", sector(32), 188, PART, 200)
    volume = sector(33)
    pack_into("<H", volume, 0, 6)
    pack_into("<I", volume, 212, B)
    pack_into("<H", volume, 240, revision)
    pack_into("<IIH", volume, 248, B, 0, meta)
    pack_into("<II", volume, 264, 6 + 64 * meta, 1 + meta)
    pack_into("<BBHH", volume, 440, 1, 6, 1, 7)
    if meta:
        pack_into("<BB3x23s8xHHI", volume, 446, 2, 64, b"*UDF Metadata Partition", 1, 7, 1)
        _entry(sector(PART + 1), 250, 0, pack("<IIII", 32 * B, 32, 32 * B, 96), 64 * B)
    pack_into("<H", sector(34), 0, 8)
    pack_into("<H", logical(0), 0, 256)
    pack_into("<IIH", logical(0), 400, B, 1, meta)
    root = _fid("BDMV", 2, meta, 2)
    _entry(logical(1), 4, 3, root, len(root), extended=bool(meta))
    # 讓 PLAYLIST 的檔名橫跨不連續的兩個目錄區段。
    bdmv = b"".join(_fid(f"{i:05}.clpi", 99, meta) for i in range(39))
    bdmv += _fid("PlayList", 33, meta, 2, wide=True) + _fid("STREAM", 34, meta, 2)
    _entry(logical(2), 4, 0, pack("<IIII", B, 3, len(bdmv) - B, 32), len(bdmv), extended=bool(meta))
    logical(3)[:] = bdmv[:B]
    logical(32)[:len(bdmv) - B] = bdmv[B:]
    playlist = _fid("00001.mpls", 35, meta) + _fid("舊檔", 99, meta, 4, wide=True)
    playlist += _fid("目錄", 99, meta, 2, wide=True) + _fid("連結", 36, meta, wide=True)
    _entry(logical(33), 4, 3, playlist, len(playlist), extended=bool(meta))
    _entry(logical(35), 5, 3, b"MPLS0200", 8, extended=bool(meta))
    _entry(logical(36), 12, 3, b"link", 4, extended=bool(meta))
    stream = _fid("00001.m2ts", 37, meta)
    _entry(logical(34), 4, 3, stream, len(stream), extended=bool(meta))
    # 影片資料在實體分割區，下一段的配置描述則和檔案項目在同一分割區。
    ads = pack("<IIH6x", B, 150, 0) + pack("<IIH6x", (3 << 30) | B, 38, meta)
    _entry(logical(37), 5, 1, ads, B + 3, extended=bool(meta))
    pack_into("<H18xIIIH6x", logical(38), 0, 258, 16, 3, 180, 0)
    sector(PART + 150)[-3:] = b"end"
    sector(PART + 180)[:3] = b"new"
    return image


@pytest.mark.parametrize("revision", [0x102, 0x150, 0x250, 0x260])
def test_udf_directory_and_file_data_in_different_partitions(revision):
    reads = []
    disc = _disc(_udf(revision), reads)
    assert disc.listdir("VIDEO_TS") == {}
    files = disc.listdir("bdmv/PLAYLIST")
    assert list(files) == ["00001.mpls"]
    assert files["00001.mpls"].read(4, 100) == b"0200"
    stream = disc.listdir("BDMV/Stream")["00001.m2ts"]
    assert all(start < (PART + 150) * B for start, _ in reads)
    assert stream.size == B + 3
    assert stream.read(B - 3, 6) == b"endnew"
    assert reads[-2:] == [((PART + 151) * B - 3, 3), ((PART + 180) * B, 3)]


def test_udf_reads_past_four_gib_without_loading_the_movie():
    # 只保留目錄和配置表，模擬九個 512 MiB 的影片區段。
    image = _udf(0x260)
    span = 512 << 20
    blocks = 1024 + 9 * span // B
    pack_into("<I", image, 32 * B + 192, blocks)
    ads = b"".join(pack("<IIH6x", span, 1024 + i * span // B, 0) for i in range(9))
    start = (PART + 64 + 37) * B
    _entry(memoryview(image)[start:start + B], 5, 1, ads, 9 * span)

    def read(pos, n):
        if pos < len(image):
            return bytes(image[pos:pos + n])
        assert (pos, n) == ((PART + 1024) * B + (4 << 30) + 5, 4)
        return b"data"

    disc = Disc(read, (PART + blocks + 256) * B)
    stream = disc.listdir("BDMV/STREAM")["00001.m2ts"]
    assert stream.size == 9 * span
    assert stream.read((4 << 30) + 5, 4) == b"data"


def test_udf_rejects_extents_outside_partition_even_inside_image():
    image = _udf(0x260)
    pack_into("<I", image, (PART + 64 + 38) * B + 28, 201)
    with pytest.raises(DiscError, match="分割區範圍"):
        _disc(image).listdir("BDMV/STREAM")


def test_udf_rejects_circular_continuation():
    image = _udf(0x250)
    pack_into("<IIH", image, (PART + 64 + 38) * B + 24, (3 << 30) | B, 38, 1)
    with pytest.raises(DiscError, match="接續位置"):
        _disc(image).listdir("BDMV/STREAM")


def test_iso_rejects_out_of_range_extent_and_partial_reads():
    image = _iso()
    pack_into("<I", image, 23 * B + 2, 36)
    with pytest.raises(DiscError, match="超出映像"):
        _disc(image).listdir("VIDEO_TS")
    with pytest.raises(DiscError, match="讀取不完整"):
        Disc(lambda offset, n: bytes(n - 1), len(image))
    with pytest.raises(DiscError, match="找不到 UDF 或 ISO 9660"):
        _disc(bytes(B))
