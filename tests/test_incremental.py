"""增量同步（生活事件＋修改時間）、刪除過期項目、115 帳號狀態。115 以一個可變的假目錄樹模擬。"""

import time
from pathlib import Path

import httpx
import pytest

from embyserver.db import Database
from embyserver.mediainfo import sidecar_path
from embyserver.p115 import LIFE_UPLOAD, LifeEventGap, P115Error, P115Service
from embyserver.strm_sync import FULL, INCREMENTAL, _sidecars, _TaskIndex, task_key

from fakes import T0, Fake115, make


def test_incremental_only_touches_new_files(tmp_path: Path):
    fake = Fake115()
    sync = make(tmp_path, fake)

    # 第一次增量同步沒有基準點，會先全量
    r = sync.run(INCREMENTAL)
    assert r.fell_back_to_full == ["/影視"] and r.strm_created == 2 and len(r.new_files) == 2
    assert sync.task_states()[0]["since"] == T0 + 10

    # 115 上新增一集、一部新片（在新資料夾裡）
    fake.dirs[104] = ("New (2024)", 101)
    fake.files.append({"fid": 3, "cid": 103, "n": "Dark.S01E02.mkv", "pc": "c" * 17, "s": 900_000_000, "te": T0 + 5000})
    fake.files.append({"fid": 4, "cid": 104, "n": "New (2024).mp4", "pc": "d" * 17, "s": 900_000_000, "te": T0 + 6000})
    fake.files.append({"fid": 5, "cid": 104, "n": "movie.nfo", "pc": "e" * 17, "s": 5, "te": T0 + 6001})
    fake.calls.clear()

    r = sync.run(INCREMENTAL)
    media = tmp_path / "media"
    assert (media / "劇集" / "Dark" / "Dark.S01E02.strm").read_text().endswith(f"/d/{'c' * 17}.mkv")
    assert (media / "電影" / "New (2024)" / "New (2024).strm").exists()
    assert (media / "電影" / "New (2024)" / "movie.nfo").read_bytes() == b"<nfo>"
    assert sorted(Path(f).name for f in r.new_files) == ["Dark.S01E02.strm", "New (2024).strm"]
    assert not r.errors and not r.fell_back_to_full
    # 增量不逐層列目錄：只有一次遞迴列檔，加上查新資料夾的路徑
    listings = [c for c in fake.calls if c[0] == "/files" and c[1].get("cur") != "0" and c[1].get("limit") != "1"]
    assert listings == []
    assert sync.task_states()[0]["since"] == T0 + 6001

    # 沒有新東西時，只打一次遞迴列檔（加上查任務目錄 id）；
    # 往回重疊的那段時間裡的檔案會再看一次，但內容沒變不會重寫
    fake.calls.clear()
    r = sync.run(INCREMENTAL)
    assert r.strm_created == 0 and not r.new_files and r.strm_unchanged == 1
    assert [c[0] for c in fake.calls if c[1].get("limit") != "1"] == ["/files/getid", "/files"]


def test_incremental_picks_up_renamed_file(tmp_path: Path):
    fake = Fake115()
    sync = make(tmp_path, fake)
    sync.run()
    movies = tmp_path / "media" / "電影"
    (movies / "Old Movie (2001).nfo").write_text("<movie/>")  # MoviePilot 刮削的
    # 沒有生活事件也抓得到：改名會更新修改時間
    fake.files[0].update(n="Old Movie (2001) 4K.mkv", te=T0 + 9000)
    r = sync.run(INCREMENTAL)
    assert (movies / "Old Movie (2001) 4K.strm").exists()
    assert not (movies / "Old Movie (2001).strm").exists()
    assert (movies / "Old Movie (2001) 4K.nfo").read_text() == "<movie/>"  # 刮削資料跟著改名
    assert r.moved == 1 and not r.new_files  # 不是新片，不會再送去刮削


def test_delete_stale_keeps_moviepilot_metadata(tmp_path: Path):
    fake = Fake115()
    sync = make(tmp_path, fake, delete_stale=True)
    sync.run()
    media = tmp_path / "media"
    # MoviePilot 刮削寫進來的檔案
    (media / "劇集" / "Dark" / "tvshow.nfo").write_text("<tvshow/>")
    (media / "劇集" / "Dark" / "Dark.S01E01.nfo").write_text("<ep/>")
    (media / "電影" / "Old Movie (2001).nfo").write_text("<movie/>")
    (media / "電影" / "Old Movie (2001)-poster.jpg").write_bytes(b"jpg")
    (media / "電影" / "notes.txt").write_text("mine")

    # 115 上刪掉電影，劇集不動
    fake.files = [f for f in fake.files if f["fid"] != 1]
    r = sync.run()
    assert not (media / "電影" / "Old Movie (2001).strm").exists()
    assert not (media / "電影" / "Old Movie (2001).nfo").exists()
    assert not (media / "電影" / "Old Movie (2001)-poster.jpg").exists()
    assert (media / "電影" / "notes.txt").exists()  # 不是中繼資料，不動
    assert (media / "劇集" / "Dark" / "tvshow.nfo").exists()
    assert (media / "劇集" / "Dark" / "Dark.S01E01.nfo").exists()
    assert r.removed == 3

    # 整部劇被刪（115 上還有別的影片）：資料夾裡的中繼資料一起清掉，空資料夾移除
    fake.files = [{"fid": 9, "cid": 101, "n": "Other (2003).mkv", "pc": "z" * 17, "s": 900_000_000, "te": T0}]
    sync.run()
    assert not (media / "劇集" / "Dark").exists()

    # 115 上一支影片都沒列出來：多半是目錄填錯或 115 沒回完整，不能把本機清空
    fake.files = []
    r = sync.run()
    assert (media / "電影" / "Other (2003).strm").exists() and r.removed == 0
    assert any("一支影片都沒列出來" in n for n in r.notes)

    # 本機一大批 strm 不在同步紀錄裡（115 目錄改填成別的、或別的工具產生的）：先按住；紀錄裡有的照刪，只差幾個的也照刪
    other_movie = {"fid": 9, "cid": 101, "n": "Other (2003).mkv", "pc": "z" * 17, "s": 900_000_000, "te": T0}
    fake.files = [other_movie]
    sync.run()
    library = media / "別的片庫"
    library.mkdir()
    for i in range(150):
        (library / f"片{i}.strm").write_text(f"http://x/{i}")
    fake.files = [{**other_movie, "fid": 10, "n": "New (2005).mkv", "pc": "y" * 17}]
    r = sync.run()
    assert len(list(library.glob("*.strm"))) == 150 and r.held == 150 and any("填錯" in n for n in r.notes)
    assert sync.held_status()[0]["unknown"] == 150
    assert not (media / "電影" / "Other (2003).strm").exists()
    for f in list(library.glob("*.strm"))[:140]:
        f.unlink()
    r = sync.run()
    assert len(list(library.glob("*.strm"))) == 10 and r.held == 10  # 按住過的，剩再少也要確認過才刪
    sync._set_held(sync.tasks[0], ())
    r = sync.run()
    assert not list(library.glob("*.strm")) and r.held == 0  # 沒按住過、只差幾個的照刪


def test_account_info():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "my.115.com":
            return httpx.Response(200, json={"state": True, "data": {
                "uid": 123, "uname": "cat",
                "face": {"face_m": "https://face/m.jpg"},
                "vip": {"is_vip": 1, "is_forever": 0, "expire_str": "2027-01-01", "level_name": "年費VIP"},
            }})
        if request.url.path == "/files/index_info":
            return httpx.Response(200, json={"state": True, "data": {"space_info": {
                "all_total": {"size": 1000, "size_format": "1000B"},
                "all_use": {"size": 250}, "all_remain": {"size": 750},
            }}})
        if "login_devices" in request.url.path:
            return httpx.Response(200, json={"state": True, "data": {"list": [
                {"name": "支付寶小程式", "ssoent": "R1", "ip": "1.2.3.4", "utime": T0, "is_current": 1},
            ]}})
        return httpx.Response(404)

    svc = P115Service(Database(":memory:"), transport=httpx.MockTransport(handler))
    svc.set_cookies("UID=123_A1; CID=x; SEID=y", source="qrcode")
    info = svc.account_info()
    assert info["account"]["user_name"] == "cat" and info["account"]["user_id"] == "123"
    assert info["account"]["vip"] == {"is_vip": True, "is_forever": False, "expire": "2027-01-01", "level": "年費VIP"}
    assert info["account"]["space"] == {"total": 1000, "used": 250, "remain": 750}
    assert info["login"]["method"] == "qrcode" and info["login"]["app"] == "alipaymini"
    assert info["cookie"]["devices"][0]["current"] is True
    assert svc.account_info() is info  # 一分鐘內用快取


def test_account_info_expired_cookie():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"state": False, "message": "请重新登录"})

    svc = P115Service(Database(":memory:"), transport=httpx.MockTransport(handler))
    svc.set_cookies("UID=1", source="cookie")
    info = svc.account_info()
    assert info["cookie"]["valid"] is False and "重新登录" in info["cookie"]["error"]
    assert info["account"] is None


def life_sync(tmp_path: Path, **kw):
    fake = Fake115()
    fake.event(2, 2)  # 之前的舊事件
    sync = make(tmp_path, fake, delete_stale=True, **kw)
    r = sync.run(INCREMENTAL)  # 第一次：全量，並記下目前最新的事件
    assert r.fell_back_to_full == ["/影視"] and fake.life_enabled
    assert sync.task_states()[0]["life_id"] == 1000
    return fake, sync, tmp_path / "media"


def test_life_events_upload_move_rename_delete(tmp_path: Path):
    fake, sync, media = life_sync(tmp_path)
    (media / "劇集" / "Dark" / "tvshow.nfo").write_text("<tvshow/>")
    (media / "劇集" / "Dark" / "Dark.S01E01.nfo").write_text("<ep/>")
    (media / "電影" / "Old Movie (2001).nfo").write_text("<movie/>")
    (media / "電影" / "Old Movie (2001)-poster.jpg").write_bytes(b"jpg")
    # 媒體庫裡已經有這些項目（項目是用路徑認的）：搬了之後 id 要一樣，觀看紀錄才不會不見
    db = sync.p115.db
    old_paths = [media / "電影" / "Old Movie (2001).strm", media / "劇集" / "Dark", f"{media / '劇集' / 'Dark'}#season1",
                 media / "劇集" / "Dark" / "Dark.S01E01.strm"]
    ids = [db.execute("INSERT INTO items(type, path) VALUES('x', ?)", (str(p),)).lastrowid for p in old_paths]
    db.execute("INSERT INTO media_info(path, data) VALUES(?, '{}')", (str(old_paths[0]),))

    # 上傳新片（修改時間很舊，只有事件抓得到）
    fake.files.append({"fid": 7, "cid": 101, "n": "Up (2009).mkv", "pc": "u" * 17, "s": 900_000_000, "te": T0 - 99999})
    fake.event(2, 7)
    # 電影移到新資料夾
    fake.dirs[105] = ("Old Movie (2001)", 101)
    fake.event(17, 105, is_dir=True)
    fake.file(1)["cid"] = 105
    fake.event(6, 1)
    # 劇集資料夾改名
    fake.dirs[103] = ("Dark (2017)", 102)
    fake.event(20, 103, is_dir=True)
    # 放到任務目錄外面的上傳不理
    fake.dirs[200] = ("待整理", 0)
    fake.files.append({"fid": 8, "cid": 200, "n": "x.mkv", "pc": "x" * 17, "s": 900_000_000, "te": T0})
    fake.event(2, 8)
    fake.calls.clear()

    r = sync.run(INCREMENTAL)
    assert not r.errors and not r.fell_back_to_full and r.events == 5
    assert [Path(f).name for f in r.new_files] == ["Up (2009).strm"]
    moved = media / "電影" / "Old Movie (2001)"
    assert (moved / "Old Movie (2001).strm").exists() and not (media / "電影" / "Old Movie (2001).strm").exists()
    assert (moved / "Old Movie (2001).nfo").read_text() == "<movie/>"
    assert (moved / "Old Movie (2001)-poster.jpg").exists()
    show = media / "劇集" / "Dark (2017)"
    assert (show / "tvshow.nfo").exists() and (show / "Dark.S01E01.strm").exists()
    assert not (media / "劇集" / "Dark").exists()
    assert r.moved == 2 and sync.task_states()[0]["life_id"] == 1005
    assert not (media / "待整理").exists()
    new_paths = [moved / "Old Movie (2001).strm", show, f"{show}#season1", show / "Dark.S01E01.strm"]
    assert [db.scalar("SELECT path FROM items WHERE id=?", (i,)) for i in ids] == [str(p) for p in new_paths]
    assert db.scalar("SELECT path FROM media_info") == str(new_paths[0])

    # 刪除：strm 連同刮削資料一起刪
    fake.files = [f for f in fake.files if f["fid"] != 1]
    fake.event(22, 1)
    fake.files = [f for f in fake.files if f["cid"] != 103]
    del fake.dirs[103]
    fake.event(22, 103, is_dir=True)
    r = sync.run(INCREMENTAL)
    assert not r.errors and r.removed >= 5
    assert not moved.exists() and not show.exists()
    assert (media / "電影" / "Up (2009).strm").exists()


def test_life_events_folder_moved_in_and_out(tmp_path: Path):
    fake, sync, media = life_sync(tmp_path)
    # 從任務目錄外面移進一整個資料夾（MoviePilot 整理完常這樣）
    fake.dirs[300] = ("Arrival (2016)", 0)
    fake.files.append({"fid": 9, "cid": 300, "n": "Arrival (2016).mkv", "pc": "r" * 17, "s": 900_000_000, "te": T0})
    fake.dirs[300] = ("Arrival (2016)", 101)
    fake.event(6, 300, is_dir=True)
    r = sync.run(INCREMENTAL)
    assert (media / "電影" / "Arrival (2016)" / "Arrival (2016).strm").exists()
    assert [Path(f).name for f in r.new_files] == ["Arrival (2016).strm"]

    # 再移出任務目錄：開了 delete_stale 就刪掉
    fake.dirs[300] = ("Arrival (2016)", 200)
    fake.dirs[200] = ("待整理", 0)
    fake.event(6, 300, is_dir=True)
    sync.run(INCREMENTAL)
    assert not (media / "電影" / "Arrival (2016)").exists()


def test_life_event_gap_falls_back_to_full(tmp_path: Path):
    fake, sync, media = life_sync(tmp_path)
    # 115 只保留最新的事件：上次讀到的位置已經不在清單裡
    fake.events = [dict(e, id=str(5000 + i)) for i, e in enumerate(fake.events)]
    fake.event(2, 2)
    fake.events[-1]["id"] = "6000"
    r = sync.run(INCREMENTAL)
    assert r.fell_back_to_full == ["/影視"] and "超過 115 保留的範圍" in r.notes[0]
    assert sync.task_states()[0]["life_id"] == 6000


def test_full_schedule_uses_last_full_time(tmp_path: Path):
    fake = Fake115()
    sync = make(tmp_path, fake, full_interval=168)
    assert not sync._full_due(time.time())  # 還沒同步過，不搶著跑
    sync.run(FULL)
    now = time.time()
    assert not sync._full_due(now + 167 * 3600)
    assert sync._full_due(now + 169 * 3600)

    # 定時同步的執行緒：某一輪出了任務以外的錯（例如資料庫暫時讀不到），下一輪照常，不會從此不再同步
    rounds = []

    def due(now):
        rounds.append(1)
        raise RuntimeError("database is locked")

    sync._full_due = due
    sync._stop.wait = lambda seconds: len(rounds) >= 3  # 不真的等一分鐘；跑三輪就停
    sync.start_schedule()
    sync.workers.join(5)
    assert len(rounds) == 3


def test_background_sync_reports_running_immediately(tmp_path: Path):
    fake = Fake115()
    sync = make(tmp_path, fake)
    before = time.time()
    assert sync.run_in_background(FULL)
    # 網頁按下同步後馬上查狀態，看到的就是這一次（不會是上一次的結果）
    started = sync.result.started
    assert started >= before and sync.result.mode == FULL
    assert not sync.run_in_background(INCREMENTAL) or sync.result.started != started
    deadline = time.time() + 10
    while sync._lock.locked() and time.time() < deadline:
        time.sleep(0.01)
    assert not sync.result.running and sync.result.finished >= started


def test_sidecars_do_not_steal_longer_names(tmp_path: Path):
    for name in ["Movie.strm", "Movie.nfo", "Movie-poster.jpg", "Movie-2.strm", "Movie-2.nfo", "Movie-2-poster.jpg", "notes.txt"]:
        (tmp_path / name).write_text("x")
    assert sorted(f.name for f in _sidecars(tmp_path, "Movie")) == ["Movie-poster.jpg", "Movie.nfo"]


def test_life_events_paging_and_filtering():
    fake = Fake115()
    for i in range(100):
        fake.event(8 if i % 10 == 0 else 2, 1)  # 8 = 瀏覽影片，不處理
    svc = P115Service(Database(":memory:"), initial_cookies="UID=1", transport=httpx.MockTransport(fake.handler))
    evs = svc.life_events(1049, int(time.time()) - 60)
    assert [e["id"] for e in evs] == [i for i in range(1051, 1100) if (i - 1000) % 10]
    assert evs[0]["name"] == "Old Movie (2001).mkv" and evs[0]["pickcode"] == "a" * 17 and not evs[0]["is_dir"]
    assert svc.latest_life_event()[0] == 1099


def test_life_event_keeps_long_ids_exact():
    from embyserver.p115 import _life_event

    ev = _life_event({"id": "3006728302924193796", "file_id": "3006728302924193797", "parent_id": "2593093001609739968"})
    # 115 的 id 有 19 位數，不能先轉成浮點數
    assert (ev["id"], ev["file_id"], ev["parent_id"]) == (3006728302924193796, 3006728302924193797, 2593093001609739968)


def test_case_only_rename_keeps_scraped_metadata(tmp_path: Path):
    """115 上把 Old Movie 改成 old movie：本機 strm 和刮削資料都要留下（macOS 磁碟大小寫不分，是同一個檔）。"""
    fake = Fake115()
    sync = make(tmp_path, fake, delete_stale=True)
    sync.run(FULL)
    folder = tmp_path / "media" / "電影"
    (folder / "Old Movie (2001).nfo").write_text("<movie/>")
    fake.file(1)["n"] = "old movie (2001).mkv"
    r = sync.run(FULL)
    assert not r.errors
    assert [p.name.lower() for p in folder.glob("*.strm")] == ["old movie (2001).strm"]
    nfos = list(folder.glob("*.nfo"))
    assert len(nfos) == 1 and nfos[0].read_text() == "<movie/>"  # 大小寫有分的磁碟上會跟著改名，內容不變


def test_same_stem_videos_share_one_strm(tmp_path: Path):
    """同一個資料夾裡只差副檔名的影片（X.mkv、X.mp4）對到同一個 X.strm：只給一支。不然每次全量同步都輪流改寫、
    把媒體資訊刪掉重新探測；刪掉沒在用的那支時，也不能連另一支的 strm、刮削資料一起刪。"""
    fake, sync, media = life_sync(tmp_path)
    folder = media / "電影"
    strm = folder / "X.strm"
    fake.files += [
        {"fid": 5, "cid": 101, "n": "X.mkv", "pc": "c" * 17, "s": 1_000_000_000, "te": T0 + 50},
        {"fid": 6, "cid": 101, "n": "X.mp4", "pc": "d" * 17, "s": 9_000_000_000, "te": T0 + 60},
    ]
    r = sync.run(FULL)
    assert strm.read_text().endswith(f"/d/{'d' * 17}.mp4")  # 都還沒有 strm：留大的
    assert any("只差副檔名" in n and "X.mkv" in n for n in r.notes)

    # 舊版同步留下的樣子：strm 指著 mkv，兩支都記成 X.strm
    strm.write_text(strm.read_text().replace(f"{'d' * 17}.mp4", f"{'c' * 17}.mkv"))
    sidecar_path(strm).write_text("[]")
    (folder / "X.nfo").write_text("<movie/>")
    index = _TaskIndex(sync.p115.db, task_key(sync.tasks[0]))
    index.set(5, "電影/X.strm", False)
    assert sync.remove_local([6]) == []  # 在「重複和大檔案」刪掉 mp4：strm、nfo 是 mkv 在用的，留著
    assert strm.exists() and (folder / "X.nfo").exists() and index.get(5) and not index.get(6)
    index.set(6, "電影/X.strm", False)
    r, again = sync.run(FULL), sync.run(FULL)  # 留 strm 現在指著的 mkv：不改寫，媒體資訊留著
    assert strm.read_text().endswith(f"/d/{'c' * 17}.mkv")
    assert r.strm_created == again.strm_created == 0 and not r.replaced and sidecar_path(strm).exists()
    assert index.get(5) and not index.get(6)
    index.set(6, "電影/X.strm", False)
    fake.event(24, 5)  # 增量遇到舊版留下的兩列：strm 指著的 mkv 有事件時，多記的 mp4 拿掉，strm 不動
    r = sync.run(INCREMENTAL)
    assert not r.errors and r.strm_created == 0 and index.get(5) and not index.get(6)

    # 增量：又上傳一支 X.ts、115 上刪掉沒在用的 mp4，strm 和刮削資料都照舊
    fake.files.append({"fid": 7, "cid": 101, "n": "X.ts", "pc": "t" * 17, "s": 900_000_000, "te": T0 - 99999})
    fake.event(2, 7)
    fake.files = [f for f in fake.files if f["fid"] != 6]
    fake.event(22, 6)
    r = sync.run(INCREMENTAL)
    assert not r.errors and any("X.ts" in n for n in r.notes)
    assert strm.read_text().endswith(f"/d/{'c' * 17}.mkv") and (folder / "X.nfo").exists() and sidecar_path(strm).exists()


def test_replace_episode_keeps_show_metadata(tmp_path: Path):
    """先刪舊集、再上傳新集：中間那一刻資料夾沒有影片，不能把 tvshow.nfo、海報清掉。"""
    fake, sync, media = life_sync(tmp_path)
    show = media / "劇集" / "Dark"
    (show / "tvshow.nfo").write_text("<tvshow/>")
    (show / "poster.jpg").write_bytes(b"jpg")
    fake.files = [f for f in fake.files if f["fid"] != 2]
    fake.event(22, 2)
    fake.files.append({"fid": 9, "cid": 103, "n": "Dark.S01E01.v2.mkv", "pc": "v" * 17, "s": 900_000_000, "te": T0 - 99999})
    fake.event(2, 9)
    r = sync.run(INCREMENTAL)
    assert not r.errors and r.events == 2
    assert not (show / "Dark.S01E01.strm").exists() and (show / "Dark.S01E01.v2.strm").exists()
    assert (show / "tvshow.nfo").exists() and (show / "poster.jpg").exists()


def test_life_event_gap_on_the_same_day(monkeypatch):
    """上次讀到的事件在今天、今天的清單裡卻找不到它：不分日期再找一次，還是沒有才算斷了（以前默默接受，漏掉中間的事件）。"""
    now = 1_700_000_000 + 12 * 3600
    monkeypatch.setattr("embyserver.p115.time.time", lambda: now)
    whole = [{"id": str(i), "type": 2, "file_id": str(i), "parent_id": "1", "file_name": f"{i}.mkv", "update_time": now - 60}
             for i in (105, 104, 103)]
    asked = []

    def handler(request):
        day = request.url.params.get("date")
        asked.append(day)
        items = whole[:1] if day else whole
        return httpx.Response(200, json={"state": True, "data": {"count": len(items), "list": items}})

    svc = P115Service(Database(":memory:"), initial_cookies="UID=1", transport=httpx.MockTransport(handler))
    assert [e["id"] for e in svc.life_events(103, now - 600)] == [104, 105]
    assert asked[0] and asked[-1] is None  # 先查今天，再不分日期
    with pytest.raises(LifeEventGap):
        svc.life_events(50, now - 600)
    asked.clear()
    assert [e["id"] for e in svc.life_events(105, now - 600)] == [] and len(asked) == 1  # 今天就找得到的不多問

    # 今天的清單跳過了上次那一筆、直接給更舊的：可能還跳過別的，一樣要再找一次
    def skipping(request):
        items = [ev for ev in whole if ev["id"] != "104"] if request.url.params.get("date") else whole
        return httpx.Response(200, json={"state": True, "data": {"count": len(items), "list": items}})

    whole.append({**whole[0], "id": "102"})
    whole[:] = [ev for ev in whole if ev["id"] != "103"] + []
    svc._client._transport = httpx.MockTransport(skipping)
    assert [e["id"] for e in svc.life_events(103, now - 600)] == [104, 105]


def test_failed_life_read_keeps_the_old_position(tmp_path: Path):
    """全量同步時讀不到最新的事件：留著原本的位置，之後接著讀，不能歸零（歸零的話中間刪掉的就漏了）。"""
    fake = Fake115()
    sync = make(tmp_path, fake, delete_stale=True)
    fake.event(LIFE_UPLOAD, 1)
    sync.run(FULL)
    before = sync.task_states()[0]["life_id"]
    sync.p115.latest_life_event = lambda: (_ for _ in ()).throw(P115Error("連不上"))
    sync.run(FULL)
    assert before and sync.task_states()[0]["life_id"] == before
