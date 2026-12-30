"""跟著刪的保護：115 沒列完整時不刪；一次要刪很多先按住，等使用者確認；搬過位置的不算刪掉。"""

import time
from pathlib import Path

import httpx
import pytest

from embyserver.p115 import LIFE_DELETE, LIFE_FOLDER_RENAME, LIFE_MOVE, LIFE_NEW_FOLDER, LIFE_RENAME, LIFE_UPLOAD, P115Incomplete
from embyserver.strm_sync import FULL, INCREMENTAL, StrmSync

from fakes import T0, Fake115, admin_headers, make, make_client

SHOW = 300  # 劇集/大劇


def pickcode(n: int) -> str:
    return f"p{n:016d}"


def episode(n: int, cid: int = SHOW) -> dict:
    return {"fid": n, "cid": cid, "n": f"大劇.S01E{n - 1000:03d}.mkv", "pc": pickcode(n), "s": 900_000_000, "te": T0 + n}


def big_show(tmp_path: Path, count: int = 120, **kw):
    """假 115：原本兩支影片，加上一部 count 集的劇；先全量同步一次。"""
    fake = Fake115()
    fake.dirs[SHOW] = ("大劇", 102)
    fake.files += [episode(1000 + i) for i in range(1, count + 1)]
    sync = make(tmp_path, fake, delete_stale=True, **kw)
    assert sync.run(FULL).strm_created == count + 2
    return fake, sync, tmp_path / "media"


def strms(media: Path) -> int:
    return sum(1 for _ in media.rglob("*.strm"))


def intercept(sync: StrmSync, fake: Fake115, change) -> None:
    """改掉假 115 列檔案的回應：change(請求參數, 回應內容) 回傳新的內容，或 None 照舊。"""

    def handler(request: httpx.Request) -> httpx.Response:
        resp = fake.handler(request)
        if request.url.path != "/files":
            return resp
        body = change(request.url.params, resp.json())
        return resp if body is None else httpx.Response(200, json=body)

    sync.p115._client._transport = httpx.MockTransport(handler)


def confirm(sync: StrmSync, held_id: str) -> None:
    assert sync.confirm_held(held_id)
    for _ in range(300):
        if not sync.result.running:
            return
        time.sleep(0.01)
    raise AssertionError("同步沒有結束")


def ids(sync: StrmSync) -> set:
    return {r["file_id"] for r in sync.p115.db.query("SELECT file_id FROM p115_index WHERE is_dir=0")}


# ---------------- 115 沒列完整 ----------------


def test_folder_listed_short_deletes_nothing(tmp_path: Path):
    """導不出目錄樹、逐層列目錄時，一個資料夾 115 說有 120 個卻只給 10 個：不刪、同步紀錄照舊，新的照樣產生。"""
    fake, sync, media = big_show(tmp_path)
    fake.export_ok = False
    fake.files.append({"fid": 5, "cid": 101, "n": "New (2020).mkv", "pc": "n" * 17, "s": 900_000_000, "te": T0 + 9999})
    asked = []

    def short(p, body):
        if p.get("cid") == str(SHOW) and p.get("limit") != "1":
            asked.append(p.get("offset"))
            return {**body, "data": body["data"][:10] if p.get("offset") == "0" else []}

    intercept(sync, fake, short)
    since = sync.task_states()[0]["since"]
    r = sync.run(FULL)
    assert strms(media) == 123 and r.removed == 0 and r.held == 0 and not r.errors
    assert (media / "電影" / "New (2020).strm").exists()
    assert any("列完整" in n and "大劇" in n for n in r.notes)
    assert ids(sync) == {f["fid"] for f in fake.files}
    assert asked == ["0", "10", "0", "10"]  # 再列一次還是不完整才算
    assert sync.task_states()[0]["since"] == since  # 可能漏了新檔案：下次增量從原本的時間找
    assert sync.held_status() == []


def test_list_dir_checks_the_total(tmp_path: Path):
    fake, sync, _ = big_show(tmp_path, 30)
    svc = sync.p115
    pages = []
    totals = {0: 30, 10: 30, 20: 30}  # 每一頁 115 說的總數

    def paged(p, body):  # 一頁只給 10 個
        if p.get("cid") == str(SHOW):
            pages.append(int(p["offset"]))
            return {**body, "data": body["data"][:10], "count": totals[pages[-1]]}

    intercept(sync, fake, paged)
    assert len(svc.list_dir(SHOW)) == 30 and pages == [0, 10, 20]
    totals[20] = 29  # 翻頁途中少了一個：後面的往前移，剛好漏掉一個
    with pytest.raises(P115Incomplete):
        svc.list_dir(SHOW)
    assert len(svc.list_dir(SHOW, partial=True)) == 30  # 只拿來顯示的照給
    totals[0] = None  # 沒給總數
    with pytest.raises(P115Incomplete):
        svc.list_dir(SHOW)
    # 不算完整的清單，全部都要的呼叫端給完才丟；只找最近的照常
    intercept(sync, fake, lambda p, body: {**body, "count": body["count"] + 1} if p.get("cur") == "0" else None)
    seen = []
    with pytest.raises(P115Incomplete):
        for f in svc.iter_changed_files(100, 0):
            seen.append(f["id"])
    assert len(seen) == 32
    assert len(list(svc.iter_changed_files(100, T0 + 1020))) == 11


def test_tree_decides_when_the_file_list_is_short(tmp_path: Path):
    """有目錄樹比對時，115 說的總數多一個不影響「跟著刪」：目錄樹裡也沒有的才刪。"""
    fake, sync, media = big_show(tmp_path)
    fake.files = [f for f in fake.files if f["fid"] != 1]
    intercept(sync, fake, lambda p, body: {**body, "count": body["count"] + 1} if p.get("cur") == "0" else None)
    r = sync.run(FULL)
    assert r.removed == 1 and strms(media) == 121 and not (media / "電影" / "Old Movie (2001).strm").exists()


# ---------------- 一次刪很多 ----------------


def test_mass_delete_waits_for_confirmation(tmp_path: Path):
    fake, sync, media = big_show(tmp_path)
    fake.files = [f for f in fake.files if f["cid"] != SHOW]
    del fake.dirs[SHOW]
    before = ids(sync)
    r = sync.run(FULL)
    assert strms(media) == 122 and r.removed == 0 and r.held == 120
    assert ids(sync) == before  # 同步紀錄照舊
    [held] = sync.held_status()
    assert (held["count"], held["total"], held["unknown"], held["remote"]) == (120, 122, 0, "/影視")
    assert held["folders"] == [{"path": "劇集/大劇", "count": 120}]
    # 只有海報之類的還在、一支影片都沒有，也一樣先按住（以前海報會被當成「有列到東西」）
    sync.run(FULL)
    assert strms(media) == 122

    with pytest.raises(ValueError):
        sync.confirm_held("不是這一份")
    confirm(sync, sync.held_status()[0]["id"])
    assert strms(media) == 2 and sync.result.removed == 120 and sync.held_status() == []
    assert ids(sync) == {1, 2}
    with pytest.raises(ValueError):
        sync.confirm_held(held["id"])  # 做完就沒有了


def test_confirmation_covers_only_what_was_shown(tmp_path: Path):
    """確認之後重新比對：115 上又有了的不刪；看清單之後才不見的一大批，另外再問。"""
    fake, sync, media = big_show(tmp_path)
    fake.dirs[301] = ("第二部", 102)
    fake.files += [{**episode(2000 + i, 301), "n": f"第二部.E{i:03d}.mkv"} for i in range(1, 121)]
    sync.run(FULL)
    everything = list(fake.files)
    fake.files = [f for f in everything if f["cid"] != SHOW]
    sync.run(FULL)
    held = sync.held_status()[0]
    # 使用者看清單的時候：大劇放回 5 集，第二部卻不見了
    fake.files = [f for f in everything if f["cid"] not in (SHOW, 301) or f["fid"] in range(1001, 1006)]
    confirm(sync, held["id"])
    assert sum(1 for _ in (media / "劇集" / "大劇").glob("*.strm")) == 5
    assert sum(1 for _ in (media / "劇集" / "第二部").glob("*.strm")) == 120
    [left] = sync.held_status()
    assert left["count"] == 120 and left["folders"] == [{"path": "劇集/第二部", "count": 120}] and left["id"] != held["id"]


def test_only_metadata_listed_is_not_a_video_library(tmp_path: Path):
    """115 目錄裡只剩一張海報：以前海報算「有列到」，本機的 strm 就全刪了。"""
    fake = Fake115()
    sync = make(tmp_path, fake, delete_stale=True, download_metadata=True)
    sync.run(FULL)
    fake.files = [{"fid": 9, "cid": 101, "n": "poster.jpg", "pc": "j" * 17, "s": 5, "te": T0}]
    r = sync.run(FULL)
    assert strms(tmp_path / "media") == 2 and r.held == 2
    assert any("一支影片都沒列出來" in n for n in r.notes)
    confirm(sync, sync.held_status()[0]["id"])  # 真的都不要了：確認後照刪
    assert strms(tmp_path / "media") == 0


def test_small_deletes_still_follow(tmp_path: Path):
    fake, sync, media = big_show(tmp_path, 60)
    fake.files = [f for f in fake.files if f["fid"] not in range(1001, 1021)]  # 20 集
    r = sync.run(FULL)
    assert r.removed == 20 and strms(media) == 42 and r.held == 0
    fake.files = [f for f in fake.files if f["fid"] not in range(1021, 1051)]  # 剩 42 個裡的 30 個：超過一半
    r = sync.run(FULL)
    assert r.removed == 0 and r.held == 30


def test_held_list_survives_a_restart(tmp_path: Path):
    fake, sync, media = big_show(tmp_path)
    fake.files = [f for f in fake.files if f["cid"] != SHOW]
    sync.run(FULL)
    old = sync.held_status()
    again = StrmSync(sync.p115, sync.cfg)  # 重新啟動
    assert again.held_status() == old and old[0]["count"] == 120
    again.cfg.delete_stale = False  # 不跟著刪了：沒有東西要確認
    assert again.held_status() == []
    again.run(FULL)
    again.cfg.delete_stale = True
    assert again.held_status() == [] and strms(media) == 122
    again.run(FULL)
    again.cfg.tasks = []  # 任務刪掉：清單一起清掉
    again.prune_index()
    assert StrmSync(sync.p115, sync.cfg)._held == {}


def test_held_files_are_never_deleted_without_confirmation(tmp_path: Path):
    """按住的剩再少也要確認過才刪：115 上放回大半、後來又有零星的刪除事件，都不能把它們順手刪掉。"""
    fake, sync, media = big_show(tmp_path)
    fake.event(LIFE_UPLOAD, 1)
    sync.run(FULL)
    everything = list(fake.files)
    fake.files = fake.files[:2]
    assert sync.run(FULL).held == 120
    fake.event(LIFE_DELETE, 1001)  # 晚到的事件
    sync.run(INCREMENTAL)
    assert strms(media) == 122 and sync.held_status()[0]["count"] == 120
    fake.files = [f for f in everything if f["fid"] not in (1001, 1002, 1003)]  # 放回 117 集
    r = sync.run(FULL)
    assert (r.removed, r.held, strms(media)) == (0, 3, 122)
    fake.files = fake.files[:2]
    fake.event(LIFE_DELETE, SHOW, is_dir=True)  # 資料夾裡有等確認的：整個資料夾一起等
    del fake.dirs[SHOW]
    sync.run(INCREMENTAL)
    assert strms(media) == 122 and sync.held_status()[0]["count"] == 120
    confirm(sync, sync.held_status()[0]["id"])
    assert strms(media) == 2


def test_file_without_pickcode_is_not_gone(tmp_path: Path):
    """全量同步時 115 沒給某一支的 pickcode：寫不了 strm，但檔案還在，原本的（就算在 115 上改了名）不能刪。"""
    fake, sync, media = big_show(tmp_path, 5)
    before = ids(sync)
    fake.file(1001)["pc"] = fake.file(1002)["pc"] = ""
    fake.file(1002)["n"] = "改名了.mkv"
    r = sync.run(FULL)
    assert r.removed == 0 and strms(media) == 7 and ids(sync) == before and len(r.errors) == 2


# ---------------- 生活事件 ----------------


def test_one_folder_delete_event_is_held(tmp_path: Path):
    """115 上刪一個資料夾只有一筆事件，本機卻是一整部劇：增量同步也先按住。"""
    fake, sync, media = big_show(tmp_path)
    fake.event(LIFE_UPLOAD, 1)
    sync.run(FULL)
    fake.event(LIFE_DELETE, SHOW, is_dir=True)
    fake.event(LIFE_DELETE, 1001)  # 上一層刪了，裡面的也有一筆：不能算兩次
    fake.files = [f for f in fake.files if f["cid"] != SHOW]
    del fake.dirs[SHOW]
    r = sync.run(INCREMENTAL)
    assert r.events == 2 and r.removed == 0 and r.held == 120 and strms(media) == 122
    assert SHOW in {r["file_id"] for r in sync.p115.db.query("SELECT file_id FROM p115_index")}
    sync.run(INCREMENTAL)  # 事件已經讀過，不會重來；等確認的還在
    assert sync.held_status()[0]["count"] == 120 and strms(media) == 122
    confirm(sync, sync.held_status()[0]["id"])
    assert strms(media) == 2


def test_reupload_while_held_takes_the_place(tmp_path: Path):
    """按住的時候 115 上又有了同名的（例如刪掉重新上傳）：strm 換成新的那支，不用再等確認。"""
    fake, sync, media = big_show(tmp_path)
    fake.event(LIFE_UPLOAD, 1)
    sync.run(FULL)
    fake.event(LIFE_DELETE, SHOW, is_dir=True)
    fake.files = [f for f in fake.files if f["cid"] != SHOW]
    del fake.dirs[SHOW]
    sync.run(INCREMENTAL)
    fake.dirs[310] = ("大劇", 102)
    fake.files.append({**episode(1001, 310), "fid": 5001, "pc": pickcode(5001)})
    fake.event(LIFE_UPLOAD, 5001)
    sync.run(INCREMENTAL)
    assert pickcode(5001) in (media / "劇集" / "大劇" / "大劇.S01E001.strm").read_text()
    assert sync.held_status()[0]["count"] == 119


def test_moving_everything_out_then_deleting_the_folder_is_not_a_mass_delete(tmp_path: Path):
    """整理時常見：影片全部搬到新資料夾，再刪掉搬空的舊資料夾。"""
    fake, sync, media = big_show(tmp_path)
    fake.event(LIFE_UPLOAD, 1)
    sync.run(FULL)
    fake.dirs[302] = ("大劇 (2024)", 102)
    for f in fake.files:
        if f["cid"] == SHOW:
            f["cid"] = 302
            fake.event(LIFE_MOVE, f["fid"])
    fake.event(LIFE_DELETE, SHOW, is_dir=True)
    del fake.dirs[SHOW]
    r = sync.run(INCREMENTAL)
    assert r.held == 0 and r.moved == 120 and strms(media) == 122
    assert not (media / "劇集" / "大劇").exists()


def test_renamed_folder_does_not_hide_the_deletes_inside(tmp_path: Path):
    """資料夾改了名（還在），裡面的檔案卻一支一支刪掉：照樣算，按住之後跟著資料夾搬到新位置。"""
    fake, sync, media = big_show(tmp_path)
    fake.event(LIFE_UPLOAD, 1)
    sync.run(FULL)
    fake.dirs[SHOW] = ("新名字", 102)
    fake.event(LIFE_FOLDER_RENAME, SHOW, is_dir=True)
    for i in range(1001, 1121):
        fake.event(LIFE_DELETE, i)
    fake.files = fake.files[:2]
    r = sync.run(INCREMENTAL)
    assert (r.removed, r.held, strms(media)) == (0, 120, 122)
    [held] = sync.held_status()
    assert held["count"] == 120 and held["folders"] == [{"path": "劇集/新名字", "count": 120}]
    assert (media / "劇集" / "新名字" / "大劇.S01E001.strm").exists()
    assert StrmSync(sync.p115, sync.cfg).held_status() == [held]
    confirm(sync, held["id"])
    assert strms(media) == 2


def test_folder_deleted_before_the_last_moves(tmp_path: Path):
    """影片搬出去、刪掉舊資料夾之後，又改了一次名：刪資料夾的事件排在影片的前面，也不能先把影片刪掉。"""
    fake, sync, media = big_show(tmp_path)
    show = media / "劇集" / "大劇"
    (show / "大劇.S01E001.nfo").write_text("本機刮削的")
    watched = item_at(sync, show / "大劇.S01E001.strm")
    fake.event(LIFE_UPLOAD, 1)
    sync.run(FULL)
    fake.dirs[302] = ("大劇 (2024)", 102)
    moved = [f for f in fake.files if f["cid"] == SHOW]
    for f in moved:
        f["cid"] = 302
        fake.event(LIFE_MOVE, f["fid"])
    fake.event(LIFE_DELETE, SHOW, is_dir=True)
    del fake.dirs[SHOW]
    for f in moved:
        fake.event(LIFE_RENAME, f["fid"])
    r = sync.run(INCREMENTAL)
    new = media / "劇集" / "大劇 (2024)"
    assert (r.held, r.moved, r.removed, strms(media)) == (0, 120, 0, 122) and not r.new_files
    assert path_of(sync, watched) == str(new / "大劇.S01E001.strm")
    assert (new / "大劇.S01E001.nfo").read_text() == "本機刮削的" and not show.exists()


def test_chain_and_swap_of_names_in_events(tmp_path: Path):
    """B 改成 C、A 改成 B、C 又改成 D：看最後一個事件時 A 排在 B 前面，不能因為 B 的位置還沒空出來就把 A 刪掉。
    X、Y 互換名字：兩支都要留著、內容對。"""
    fake = Fake115()
    names = {3: "A.mkv", 4: "B.mkv", 5: "X.mkv", 6: "Y.mkv"}
    fake.files += [{"fid": i, "cid": 101, "n": n, "pc": pickcode(i), "s": 900_000_000, "te": T0 - 99999} for i, n in names.items()]
    sync = make(tmp_path, fake, delete_stale=True)
    fake.event(LIFE_UPLOAD, 1)
    sync.run(FULL)
    folder = tmp_path / "media" / "電影"
    (folder / "A.nfo").write_text("A 的")
    a, b = item_at(sync, folder / "A.strm"), item_at(sync, folder / "B.strm")
    for fid, name in ((4, "C.mkv"), (3, "B.mkv"), (4, "D.mkv"), (5, "temp.mkv"), (6, "X.mkv"), (5, "Y.mkv")):
        fake.file(fid)["n"] = name
        fake.event(LIFE_RENAME, fid)
    r = sync.run(INCREMENTAL)
    assert (path_of(sync, a), path_of(sync, b)) == (str(folder / "B.strm"), str(folder / "D.strm"))
    assert (folder / "B.nfo").read_text() == "A 的" and r.removed == 0 and strms(folder) == 5
    for fid, name in {3: "B", 4: "D", 5: "Y", 6: "X"}.items():
        assert pickcode(fid) in (folder / f"{name}.strm").read_text()
    assert ids(sync) == {1, 2, 3, 4, 5, 6}


@pytest.mark.parametrize("mode", [INCREMENTAL, FULL])
def test_chain_and_swap_of_folders(tmp_path: Path, mode):
    """資料夾也一樣：B 改成 D、A 改成 B，X、Y 互換；各自的觀看紀錄和 tvshow.nfo 跟著走。"""
    fake = Fake115()
    names = {300: "A", 301: "B", 302: "X", 303: "Y"}
    for cid, name in names.items():
        fake.dirs[cid] = (name, 102)
        fake.files.append({"fid": cid + 1000, "cid": cid, "n": f"{name}.S01E01.mkv", "pc": pickcode(cid), "s": 900_000_000, "te": T0})
    sync = make(tmp_path, fake, delete_stale=True)
    fake.event(LIFE_UPLOAD, 1)
    sync.run(FULL)
    shows = tmp_path / "media" / "劇集"
    items = {}
    for cid, name in names.items():
        (shows / name / "tvshow.nfo").write_text(name)
        items[cid] = item_at(sync, shows / name)
    for cid, name in ((301, "C"), (300, "B"), (301, "D"), (302, "temp"), (303, "X"), (302, "Y")):
        fake.dirs[cid] = (name, 102)
        fake.event(LIFE_FOLDER_RENAME, cid, is_dir=True)
    r = sync.run(mode)
    assert r.removed == 0 and strms(shows) == 5 and not r.new_files and not (shows / "A").exists()
    for cid, name in {300: "B", 301: "D", 302: "Y", 303: "X"}.items():
        assert (shows / name / "tvshow.nfo").read_text() == names[cid]
        assert pickcode(cid) in (shows / name / f"{names[cid]}.S01E01.strm").read_text()
        assert path_of(sync, items[cid]) == str(shows / name)
    assert sorted(p.name for p in shows.iterdir()) == ["B", "D", "Dark", "X", "Y"]


@pytest.mark.parametrize("mode", [INCREMENTAL, FULL])
def test_moving_another_folder_over_a_deleted_one(tmp_path: Path, mode):
    """刪掉舊版，再把新版搬到相同位置。兩個資料夾裡的名字完全一樣，strm 和刮削資料都要換成新版。"""
    fake = Fake115()
    fake.export_ok = False
    fake.dirs[310] = ("新版", 102)
    fake.files.append({**fake.file(2), "fid": 10, "cid": 310, "pc": pickcode(10), "te": T0 - 99999})
    fake.event(LIFE_UPLOAD, 1)
    sync = make(tmp_path, fake, delete_stale=True)
    sync.run(FULL)
    shows = tmp_path / "media" / "劇集"
    target = shows / "Dark" / "Dark.S01E01.strm"
    target.with_suffix(".nfo").write_text("舊版")
    (shows / "新版" / "Dark.S01E01.nfo").write_text("新版")
    fake.event(LIFE_DELETE, 103, is_dir=True)
    del fake.dirs[103]
    fake.files.remove(fake.file(2))
    fake.dirs[310] = ("Dark", 102)
    fake.event(LIFE_FOLDER_RENAME, 310, is_dir=True)
    r = sync.run(mode)
    assert not r.errors and strms(shows) == 1 and ids(sync) == {1, 10}
    assert pickcode(10) in target.read_text() and target.with_suffix(".nfo").read_text() == "新版"


def test_folder_takes_over_name_while_its_occupant_moves_out(tmp_path: Path):
    """原本的 A/X 另有去處，刪掉 A 又把 B 改成 A。B/X 和原本的 A/X 都還在，不能把其中一支算成刪掉。"""
    fake = Fake115()
    fake.dirs.update({310: ("A", 101), 311: ("B", 101)})
    for fid, cid in ((10, 310), (11, 311)):
        fake.files.append({**fake.file(1), "fid": fid, "cid": cid, "n": "X.mkv", "pc": pickcode(fid), "te": T0 - 99999})
    fake.event(LIFE_UPLOAD, 1)
    sync = make(tmp_path, fake, delete_stale=True)
    sync.run(FULL)
    folder = tmp_path / "media" / "電影"
    a, b = folder / "A" / "X.strm", folder / "B" / "X.strm"
    for path in (a, b):
        path.with_suffix(".nfo").write_text(path.parent.name)
    first, second = item_at(sync, a), item_at(sync, b)
    fake.file(10)["cid"] = 101
    fake.event(LIFE_MOVE, 10)
    fake.event(LIFE_DELETE, 310, is_dir=True)
    del fake.dirs[310]
    fake.dirs[311] = ("A", 101)
    fake.event(LIFE_FOLDER_RENAME, 311, is_dir=True)
    result = sync.run(INCREMENTAL)
    assert not result.errors and not result.removed and ids(sync) == {1, 2, 10, 11}
    for path, fid, item, origin in ((folder / "X.strm", 10, first, "A"), (a, 11, second, "B")):
        assert pickcode(fid) in path.read_text() and path.with_suffix(".nfo").read_text() == origin
        assert path_of(sync, item) == str(path)
    assert not list(folder.rglob("*mi302-tmp*"))


def test_folder_listing_does_not_overwrite_a_pending_move(tmp_path: Path):
    """一支影片搬出，新列出的資料夾裡另一支接手它的名字。先搬完再列，不讓後者蓋掉前者的紀錄。"""
    fake = Fake115()
    fake.dirs[310] = ("A", 101)
    for fid, name in ((10, "X.mkv"), (11, "Y.mkv")):
        fake.files.append({**fake.file(1), "fid": fid, "cid": 310, "n": name, "pc": pickcode(fid), "te": T0 - 99999})
    fake.event(LIFE_UPLOAD, 1)
    sync = make(tmp_path, fake, delete_stale=True)
    sync.run(FULL)
    folder = tmp_path / "media" / "電影"
    first = folder / "A" / "X.strm"
    first.with_suffix(".nfo").write_text("第一支")
    item = item_at(sync, first)
    fake.dirs[311] = ("B", 101)
    fake.dirs[310] = ("A", 311)
    fake.event(LIFE_MOVE, 311, is_dir=True)
    fake.event(LIFE_MOVE, 310, is_dir=True)
    fake.file(10)["cid"] = 101
    fake.event(LIFE_MOVE, 10)
    fake.file(11)["n"] = "X.mkv"
    fake.event(LIFE_RENAME, 11)
    assert not sync.run(INCREMENTAL).errors
    assert path_of(sync, item) == str(folder / "X.strm")
    assert (folder / "X.nfo").read_text() == "第一支"
    assert pickcode(11) in (folder / "B" / "A" / "X.strm").read_text()


def test_folder_moved_under_its_former_name(tmp_path: Path):
    """Dark 改為第一季，再裝進新建的 Dark，不能把資料夾搬進自己裡面，也不能蓋掉既有的暫存目錄。"""
    fake = Fake115()
    fake.event(LIFE_UPLOAD, 1)
    sync = make(tmp_path, fake, delete_stale=True)
    sync.run(FULL)
    shows = tmp_path / "media" / "劇集"
    saved = shows / "Dark.mi302-tmp" / "notes.txt"
    saved.parent.mkdir()
    saved.write_text("留下")
    original = shows / "Dark" / "Dark.S01E01.strm"
    watched = item_at(sync, original)
    fake.dirs[103] = ("第一季", 102)
    fake.event(LIFE_FOLDER_RENAME, 103, is_dir=True)
    fake.dirs[310] = ("Dark", 102)
    fake.event(LIFE_NEW_FOLDER, 310, is_dir=True)
    fake.dirs[103] = ("第一季", 310)
    fake.event(LIFE_MOVE, 103, is_dir=True)
    r = sync.run(INCREMENTAL)
    target = original.parent / "第一季" / original.name
    assert not r.errors and target.exists() and path_of(sync, watched) == str(target)
    assert saved.read_text() == "留下" and not (target.parent / "notes.txt").exists()
    assert not sync.run(INCREMENTAL).errors and strms(shows) == 1


def test_newly_populated_empty_folder_follows_rename_and_delete(tmp_path: Path):
    """目錄樹裡只有名字的空目錄，第一次有檔案搬進去才知道 id。之後只有目錄本身的事件也要跟得上。"""
    fake = Fake115()
    fake.dirs[310] = ("空資料夾", 102)
    fake.event(LIFE_UPLOAD, 1)
    sync = make(tmp_path, fake, delete_stale=True)
    sync.run(FULL)
    fake.file(2).update(cid=310, te=T0 - 99999)
    fake.event(LIFE_MOVE, 2)
    sync.run(INCREMENTAL)
    shows = tmp_path / "media" / "劇集"
    path = shows / "空資料夾" / "Dark.S01E01.strm"
    assert path.exists()
    fake.dirs[310] = ("新名字", 102)
    fake.event(LIFE_FOLDER_RENAME, 310, is_dir=True)
    sync.run(INCREMENTAL)
    assert not path.exists() and (shows / "新名字" / path.name).exists()
    fake.event(LIFE_DELETE, 310, is_dir=True)
    del fake.dirs[310]
    fake.files.remove(fake.file(2))
    assert sync.run(INCREMENTAL).removed == 1 and not strms(shows) and ids(sync) == {1}


def test_renumbered_season(tmp_path: Path):
    """整季集數往後移一集：每一集的新名字都是下一集的舊名字。"""
    fake, sync, media = big_show(tmp_path, 30)
    fake.event(LIFE_UPLOAD, 1)
    sync.run(FULL)
    show = media / "劇集" / "大劇"
    first = item_at(sync, show / "大劇.S01E001.strm")
    for i in range(1001, 1031):
        fake.file(i)["n"] = f"大劇.S01E{i - 999:03d}.mkv"
        fake.event(LIFE_RENAME, i)
    r = sync.run(INCREMENTAL)
    assert (r.removed, r.held, r.moved, strms(media)) == (0, 0, 30, 32) and not r.new_files
    assert path_of(sync, first) == str(show / "大劇.S01E002.strm")
    assert all(pickcode(i) in (show / f"大劇.S01E{i - 999:03d}.strm").read_text() for i in range(1001, 1031))


def test_occupant_that_moves_with_an_unknown_strm(tmp_path: Path):
    """B 的 strm 被人手動改過、對不上：B 改成 C、A 改成 B 時，A 不能因為 B 的位置還佔著就被刪掉。"""
    fake = Fake115()
    fake.files += [{"fid": i, "cid": 101, "n": n, "pc": pickcode(i), "s": 900_000_000, "te": T0 - 99999} for i, n in ((3, "A.mkv"), (4, "B.mkv"))]
    sync = make(tmp_path, fake, delete_stale=True)
    fake.event(LIFE_UPLOAD, 1)
    sync.run(FULL)
    folder = tmp_path / "media" / "電影"
    (folder / "B.strm").write_text("http://別的/網址.mkv")
    for fid, name in ((4, "C.mkv"), (3, "B.mkv"), (4, "D.mkv")):
        fake.file(fid)["n"] = name
        fake.event(LIFE_RENAME, fid)
    sync.run(INCREMENTAL)
    assert pickcode(3) in (folder / "B.strm").read_text() and pickcode(4) in (folder / "D.strm").read_text()
    assert ids(sync) == {1, 2, 3, 4}


def test_moves_without_a_free_place_count_as_deletes(tmp_path: Path):
    """120 支搬進另一個資料夾，那裡已經有同名的 .mp4 在用那些 strm：原本位置的照「刪掉」算，一次這麼多要先問。"""
    fake, sync, media = big_show(tmp_path)
    fake.dirs[303] = ("別的版本", 102)
    fake.files += [{**f, "fid": f["fid"] + 5000, "cid": 303, "n": f["n"][:-3] + "mp4", "pc": pickcode(f["fid"] + 5000)}
                   for f in fake.files if f["cid"] == SHOW]
    fake.event(LIFE_UPLOAD, 1)
    sync.run(FULL)
    for f in fake.files:
        if f["cid"] == SHOW:
            f["cid"] = 303
            fake.event(LIFE_MOVE, f["fid"])
    r = sync.run(INCREMENTAL)
    assert (r.removed, r.held, strms(media)) == (0, 120, 242)
    assert pickcode(6001) in (media / "劇集" / "別的版本" / "大劇.S01E001.strm").read_text()


@pytest.mark.parametrize("follow", [True, False])
def test_folder_deleted_and_uploaded_again(tmp_path: Path, follow):
    """整個資料夾刪掉、同一個名字重新上傳（只有 3 集）：新的 strm 換上去，另外的跟著刪；沒開「跟著刪」就留著。"""
    fake, sync, media = big_show(tmp_path, 15)
    sync.cfg.delete_stale = follow
    fake.event(LIFE_UPLOAD, 1)
    sync.run(FULL)
    fake.files = [f for f in fake.files if f["cid"] != SHOW]
    fake.event(LIFE_DELETE, SHOW, is_dir=True)
    del fake.dirs[SHOW]
    fake.dirs[310] = ("大劇", 102)
    fake.files += [{**episode(1000 + i, 310), "fid": 5000 + i, "pc": pickcode(5000 + i)} for i in (1, 2, 3)]
    fake.event(LIFE_UPLOAD, 310, is_dir=True)
    r = sync.run(INCREMENTAL)
    show = media / "劇集" / "大劇"
    assert pickcode(5001) in (show / "大劇.S01E001.strm").read_text() and r.held == 0
    assert r.removed == (12 if follow else 0)  # 新的那 3 支沒有被刪掉再產生
    assert len(list(show.glob("*.strm"))) == (3 if follow else 15)


def test_waiting_files_keep_their_folder_and_follow_it(tmp_path: Path):
    """資料夾裡有一支在等確認：資料夾改名，清單跟著改；之後整個刪掉（只有 5 集，沒到「很多」），也整個一起等。"""
    fake, sync, media = big_show(tmp_path, 5)
    fake.event(LIFE_UPLOAD, 1)
    sync.run(FULL)
    sync._set_held(sync.tasks[0], {"劇集/大劇/大劇.S01E001.strm"}, 7)
    fake.files = [f for f in fake.files if f["fid"] != 1001]
    fake.dirs[SHOW] = ("新名字", 102)
    fake.event(LIFE_FOLDER_RENAME, SHOW, is_dir=True)
    sync.run(INCREMENTAL)
    assert sync.held_status()[0]["folders"] == [{"path": "劇集/新名字", "count": 1}]
    assert sync.run(FULL).held == 1 and strms(media) == 7
    fake.files = [f for f in fake.files if f["cid"] != SHOW]
    fake.event(LIFE_DELETE, SHOW, is_dir=True)
    del fake.dirs[SHOW]
    r = sync.run(INCREMENTAL)
    assert (r.removed, strms(media), sync.held_status()[0]["count"]) == (0, 7, 5)


def test_deleting_from_mi302_updates_the_waiting_list(tmp_path: Path):
    fake, sync, media = big_show(tmp_path)
    fake.files = fake.files[:2]
    sync.run(FULL)
    sync.remove_local([1001])
    assert sync.held_status()[0]["count"] == 119 == StrmSync(sync.p115, sync.cfg).held_status()[0]["count"]


def test_event_without_pickcode_keeps_the_strm(tmp_path: Path):
    fake = Fake115()
    sync = make(tmp_path, fake, delete_stale=True)
    fake.event(LIFE_UPLOAD, 1)
    sync.run(FULL)
    fake.event(LIFE_UPLOAD, 1)
    fake.events[-1]["pick_code"] = ""
    fake.file(1)["te"] = T0 - 99999
    sync.run(INCREMENTAL)
    assert (tmp_path / "media" / "電影" / "Old Movie (2001).strm").exists()


# ---------------- 搬過位置的不是刪掉 ----------------


def item_at(sync: StrmSync, path: Path) -> int:
    return sync.p115.db.execute("INSERT INTO items(type, path) VALUES('x', ?)", (str(path),)).lastrowid


def path_of(sync: StrmSync, item: int) -> str:
    return sync.p115.db.scalar("SELECT path FROM items WHERE id=?", (item,))


def test_full_sync_follows_moves(tmp_path: Path):
    """事件讀不到、改跑全量時：115 上改名的資料夾、搬走的影片，本機跟著搬，媒體庫的項目（觀看紀錄）不變。"""
    fake, sync, media = big_show(tmp_path)
    show, movie = media / "劇集" / "大劇", media / "電影" / "Old Movie (2001).strm"
    (show / "tvshow.nfo").write_text("本機刮削的")
    (media / "電影" / "Old Movie (2001)-poster.jpg").write_bytes(b"jpg")
    series, episode_1, film = item_at(sync, show), item_at(sync, show / "大劇.S01E001.strm"), item_at(sync, movie)
    fake.dirs[SHOW] = ("大劇 (2024)", 102)
    fake.dirs[105] = ("老電影", 101)
    fake.file(1).update(cid=105, n="Old Movie (2001) 1080p.mkv")
    r = sync.run(FULL)
    assert r.removed == 0 and r.held == 0 and r.moved == 2 and not r.new_files and strms(media) == 122
    assert path_of(sync, series) == str(media / "劇集" / "大劇 (2024)")
    assert path_of(sync, episode_1) == str(media / "劇集" / "大劇 (2024)" / "大劇.S01E001.strm")
    assert path_of(sync, film) == str(media / "電影" / "老電影" / "Old Movie (2001) 1080p.strm")
    assert (media / "劇集" / "大劇 (2024)" / "tvshow.nfo").exists() and not show.exists()
    assert (media / "電影" / "老電影" / "Old Movie (2001) 1080p-poster.jpg").exists()


def test_full_sync_moves_chains_and_swaps(tmp_path: Path):
    """一支搬去的位置是另一支剛離開的：照順序搬。兩支互換名字的也一樣，觀看紀錄跟著影片走。"""
    fake = Fake115()
    names = {1: "A.mkv", 3: "B.mkv", 4: "X.mkv", 5: "Y.mkv"}
    fake.files = [{"fid": i, "cid": 101, "n": n, "pc": pickcode(i), "s": 900_000_000, "te": T0} for i, n in names.items()]
    sync = make(tmp_path, fake, delete_stale=True)
    sync.run(FULL)
    folder = tmp_path / "media" / "電影"
    a, b = item_at(sync, folder / "A.strm"), item_at(sync, folder / "B.strm")
    x = item_at(sync, folder / "X.strm")
    (folder / "X.nfo").write_text("X 的")
    for fid, name in {1: "B.mkv", 3: "C.mkv", 4: "Y.mkv", 5: "X.mkv"}.items():
        fake.file(fid)["n"] = name
    sync.run(FULL)
    assert (path_of(sync, a), path_of(sync, b)) == (str(folder / "B.strm"), str(folder / "C.strm"))
    assert path_of(sync, x) == str(folder / "Y.strm") and (folder / "Y.nfo").read_text() == "X 的"
    assert not list(folder.glob("*mi302-tmp*"))
    for fid, name in {1: "B", 3: "C", 4: "Y", 5: "X"}.items():
        assert pickcode(fid) in (folder / f"{name}.strm").read_text()
    assert strms(folder) == 4


def test_folder_name_reused_by_another_folder(tmp_path: Path):
    """資料夾改名之後，原本的名字又給了別的資料夾，本機那個 strm 已經是新資料夾裡那支的：一支一支比對，不整個搬走。"""
    fake, sync, media = big_show(tmp_path, 3)
    old = media / "劇集" / "大劇" / "大劇.S01E001.strm"
    old.write_text(f"http://127.0.0.1:8096/d/{pickcode(777)}.mkv")
    kept, second = item_at(sync, old), item_at(sync, old.with_name("大劇.S01E002.strm"))
    fake.dirs[SHOW] = ("改名了", 102)
    fake.dirs[311] = ("大劇", 102)
    fake.files.append({**episode(1001, 311), "fid": 777, "pc": pickcode(777)})
    sync.run(FULL)
    assert path_of(sync, kept) == str(old) and pickcode(777) in old.read_text()
    assert path_of(sync, second) == str(media / "劇集" / "改名了" / "大劇.S01E002.strm")
    assert strms(media / "劇集" / "改名了") == 3 and strms(old.parent) == 1


def test_old_place_already_used_by_another_video_is_not_moved(tmp_path: Path):
    """舊位置的 strm 已經是別支影片的（同步紀錄沒跟上）：不能把它搬走。"""
    fake = Fake115()
    sync = make(tmp_path, fake, delete_stale=True)
    sync.run(FULL)
    movie = tmp_path / "media" / "電影" / "Old Movie (2001).strm"
    movie.write_text(f"http://127.0.0.1:8096/d/{pickcode(8)}.mkv")
    kept = item_at(sync, movie)
    fake.files.append({"fid": 8, "cid": 101, "n": "Old Movie (2001).mkv", "pc": pickcode(8), "s": 900_000_000, "te": T0})
    fake.file(1)["n"] = "Renamed (2001).mkv"
    sync.run(FULL)
    assert path_of(sync, kept) == str(movie) and pickcode(8) in movie.read_text()
    assert (movie.parent / "Renamed (2001).strm").exists()


# ---------------- 網頁 ----------------


def test_confirm_api(tmp_path: Path):
    media = tmp_path / "media"
    c = make_client(tmp_path, {
        "users": [{"name": "admin", "password": "pw", "admin": True}, {"name": "kid", "password": "pw"}],
        "p115": {"cookies": "UID=1", "strm": {"tasks": [{"remote": "/影視", "local": str(media)}], "request_delay": 0,
                                               "delete_stale": True, "scan_after_sync": False}}})
    fake, state = Fake115(), c.app.state
    sync = state.strm_sync
    sync.p115 = state.p115
    state.p115._client._transport = httpx.MockTransport(fake.handler)
    state.p115._client._mounts = {}
    state.p115.download_url = lambda pc, ua="": f"https://cdn.115.test/{pc}"
    state.p115.export_poll = 0
    h = admin_headers(c)
    sync.run(FULL)
    fake.files = []
    sync.run(FULL)
    [held] = c.get("/p115/strm/status", headers=h).json()["held"]
    assert held["count"] == 2
    assert c.post("/p115/strm/held/confirm", json={"id": held["id"]}, headers=admin_headers(c, "kid")).status_code == 403
    assert c.post("/p115/strm/held/confirm", json={"id": "x"}, headers=h).status_code == 409
    assert c.post("/p115/strm/held/confirm", json={"id": held["id"]}, headers=h).json()["started"]
    for _ in range(300):
        if not sync.result.running:
            break
        time.sleep(0.01)
    assert strms(media) == 0 and c.get("/p115/strm/status", headers=h).json()["held"] == []
