"""以位元組範圍讀取影片光碟的目錄和檔案，不掛載映像。

目錄與配置描述依 ECMA-167 第 3、4 部分、ECMA TR/112-2（UDF 2.60）
§2.2.10、§2.2.13、§2.3 及 ECMA-119（ISO 9660）§9、§10。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from struct import unpack_from

_BLOCK = 2048
_Read = Callable[[int, int], bytes]
_Extent = tuple[_Read, int, int]  # 來源、起始位元組、長度


class DiscError(RuntimeError):
    """無法辨識的光碟格式，或映像內容不完整。"""


def _u16(data: bytes, pos: int) -> int:
    return unpack_from("<H", data, pos)[0]


def _u32(data: bytes, pos: int) -> int:
    return unpack_from("<I", data, pos)[0]


class DiscFile:
    """只讀的位元組範圍。UDF 的中繼資料分割區本身也是一個可分段的檔案。"""

    def __init__(self, extents: list[_Extent], size: int | None = None):
        self._extents = extents
        allocated = sum(length for _, _, length in extents)
        self.size = allocated if size is None else size
        if self.size > allocated:
            raise DiscError("光碟檔案長度超出配置的資料區段")

    def read(self, offset: int, length: int) -> bytes:
        if offset < 0 or length < 0:
            raise DiscError("光碟讀取位置與長度不可為負數")
        length = min(length, self.size - offset)
        chunks = []
        for read, start, size in self._extents:
            if length <= 0:
                break
            if offset >= size:
                offset -= size
                continue
            count = min(length, size - offset)
            chunk = read(start + offset, count)
            if len(chunk) != count:
                raise DiscError("光碟映像讀取不完整")
            chunks.append(chunk)
            offset = 0
            length -= count
        return b"".join(chunks)

    def _extent(self, block: int, length: int) -> _Extent:
        offset = block * _BLOCK
        if offset + length > self.size:
            raise DiscError("光碟資料區段超出映像或分割區範圍")
        return self.read, offset, length

    def _block(self, block: int) -> bytes:
        read, offset, length = self._extent(block, _BLOCK)
        return read(offset, length)


class Disc:
    """read 接受位元組位置及長度，由呼叫端負責本機或遠端讀取和快取。"""

    def __init__(self, read: _Read, size: int):
        self._image = DiscFile([(read, 0, size)])
        self._partitions: dict[int, DiscFile] = {}
        primary = self._iso_root()
        if primary is not None:
            self._root = primary
            return
        last = size // _BLOCK - 1
        for block in (256, last, last - 256):
            if 0 <= block <= last:
                anchor = self._image._block(block)
                if _u16(anchor, 0) == 2 and _u32(anchor, 12) == block:
                    self._root = self._udf_root(anchor)
                    return
        raise DiscError("找不到 UDF 或 ISO 9660 光碟目錄")

    def listdir(self, path: str) -> dict[str, DiscFile]:
        """逐層比對目錄名，不分大小寫，只傳回該層的一般檔案，保留原檔名。"""
        directory = self._root
        for name in filter(None, path.split("/")):
            match = next(self._entries(directory, name.casefold()), None)
            if match is None:
                return {}
            directory = match[1]
        return dict(self._entries(directory, None))

    def _entries(self, directory: DiscFile, subdir: str | None) -> Iterator[tuple[str, DiscFile]]:
        data = directory.read(0, directory.size)
        if self._partitions:
            return self._udf_entries(data, subdir)
        return self._iso_entries(data, subdir)

    # UDF：磁碟區描述 → 分割區對照表 → 檔案集 → 根目錄。
    def _udf_root(self, anchor: bytes) -> DiscFile:
        length, start = unpack_from("<II", anchor, 16)
        physical = {}
        logical = None
        for block in range(start, start + length // _BLOCK):
            desc = self._image._block(block)
            tag = _u16(desc, 0)
            if tag == 5:  # Partition Descriptor
                pos, blocks = unpack_from("<II", desc, 188)
                physical[_u16(desc, 22)] = DiscFile([self._image._extent(pos, blocks * _BLOCK)])
            elif tag == 6:  # Logical Volume Descriptor
                logical = desc
            elif tag in (0, 8):
                break
        if logical is None or _u32(logical, 212) != _BLOCK:
            raise DiscError("找不到可讀取的 UDF 邏輯磁碟區描述")
        self._map_partitions(logical, physical)
        _, fsd = self._reference(logical, 248)
        if _u16(fsd, 0) != 256:
            raise DiscError("找不到 UDF 檔案集描述")
        partition, root = self._reference(fsd, 400)
        if root[27] != 4:
            raise DiscError("UDF 根目錄項目無效")
        return self._file(partition, root)

    def _map_partitions(self, logical: bytes, physical: dict[int, DiscFile]) -> None:
        # long_ad 引用的是對照表索引，和實體分割區編號不同。
        pos = 440
        end = pos + _u32(logical, 264)
        for index in range(_u32(logical, 268)):
            if pos + 2 > end or end > _BLOCK:
                raise DiscError("UDF 分割區對照表不完整")
            kind, length = logical[pos:pos + 2]
            entry = logical[pos:pos + length]
            if pos + length > end:
                raise DiscError("UDF 分割區對照表長度錯誤")
            if kind == 1 and length == 6:
                number = _u16(entry, 4)
            elif kind == 2 and length == 64 and entry[5:28] == b"*UDF Metadata Partition":
                number = _u16(entry, 38)
            else:
                raise DiscError("不支援這種 UDF 分割區")
            if number not in physical:
                raise DiscError("找不到 UDF 實體分割區")
            partition = physical[number]
            if kind == 2:
                partition = self._file(partition, partition._block(_u32(entry, 40)))
            self._partitions[index] = partition
            pos += length

    def _partition(self, index: int) -> DiscFile:
        if index not in self._partitions:
            raise DiscError("UDF 分割區索引錯誤")
        return self._partitions[index]

    def _reference(self, data: bytes, pos: int) -> tuple[DiscFile, bytes]:
        length, block, index = unpack_from("<IIH", data, pos)
        partition = self._partition(index)
        if length < _BLOCK or length >> 30:
            raise DiscError("UDF 描述區段無效")
        read, offset, _ = partition._extent(block, length)
        return partition, read(offset, _BLOCK)

    def _file(self, partition: DiscFile, entry: bytes) -> DiscFile:
        tag = _u16(entry, 0)
        if tag not in (261, 266):
            raise DiscError("找不到 UDF 檔案項目")
        size = unpack_from("<Q", entry, 56)[0]
        # 一般與延伸檔案項目的固定欄位長度不同，配置描述都接在延伸屬性後。
        base = 176 if tag == 261 else 216
        attributes, length = unpack_from("<II", entry, base - 8)
        start = base + attributes
        if start + length > _BLOCK:
            raise DiscError("UDF 檔案配置描述超出區塊")
        ads = entry[start:start + length]
        kind = entry[34] & 7
        if kind == 3:  # 直接存於檔案項目的小檔案或目錄
            return DiscFile([(lambda pos, n: ads[pos:pos + n], 0, length)], size)
        if kind not in (0, 1):
            raise DiscError("不支援這種 UDF 檔案配置")
        return DiscFile(list(self._extents(partition, ads, 8 if kind == 0 else 16)), size)

    def _extents(self, partition: DiscFile, ads: bytes, width: int) -> Iterator[_Extent]:
        # 短描述沿用檔案項目所在分割區，長描述另指定分割區。大型檔案可接續至下一塊。
        seen = set()
        while ads:
            if len(ads) % width:
                raise DiscError("UDF 配置描述長度錯誤")
            for pos in range(0, len(ads), width):
                raw, block = unpack_from("<II", ads, pos)
                kind, length = raw >> 30, raw & 0x3fffffff
                source = partition if width == 8 else self._partition(_u16(ads, pos + 8))
                if kind == 3:
                    if block in seen or source is not partition or not 24 <= length <= _BLOCK:
                        raise DiscError("UDF 配置描述接續位置錯誤")
                    seen.add(block)
                    desc = source._block(block)
                    count = _u32(desc, 20)
                    if _u16(desc, 0) != 258 or 24 + count > length:
                        raise DiscError("UDF 接續配置描述不完整")
                    ads = desc[24:24 + count]
                    break
                if kind:
                    raise DiscError("UDF 資料區段未寫入")
                yield source._extent(block, length)
            else:
                return

    def _udf_entries(self, data: bytes, subdir: str | None) -> Iterator[tuple[str, DiscFile]]:
        pos = 0
        while pos < len(data):
            if pos + 38 > len(data) or _u16(data, pos) != 257:
                raise DiscError("UDF 目錄項目不完整")
            flags, length = data[pos + 18:pos + 20]
            start = pos + 38 + _u16(data, pos + 36)
            end = start + length
            if end > len(data):
                raise DiscError("UDF 目錄檔名超出範圍")
            # 跳過已刪除項目及父目錄，只讀取目標目錄或檔案的項目。
            icb, pos = pos + 20, (end + 3) & ~3
            if flags & 0x0c or bool(flags & 2) != (subdir is not None):
                continue
            name = _udf_name(data[start:end])
            if subdir is not None and name.casefold() != subdir:
                continue
            partition, entry = self._reference(data, icb)
            if entry[27] == (4 if subdir is not None else 5):
                yield name, self._file(partition, entry)

    # ISO 9660：主磁碟區描述含根目錄紀錄，子目錄直接列出各檔案的位置。
    def _iso_root(self) -> DiscFile | None:
        # 混合光碟的 ISO 描述之後還有 UDF 辨識序列，優先採用保留完整檔名的 UDF。
        primary = None
        for block in range(16, self._image.size // _BLOCK):
            desc = self._image._block(block)
            if desc[1:6] in (b"NSR02", b"NSR03"):
                return None
            if desc[1:6] == b"BEA01":
                continue
            if desc[1:6] != b"CD001":
                break
            if desc[0] == 1:
                primary = desc
        if primary is None:
            return None
        if _u16(primary, 128) != _BLOCK:
            raise DiscError("不支援這種 ISO 9660 邏輯區塊大小")
        return DiscFile([self._iso_extent(primary, 156)])

    def _iso_extent(self, data: bytes, pos: int) -> _Extent:
        if data[pos + 26] or data[pos + 27]:
            raise DiscError("不支援交錯記錄的 ISO 9660 檔案")
        block = _u32(data, pos + 2) + data[pos + 1]  # 跳過延伸屬性區塊
        return self._image._extent(block, _u32(data, pos + 10))

    def _iso_entries(self, data: bytes, subdir: str | None) -> Iterator[tuple[str, DiscFile]]:
        pos = 0
        parts = []
        pending = None
        while pos < len(data):
            length = data[pos]
            if not length:  # 每個磁區的剩餘空間以零填滿
                pos = (pos // _BLOCK + 1) * _BLOCK
                continue
            rec = data[pos:pos + length]
            pos += length
            if len(rec) != length or length < 34 or 33 + rec[32] > length:
                raise DiscError("ISO 9660 目錄項目不完整")
            flags = rec[25]
            raw = rec[33:33 + rec[32]]
            if raw in (b"\0", b"\1") or flags & 4 or bool(flags & 2) != (subdir is not None):
                continue
            name = raw.split(b";", 1)[0].decode("latin1").rstrip(".")
            if subdir is not None and name.casefold() != subdir:
                continue
            if pending is not None and pending != name:
                raise DiscError("ISO 9660 檔案區段不連續")
            parts.append(self._iso_extent(rec, 0))
            if flags & 128:
                pending = name
            else:
                yield name, DiscFile(parts)
                parts, pending = [], None
        if pending is not None:
            raise DiscError("ISO 9660 檔案缺少最後一段")


def _udf_name(raw: bytes) -> str:
    if not raw or raw[0] not in (8, 16):
        raise DiscError("UDF 檔名編碼無效")
    try:
        return raw[1:].decode("latin1" if raw[0] == 8 else "utf-16-be")
    except UnicodeDecodeError as exc:
        raise DiscError("UDF 檔名編碼錯誤") from exc
