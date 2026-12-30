"""從 115 目錄產生 strm（以及下載 nfo／圖片／字幕）。

詳細說明見 docs/modules.md 的「embyserver/strm_sync.py」。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import posixpath
import re
import shutil
import sqlite3
import threading
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Callable, Container, Dict, FrozenSet, Iterable, Iterator, List, Optional, Set, Tuple
from urllib.parse import quote, unquote

import httpx

from . import logs, subtitles, usage
from .config import P115StrmConfig, StrmTask
from .db import Database
from .filetypes import LIBRARY_VIDEO_EXTS, METADATA_EXTS, VIDEO_EXTS
from .mediainfo import SIDECAR_SUFFIX as MEDIAINFO_SUFFIX
from .mediainfo import sidecar_path as mediainfo_sidecar
from .p115 import (
    LIFE_COPY_FOLDER, LIFE_DELETE, LIFE_NEW_FOLDER, LIFE_RECEIVE, LIFE_UPLOAD, PLAIN_UA,
    LifeEventGap, P115Busy, P115Error, P115Incomplete, P115NotFound, P115Service, P115Throttled, extract_pickcode,
)
from .workers import Stopped, Workers

log = logging.getLogger(__name__)


# 自動偵測到的伺服器位址、各任務的同步進度，存在資料庫 meta
SERVER_URL_META_KEY = "server_url"
STATE_META_KEY = "p115_sync_state"
HELD_META_KEY = "p115_held_deletes"  # 等使用者確認才刪的 strm
LAST_RESULT_META_KEY = "p115_sync_last_result"  # 上一次同步的結果摘要，重新啟動後網頁照樣顯示
# 增量同步往回多看一段時間，避免 115 與本機時間差或同一秒上傳的檔案漏掉；重複處理只會判定為「未變」
INCREMENTAL_OVERLAP = 600
# 全量同步：115 一次列出的影片少於目錄樹裡的這個比例，代表清單不完整，改成逐層列目錄
MIN_LISTED_RATIO = 0.9
# 跟著刪：一次要刪的 strm 超過 HOLD_MANY 個，或超過 HOLD_FEW 個又超過本機的 HOLD_RATIO，先按住不刪，等使用者在網頁上確認。
# 115 目錄填錯、在 115 上誤刪或搬錯整個資料夾時，照刪會把本機媒體庫（連同觀看紀錄）清掉一大半
HOLD_MANY = 100
HOLD_FEW = 20
HOLD_RATIO = 0.5
SWAP_SUFFIX = ".mi302-tmp"  # 兩個檔案、資料夾互換名字時，其中一個先用的暫時名字
HELD_FOLDERS = 20  # 等確認的清單在網頁上最多列幾個資料夾
# 中繼資料（nfo、圖片、字幕）超過這麼大的不下載：正常的不會這麼大，多半是取錯副檔名的檔案
METADATA_MAX_BYTES = 64 << 20
# 下載中繼資料時，兩次向 115 取直鏈至少間隔幾秒（request_delay 比較大就照它；設成 0 是使用者明說不要間隔）
METADATA_PACE = 0.5

FULL = "full"
INCREMENTAL = "incremental"
TARGETED = "targeted"


@dataclass
class SyncResult:
    mode: str = ""
    started: float = 0.0
    finished: float = 0.0
    running: bool = False
    stopped: bool = False  # 按了停止：沒做完的任務進度不存，下次同步再補
    strm_created: int = 0
    strm_unchanged: int = 0
    metadata_downloaded: int = 0
    metadata_skipped: int = 0  # 115 限流時先不下載的中繼資料（strm 照常產生），下次全量同步再補
    removed: int = 0
    held: int = 0  # 要刪的 strm 太多，先按住沒刪、等使用者確認的
    # 增量同步讀到的生活事件數、依事件搬移（移動、改名）的本機檔案或資料夾數
    events: int = 0
    moved: int = 0
    errors: List[str] = field(default_factory=list)
    # 這次新產生的 strm（本機路徑），同步後交給 MoviePilot 刮削
    new_files: List[str] = field(default_factory=list)
    # 115 上的檔案被換掉（pickcode 變了）的 strm：舊的媒體資訊已作廢，要重新探測
    replaced: List[str] = field(default_factory=list)
    # 增量同步時改跑全量的任務，以及原因
    fell_back_to_full: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    # 本機有變動的路徑（新增、更新、搬移前後、刪除），同步後只重新掃描這些地方
    changed: List[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        d = asdict(self)
        d["new_files"] = len(self.new_files)
        d["replaced"] = len(self.replaced)
        d["changed"] = len(self.changed)
        return d


@dataclass(frozen=True)
class HeldDeletes:
    """一個任務先按住、等使用者確認才刪的 strm。按住的一定要確認過，或 115 上又有了，才會從這裡拿掉。"""

    task: str  # task_key
    paths: FrozenSet[str]  # 本機相對路徑
    total: int  # 這個任務本機共有幾個 strm
    unknown: int  # 其中幾個不是從這個 115 目錄同步來的（同步紀錄裡沒有）

    @property
    def id(self) -> str:
        """確認時帶回來比對，使用者確認的才會是他看到的那一份清單。"""
        return hashlib.sha1(json.dumps([self.task, sorted(self.paths)]).encode()).hexdigest()[:16]

    def folders(self, q: str = "", samples: bool = False) -> List[dict]:
        """依符合路徑或檔名的檔案數排序；狀態輪詢只統計數量，不整理檔名範例。"""
        counts = Counter()
        names = defaultdict(list)
        query = q.casefold()
        for path in self.paths:
            if query and query not in path.casefold():
                continue
            folder, name = posixpath.split(path)
            counts[folder] += 1
            if samples:
                names[folder].append(name)
        folders = [{"path": path, "count": n} for path, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
        if samples:
            for folder in folders:
                folder["sample"] = sorted(names[folder["path"]])[:3]
        return folders


# Mi302 產生的 strm：{伺服器網址}/d/{pickcode}.{副檔名}，可能再附 ?/{原檔名}；伺服器網址可以帶路徑（反向代理的子路徑）
OWN_STRM_RE = re.compile(r"^https?://\S+?/d/([A-Za-z0-9]{17})(\.[A-Za-z0-9]{1,5})?(?:\?/(.*))?$")


@dataclass
class RewriteResult:
    """把現有 strm 改成新的伺服器網址（或附不附原檔名）的結果。"""

    running: bool = False
    started: float = 0.0
    finished: float = 0.0
    base_url: str = ""  # 改成哪個網址
    rewritten: int = 0
    unchanged: int = 0
    skipped: int = 0  # 不是 Mi302 產生的 strm（別的工具的網址、本機路徑），不動
    stopping: bool = False  # 按了停止：在兩個檔案之間停下，改好的留著
    stopped: bool = False
    errors: List[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        d = asdict(self)
        d["errors"] = self.errors[:20]
        return d


def strm_content(cfg: P115StrmConfig, pickcode: str, file_name: str, base_url: Optional[str] = None) -> str:
    """本伺服器的短連結：{base_url}/d/{pickcode}.{副檔名}

    副檔名讓播放器與掃描器認得容器格式；include_name 時再附上 ?/{原檔名} 方便辨識。
    """
    base = base_url or cfg.base_url or "http://127.0.0.1:8096"
    url = f"{base.rstrip('/')}/d/{pickcode}{Path(file_name).suffix.lower()}"
    if cfg.include_name:
        url += f"?/{quote(file_name)}"
    return url


def library_coverage(libraries) -> Callable[[str], bool]:
    # 只整理路徑字串，不碰檔案系統：媒體庫常在網路磁碟上，resolve() 會讓每次輪詢都等它
    def norm(p: str) -> Path:
        return Path(os.path.normpath(os.path.expanduser(str(p))))

    libs = [norm(p) for lib in libraries for p in lib.paths]

    def in_library(local: str) -> bool:
        path = norm(local)
        return any(path == lib or lib in path.parents or path in lib.parents for lib in libs)

    return in_library


def task_key(task: StrmTask) -> str:
    """同步任務在資料庫裡的鍵（p115_index.task、同步進度）：115 目錄和本機資料夾，中間隔一個換行。"""
    return f"{task.remote}\n{task.local}"


def remote_root(task: StrmTask) -> str:
    """同步任務的 115 目錄，統一成「/開頭、結尾沒有 /」（根目錄是 /）。"""
    return "/" + task.remote.strip("/")


def outer_roots(tasks: Iterable[StrmTask]) -> List[str]:
    """同步任務的 115 目錄；互相包含的只留外層，免得同一個檔案、資料夾看兩次。"""
    out: List[str] = []
    for root in sorted({remote_root(t) for t in tasks}, key=len):
        if not any(root == o or root.startswith(o.rstrip("/") + "/") for o in out):
            out.append(root)
    return out


def safe_rel(rel: str) -> bool:
    """115 上的名稱組出來的相對路徑能不能直接接在本機的任務資料夾後面：每一層都不能是空的、「.」、「..」
    （local / "../x.nfo" 會寫到、刪到任務資料夾外面），不能有 NUL；Windows 上反斜線也是分隔符號。"""
    parts = rel.split("/")
    return bool(rel) and not any(p in ("", ".", "..") or "\x00" in p or (os.sep == "\\" and "\\" in p) for p in parts)


def _rel(root: str, path: str) -> Optional[str]:
    """115 路徑相對於任務目錄的路徑；任務目錄本身是 ""，不在任務目錄底下是 None。
    會跑出本機任務資料夾的（某一層叫「..」）也當成不在任務目錄裡。"""
    if root == "/":
        rel: Optional[str] = path.strip("/")
    elif path == root:
        rel = ""
    elif path.startswith(root + "/"):
        rel = path[len(root) + 1:]
    else:
        return None
    return rel if not rel or safe_rel(rel) else None


def _belongs(name: str, stem: str) -> bool:
    return name.startswith(stem + ".") or name.startswith(stem + "-")


def _is_metadata(f: Path) -> bool:
    """跟著影片的附屬檔：nfo、圖片、字幕，以及媒體資訊 X-mediainfo.json（不從 115 下載，只在本機跟著搬、跟著刪）。"""
    return f.suffix.lower() in METADATA_EXTS or f.name.lower().endswith(MEDIAINFO_SUFFIX)


def _clear_tree(path: Path) -> Tuple[int, List[str]]:
    """刪掉資料夾裡 Mi302 產生的東西（strm 和中繼資料，其他檔案不動），再刪空的子資料夾和它自己。
    回傳 (刪了幾個檔案, 刪掉的 strm 路徑)。"""
    count, strms = 0, []
    if not path.is_dir():
        return count, strms
    for f in sorted(path.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if f.is_file() and (f.suffix.lower() == ".strm" or _is_metadata(f)):
            if f.suffix.lower() == ".strm":
                strms.append(str(f))
            f.unlink(missing_ok=True)
            count += 1
        elif f.is_dir():
            try:
                f.rmdir()
            except OSError:
                pass
    try:
        path.rmdir()
    except OSError:
        pass
    return count, strms


def _sidecars(folder: Path, stem: str) -> List[Path]:
    """跟著某支影片的中繼資料：X.nfo、X-poster.jpg、X.zh.srt、X-mediainfo.json 這類同名檔案。

    同資料夾裡有 X-2.strm 時，X-2.nfo 屬於 X-2 而不是 X。
    """
    if not folder.is_dir():
        return []
    entries = list(folder.iterdir())
    files = [f for f in entries if f.is_file()]
    if any(f.stem == stem and f.suffix.lower() in VIDEO_EXTS for f in files):
        return []  # 同名的實體影片還在用這些檔案
    longer = [f.stem for f in files if f.suffix.lower() in LIBRARY_VIDEO_EXTS and f.stem != stem and f.stem.startswith(stem)]
    return [
        f for f in files
        if _is_metadata(f) and f.suffix[1:].lower() not in subtitles.FORMATS
        and _belongs(f.name, stem) and not any(_belongs(f.name, o) for o in longer)
    ] + subtitles.matching(entries, stem)


def _has_video(folder: Path) -> bool:
    if folder.name.lower() in subtitles.FOLDERS and any(
            p.suffix.lower() in LIBRARY_VIDEO_EXTS and p.is_file() for p in folder.parent.iterdir()):
        return True  # 外掛字幕目錄裡沒有影片，但上層的影片還在用
    return any(p.suffix.lower() in LIBRARY_VIDEO_EXTS for p in folder.rglob("*") if p.is_file())


def _too_many(gone: int, total: int) -> bool:
    """一次要刪的 strm 是不是多到要先問過使用者。"""
    return gone > HOLD_MANY or gone > HOLD_FEW and gone > total * HOLD_RATIO


def _local_strm(folder: Path) -> Iterator[Path]:
    for dirpath, _, filenames in os.walk(folder):
        for name in filenames:
            if name.lower().endswith(".strm"):
                yield Path(dirpath) / name


def _under(path: str, folder: str) -> bool:
    """相對路徑在不在這個資料夾底下（不含它自己）。"""
    return path.startswith(folder + "/")


def _inside_any(path: str, folders: Container[str]) -> bool:
    """相對路徑在不在其中一個資料夾底下（不含它自己）。"""
    while path := posixpath.dirname(path):
        if path in folders:
            return True
    return False


def _same_file(a: Path, b: Path) -> bool:
    """兩個路徑是不是磁碟上同一個檔案（大小寫不分的檔案系統上，只差大小寫的名字就是）。"""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


class _TaskIndex:
    """一個同步任務的 115 檔案／資料夾 id → 本機相對路徑。"""

    def __init__(self, db: Database, key: str):
        self.db, self.key = db, key

    def get(self, file_id: int) -> Optional[Tuple[str, bool]]:
        row = self.db.one("SELECT path, is_dir FROM p115_index WHERE task=? AND file_id=?", (self.key, file_id))
        return (row["path"], bool(row["is_dir"])) if row else None

    def set(self, file_id: int, path: str, is_dir: bool) -> None:
        self.db.execute(
            "INSERT INTO p115_index(task, file_id, is_dir, path) VALUES(?,?,?,?) "
            "ON CONFLICT(task, file_id) DO UPDATE SET is_dir=excluded.is_dir, path=excluded.path",
            (self.key, file_id, int(is_dir), path),
        )

    def others_at(self, path: str, file_id: int) -> Set[int]:
        """本機這個檔案還是哪幾支 115 檔案的（同名不同副檔名的影片搶同一個 strm 時，只有一支記在這裡；
        舊版同步會把它們都記成同一個 strm）。"""
        return {r["file_id"] for r in self.db.query(
            "SELECT file_id FROM p115_index WHERE task=? AND path=? AND is_dir=0 AND file_id<>?", (self.key, path, file_id))}

    def delete(self, file_id: int) -> None:
        self.db.execute("DELETE FROM p115_index WHERE task=? AND file_id=?", (self.key, file_id))

    def drop_others(self, path: str, file_id: int) -> None:
        """本機這個檔案只算 file_id 的：別的 115 檔案對到它的列拿掉。"""
        self.db.execute(
            "DELETE FROM p115_index WHERE task=? AND path=? AND is_dir=0 AND file_id<>?", (self.key, path, file_id))

    def dirs(self) -> Dict[int, str]:
        return {
            r["file_id"]: r["path"]
            for r in self.db.query("SELECT file_id, path FROM p115_index WHERE task=? AND is_dir=1", (self.key,))
        }

    def rows(self) -> Dict[int, Tuple[str, bool]]:
        """115 id → (本機相對路徑, 是不是資料夾)。"""
        return {
            r["file_id"]: (r["path"], bool(r["is_dir"]))
            for r in self.db.query("SELECT file_id, path, is_dir FROM p115_index WHERE task=?", (self.key,))
        }

    def files(self) -> Dict[str, int]:
        """檔案的本機相對路徑 → 115 檔案 id。"""
        return {
            r["path"]: r["file_id"]
            for r in self.db.query("SELECT file_id, path FROM p115_index WHERE task=? AND is_dir=0", (self.key,))
        }

    def tree(self, path: str) -> List:
        return self.db.query(
            "SELECT file_id, path FROM p115_index WHERE task=? AND (path=? OR substr(path, 1, ?)=?)",
            (self.key, path, len(path) + 1, path + "/"),
        )

    def move_tree(self, old: str, new: str) -> None:
        rows = self.tree(old)
        self.db.executemany(
            "UPDATE p115_index SET path=? WHERE task=? AND file_id=?",
            [(new + r["path"][len(old):], self.key, r["file_id"]) for r in rows],
        )

    def delete_tree(self, path: str) -> None:
        self.db.executemany(
            "DELETE FROM p115_index WHERE task=? AND file_id=?", [(self.key, r["file_id"]) for r in self.tree(path)]
        )

    def replace_all(self, rows: List[Tuple[int, str, bool]]) -> None:
        with self.db.transaction() as c:
            c.execute("DELETE FROM p115_index WHERE task=?", (self.key,))
            c.executemany(
                "INSERT OR REPLACE INTO p115_index(task, file_id, is_dir, path) VALUES(?,?,?,?)",
                ((self.key, fid, int(is_dir), path) for fid, path, is_dir in rows),
            )


def match_tree_dirs(
    tree: Iterable[Tuple[str, ...]], files: List[dict], root_cid: int, hints: Optional[Dict[int, str]] = None
) -> Tuple[Dict[int, str], List[int]]:
    """把「資料夾 id → 相對路徑」對出來：目錄樹只有路徑，檔案清單只有所在資料夾的 id。

    一個資料夾 id 裡的每個檔名，在目錄樹裡出現在哪些資料夾，取交集就是它的路徑。
    檔名很普通（例如 01.mkv、movie.nfo）對到好幾個時，先用上次同步記下的 id，再用「已經被別的
    資料夾確定的路徑」排除。回傳 (對照表, 對不上的資料夾 id)；任務目錄本身是 ""。
    """
    candidates = _dir_candidates(tree, files, root_cid)
    result: Dict[int, str] = {root_cid: ""}
    for cid, cands in candidates.items():
        if hints and hints.get(cid) in cands:
            result[cid] = hints[cid]
    _settle_unique(candidates, result)
    _drop_shared_paths(result, root_cid)
    return result, [cid for cid in candidates if cid not in result]


def _dir_candidates(tree: Iterable[Tuple[str, ...]], files: List[dict], root_cid: int) -> Dict[int, Set[str]]:
    """每個資料夾 id 可能的路徑：它裡面的檔名在目錄樹裡出現的資料夾取交集。"""
    parents: Dict[str, Set[str]] = {}
    for parts in tree:
        if parts:
            parents.setdefault(parts[-1], set()).add("/".join(parts[:-1]))
    names: Dict[int, Set[str]] = {}
    for f in files:
        if f["parent_id"] != root_cid:
            names.setdefault(f["parent_id"], set()).add(f["name"])
    candidates: Dict[int, Set[str]] = {}
    for cid, group in names.items():
        found: Optional[Set[str]] = None
        # 少見的檔名先比，通常一兩個就能確定；目錄樹裡沒有的檔名（導出之後才上傳的）不算
        for name in sorted(group, key=lambda n: len(parents.get(n, ()))):
            where = parents.get(name)
            if not where:
                continue
            found = set(where) if found is None else found & where
            if len(found) <= 1:
                break
        candidates[cid] = found or set()
    return candidates


def _settle_unique(candidates: Dict[int, Set[str]], result: Dict[int, str]) -> None:
    """反覆排除：扣掉已經確定的路徑只剩一個，而且沒有別的資料夾也剩這一個，才算對上。"""
    while True:
        taken = set(result.values())
        proposals: Dict[str, List[int]] = {}
        for cid, cands in candidates.items():
            if cid not in result:
                left = cands - taken
                if len(left) == 1:
                    proposals.setdefault(next(iter(left)), []).append(cid)
        unique = {rel: cids[0] for rel, cids in proposals.items() if len(cids) == 1}
        if not unique:
            return
        for rel, cid in unique.items():
            result[cid] = rel


def _drop_shared_paths(result: Dict[int, str], root_cid: int) -> None:
    """同一個路徑對到兩個資料夾（例如導出之後才複製的資料夾）：分不出誰對，都另外查。"""
    owners: Dict[str, List[int]] = {}
    for cid, rel in result.items():
        owners.setdefault(rel, []).append(cid)
    for cids in owners.values():
        if len(cids) > 1:
            for cid in cids:
                if cid != root_cid:
                    del result[cid]


def _known_below(by_path: Dict[str, int]) -> Dict[str, int]:
    """每個上層資料夾 → 它底下任一個已知 id 的資料夾（向 115 查那個就能順便知道上層的 id）。"""
    below: Dict[str, int] = {}
    for rel, d in by_path.items():
        while "/" in rel:
            rel = rel.rsplit("/", 1)[0]
            below.setdefault(rel, d)
    return below


def tree_folders(tree: Iterable[Tuple[str, ...]]) -> Set[str]:
    """目錄樹裡底下還有東西的資料夾（相對路徑）。"""
    folders: Set[str] = set()
    for parts in tree:
        for k in range(1, len(parts)):
            folders.add("/".join(parts[:k]))
    return folders


class _Ctx:
    """處理一個任務時用到的東西。"""

    def __init__(self, task: StrmTask, db: Database):
        self.task = task
        self.root = remote_root(task)
        self.local = Path(task.local).expanduser()
        self.index = _TaskIndex(db, task_key(task))
        self.gone: Set[int] = set()  # 這批生活事件之後 115 上已經沒有的 id（本機可能還有）
        self.destinations: Dict[int, str] = {}  # 這批生活事件裡影片最後要在的位置
        # 刪除、搬走後可能空掉的資料夾；等這一輪事件全處理完再清，
        # 「先刪舊集再上傳新集」中間那一刻資料夾沒有影片，不能就把 nfo、海報清掉
        self.to_prune: Set[Path] = set()


@dataclass
class _Listing:
    """全量同步時 115 上有什麼。"""

    entries: Iterable[Tuple[str, dict]]  # (相對路徑, 資訊)
    # 目錄樹裡有、115 卻沒列出來的影片對應的 strm（相對路徑）：不能當成已經刪掉
    keep: Set[str] = field(default_factory=set)
    unplaced: int = 0  # 幾個資料夾查不到路徑，裡面的檔案不知道放哪
    incomplete: List[str] = field(default_factory=list)  # 115 沒列完整的資料夾；逐層列目錄時邊走邊記，entries 走完才算數
    short: bool = False  # 一次列出的檔案清單不完整。刪不刪是照目錄樹比對的，不受影響，只是可能少了新檔案

    @property
    def deletable(self) -> bool:
        """沒列到的能不能當成 115 上已經沒有。"""
        return not self.unplaced and not self.incomplete


class StrmSync:
    def __init__(
        self,
        p115: P115Service,
        cfg: P115StrmConfig,
        on_done: Optional[Callable[[SyncResult], None]] = None,
        port: int = 8096,
        on_alert: Optional[Callable[[str], None]] = None,
    ):
        self.p115 = p115
        self.cfg = cfg
        self.port = port
        self.on_done = on_done
        self.on_alert = on_alert
        self.result = self._load_last_result()  # 重新啟動前最後一次同步的結果，網頁才不會顯示「還沒同步過」
        self._lock = threading.Lock()
        self._http = httpx.Client(timeout=60, follow_redirects=True)
        self._stop = threading.Event()
        self.workers = Workers(self._stop)  # 同步、定時同步、改寫 strm 的執行緒；程式結束時等它們停下
        self.rewrite_result = RewriteResult()
        self._rewriting = threading.Lock()
        self._format = (cfg.base_url, cfg.include_name)  # 現有 strm 用的格式；設定改了就改寫
        self._dirs: Dict[int, Optional[str]] = {}  # 這次同步查過的 115 目錄路徑；None = 已不存在
        self._latest: Optional[Tuple[int, int]] = None
        self._life_enabled = False
        self._held = self._load_held()  # task_key → 等使用者確認才刪的 strm
        self._held_changed = False
        self.notify_delay = 15.0
        self._notify_lock = threading.Lock()
        self._notify_due = 0.0
        self._pending: Set[str] = set()
        self._incremental = False
        self.metadata_pace = METADATA_PACE
        self._last_fetch = 0.0  # 上次為了下載中繼資料向 115 取直鏈的時間（單調時鐘）

    # ---------------- 設定 ----------------

    @property
    def tasks(self) -> List[StrmTask]:
        """設定檔的 p115.strm.tasks（網頁上修改時會寫回設定檔）。"""
        return list(self.cfg.tasks)

    def prune_index(self) -> None:
        """刪掉的任務不再需要對照表。"""
        keys = {task_key(t) for t in self.tasks}
        stale = [r["task"] for r in self.p115.db.query("SELECT DISTINCT task FROM p115_index") if r["task"] not in keys]
        self.p115.db.executemany("DELETE FROM p115_index WHERE task=?", [(k,) for k in stale])
        if self._held.keys() - keys:
            self._held = {k: h for k, h in self._held.items() if k in keys}
            self._save_held()

    @property
    def base_url(self) -> str:
        """設定檔有填就用設定檔的；沒填就用管理員開網頁時的網址。"""
        return (
            self.cfg.base_url
            or self.p115.db.get_meta(SERVER_URL_META_KEY)
            or f"http://127.0.0.1:{self.port}"
        )

    # ---------------- 改寫現有 strm ----------------

    def follow_format(self) -> bool:
        """設定裡的 strm 伺服器網址或「附上原檔名」改了：在背景把現有的 strm 一起改過去。"""
        now = (self.cfg.base_url, self.cfg.include_name)
        if now == self._format:
            return False
        self._format = now
        return self.rewrite_in_background()

    def rewrite_in_background(self) -> bool:
        if self._rewriting.locked():
            return False
        self.rewrite_result = RewriteResult(running=True, started=time.time(), base_url=self.base_url)
        self.workers.start(self.rewrite_strm)
        return True

    def rewrite_strm(self) -> RewriteResult:
        """把各同步任務資料夾裡 Mi302 產生的 strm 改成目前的伺服器網址和格式。

        只讀寫本機檔案、不連 115：pickcode 和副檔名照舊，所以媒體資訊照用，也不必重新掃描。
        別的工具產生的 strm（其他網址、本機路徑）不動；那些要換開頭的話用 redirect.path_rules。
        正在同步時等它做完再改，免得兩邊同時寫同一個檔案。
        """
        with self._rewriting:
            r = self.rewrite_result
            if not r.running:
                r = self.rewrite_result = RewriteResult(running=True, started=time.time())
            with self._lock:
                r.base_url = self.base_url
                try:
                    for path in self._task_strm_files():
                        if r.stopping or self.workers.stop.is_set():
                            r.stopped = r.stopping
                            break
                        self._rewrite_one(path, r)
                finally:
                    r.running = False
                    r.finished = time.time()
            log.info("現有 strm 改成 %s：改了 %s 個，不用改 %s 個，不是 Mi302 的 %s 個，失敗 %s 個%s",
                     r.base_url, r.rewritten, r.unchanged, r.skipped, len(r.errors), "，按了停止" if r.stopped else "")
            return r

    def cancel_rewrite(self) -> bool:
        """按了停止：在兩個檔案之間停下，改好的留著；再按一次「改成這個網址」會接著改剩下的（改過的算不用改）。
        沒在改回傳 False。"""
        if not self.rewrite_result.running:
            return False
        self.rewrite_result.stopping = True
        return True

    def _task_strm_files(self) -> Iterator[Path]:
        """同步任務本機資料夾裡所有的 strm。"""
        for task in self.tasks:
            for dirpath, _, filenames in os.walk(Path(task.local).expanduser()):
                for name in filenames:
                    if name.lower().endswith(".strm"):
                        yield Path(dirpath) / name

    def _rewrite_one(self, path: Path, r: RewriteResult) -> None:
        try:
            old = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            r.errors.append(f"{path.name}：{exc}")
            return
        m = OWN_STRM_RE.match(old)
        if not m:
            r.skipped += 1
            return
        pickcode, ext, named = m.group(1).lower(), m.group(2) or "", m.group(3)
        # 原檔名：附在網址後面的那一段；沒有的話，strm 的檔名本來就是原檔名換掉副檔名
        file_name = unquote(named) if named else path.stem + ext
        new = strm_content(self.cfg, pickcode, file_name, self.base_url)
        if new == old:
            r.unchanged += 1
            return
        try:
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(new, encoding="utf-8")
            os.replace(tmp, path)
            r.rewritten += 1
        except OSError as exc:
            r.errors.append(f"{path.name}：{exc}")

    # ---------------- 115 上刪掉了（例如刪重複） ----------------

    def remove_local(self, file_ids: Iterable[int]) -> List[str]:
        """115 上刪掉了這些檔案（或資料夾）：本機的 strm 和同名的中繼資料一起刪、清掉對照表，回傳刪掉的 strm 路徑。

        資料夾只刪裡面的 strm 和中繼資料，其他檔案不動。不看「跟著刪」的設定，因為是使用者自己在 Mi302 刪的。
        正在同步時等同步做完。
        """
        with self._lock:
            return self._remove_local(file_ids)

    @contextmanager
    def linked_delete(self):
        """播放器先核對同步紀錄和 115 原檔，再刪遠端和本機。中途不能開始同步或改寫 strm。"""
        if not self._lock.acquire(blocking=False):
            raise P115Busy("正在同步或改寫 strm，請稍後再刪除")
        try:
            yield self._remove_local
        finally:
            self._lock.release()

    def _remove_local(self, file_ids: Iterable[int], *, prune_parent: bool = True) -> List[str]:
        ids = [int(i) for i in file_ids]
        removed: List[str] = []
        for task in self.tasks:
            ctx = _Ctx(task, self.p115.db)
            for fid in ids:
                old = ctx.index.get(fid)
                if not old:
                    continue
                path = ctx.local / old[0]
                self._change_held(task, lambda p: None if p == old[0] or old[1] and _under(p, old[0]) else p)
                if old[1]:
                    removed += _clear_tree(path)[1]
                    ctx.index.delete_tree(old[0])
                    continue
                if ctx.index.others_at(old[0], fid):
                    ctx.index.delete(fid)  # strm 是另一支影片在用的，留著
                    continue
                if path.suffix.lower() == ".strm":
                    for f in _sidecars(path.parent, path.stem):
                        f.unlink(missing_ok=True)
                path.unlink(missing_ok=True)
                ctx.index.delete(fid)
                removed.append(str(path))
                if prune_parent:
                    try:
                        path.parent.rmdir()  # 只有空資料夾才刪得掉
                    except OSError:
                        pass
        if self._held_changed:
            self._save_held()
        return removed

    def clear_local_dir(self, path: str) -> List[str]:
        """115 上已經刪掉的資料夾在本機對應的位置（同步紀錄裡不一定有）：裡面 Mi302 產生的 strm 和中繼資料刪掉，
        其他檔案不動，空了就連資料夾一起刪。回傳刪掉的 strm 路徑。正在同步時等同步做完。"""
        with self._lock:
            return _clear_tree(Path(path))[1]

    def remember_base_url(self, url: str) -> None:
        url = url.rstrip("/")
        if url and not self.cfg.base_url and self.p115.db.get_meta(SERVER_URL_META_KEY) != url:
            self.p115.db.set_meta(SERVER_URL_META_KEY, url)

    # ---------------- 同步進度 ----------------
    # 每個任務：since = 看過的最新修改時間，life_id／life_time = 處理到的生活事件，
    # indexed = 已經建好 p115_index，full_at／incremental_at = 上次同步時間

    def _states(self) -> Dict[str, dict]:
        try:
            return json.loads(self.p115.db.get_meta(STATE_META_KEY) or "{}")
        except ValueError:
            return {}

    def _save_state(self, task: StrmTask, **values) -> None:
        states = self._states()
        states.setdefault(task_key(task), {}).update(values)
        self.p115.db.set_meta(STATE_META_KEY, json.dumps(states))

    def task_states(self) -> List[dict]:
        """每個任務上次全量、增量同步的時間，給網頁顯示。"""
        states = self._states()
        return [states.get(task_key(t), {}) for t in self.tasks]

    # ---------------- 大批刪除先按住 ----------------

    def held_status(self) -> List[dict]:
        """等使用者確認才刪的 strm，一個任務一筆，給網頁顯示。"""
        if not self.cfg.delete_stale:
            return []
        out = []
        for task in self.tasks:
            held = self._held.get(task_key(task))
            if held:
                folders = held.folders()
                out.append({"id": held.id, "remote": task.remote, "local": task.local,
                            "count": len(held.paths), "total": held.total, "unknown": held.unknown,
                            "folder_count": len(folders), "folders": folders[:HELD_FOLDERS]})
        return out

    def held_folders(self, held_id: str, q: str, offset: int, limit: int) -> Optional[dict]:
        if not self.cfg.delete_stale:
            return None
        for task in self.tasks:
            held = self._held.get(task_key(task))
            if held and held.id == held_id:
                folders = held.folders(q, samples=True)
                return {"id": held.id, "remote": task.remote, "local": task.local, "total": len(folders),
                        "files": sum(f["count"] for f in folders), "items": folders[offset:offset + limit]}
        return None

    def confirm_held(self, held_id: str) -> bool:
        """使用者看過清單、確認要刪：在背景把那個任務全量同步一次，這次還是找不到、而且在清單裡的才刪。
        清單已經換掉丟 ValueError；正在同步回傳 False。"""
        held = next((h for t in self.tasks if (h := self._held.get(task_key(t))) and h.id == held_id), None)
        if held is None:
            raise ValueError("清單已經變了（這段時間又同步過），請重新看過再確認")
        if not self._begin(FULL):
            return False
        self.workers.start(self._run_started, FULL, held)
        return True

    def _load_held(self) -> Dict[str, HeldDeletes]:
        raw = self.p115.db.get_meta(HELD_META_KEY)
        if raw is None:
            return {}
        return {k: HeldDeletes(k, frozenset(h["paths"]), h["total"], h["unknown"]) for k, h in json.loads(raw).items()}

    def _save_held(self) -> None:
        self.p115.db.set_meta(HELD_META_KEY, json.dumps(
            {k: {"paths": sorted(h.paths), "total": h.total, "unknown": h.unknown} for k, h in self._held.items()}))
        self._held_changed = False

    def _held_paths(self, task: StrmTask) -> FrozenSet[str]:
        held = self._held.get(task_key(task))
        return held.paths if held else frozenset()

    def _set_held(self, task: StrmTask, paths: Iterable[str], total: int = 0, unknown: int = 0) -> None:
        """換掉這個任務等確認的清單；空的就是沒有要確認的了。"""
        key, paths = task_key(task), frozenset(paths)
        if paths:
            previous = self._held.get(key)
            self._held[key] = HeldDeletes(key, paths, total, unknown)
            self._save_held()
            # 清單 id 只取決於任務與路徑集合；同一份清單再次同步不重發。
            if self.on_alert and (not previous or previous.paths != paths):
                self.on_alert(f"115 同步｜{task.remote} 有 {len(paths)} 個 strm 待確認刪除，請到管理網頁檢查。")
        elif self._held.pop(key, None):
            self._save_held()

    def _change_held(self, task: StrmTask, change: Callable[[str], Optional[str]]) -> None:
        """清單裡的 strm 搬了（change 回傳新路徑）、不用刪了或已經刪了（回傳 None）。一次同步可能改很多次，同步完才存。"""
        held = self._held.get(task_key(task))
        if not held:
            return
        paths = frozenset(new for p in held.paths if (new := change(p)) is not None)
        if paths != held.paths:
            self._held_changed = True  # 由拿著鎖的人在放開之前存
            if paths:
                self._held[held.task] = HeldDeletes(held.task, paths, held.total, min(held.unknown, len(paths)))
            else:
                del self._held[held.task]

    def _hold(self, ctx: _Ctx, paths: Set[str], total: int, why: str = "一次刪這麼多") -> None:
        """這些 strm 先按住不刪，等使用者在網頁上確認。"""
        unknown = len(paths - ctx.index.files().keys())
        self._set_held(ctx.task, paths, total, unknown)
        self.result.held += len(paths)
        log.warning("%s：本機 %s 個 strm 裡有 %s 個在 115 上找不到了（%s 個不在同步紀錄裡），先不刪，等確認",
                    ctx.root, total, len(paths), unknown)
        note = f"{ctx.root}：本機有 {len(paths)} 個 strm（共 {total} 個）在 115 上找不到了，{why}，先不刪，等你確認"
        if unknown > HOLD_FEW:
            note += f"。其中 {unknown} 個不是從這個 115 目錄同步來的，先看看同步任務的 115 目錄是不是填錯了"
        self.result.notes.append(note)

    # ---------------- 整理完成通知 ----------------

    def _matches(self, path: str) -> Iterator[Tuple[StrmTask, str]]:
        """通知可能用本機或 115 路徑，逐層比對，避免「電影」誤中「電影版」。"""
        if not path or not path.startswith("/"):
            return
        path = path.rstrip("/") or "/"
        for task in self.tasks:
            for root in (Path(task.local).expanduser().as_posix(), remote_root(task)):
                rel = _rel(root, path)
                if rel is not None:
                    yield task, rel

    def needs_sync(self, path: str) -> bool:
        """Emby 媒體更新通知：現有檔案只掃本機，不再列 115。"""
        return next(self._matches(path), None) is not None and not Path(path).exists()

    def _targets(self, paths: Iterable[str]) -> Dict[str, Set[str]]:
        targets = defaultdict(set)
        for path in paths:
            matches = {(task_key(t), rel) for t, rel in self._matches(path)}
            if len(matches) != 1:
                return {}
            key, rel = matches.pop()
            if Path(rel).suffix.lower() in LIBRARY_VIDEO_EXTS | METADATA_EXTS:
                rel = posixpath.dirname(rel)
            if not rel:
                return {}
            targets[key].add(rel)
        return targets

    def notify_paths(self, paths: Iterable[str], mode: str = "auto") -> dict:
        """最後一筆通知後等 15 秒。整批有一筆無法定向，就一起交給生活事件增量。"""
        paths = set(paths)
        with self._notify_lock:
            self._pending.update(paths)
            self._incremental |= mode == INCREMENTAL or not paths or not self._targets(paths)
            start = not self._notify_due
            self._notify_due = time.monotonic() + self.notify_delay
            if start:
                self.workers.start(self._wait_notifications)
            return {"accepted": True, "mode": INCREMENTAL if self._incremental else TARGETED,
                    "queued_paths": len(self._pending)}

    def _wait_notifications(self) -> None:
        """等到能佔住同步鎖才取走通知；同步期間又來的通知另成一批。"""
        while not self._stop.wait(max(0, self._notify_due - time.monotonic())):
            if self.p115.breaker.tripped or self._lock.locked():
                self._stop.wait(0.5)
                continue
            with self._notify_lock:
                if time.monotonic() < self._notify_due:
                    continue
                targets = {} if self._incremental else self._targets(self._pending)
                mode = TARGETED if targets else INCREMENTAL
                if self._begin(mode):
                    batch, self._pending = self._pending, set()
                    self._incremental = False
                    self._notify_due = 0.0
                    break
        else:
            return
        self._run_started(mode, targets=targets)
        if self.p115.breaker.tripped and not self.workers.halted:
            # 列到一半才被限流，尚未處理的目錄也要在冷卻後補上。
            self.notify_paths(batch, INCREMENTAL if mode == INCREMENTAL else "auto")

    def _run_targeted(self, targets: Dict[str, Set[str]]) -> None:
        for task in self.tasks:
            folders = targets.get(task_key(task), set())
            for folder in sorted(folders):
                if self.workers.halted or self.p115.breaker.tripped:
                    return
                if not _inside_any(folder, folders):
                    self._guard(task, lambda: self._sync_folder(task, folder))

    def _sync_folder(self, task: StrmTask, folder: str) -> None:
        """只補寫通知範圍，不搬舊檔、不推進生活事件進度。移動、刪除由正常同步核對。"""
        ctx = _Ctx(task, self.p115.db)
        remote = posixpath.join(ctx.root, folder)
        self.p115.breaker.check()
        cid = self.p115.dir_id(remote)
        ctx.index.set(cid, folder, True)
        videos, metadata = [], []
        for rel, info in self.p115.walk(cid, folder, self.cfg.request_delay, dirs=True):
            self.workers.check()
            if info["is_dir"]:
                if safe_rel(rel):
                    ctx.index.set(info["id"], rel, True)
            elif Path(rel).suffix.lower() in VIDEO_EXTS:
                videos.append((rel, info))
            else:
                metadata.append((rel, info))
        restored = set()
        for rel, info in self._one_per_strm(remote, ctx.local, videos) + metadata:
            self.workers.check()
            target = self._target(rel, info)
            if target is None or not self._handle_file(ctx.local, target, info):
                continue
            path = target.as_posix()
            ctx.index.drop_others(path, info["id"])
            ctx.index.set(info["id"], path, False)
            restored.add(path)
        self._change_held(task, lambda p: None if p in restored else p)

    # ---------------- 漏同步提醒 ----------------

    def _ignored_dirs(self) -> Set[str]:
        return set(json.loads(self.p115.db.get_meta("p115_missed_ignored") or "[]"))

    def ignore_missed(self, remote: str, ignored: bool) -> None:
        db = self.p115.db
        with db.transaction() as conn:
            saved = conn.execute("SELECT value FROM meta WHERE key='p115_missed_ignored'").fetchone()
            paths = set(json.loads(saved[0])) if saved else set()
            if ignored:
                paths.add(remote)
            else:
                paths.discard(remote)
            db.set_meta("p115_missed_ignored", json.dumps(sorted(paths)))

    def missed_status(self, show_ignored: bool = False) -> dict:
        raw = self.p115.db.get_meta("p115_missed_sync")
        cached = json.loads(raw) if raw else {"checked_at": None, "error": "", "items": []}
        ignored = self._ignored_dirs()
        items = [dict(item, ignored=item["remote"] in ignored) for item in cached["items"]]
        return {**cached, "ignored_count": sum(item["ignored"] for item in items),
                "items": [item for item in items if show_ignored or not item["ignored"]]}

    @usage.module("sync")
    def check_missed(self) -> None:
        """只看各任務上一層。查詢失敗留著上次的結果，不能把沒查到當成沒有。"""
        roots = {remote_root(t) for t in self.tasks}
        items = []
        db = self.p115.db
        try:
            for parent in sorted({posixpath.dirname(root) for root in roots if root != "/"}):
                if self._stop.is_set():
                    return
                self.p115.breaker.check()
                cid = self.p115.dir_id(parent)
                self.p115.breaker.check()
                for entry in self.p115.list_dir(cid, partial=True):
                    if not entry["is_dir"]:
                        continue
                    remote = posixpath.join(parent, entry["name"])
                    if not any(_rel(root, remote) is not None or _rel(remote, root) is not None for root in roots):
                        items.append({"remote": remote, "parent": parent})
            error = ""
        except Exception as exc:
            error = logs.redact(str(exc))
            log.warning("檢查 115 漏同步目錄失敗：%s", error)
            raw = db.get_meta("p115_missed_sync")
            items = json.loads(raw)["items"] if raw else []
        db.set_meta("p115_missed_sync", json.dumps({"checked_at": int(time.time()), "items": items, "error": error}))

    # ---------------- 執行 ----------------

    def run(self, mode: str = FULL) -> SyncResult:
        if not self._begin(mode):
            log.info("115 strm 同步已在進行，略過")
            return self.result
        return self._run_started(mode)

    def _begin(self, mode: str) -> bool:
        """佔住同步鎖並換上新的結果，讓呼叫端立刻看得到「同步中」與這次的開始時間。"""
        if not self._lock.acquire(blocking=False):
            return False
        self.workers.cancel.clear()
        self.result = SyncResult(mode=mode, started=time.time(), running=True)
        self._dirs = {}
        self._latest = None
        return True

    @usage.module("sync")
    def _run_started(self, mode: str, confirmed: Optional[HeldDeletes] = None,
                     targets: Optional[Dict[str, Set[str]]] = None) -> SyncResult:
        """confirmed：使用者確認要刪的清單，只全量同步那一個任務。"""
        r = self.result
        try:
            if targets:
                self._run_targeted(targets)
            else:
                self._run(mode, confirmed)
            if (mode == FULL and not confirmed and self.tasks and not r.errors
                    and not self.workers.halted and not self.p115.breaker.tripped):
                self.check_missed()
        finally:
            if self._held_changed:
                self._save_held()
            r.running = False
            r.finished = time.time()
            self._lock.release()
        self._save_last_result(r)
        log.info(
            "115 strm %s同步完成：生活事件 %s，搬移 %s，新增/更新 %s（新檔 %s），未變 %s，下載中繼資料 %s，刪除 %s，錯誤 %s",
            {INCREMENTAL: "增量", TARGETED: "定向"}.get(mode, "全量"), r.events, r.moved,
            r.strm_created, len(r.new_files), r.strm_unchanged, r.metadata_downloaded, r.removed, len(r.errors),
        )
        if self.on_done:
            try:
                self.on_done(r)
            except Exception:
                log.exception("同步後續處理失敗")
        return r

    def _load_last_result(self) -> SyncResult:
        """上一次同步的結果摘要（存在 meta）；沒有、壞掉回傳空的。"""
        db = getattr(self.p115, "db", None)
        try:
            raw = json.loads(db.get_meta(LAST_RESULT_META_KEY) or "{}") if db is not None else {}
            keep = {f.name for f in fields(SyncResult)} - {"running", "new_files", "replaced", "changed"}
            return SyncResult(**{k: v for k, v in raw.items() if k in keep})
        except (ValueError, TypeError, AttributeError, sqlite3.Error):
            return SyncResult()

    def _save_last_result(self, r: SyncResult) -> None:
        """同步結果的摘要記進 meta（新檔清單這些只記數量、錯誤最多 20 條）：重新啟動後網頁還看得到上次同步。"""
        db = getattr(self.p115, "db", None)
        if db is None:
            return
        d = {k: v for k, v in r.as_dict().items() if k not in ("running", "new_files", "replaced", "changed")}
        d["errors"] = d["errors"][:20]
        try:
            db.set_meta(LAST_RESULT_META_KEY, json.dumps(d, ensure_ascii=False))
        except sqlite3.Error as exc:  # 程式正在結束、資料庫已經關了
            log.debug("記不下同步結果：%s", exc)

    def _run(self, mode: str, confirmed: Optional[HeldDeletes] = None) -> None:
        if self.p115.breaker.tripped:
            # 115 限流或登入失效：再打只會封更久，等冷卻期過了再同步
            self.result.notes.append(self.p115.breaker.message() + "，這次不同步")
            log.warning("115 熔斷中，略過同步：%s", self.p115.breaker.reason)
            return
        states = self._states()
        full: List[StrmTask] = []
        incremental: List[StrmTask] = []
        for task in self.tasks:
            if confirmed and task_key(task) != confirmed.task:
                continue
            if mode == INCREMENTAL and states.get(task_key(task), {}).get("indexed"):
                incremental.append(task)
            else:
                if mode == INCREMENTAL:
                    # 還沒全量同步過（或是舊版同步的），先全量一次建立對照表
                    self.result.fell_back_to_full.append(task.remote)
                full.append(task)

        events: Optional[List[dict]] = None
        pointers = [states[task_key(t)].get("life_id") or 0 for t in incremental]
        if incremental and self.p115.cookies and not self.p115.cookie_usable:
            self.result.notes.append("115 cookie 失效，這次只用開放平台補抓新檔案；115 上刪掉、搬走的，重新掃碼登入後才會跟著變")
        if incremental and self.p115.cookie_usable and any(pointers):
            first = min((states[task_key(t)] for t in incremental if states[task_key(t)].get("life_id")),
                        key=lambda st: st["life_id"])
            try:
                events = self.p115.life_events(first["life_id"], first.get("life_time") or 0)
                self.result.events = len(events)
            except LifeEventGap as exc:
                self.result.notes.append(f"{exc}，改跑全量")
                for task in incremental:
                    self.result.fell_back_to_full.append(task.remote)
                full += incremental
                incremental = []
            except P115Error as exc:
                # 讀不到事件時仍然用修改時間補抓新檔案，事件下次再讀
                self.result.errors.append(f"讀取 115 生活事件失敗：{exc}")
                log.warning("讀取 115 生活事件失敗，這次只用修改時間補抓：%s", exc)

        jobs = [(t, lambda t=t: self._run_full(t, confirmed.paths if confirmed else frozenset())) for t in full]
        jobs += [(t, lambda t=t: self._run_incremental(t, states[task_key(t)], events)) for t in incremental]
        for i, (task, job) in enumerate(jobs):
            if self.p115.breaker.tripped:
                left = "、".join(t.remote for t, _ in jobs[i:])
                self.result.notes.append(f"{self.p115.breaker.message()}，這些任務這次不同步：{left}")
                break
            if self.workers.halted:
                self.result.stopped = self.workers.by_user
                left = "、".join(t.remote for t, _ in jobs[i:])
                self.result.notes.append(f"{'按了停止' if self.result.stopped else '程式要結束'}，這些任務這次不同步：{left}")
                break
            self._guard(task, job)

    def _guard(self, task: StrmTask, job: Callable[[], None]) -> None:
        """一個任務出錯不影響其他任務，錯誤顯示在網頁上。"""
        try:
            job()
        except Stopped:
            # 進度（since、生活事件）還沒存，也不刪沒列到的 strm；沒做完的下次同步重做，重做只會判定為「未變」
            self.result.stopped = self.result.stopped or self.workers.by_user
            why = "按了停止" if self.workers.by_user else "程式要結束"
            self.result.notes.append(f"{task.remote}：{why}，同步中途停下，下次同步再補")
        except Exception as exc:
            if not isinstance(exc, P115Error):
                log.exception("115 strm 同步發生未預期的錯誤")
            msg = f"{task.remote}: {exc}"
            log.error("115 strm 同步失敗：%s", msg)
            self.result.errors.append(msg)

    def run_in_background(self, mode: str = FULL) -> bool:
        if not self._begin(mode):
            return False
        self.workers.start(self._run_started, mode)
        return True

    def start_schedule(self) -> None:
        """定時同步；間隔在網頁上可隨時修改，所以每分鐘檢查一次是否到期。

        interval（分鐘）跑增量；full_interval（小時）跑全量，依各任務上次全量的時間計算，
        重新啟動不會重新計時。兩者同時到期時只跑全量。
        """

        def loop():
            last_inc = time.time()
            while not self._stop.wait(60):
                try:
                    if not (self.p115.logged_in and self.tasks) or self.p115.breaker.tripped:
                        continue  # 115 熔斷中就等冷卻期過了再排
                    now = time.time()
                    if self._full_due(now):
                        last_inc = now
                        self.run(FULL)
                    elif self.cfg.interval > 0 and now - last_inc >= self.cfg.interval * 60:
                        last_inc = now
                        self.run(INCREMENTAL)
                except Exception:
                    # 任務裡的錯誤 _guard 會接住；這裡接的是任務以外的（資料庫暫時寫不進去、115 回了看不懂的事件…）。
                    # 不接的話這條執行緒就結束了，之後都不會再自動同步，網頁上也看不出來
                    log.exception("定時同步這一輪出錯，下一輪照常")

        self.workers.start(loop)

    def cancel(self) -> bool:
        """按了停止：這一次同步在兩個檔案之間停下，進度不存、不刪 strm，下次同步再補；定時同步照舊。
        沒在同步回傳 False。"""
        if not self.result.running:
            return False
        self.workers.cancel.set()
        return True

    def stop(self) -> None:
        """程式關閉時：停掉定時同步；正在跑的那一次在兩個檔案之間停下（進度不存，下次再補）。"""
        self._stop.set()

    def close(self) -> None:
        """程式結束時關掉下載 nfo、圖片用的連線池。"""
        self._http.close()

    def _full_due(self, now: float) -> bool:
        if self.cfg.full_interval <= 0:
            return False
        if self.p115.cookies and not self.p115.cookie_usable:
            return False  # 導不出目錄樹，改用開放平台一個資料夾一個資料夾列容易被限流；等重新掃碼登入再補
        states = self._states()
        done = [states.get(task_key(t), {}).get("full_at") for t in self.tasks]
        done = [t for t in done if t]
        # 從沒同步過的任務等使用者第一次按同步（或增量同步自動補全量），這裡不搶著跑
        return bool(done) and now - min(done) >= self.cfg.full_interval * 3600

    def _latest_event(self) -> Tuple[int, int]:
        """目前最新的生活事件；全量同步前記下，同步期間發生的事件下次增量再處理。"""
        if self._latest is None:
            self._latest = (0, 0)
            if self.p115.cookie_usable:
                try:
                    if not self._life_enabled:
                        self.p115.enable_life()
                        self._life_enabled = True
                    self._latest = self.p115.latest_life_event()
                except P115Error as exc:
                    log.warning("讀取 115 生活事件失敗，增量同步只能靠修改時間：%s", exc)
                    self.result.notes.append(f"讀不到 115 生活事件（{exc}），這次只依修改時間補抓")
        return self._latest

    def _run_full(self, task: StrmTask, confirmed: FrozenSet[str] = frozenset()) -> None:
        """confirmed：使用者確認過可以刪的 strm（相對路徑）。"""
        ctx = _Ctx(task, self.p115.db)
        remote, local = task.remote, ctx.local
        log.info("開始全量同步 115:%s -> %s", remote, local)
        life = self._latest_event()
        cid = self.p115.dir_id(remote)
        local.mkdir(parents=True, exist_ok=True)
        produced: set[str] = set()
        rows: List[Tuple[int, str, bool]] = []
        newest = 0
        listing = self._full_entries(task, cid)
        metadata: List[Tuple[str, dict]] = []

        def place(rel: str, info: dict) -> None:
            target = self._target(rel, info)
            if target is None:
                return
            place = target.as_posix()
            if self._handle_file(local, target, info) is None:
                # 115 沒給 pickcode，寫不了 strm；檔案還在，原本的（可能在舊位置）照舊留著，不能當成刪掉
                old = ctx.index.get(info["id"])
                if old and (local / old[0]).is_file():
                    place = old[0]
            produced.add(str(local / place))
            rows.append((info["id"], place, False))

        videos: List[Tuple[str, dict]] = []
        for rel, info in listing.entries:
            self.workers.check()  # 停下要直接丟出去：照常做完的話，沒列到的檔案會被當成已經刪掉
            if info["is_dir"]:
                if safe_rel(rel):
                    rows.append((info["id"], rel, True))
                continue
            newest = max(newest, info.get("mtime") or 0)
            if Path(rel).suffix.lower() in VIDEO_EXTS:
                videos.append((rel, info))
            else:
                metadata.append((rel, info))
        if listing.deletable:
            here = {fid for fid, _, _ in rows} | {info["id"] for _, info in videos + metadata}
            ctx.gone = ctx.index.rows().keys() - here
        # 115 上搬過、改過名的先在本機搬過去，再產生 strm：直接在新位置產生的話，舊的會被當成刪掉、新的當成新片，
        # 看過、續播點、收藏和刮削資料都不見（平常由生活事件處理；事件讀不到、改跑全量時靠這裡）
        self._follow_moved_dirs(ctx, [(fid, rel) for fid, rel, _ in rows])
        videos = self._one_per_strm(remote, local, videos)
        self._follow_moved_files(ctx, videos)
        # strm 先全部產生（不用問 115），中繼資料最後再一個一個下載（每個要取一次直鏈、要隔開）：
        # 新片不必等前面幾千個 nfo、海報下載完才出現
        for rel, info in videos:
            self.workers.check()
            place(rel, info)
        for rel, info in metadata:
            self.workers.check()
            place(rel, info)
        # 刪舊 strm、換索引、存進度之前再看一次：最後一項做完才按停止，也照樣不刪、不存（下次同步重做只會是「未變」）
        self.workers.check()
        known = ctx.index.rows()
        if not listing.deletable:
            self._note_unlisted(remote, listing)
            unseen = set(known)  # 沒列到的不知道還在不在：同步紀錄照舊留著，之後的生活事件還要靠它找到本機的檔案
        else:
            held: Set[str] = set()
            if self.cfg.delete_stale:
                kept = produced | {str(local / p) for p in listing.keep}
                held = self._hold_stale(ctx, kept, confirmed)
                self._remove_stale(local, kept | {str(local / p) for p in held})
            else:
                self._set_held(task, ())
            unseen = {fid for fid, (path, is_dir) in known.items() if not is_dir and (path in listing.keep or path in held)}
        ids, taken = {fid for fid, _, _ in rows}, {path for _, path, _ in rows}
        rows += [(fid, *known[fid]) for fid in unseen if fid not in ids and known[fid][0] not in taken]
        ctx.index.replace_all(rows)
        self._prune_all(ctx)
        self._save_full_state(task, listing, newest, life)

    def _save_full_state(self, task: StrmTask, listing: _Listing, newest: int, life: Tuple[int, int]) -> None:
        """檔案清單或生活事件沒讀完整時，保留那一邊的進度，讓下次增量能補抓。"""
        state = {"since": newest or int(time.time()), "full_at": int(time.time()), "indexed": True}
        before = self._states().get(task_key(task), {})
        if before.get("since") and (listing.incomplete or listing.short):
            state["since"] = before["since"]  # 可能漏了新檔案：下次增量同步從原本的時間再找一次
        if life[0] or not before.get("life_id"):
            state.update(life_id=life[0], life_time=life[1])  # 讀不到最新的事件時留著原本的位置，之後接著讀
        self._save_state(task, **state)

    def _note_unlisted(self, remote: str, listing: _Listing) -> None:
        if listing.unplaced:
            self.result.notes.append(f"{remote}：有資料夾查不到路徑，這次不刪除本機多出來的 strm")
        if listing.incomplete:
            names = "、".join(p or "最上層" for p in listing.incomplete[:3])
            self.result.notes.append(
                f"{remote}：115 沒把 {len(listing.incomplete)} 個資料夾列完整（{names}），可能少了幾支新片，也不刪本機多出來的 strm；下次全量同步再補")

    def _follow_moved_dirs(self, ctx: _Ctx, dirs: List[Tuple[int, str]]) -> None:
        """115 上換了位置的資料夾，本機整個搬過去（連同只有本機有的刮削資料）。新位置已經有東西的不搬，裡面的影片等一下一支一支搬。"""
        known = ctx.index.dirs()
        now = {rel: fid for fid, rel in dirs}
        moves = []
        for fid, rel in dirs:
            old = known.get(fid)
            if old is None:
                continue
            other = now.get(old, fid)
            if other != fid and known.get(other, old) == old:
                continue  # 原本的名字給了一個沒見過的資料夾：本機那裡的東西不一定是搬走的這個的，一支一支比對著搬
            moves.append((fid, old, rel))
        self._move_in_order(ctx, moves, is_dir=True)

    def _follow_moved_files(self, ctx: _Ctx, videos: List[Tuple[str, dict]]) -> None:
        """115 上換了位置的影片，本機的 strm 和同名的刮削資料搬過去。舊位置的 strm 已經是別支影片的不搬。"""
        known = ctx.index.rows()
        moves = []
        for rel, info in videos:
            new, old = self._strm_rel(rel, info), known.get(info["id"])
            if new and old and not old[1] and old[0] != new and self._points_to(ctx.local / old[0], info):
                moves.append((info["id"], old[0], new))
        self._move_in_order(ctx, moves, is_dir=False)

    def _move_in_order(self, ctx: _Ctx, moves: List[Tuple[int, str, str]], is_dir: bool, merge: bool = False) -> None:
        """本機搬檔案或資料夾：(115 id, 原本的位置, 新位置)，都是相對路徑。

        新位置還被另一個也要搬的佔著（A 改成 B、B 改成 C，整季集數往後移一集），等它先走；互換位置的（繞成一圈）
        先把一個挪到暫時的名字。新位置有別的東西的不搬；merge（資料夾）時併進去。
        位置沒變的資料夾也要給：外面那層換成別的同名資料夾時，路徑看起來一樣，它卻會跟著原本那層被搬走。
        """
        moving = {old for _, old, new in moves if old != new}
        pending = {old: (fid, new) for fid, old, new in sorted(moves, key=lambda m: m[1].count("/"))
                   if old != new or _inside_any(old, moving)}

        def taken(new: str) -> bool:  # 搬進自己原本的位置底下（外面那層換成別的資料夾）也算
            return new in pending or _inside_any(new, pending)

        while pending:
            self.workers.check()
            old = next((o for o, (_, new) in pending.items() if not taken(new)), None)
            circle = old is None
            if old is None:
                old = next(iter(pending))
            fid, new = pending.pop(old)
            if circle:
                to = self._spare_name(ctx, old, is_dir)
                pending[to] = (fid, new)
            else:
                to = new
                if (ctx.local / to).exists() and not (merge if is_dir else self._replaceable(ctx, to)):
                    continue
            if is_dir:
                self._move_dir(ctx, old, to)  # 同步紀錄裡在它底下的一起改；還沒搬的也要跟著改
                changed = [(to + p[len(old):] if _under(p, old) else p, job) for p, job in pending.items()]
                pending = dict(changed)
                for p in [p for p, job in changed if p == job[1] and not _inside_any(p, pending)]:
                    del pending[p]  # 跟著上一層就搬到了
            else:
                self._move_file(ctx, old, to)
                ctx.index.drop_others(to, fid)
                ctx.index.set(fid, to, False)

    @staticmethod
    def _spare_name(ctx: _Ctx, old: str, is_dir: bool) -> str:
        """互換名字時先用的暫時名字；上次停在一半留下的不能蓋掉。"""
        stem, ext = (old, "") if is_dir else (old[:-len(".strm")], ".strm")
        n = 0
        while (ctx.local / (name := f"{stem}{SWAP_SUFFIX}{n or ''}{ext}")).exists():
            n += 1
        return name

    @staticmethod
    def _replaceable(ctx: _Ctx, rel: str) -> bool:
        """本機這個檔案是不是 115 上已經沒有的那支的（刪掉舊版本、把新的改成同一個名字）：可以直接換成新的。"""
        users = ctx.index.others_at(rel, 0)
        return bool(users) and users <= ctx.gone

    def _one_per_strm(self, remote: str, local: Path, videos: List[Tuple[str, dict]]) -> List[Tuple[str, dict]]:
        """同一個資料夾裡只差副檔名的影片（X.mkv、X.mp4）會對到同一個 X.strm：每個 strm 只給一支。

        不然每次全量同步都輪流改寫 strm、把媒體資訊刪掉重新探測。留 strm 現在指著的那支（媒體資訊、觀看紀錄是它的），
        都不是就留最大的；其他的不產生 strm、不記進同步紀錄，結果裡提醒。
        """
        groups: Dict[str, List[Tuple[str, dict]]] = {}
        out: List[Tuple[str, dict]] = []
        for rel, info in videos:
            key = self._strm_rel(rel, info)
            if key is None:
                out.append((rel, info))  # 不產生 strm 的（太小、路徑不安全）照舊交給 _target 判斷
            else:
                groups.setdefault(key, []).append((rel, info))
        skipped: List[str] = []
        for key, members in groups.items():
            if len(members) > 1:
                keep = self._strm_owner(local / key, members)
                others = [rel for rel, info in members if info is not keep[1]]
                log.warning("115 上 %s 都對到 %s，只用 %s", "、".join(rel for rel, _ in members), key, keep[0])
                skipped += others
                members = [keep]
            out += members
        if skipped:
            self.result.notes.append(
                f"{remote}：有 {len(skipped)} 支影片和同一個資料夾裡只差副檔名的另一支對到同一個 strm，沒有產生 strm"
                f"（例如 {'、'.join(skipped[:3])}）；每個 strm 用原本在用的那支，不然用最大的。不要的版本可以在 115 上刪掉")
        return out

    def _strm_rel(self, rel: str, info: dict) -> Optional[str]:
        """影片在本機的 strm（相對路徑）；太小、路徑不安全而不產生 strm 的是 None。"""
        if not safe_rel(rel) or Path(rel).suffix.lower() not in VIDEO_EXTS:
            return None
        if info["size"] < self.cfg.min_size_mb * 1024 * 1024:
            return None
        return Path(rel).with_suffix(".strm").as_posix()

    def _strm_owner(self, strm: Path, members: List[Tuple[str, dict]]) -> Tuple[str, dict]:
        """幾支影片搶同一個 strm：strm 現在指著哪支就留哪支；都不是就留有 pickcode、最大的，一樣大留 id 小的。"""
        for rel, info in members:
            if self._points_to(strm, info):
                return rel, info
        return max(members, key=lambda m: (bool(m[1].get("pickcode")), m[1]["size"], -m[1]["id"]))

    @staticmethod
    def _points_to(strm: Path, info: dict) -> bool:
        """本機的 strm 是不是指著這支 115 檔案（比 pickcode）。"""
        try:
            current = extract_pickcode(strm.read_text(encoding="utf-8").strip())
        except OSError:
            return False
        return bool(current) and current == (info.get("pickcode") or "").lower()

    def _full_entries(self, task: StrmTask, cid: int) -> _Listing:
        """全量同步要處理的檔案和資料夾。

        有 cookie 時用導出目錄樹；導出、列檔案或查路徑失敗就改回逐層列目錄。115 一直說還有別的導出任務在跑、
        被限流時例外：丟出去，這個任務這次不同步。
        """
        if self.p115.cookie_usable:
            try:
                tree = self.p115.export_tree(cid, task.remote)
                found = self._tree_entries(task, cid, tree)
            except P115Throttled:
                raise  # 被限流時改逐層列目錄只會打得更多
            except P115Busy as exc:
                # 115 還在跑別的導出任務：改逐層列目錄要一個資料夾一個資料夾問 115，容易被限流；這個任務下次再全量
                raise P115Busy(f"{exc}，這次不全量同步，下次再試") from exc
            except P115Error as exc:
                log.warning("115 目錄樹比對失敗，改成逐層列目錄：%s", exc)
                self.result.notes.append(f"{task.remote}：目錄樹比對失敗（{exc}），改成逐層列目錄")
            else:
                if found is not None:
                    return found
        incomplete: List[str] = []
        return _Listing(self.p115.walk(cid, delay=self.cfg.request_delay, dirs=True, incomplete=incomplete), incomplete=incomplete)

    def _tree_entries(
        self, task: StrmTask, cid: int, tree: List[Tuple[str, ...]]
    ) -> Optional[_Listing]:
        files: List[dict] = []
        short = False
        try:
            for f in self.p115.iter_changed_files(cid, 0):
                files.append(f)
        except P115Incomplete as exc:
            short = True  # 少的幾個在目錄樹裡看得到，下面照目錄樹保留
            log.warning("%s：%s", task.remote, exc)
        # 列出的影片比目錄樹少很多，代表清單不完整；照這份清單會漏檔、誤刪，改回逐層列目錄
        in_tree = sum(1 for parts in tree if Path(parts[-1]).suffix.lower() in VIDEO_EXTS)
        listed = sum(1 for f in files if Path(f["name"]).suffix.lower() in VIDEO_EXTS)
        if listed < in_tree * MIN_LISTED_RATIO:
            log.warning("115 列出的影片（%s）比目錄樹（%s）少很多，改成逐層列目錄", listed, in_tree)
            self.result.notes.append(f"{task.remote}：115 列出的影片比目錄樹少，改成逐層列目錄")
            return None
        hints = _TaskIndex(self.p115.db, task_key(task)).dirs()
        dirs, unmatched = match_tree_dirs(tree, files, cid, hints)
        queries = self._resolve_tree_dirs(task, dirs, unmatched, tree_folders(tree), hints)
        missing = {f["parent_id"] for f in files} - dirs.keys()
        log.info(
            "全量同步 115:%s：目錄樹 %s 項、檔案 %s 個、資料夾 %s 個（另外查了 %s 次路徑，%s 個資料夾查不到）",
            task.remote, len(tree), len(files), len(dirs) - 1, queries, len(missing),
        )
        entries: List[Tuple[str, dict]] = [
            (rel, {"is_dir": True, "id": d}) for d, rel in sorted(dirs.items(), key=lambda kv: kv[1]) if rel
        ]
        placed: Set[str] = set()
        for f in files:
            parent = dirs.get(f["parent_id"])
            if parent is not None:
                rel = posixpath.join(parent, f["name"]) if parent else f["name"]
                placed.add(rel)
                entries.append((rel, {**f, "is_dir": False}))
        # 目錄樹裡有、115 卻沒列出來的影片（清單少給了，或導出之後才刪掉）：不能當成已刪除，
        # 這次保留它們的 strm；下次全量兩邊都沒有才刪
        keep = {
            Path("/".join(parts)).with_suffix(".strm").as_posix()
            for parts in tree
            if Path(parts[-1]).suffix.lower() in VIDEO_EXTS and "/".join(parts) not in placed
        }
        if keep:
            log.warning("115 沒列出目錄樹裡的 %s 個影片，這次保留它們的 strm：%s", len(keep), sorted(keep)[:5])
            self.result.notes.append(f"{task.remote}：115 沒列出目錄樹裡的 {len(keep)} 個影片，這次保留它們的 strm 不刪")
        return _Listing(entries, keep, unplaced=len(missing), short=short)

    def _resolve_tree_dirs(
        self, task: StrmTask, dirs: Dict[int, str], unmatched: List[int], folders: Set[str], hints: Dict[int, str]
    ) -> int:
        """補齊 dirs：用檔名對不上的資料夾，以及只有子資料夾、沒有檔案的資料夾（例如只放各季的劇集資料夾）。

        後者不影響產生 strm，但增量同步遇到它改名、搬移、刪除時，要靠記下的 id 把本機整個資料夾（連同刮削
        資料）一起搬。每查一個資料夾，115 會一起給它所有上層資料夾的 id，所以一次能補好幾層。回傳查了幾次。
        """
        root = remote_root(task)
        by_path = {rel: d for d, rel in dirs.items()}
        asked: Set[int] = set()

        def ask(d: int) -> None:
            if d in asked:
                return
            asked.add(d)
            path = ""
            for aid, name in self._remote_ancestors(d) or []:
                path = f"{path}/{name}"
                rel = _rel(root, path)
                if not rel:
                    continue  # 任務目錄本身或更上層
                wrong = by_path.get(rel)
                if wrong is not None and wrong != aid:
                    dirs.pop(wrong, None)  # 115 說這個路徑是別的資料夾：先前用檔名對錯了
                    queue.append(wrong)
                if aid in dirs:
                    by_path.pop(dirs[aid], None)
                dirs[aid] = rel
                by_path[rel] = aid

        def drain() -> None:
            while queue:
                d = queue.pop()
                if d not in dirs:  # 可能已經在查別的資料夾時順便查到了
                    ask(d)

        queue = list(unmatched)
        drain()
        # 只有子資料夾的資料夾：先用上次記下的 id，其餘從它底下已知的資料夾往上查
        for d, rel in hints.items():
            if rel in folders and rel not in by_path and d not in dirs:
                dirs[d] = rel
                by_path[rel] = d
        below = _known_below(by_path)
        for rel in sorted(folders, key=lambda r: -r.count("/")):
            if rel not in by_path and rel in below:
                ask(below[rel])
        drain()
        return len(asked)

    def _run_incremental(self, task: StrmTask, state: dict, events: Optional[List[dict]]) -> None:
        ctx = _Ctx(task, self.p115.db)
        ctx.local.mkdir(parents=True, exist_ok=True)
        pointer = state.get("life_id") or 0
        if events is not None and pointer:
            mine = [e for e in events if e["id"] > pointer]
            if mine:
                self._apply_events(ctx, mine)
                self.workers.check()  # 存讀到哪一筆之前：按了停止就不存，下次重讀（重做只會是「未變」）
                self._save_state(task, life_id=mine[-1]["id"], life_time=mine[-1]["mtime"])
        elif not pointer and self.p115.cookie_usable:
            # 之前沒讀過事件（例如只用開放平台）：從現在開始記
            life = self._latest_event()
            if life[0]:
                self._save_state(task, life_id=life[0], life_time=life[1])
        self._scan_recent(ctx, state)
        self._prune_all(ctx)

    # ---------------- 增量：生活事件 ----------------

    def _apply_events(self, ctx: _Ctx, events: List[dict]) -> None:
        """同一個檔案、資料夾只看最後一個事件，那就是它現在的狀態。

        先處理還在的（搬移、改名、新增），再一起算哪些真的沒了，最後才刪：照事件順序邊看邊刪的話，刪掉舊資料夾的事件
        可能排在影片搬出去的前面，影片連同刮削資料先被刪掉；也沒辦法先知道這一批一共要刪多少。
        """
        log.info("處理 %s 個 115 生活事件（%s）", len(events), ctx.root)
        moved, added, files, gone = [], [], [], []
        fate: Dict[str, bool] = {}  # 有事件的，原本的本機相對路徑 → 還在不在
        for ev in sorted({e["file_id"]: e for e in events}.values(), key=lambda e: e["id"]):
            self.workers.check()
            old = ctx.index.get(ev["file_id"])
            if not old and (ev["type"] == LIFE_DELETE or not ev["is_dir"] and not self._wanted(ev["name"])):
                continue  # 本機沒有的、跟影片無關的，不必查它在哪裡
            rel = self._event_rel(ctx, ev)
            here = rel is not None and (ev["is_dir"] or self._target(rel, ev) is not None)
            if here:
                (files if not ev["is_dir"] else moved if old else added).append((ev, rel))
            elif old:
                gone.append(ev["file_id"])  # 刪掉、移出任務目錄，或改名成不是影片
            if old:
                fate[old[0]] = here
        ctx.gone = self._gone_ids(ctx, gone, {e["file_id"] for e, _ in moved + files}, fate)
        # 併資料夾前就要知道哪些同名檔案稍後會搬走，先把位置讓出來。
        ctx.destinations = {ev["file_id"]: dest for ev, rel in files if (dest := self._strm_rel(rel, ev))}
        # 資料夾先搬，再搬有事件的影片。新出現的資料夾裡可能有影片接手原名，最後才列，避免蓋掉還沒搬的。
        self._move_in_order(ctx, [(ev["file_id"], ctx.index.get(ev["file_id"])[0], rel) for ev, rel in moved if rel],
                            is_dir=True, merge=True)
        infos = [(rel, {"id": ev["file_id"], "name": ev["name"], "pickcode": ev["pickcode"], "size": ev["size"],
                        "mtime": ev["mtime"]}) for ev, rel in files]
        self._follow_moved_files(ctx, infos)
        for ev, rel in moved + added:
            self.workers.check()
            try:
                self._event_dir(ctx, ev, rel)
            except P115NotFound:
                continue  # 之後又被刪掉或移走了
        for ev, rel in moved + added + files:
            self._know_folder(ctx, ev["parent_id"], rel)
        for rel, info in infos:
            self.workers.check()
            self._place_file(ctx, rel, info)
        if self.cfg.delete_stale:
            self._delete_gone(ctx)

    @staticmethod
    def _know_folder(ctx: _Ctx, cid: int, rel: str) -> None:
        """記下它所在資料夾的 id：全量同步時是空的資料夾不在同步紀錄裡，不記的話之後它改名、刪掉，本機跟不上。"""
        folder = posixpath.dirname(rel)
        if folder and not ctx.index.get(cid):
            ctx.index.set(cid, folder, True)

    @staticmethod
    def _gone_ids(ctx: _Ctx, gone: List[int], here: Set[int], fate: Dict[str, bool]) -> Set[int]:
        """115 上已經沒有的 id：事件說沒了的，和跟著上層資料夾一起沒了的（115 只給資料夾那一筆事件）。
        資料夾裡面自己有事件的照它自己的；在裡面的子資料夾有事件的，照離它最近的那一層。"""
        out = set(gone)
        for fid in gone:
            path, is_dir = ctx.index.get(fid) or ("", False)
            if not is_dir:
                continue
            for row in ctx.index.tree(path):
                top = row["path"]
                while top not in fate:
                    top = posixpath.dirname(top)
                if row["file_id"] not in here and not fate[top]:
                    out.add(row["file_id"])
        return out

    def _delete_gone(self, ctx: _Ctx) -> None:
        """刪掉 ctx.gone（115 上已經沒有的）在本機的 strm 和刮削資料。一次太多、或之前就按住的，先不刪，等使用者確認。"""
        rows = ctx.index.rows()
        gone = {fid: rows[fid] for fid in ctx.gone if fid in rows}
        if not gone:
            return
        alive = {path for fid, (path, is_dir) in rows.items() if not is_dir and fid not in gone}
        for fid in [fid for fid, (path, is_dir) in gone.items() if not is_dir and path in alive]:
            ctx.index.delete(fid)  # 那個檔案是別支在用的（同名重新上傳、舊版同步多記的），本機的不刪
            del gone[fid]
        folders: List[str] = []  # 只留最外層的
        for path in sorted({path for path, is_dir in gone.values() if is_dir}, key=len):
            if not any(_under(path, f) for f in folders):
                folders.append(path)
        inside = {f: {p for p in self._strm_in(ctx, f) if p not in alive} for f in folders}
        loose = {fid: path for fid, (path, is_dir) in gone.items() if not is_dir and not any(_under(path, f) for f in folders)}
        strms = {p for p in loose.values() if p.endswith(".strm") and (ctx.local / p).is_file()}
        strms = strms.union(*inside.values())
        waiting = self._held_paths(ctx.task)
        if len(strms) > HOLD_FEW:  # 不然不必數本機一共幾個
            total = sum(1 for _ in _local_strm(ctx.local))
            if _too_many(len(strms), total):
                self._hold(ctx, strms | waiting, total)
                return
        more: Set[str] = set()
        for folder in folders:
            if inside[folder] & waiting:
                more |= inside[folder]  # 裡面有等確認的：整個資料夾一起等
            else:
                self._delete_folder(ctx, folder, inside[folder], alive)
        for fid, path in loose.items():
            if path not in waiting:
                self._delete_file(ctx, path, alive)
                ctx.index.delete(fid)
        if more - waiting:
            self._hold(ctx, more | waiting, sum(1 for _ in _local_strm(ctx.local)), "同一個資料夾裡有之前先按住的")

    @staticmethod
    def _strm_in(ctx: _Ctx, folder: str) -> Set[str]:
        """本機這個資料夾（相對路徑）裡所有的 strm（相對路徑）。"""
        return {f.relative_to(ctx.local).as_posix() for f in _local_strm(ctx.local / folder)}

    def _delete_folder(self, ctx: _Ctx, folder: str, strms: Set[str], alive: Set[str]) -> None:
        path = ctx.local / folder
        if any(_under(p, folder) for p in alive):  # 同一個位置又有了新的資料夾：只刪沒了的那幾支
            for p in strms:
                self._delete_file(ctx, p, alive)
        else:
            self.result.removed += _clear_tree(path)[0]
            self.result.changed.append(str(path))
            log.info("115 上已刪除或移走，本機跟著刪：%s", folder)
            ctx.to_prune.add(path.parent)
        for row in ctx.index.tree(folder):
            if row["file_id"] in ctx.gone:
                ctx.index.delete(row["file_id"])

    def _delete_file(self, ctx: _Ctx, rel: str, alive: Set[str]) -> None:
        """刪掉一個本機檔案；是 strm 就連同名的中繼資料一起（115 上還有的不刪），其他檔案不動。"""
        path = ctx.local / rel
        doomed = [path]
        if path.suffix.lower() == ".strm":
            doomed += [f for f in _sidecars(path.parent, path.stem) if f.relative_to(ctx.local).as_posix() not in alive]
        for f in doomed:
            if f.exists():
                f.unlink()
                self.result.removed += 1
        self.result.changed.append(str(path))
        log.info("115 上已刪除或移走，本機跟著刪：%s", rel)
        ctx.to_prune.add(path.parent)

    def _event_rel(self, ctx: _Ctx, ev: dict) -> Optional[str]:
        """事件裡的檔案、資料夾現在在任務目錄裡的相對路徑（任務目錄本身是 ""）；刪掉、移出去了是 None。"""
        if ev["type"] == LIFE_DELETE:
            return None
        parent = self._remote_dir(ev["file_id"] if ev["is_dir"] else ev["parent_id"])
        if parent is None:
            return None
        return _rel(ctx.root, parent if ev["is_dir"] else posixpath.join(parent, ev["name"]))

    def _remote_dir(self, cid: int) -> Optional[str]:
        if cid not in self._dirs:
            self._remote_ancestors(cid)
        return self._dirs.get(cid)

    def _remote_ancestors(self, cid: int) -> Optional[List[Tuple[int, str]]]:
        """向 115 查資料夾由根往下的每一層 (id, 名稱)；順便記下每一層的路徑。已不存在時回傳 None。"""
        self.p115.breaker.check()  # 逐一查路徑可能很多次，被限流了就別再打
        if self.cfg.request_delay and self.workers.wait(self.cfg.request_delay):
            raise Stopped()
        try:
            chain = self.p115.dir_ancestors(cid)
        except P115NotFound:
            self._dirs[cid] = None
            return None
        path = ""
        for aid, name in chain:
            path = f"{path}/{name}"
            self._dirs[aid] = path
        self._dirs.setdefault(cid, path or "/")
        return chain

    def _wanted(self, name: str) -> bool:
        suffix = Path(name).suffix.lower()
        return suffix in VIDEO_EXTS or (suffix in METADATA_EXTS and self.cfg.download_metadata)

    def _event_dir(self, ctx: _Ctx, ev: dict, rel: str) -> None:
        if not rel:
            return  # 任務目錄本身
        fid = ev["file_id"]
        old = ctx.index.get(fid)
        ctx.index.set(fid, rel, True)
        if (not old and ev["type"] != LIFE_NEW_FOLDER) or ev["type"] in (LIFE_UPLOAD, LIFE_RECEIVE, LIFE_COPY_FOLDER):
            # 新出現在任務目錄裡的資料夾（上傳、接收、複製、從外面移進來）：列出裡面的檔案
            incomplete: List[str] = []
            for sub, info in self.p115.walk(fid, rel, self.cfg.request_delay, dirs=True, incomplete=incomplete):
                self.workers.check()
                if info["is_dir"]:
                    ctx.gone.discard(info["id"])
                    ctx.index.set(info["id"], sub, True)
                else:
                    self._place_file(ctx, sub, info)
            if incomplete:
                self._note_unlisted(ctx.root, _Listing((), incomplete=incomplete))

    # ---------------- 增量：依修改時間補抓 ----------------

    def _scan_recent(self, ctx: _Ctx, state: dict) -> None:
        since = float(state.get("since") or 0)
        log.info("找 115:%s 裡 %s 之後修改的檔案", ctx.root, time.ctime(since))
        cid = self.p115.dir_id(ctx.root)
        self._dirs.setdefault(cid, ctx.root)
        newest = since
        for info in self.p115.iter_changed_files(cid, since - INCREMENTAL_OVERLAP):
            self.workers.check()
            newest = max(newest, info["mtime"])
            parent = self._remote_dir(info["parent_id"])
            rel = _rel(ctx.root, posixpath.join(parent, info["name"])) if parent is not None else None
            if rel:
                self._know_folder(ctx, info["parent_id"], rel)
                self._place_file(ctx, rel, info)
        self.workers.check()
        self._save_state(ctx.task, since=newest, incremental_at=int(time.time()))

    # ---------------- 本機檔案 ----------------

    def _target(self, rel: str, info: dict) -> Optional[Path]:
        """115 上的檔案在本機對應的相對路徑；不需要的檔案回傳 None。"""
        if not safe_rel(rel):
            log.warning("115 上的路徑會跑出本機的同步資料夾，略過：%r", rel)
            self.result.errors.append(f"{rel}: 路徑裡有「..」這類名稱，會寫到同步資料夾外面，略過")
            return None
        suffix = Path(rel).suffix.lower()
        if suffix in VIDEO_EXTS:
            if info["size"] < self.cfg.min_size_mb * 1024 * 1024:
                return None
            return Path(rel).with_suffix(".strm")
        if suffix in METADATA_EXTS and self.cfg.download_metadata:
            return Path(rel)
        return None

    def _handle_file(self, local: Path, target: Path, info: dict) -> Optional[Path]:
        """依副檔名產生 strm 或下載中繼資料，回傳本機檔案路徑（略過的檔案回傳 None）。"""
        if target.suffix == ".strm":
            if not self._write_strm(local / target, info):
                return None
        else:
            self._download(local / target, info)
        return local / target

    def _place_file(self, ctx: _Ctx, rel: str, info: dict) -> Optional[Path]:
        """確保 115 上的檔案在本機的正確位置：位置變了就搬（連同刮削資料），沒有就產生。"""
        target = self._target(rel, info)
        if target is None:
            return None
        ctx.gone.discard(info["id"])
        users = ctx.index.others_at(target.as_posix(), info["id"]) if target.suffix == ".strm" else set()
        if users:
            path = target.as_posix()
            leaving = all(fid in ctx.gone or ctx.destinations.get(fid, path) != path for fid in users)
            if leaving or path in self._held_paths(ctx.task) or self._points_to(ctx.local / target, info):
                # 原本那支 115 上已經沒有了（刪掉重新上傳）、或也換了位置（兩支互換名字），位置讓給新的；
                # 或 strm 本來就是這支的，舊版同步多記的拿掉
                ctx.index.drop_others(target.as_posix(), info["id"])
            else:
                # 同一個資料夾裡只差副檔名的另一支已經在用這個 strm：照全量同步的規則留原本那支
                log.warning("115 上的 %s 和另一支影片對到同一個 strm，沒有產生 strm", rel)
                self.result.notes.append(
                    f"{posixpath.join(ctx.root, rel)}：同一個資料夾裡有只差副檔名的另一支影片在用 {target.name}，沒有產生 strm")
                if ctx.index.get(info["id"]):
                    ctx.gone.add(info["id"])  # 搬進來沒有位置：原本位置的 strm 照刪掉的算
                return None
        old = ctx.index.get(info["id"])
        if old and not old[1] and old[0] != target.as_posix():
            self._move_file(ctx, old[0], target.as_posix())
        path = self._handle_file(ctx.local, target, info)
        ctx.index.set(info["id"], target.as_posix(), False)
        if path:  # 115 上又有了：不用刪了
            self._change_held(ctx.task, lambda p: None if p == target.as_posix() else p)
        return path

    def _move_file(self, ctx: _Ctx, old: str, new: str) -> None:
        src, dst = ctx.local / old, ctx.local / new
        if not src.is_file():
            return
        dst.parent.mkdir(parents=True, exist_ok=True)
        self._change_held(ctx.task, lambda p: None if p == new else new if p == old else p)
        self._move_over(src, dst)
        self._repath(src, dst, is_dir=False)
        self.result.moved += 1
        self.result.changed += [str(src), str(dst)]
        log.info("115 上移動或改名，本機跟著搬：%s -> %s", old, new)
        ctx.to_prune.add(src.parent)

    def _repath(self, src: Path, dst: Path, is_dir: bool) -> None:
        """本機的 strm（或整個資料夾）搬了：媒體庫裡的項目和媒體資訊跟著改路徑，項目的 id 不變。
        媒體庫的項目是用路徑認的，不改的話掃描會把舊路徑的項目刪掉、新路徑當成新項目，看過、續播點、收藏、
        片頭片尾紀錄全部不見（「整理 115 網盤」之後整部劇變成沒看過）。新路徑已經有項目的不動（OR IGNORE）。"""
        db, old, new = self.p115.db, str(src), str(dst)
        for table in ("items", "media_info"):
            if not is_dir:
                db.execute(f"UPDATE OR IGNORE {table} SET path=? WHERE path=?", (new, old))
                continue
            # 資料夾：它自己（劇）、底下的檔案和資料夾（old/…）、劇集沒有季資料夾時的「資料夾#season1」
            n = len(old) + 1
            db.execute(
                f"UPDATE OR IGNORE {table} SET path=? || substr(path, ?) "
                "WHERE path=? OR substr(path, 1, ?)=? OR substr(path, 1, ?)=?",
                (new, n, old, n, old + os.sep, n, old + "#"),
            )

    def _move_over(self, src: Path, dst: Path) -> None:
        """搬一個檔案；是 strm 就連同刮削資料。新位置有舊版本的 strm 時換掉它，舊版本的媒體資訊作廢。"""
        if src.suffix.lower() == ".strm":
            replace = dst.exists() and not _same_file(src, dst)
            if replace:
                mediainfo_sidecar(dst).unlink(missing_ok=True)
                self.p115.db.execute("DELETE FROM media_info WHERE path=?", (str(dst),))
            self._move_sidecars(src, dst, replace)
        shutil.move(str(src), str(dst))

    def _move_sidecars(self, src: Path, dst: Path, replace: bool = False) -> None:
        """strm 改名或搬家時，X.nfo、X-poster.jpg 這些跟著改成新名字；已有同名檔的不動（replace 時換掉）。"""
        for f in _sidecars(src.parent, src.stem):
            folder = dst.parent / f.parent.relative_to(src.parent)
            folder.mkdir(parents=True, exist_ok=True)
            moved = folder / (dst.stem + f.name[len(src.stem):])
            if replace or not moved.exists():
                shutil.move(str(f), str(moved))

    def _move_dir(self, ctx: _Ctx, old: str, new: str) -> None:
        src, dst = ctx.local / old, ctx.local / new
        stuck: Set[str] = set()
        if src.is_dir():
            if dst.exists():
                self._merge_dir(ctx, src, dst)
                stuck = self._strm_in(ctx, old)
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
            self._repath(src, dst, is_dir=True)
            self.result.moved += 1
            self.result.changed += [str(src), str(dst)]
            log.info("115 上移動或改名資料夾，本機跟著搬：%s -> %s", old, new)
            ctx.to_prune.add(src.parent)
        left = [(row["file_id"], row["path"]) for row in ctx.index.tree(old) if row["path"] in stuck]
        ctx.index.move_tree(old, new)
        self._change_held(ctx.task, lambda p: new + p[len(old):] if _under(p, old) else p)
        for fid, path in left:  # 新位置的 strm 是另一支還在的（只差副檔名）：留在原本位置的照刪掉的算
            ctx.index.set(fid, path, False)
            ctx.gone.add(fid)

    def _merge_dir(self, ctx: _Ctx, src: Path, dst: Path) -> None:
        """src 裡的東西併進已經有的 dst。同名的檔案留 dst 的；strm 例外：dst 那支 115 上已經沒有了就換成 src 的，連同刮削資料。"""
        children = sorted(src.iterdir(), key=lambda p: p.suffix.lower() != ".strm")  # strm 先，它的刮削資料跟著它走
        for child in children:
            target = dst / child.name
            if not child.exists():
                continue  # 剛才跟著 strm 搬走了
            if child.is_dir() and target.is_dir():
                self._merge_dir(ctx, child, target)
            elif not target.exists():
                shutil.move(str(child), str(target))
            elif child.suffix.lower() == ".strm" and not _same_file(child, target):
                rel = target.relative_to(ctx.local).as_posix()
                users = ctx.index.others_at(rel, 0)
                occupant = users.pop() if len(users) == 1 else None
                if occupant and ctx.destinations.get(occupant, rel) != rel:
                    # 這支還在，等一下才會依檔案事件搬走。先挪開，連同它的刮削資料和觀看紀錄一起。
                    spare = self._spare_name(ctx, rel, is_dir=False)
                    self._move_file(ctx, rel, spare)
                    ctx.index.set(occupant, spare, False)
                elif not self._replaceable(ctx, rel):
                    continue
                self._change_held(ctx.task, lambda p: None if p == rel else p)
                self._move_over(child, target)
                self.result.changed.append(str(target))
        try:
            src.rmdir()
        except OSError:
            pass

    def _prune_all(self, ctx: _Ctx) -> None:
        for folder in sorted(ctx.to_prune, key=lambda f: len(f.parts), reverse=True):
            self._prune(ctx, folder)

    def _prune(self, ctx: _Ctx, folder: Path) -> None:
        """由下往上清掉空資料夾；開了 delete_stale 時，已經沒有影片的資料夾裡的中繼資料也一起刪。

        只在一輪事件全部處理完後呼叫（ctx.to_prune），不會在「刪舊集、上傳新集」中間誤清。
        """
        while folder != ctx.local and ctx.local in folder.parents:
            if folder.is_dir():
                if self.cfg.delete_stale and not _has_video(folder):
                    self.result.changed.append(str(folder))
                    for f in sorted(folder.rglob("*"), key=lambda p: len(p.parts), reverse=True):
                        if f.is_file() and _is_metadata(f):
                            f.unlink(missing_ok=True)
                            self.result.removed += 1
                        elif f.is_dir():
                            try:
                                f.rmdir()
                            except OSError:
                                pass
                try:
                    folder.rmdir()
                except OSError:
                    return  # 還有東西，上層也不會是空的
            folder = folder.parent

    def _write_strm(self, target: Path, info: dict) -> bool:
        """寫 strm；內容沒變就不動。回傳有沒有處理（115 沒給 pickcode 時略過）。"""
        if not info["pickcode"]:
            self.result.errors.append(f"{target.name}: 沒有 pickcode")
            log.warning("115 沒有回傳 pickcode，略過：%s", target)
            return False
        content = strm_content(self.cfg, info["pickcode"].lower(), info["name"], self.base_url)
        existed = target.is_file()
        old: Optional[str] = None
        if existed:
            try:
                old = target.read_text(encoding="utf-8").strip()
            except OSError:
                pass  # 讀不到就重寫；不知道舊內容，媒體資訊先留著
            if old == content:
                self.result.strm_unchanged += 1
                return True
        if old is not None and extract_pickcode(old) != info["pickcode"].lower():
            self._forget_media_info(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        self.result.strm_created += 1
        self.result.changed.append(str(target))
        if not existed:
            self.result.new_files.append(str(target))
        return True

    def _forget_media_info(self, target: Path) -> None:
        """115 上的檔案被換掉了（pickcode 變了）：舊的媒體資訊是另一個檔案的，刪掉等重新探測。

        只改伺服器網址、檔名附註而重寫 strm 時 pickcode 不變，媒體資訊照用。
        """
        sidecar = mediainfo_sidecar(target)
        had = sidecar.exists()
        sidecar.unlink(missing_ok=True)
        self.p115.db.execute("DELETE FROM media_info WHERE path=?", (str(target),))
        self.result.replaced.append(str(target))
        if had:
            log.info("115 上的檔案換了，舊的媒體資訊作廢：%s", target.name)

    def _download(self, target: Path, info: dict) -> None:
        if target.is_file() and target.stat().st_size == info["size"]:
            return
        if (info.get("size") or 0) > METADATA_MAX_BYTES:
            self.result.errors.append(f"{target.name}: 有 {info['size'] >> 20} MB，超過 {METADATA_MAX_BYTES >> 20} MB，不下載")
            return
        if not self._download_turn():
            return
        tmp = target.with_name(target.name + ".part")
        try:
            # 115 的 CDN 對 115Browser 的 UA 要 cookie，用一般瀏覽器的 UA
            url = self.p115.download_url(info["pickcode"], PLAIN_UA)
            target.parent.mkdir(parents=True, exist_ok=True)
            self._fetch_to(url, tmp)
        except P115Throttled as exc:
            tmp.unlink(missing_ok=True)
            self._skip_metadata(str(exc))  # 熔斷已經設了，後面的不會再去問 115
            return
        except (P115Error, httpx.HTTPError) as exc:
            tmp.unlink(missing_ok=True)
            self.result.errors.append(f"{target.name}: {exc}")
            log.warning("下載 %s 失敗：%s", target.name, exc)
            return
        except BaseException:
            tmp.unlink(missing_ok=True)  # 磁碟滿、按了停止：不留寫一半的檔
            raise
        os.replace(tmp, target)
        self.result.metadata_downloaded += 1
        self.result.changed.append(str(target))

    def _download_turn(self) -> bool:
        """下載一個中繼資料之前：115 熔斷中就不下載（回傳 False，strm 照常產生）；兩次取直鏈之間至少隔
        metadata_pace 秒（request_delay 比較大就照它，熔斷剛恢復時再放慢）。上千個 nfo、海報一口氣取直鏈會被 115 限流。"""
        if self.p115.breaker.tripped:
            self._skip_metadata(self.p115.breaker.message())
            return False
        delay = self.cfg.request_delay or 0
        delay = max(delay, self.metadata_pace) * self.p115.breaker.slowdown() if delay else 0
        left = delay - (time.monotonic() - self._last_fetch)
        if left > 0 and self.workers.wait(left):
            raise Stopped()
        self._last_fetch = time.monotonic()
        return True

    def _skip_metadata(self, why: str) -> None:
        if not self.result.metadata_skipped:
            log.warning("115 限流，這次同步剩下的中繼資料先不下載：%s", why)
            self.result.notes.append(f"115 限流（{why}）：nfo、圖片、字幕這次先不下載，strm 照常產生；下次全量同步再補")
        self.result.metadata_skipped += 1

    def _fetch_to(self, url: str, tmp: Path) -> None:
        """把直鏈的內容一段一段寫進暫存檔（不整個讀進記憶體），超過 METADATA_MAX_BYTES 就放棄；CDN 回 405／429 算限流。"""
        with self._http.stream("GET", url, headers=self.p115.file_headers(url, PLAIN_UA)) as resp:
            if resp.status_code in (405, 429):
                self.p115.breaker.inspect(status=resp.status_code)
                raise P115Throttled(self.p115.breaker.message())
            resp.raise_for_status()
            size = 0
            with open(tmp, "wb") as f:
                for chunk in resp.iter_bytes():
                    self.p115.usage.record("sync", bytes_read=len(chunk))
                    size += len(chunk)
                    if size > METADATA_MAX_BYTES:
                        raise P115Error(f"內容超過 {METADATA_MAX_BYTES >> 20} MB，不像中繼資料，不下載")
                    f.write(chunk)

    def _hold_stale(self, ctx: _Ctx, kept: Set[str], confirmed: FrozenSet[str]) -> Set[str]:
        """這次要刪的 strm（本機有、kept 沒有的）太多，或 115 上一支影片都沒有：先按住，回傳它們。使用者確認過的不算在內。

        同步來的（同步紀錄裡有的）只看它們自己多不多：本機資料夾裡放了一大批別的工具產生的 strm 時，那一批一直按著，
        115 上刪掉的照樣跟著刪。"""
        lowered = {p.lower() for p in kept}
        gone, total = set(), 0
        for path in _local_strm(ctx.local):
            total += 1
            if str(path) not in kept and str(path).lower() not in lowered:  # 只改了大小寫的不算刪掉
                gone.add(path.relative_to(ctx.local).as_posix())
        gone -= confirmed
        synced = gone & ctx.index.files().keys()
        if not any(p.lower().endswith(".strm") for p in kept):
            held, why = gone, "115 上一支影片都沒列出來"
        elif _too_many(len(synced), total):
            held, why = gone, "一次刪這麼多"
        elif _too_many(len(gone), total):
            held, why = gone - synced, "一次刪這麼多"
        else:
            held, why = set(), "之前先按住的還沒確認"
        held = held | gone & self._held_paths(ctx.task)  # 按住過的，剩再少也要確認過才刪
        if held:
            self._hold(ctx, held, total, why)
        else:
            self._set_held(ctx.task, ())
        return held

    def _remove_stale(self, local: Path, produced: set[str]) -> None:
        """刪除 115 上已不存在的 strm，以及跟著它的中繼資料。

        MoviePilot 刮削產生的 nfo／圖片不在 115 上，所以中繼資料不能只看「這次有沒有從 115 下載」：
        只刪掉與被刪 strm 同名的檔案（例如 X.nfo、X-poster.jpg、X.zh.srt），
        以及底下已經沒有任何影片的資料夾裡的中繼資料。其他副檔名的檔案一律不動。
        """
        gone_stems = self._remove_stale_strm(local, produced)
        for folder, stems in gone_stems.items():
            for stem in stems:
                for f in _sidecars(folder, stem):
                    if str(f) not in produced and f.exists():
                        f.unlink()
                        self.result.removed += 1
        self._remove_orphan_metadata(local, produced)

    def _remove_stale_strm(self, local: Path, produced: set[str]) -> Dict[Path, List[str]]:
        """刪掉這次沒產生的 strm；回傳每個資料夾刪掉了哪些檔名（不含副檔名）。"""
        by_lower = {p.lower(): p for p in produced}
        gone_stems: Dict[Path, List[str]] = {}
        for dirpath, _, filenames in os.walk(local):
            for name in filenames:
                path = Path(dirpath) / name
                if path.suffix.lower() != ".strm" or str(path) in produced:
                    continue
                twin = by_lower.get(str(path).lower())
                if twin and _same_file(path, Path(twin)):
                    continue  # 115 上只改了大小寫；macOS 這類大小寫不分的磁碟上還是同一個檔案
                if twin:
                    self._move_sidecars(path, Path(twin))  # 大小寫有分的磁碟：新舊是兩個檔，刮削資料跟著新名字
                path.unlink(missing_ok=True)
                self.result.removed += 1
                self.result.changed.append(str(path))
                gone_stems.setdefault(path.parent, []).append(path.stem)
        return gone_stems

    def _remove_orphan_metadata(self, local: Path, produced: set[str]) -> None:
        """由下往上：底下已經沒有影片的資料夾，刪掉裡面的中繼資料，空了就刪資料夾。"""
        for dirpath, dirnames, filenames in os.walk(local, topdown=False):
            folder = Path(dirpath)
            if folder == local:
                continue
            if _has_video(folder):
                continue
            for name in filenames:
                f = folder / name
                if _is_metadata(f) and str(f) not in produced:
                    f.unlink(missing_ok=True)
                    self.result.removed += 1
                    self.result.changed.append(str(f))
            try:
                folder.rmdir()  # 只有空資料夾才刪得掉
            except OSError:
                pass
