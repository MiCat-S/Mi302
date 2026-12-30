"""播放器與管理網頁聯動刪除：找出媒體庫項目對應的 115 影片，刪除前逐支核對。

詳細說明見 docs/modules.md 的「embyserver/player_delete.py」。
"""

from __future__ import annotations

import logging
import os
import posixpath
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from . import deletelog
from .dto import VIDEO_TYPES, Prefetch
from .filetypes import METADATA_EXTS, VIDEO_EXTS
from .p115 import P115Error
from .scanner import read_strm
from .strm_sync import OWN_STRM_RE, remote_root, task_key
from .workers import Stopped

log = logging.getLogger(__name__)


class DeleteConflict(Exception):
    """指定的項目不能整批刪除。"""


@dataclass
class DeleteJob:
    running: bool = False
    stopping: bool = False
    stopped: bool = False
    total: int = 0
    checked: int = 0
    deleted: int = 0
    freed: int = 0  # 已確認移到回收站的影片位元組數
    error: str = ""
    finished: float | None = None

    def check(self) -> None:
        if self.stopping:
            raise Stopped()


def unavailable(sync) -> str:
    """管理網頁的說明。播放器另外受開關和帳號權限限制。"""
    if not sync.p115.cookie_usable:
        return "尚未登入 115，請先掃碼登入"
    if sync.p115.breaker.throttled:
        return sync.p115.breaker.message()
    if not sync.tasks:
        return "請先設定 115 同步任務"
    return ""


def allowed(st, user: dict, via_api_key: bool = False) -> bool:
    """API 金鑰在其他 Emby API 代表管理員，但不能用來刪 115 原檔。"""
    return bool(st.config.server.allow_player_delete is True and user["is_admin"] and not via_api_key
                and not unavailable(st.strm_sync))


def selections(sync, items) -> dict:
    """電影和單集卡片包含全部版本。VideoFile 只核對指定檔案，劇和季則直接查所有影片。"""
    video_ids = [r["id"] for r in items if r["type"] in VIDEO_TYPES]
    copies = Prefetch.select(sync.p115.db, "SELECT id,type,version_of FROM items WHERE version_of IN ({}) ORDER BY id", video_ids)
    selected = file_selections(sync, [*items, *copies])
    for row in copies:
        primary = row["version_of"]
        if row["id"] not in selected:
            selected.pop(primary, None)
        elif primary in selected:
            selected[primary].extend(selected[row["id"]])
    return {r["id"]: selected[r["id"]] for r in items if r["id"] in selected}


def file_selections(sync, items) -> dict:
    """只查本機索引。整頁一起查，每支影片都要有唯一的 115 對照。"""
    tasks = sync.tasks
    if not tasks:
        return {}
    roots = ", ".join(["(?, ?)"] * len(tasks))
    params = tuple(v for t in tasks for v in (task_key(t), os.path.join(str(Path(t.local).expanduser()), "")))
    # remove_local 會沿著檔案 id 清掉每個任務的對照。跨任務重複的來源不能當成單一影片刪。
    selected = defaultdict(list)
    invalid = set()
    for col, kinds in (("id", (*VIDEO_TYPES, "VideoFile")), ("series_id", ("Series",)), ("season_id", ("Season",))):
        ids = [r["id"] for r in items if r["type"] in kinds]
        sql = f"""
            WITH roots(task, prefix) AS (VALUES {roots})
            SELECT i.{col} AS owner, i.path, i.is_strm, s.path AS series, p.task, p.file_id, p.path AS rel,
                   COUNT(p.file_id) AS matches,
                   EXISTS (SELECT 1 FROM p115_index other WHERE other.file_id=p.file_id AND other.task<>p.task) AS shared
            FROM items i LEFT JOIN items s ON s.id=i.series_id
            LEFT JOIN roots r ON substr(i.path,1,length(r.prefix))=r.prefix
            LEFT JOIN p115_index p ON p.task=r.task AND p.path=replace(substr(i.path,length(r.prefix)+1), ?, '/')
                 AND p.is_dir=0
            WHERE i.{col} IN ({{}}) AND i.type IN ('Movie','Episode')
            GROUP BY i.id
        """
        for row in Prefetch.select(sync.p115.db, sql, ids, (*params, os.sep)):
            if row["is_strm"] and row["matches"] == 1 and row["file_id"] > 0 and not row["shared"]:
                selected[row["owner"]].append(row)
            else:
                invalid.add(row["owner"])
    return {key: rows for key, rows in selected.items() if key not in invalid}


def _matches(path: Path, entry: dict) -> bool:
    name = Path(entry["name"])
    if entry["is_dir"] or name.suffix.lower() not in VIDEO_EXTS:
        return False
    link = OWN_STRM_RE.fullmatch(read_strm(path))
    return bool(link and link[1].lower() == entry["pickcode"].lower()
                and path.stem == name.stem and link[2] == name.suffix.lower())


def verified(sync, items, job: DeleteJob | None = None) -> tuple[list, dict]:
    """整批核對完才送出。以同步任務的原路徑重查 115，不追著已搬走的檔案 id 刪。"""
    selected = selections(sync, items)
    if len(selected) != len(items):
        raise DeleteConflict("有項目不是由 Mi302 同步的 115 影片，或同步紀錄不唯一，整批未刪除")
    tasks = {task_key(t): t for t in sync.tasks}
    sources = {r["file_id"]: r for rows in selected.values() for r in rows}
    folders = {}
    files = []
    for fid, row in sources.items():
        if job:
            job.check()
        task = tasks[row["task"]]
        parent = posixpath.dirname(posixpath.join(remote_root(task), row["rel"]))
        if parent not in folders:
            _, entries = sync.p115.folder_for_delete(parent)
            folders[parent] = {e["id"]: e for e in entries}
        entry = folders[parent].get(fid)
        local = Path(row["path"])
        if not entry or not _matches(local, entry):
            raise DeleteConflict(f"「{local.name}」和 115 原檔對不上，整批未刪除，請先同步")
        files.append({"file_id": fid, "path": posixpath.join(parent, entry["name"]), "size": entry["size"]})
        if job:
            job.checked += 1
    return files, sources


def _cleanup_folders(sync, sources: dict, libraries) -> dict:
    """只看影片所在目錄，劇集最多往上清到這部劇。同步和媒體庫的根目錄都保留。"""
    tasks = {task_key(t): t for t in sync.tasks}
    roots = {Path(p).expanduser() for lib in libraries for p in lib.paths}
    remote_roots = {remote_root(t) for t in tasks.values()}
    folders = {}
    for row in sources.values():
        task = tasks[row["task"]]
        base = Path(task.local).expanduser()
        folder = Path(row["path"]).parent
        while folder != base and folder not in roots:
            rel = folder.relative_to(base).as_posix()
            remote = posixpath.join(remote_root(task), rel)
            if any(root == remote or root.startswith(remote + "/") for root in remote_roots):
                break
            folders[folder] = (row["task"], rel, remote)
            if not row["series"] or str(folder) == row["series"]:
                break
            folder = folder.parent
    return folders


def cleanup(sync, sources: dict, libraries, remove_local, unchanged, source: str) -> None:
    """只清確定已空或只剩刮削資料的目錄。失敗時影片已經刪好，保留目錄並留下原因。"""
    if not unchanged():
        return
    folders = _cleanup_folders(sync, sources, libraries)
    for folder in sorted(folders, key=lambda p: len(p.parts), reverse=True):
        key, rel, remote = folders[folder]
        try:
            if folder.exists() and any(p.is_dir() or p.suffix.lower() not in METADATA_EXTS for p in folder.iterdir()):
                continue
            rows = sync.p115.db.query("SELECT file_id FROM p115_index WHERE task=? AND path=? AND is_dir=1", (key, rel))
            if len(rows) != 1:
                continue
            cid = rows[0]["file_id"]
            if not cid or sync.p115.db.scalar("SELECT COUNT(*) FROM p115_index WHERE file_id=?", (cid,)) != 1:
                continue
            current, left = sync.p115.folder_for_delete(remote)
            if current != cid or any(e["is_dir"] or Path(e["name"]).suffix.lower() not in METADATA_EXTS for e in left):
                continue
            if not unchanged():
                return  # 列目錄時換了登入或同步設定，不拿新帳號刪舊目錄
            sync.p115.delete_files([cid])
            deletelog.record(sync.p115.db, source, [{"file_id": cid, "path": remote, "is_dir": True}])
            remove_local([cid])
        except (P115Error, OSError) as exc:
            log.warning("已刪除影片，清理「%s」未完成：%s", remote, exc)
