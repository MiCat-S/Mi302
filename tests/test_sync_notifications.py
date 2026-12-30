"""整理完成通知、父目錄漏同步檢查、待確認刪除分頁。"""

import importlib.util
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from embyserver.config import StrmTask
from embyserver.p115 import P115Error
from embyserver.strm_sync import FULL, INCREMENTAL, TARGETED, StrmSync, task_key
from fakes import Fake115, T0, admin_headers, make, make_client, touch


def test_targeted_batch(tmp_path):
    fake = Fake115()
    sync = make(tmp_path, fake, delete_stale=True, download_metadata=True)
    sync.run(FULL)
    states = sync.task_states()
    media = tmp_path / "media"
    show = media / "劇集" / "Dark"
    movie = media / "電影" / "Old Movie (2001).strm"
    fake.files.remove(fake.file(1))
    fake.dirs[104] = ("Season 2", 103)
    fake.files += [
        {"fid": 3, "cid": 104, "n": "S02E01.mkv", "pc": "c" * 17, "s": 900_000_000, "te": T0},
        {"fid": 4, "cid": 104, "n": "S02E01.nfo", "pc": "d" * 17, "s": 5, "te": T0},
    ]
    fake.file(2)["pc"] = "e" * 17
    fake.calls.clear()
    done = []
    sync.on_done = done.append
    sync.notify_delay = 0.05
    for n in range(20):
        assert sync.notify_paths([f"/影視/劇集/Dark/Season 2/S02E{n:02}.mkv"])["mode"] == TARGETED
    assert sync.notify_paths([str(show / "Dark.S01E01.strm")])["queued_paths"] == 21
    assert not sync.workers.join(3)
    [result] = done
    assert result.mode == TARGETED and not result.errors and not result.removed
    assert result.new_files == [str(show / "Season 2/S02E01.strm")]
    assert (show / "Season 2/S02E01.nfo").read_text() == "<nfo>"
    assert result.replaced == [str(show / "Dark.S01E01.strm")]
    assert movie.exists() and sync.task_states() == states
    assert [p["cid"] for path, p in fake.calls if path == "/files"] == ["103", "104"]
    assert [p["path"] for path, p in fake.calls if path == "/files/getid"] == ["/影視/劇集/Dark"]
    index = dict(sync.p115.db.query("SELECT file_id, path FROM p115_index"))
    assert index[1] == "電影/Old Movie (2001).strm" and index[3] == "劇集/Dark/Season 2/S02E01.strm"
    assert index[104] == "劇集/Dark/Season 2" and index[4].endswith(".nfo")


@pytest.mark.parametrize("paths,mode", [
    ([], "auto"), (["/影視/"], "auto"), (["/影視/X.mkv"], "auto"), (["/影視/劇集"], "incremental"),
    (["/影視/劇集", "/別處"], "auto"), (["/影視/../別處"], "auto"),
])
def test_incremental_batch(tmp_path, paths, mode):
    sync = make(tmp_path, Fake115())
    sync.run(FULL)
    sync.notify_delay = 0.03
    done = []
    sync.on_done = done.append
    assert sync.notify_paths(paths, mode)["mode"] == INCREMENTAL
    assert sync.notify_paths(["/影視/劇集/Dark"])["mode"] == INCREMENTAL
    assert not sync.workers.join(3)
    [result] = done
    assert result.mode == INCREMENTAL and not result.errors and not result.fell_back_to_full


def test_queued_while_syncing_and_shutdown(tmp_path, monkeypatch):
    fake = Fake115()
    sync = make(tmp_path, fake)
    entered, resume = threading.Event(), threading.Event()
    done = []
    sync.on_done = done.append
    sync.notify_delay = 0
    original = sync._run

    def busy(*args):
        entered.set()
        assert resume.wait(2)
        original(*args)

    monkeypatch.setattr(sync, "_run", busy)
    assert sync.run_in_background(FULL) and entered.wait(2)
    sync.notify_paths(["/影視/劇集"])
    resume.set()
    assert not sync.workers.join(3)
    assert [r.mode for r in done] == [FULL, TARGETED]
    sync.notify_delay = 60
    sync.notify_paths(["/影視/電影"])
    sync.stop()
    assert not sync.workers.join(0.5) and len(done) == 2


def test_breaker_preserves_batch(tmp_path):
    fake = Fake115()
    sync = make(tmp_path, fake)
    sync.notify_delay = 0
    sync.p115.breaker.trip("登入失效", login=True)
    sync.notify_paths(["/影視/電影"])
    assert sync.workers.join(0.05) and not fake.calls
    sync.p115.breaker.login_renewed()
    assert not sync.workers.join(2)
    assert sync.result.mode == TARGETED and sync.result.strm_created == 1


def _client(tmp_path):
    media = str(tmp_path / "media")
    c = make_client(tmp_path, {
        "users": [{"name": "admin", "password": "pw", "admin": True}],
        "api_keys": ["moviepilot"],
        "moviepilot": {"path_mappings": [{"from": media, "to": "/mp"}]},
        "p115": {"cookies": "UID=1", "strm": {"tasks": [{"remote": "/影視", "local": media}], "delete_stale": True}},
    })
    return c, admin_headers(c)


def test_notify_api_and_media_updated(tmp_path, monkeypatch):
    c, h = _client(tmp_path)
    st = c.app.state
    token = {"X-Emby-Token": "moviepilot"}
    url = "/p115/strm/notify"
    assert c.post(url).status_code == 401
    assert c.get("/p115/strm/status", headers=token).status_code == 403
    assert c.post(url, json={"mode": "full"}, headers=h).status_code == 400
    assert c.post(url, json={"paths": "x"}, headers=h).status_code == 400
    body = {"paths": ["/影視/劇集/Dark"], "path": "/影視/電影/A.mkv"}
    assert c.post(url, json=body, headers=token).json() == {"accepted": True, "mode": TARGETED, "queued_paths": 2}
    assert c.post(url, headers=h).json()["mode"] == INCREMENTAL
    st.strm_sync.stop()
    assert not st.strm_sync.workers.join(1)
    paths, scans = [], []
    monkeypatch.setattr(st.strm_sync, "notify_paths", paths.extend)
    monkeypatch.setattr(st.scanner, "in_background", lambda job, selection: scans.append(selection))
    touch(tmp_path / "media/電影/here.strm")
    updates = ["/mp/電影/here.strm", "/mp/電影/new.mkv", "/影視/劇集/Dark", "/mp-other/電影/x.mkv"]
    resp = c.post("/library/media/updated", headers=token, json={"Updates": [{"Path": p} for p in updates]})
    assert resp.status_code == 204 and len(scans[0]) == 4
    assert paths == [str(tmp_path / "media/電影/new.mkv"), "/影視/劇集/Dark"]
    st.p115.logout()
    assert c.post(url, headers=h).status_code == 400
    st.p115.set_cookies("UID=1")
    st.strm_sync.cfg.tasks = []
    assert c.post(url, headers=h).status_code == 400


def test_missed_api(tmp_path, monkeypatch):
    c, h = _client(tmp_path)
    st, fake = c.app.state, Fake115()
    sync = st.strm_sync
    sync.cfg.tasks = [StrmTask("/影視/電影", "/local1"), StrmTask("/影視/劇集/Dark", "/local2"),
                      StrmTask("/影視/電影/子目錄", "/local3")]
    fake.dirs.update({104: ("動畫", 100), 105: ("劇集2", 100), 106: ("其他", 101)})
    svc = make(tmp_path, fake).p115
    monkeypatch.setattr(st.p115, "dir_id", svc.dir_id)
    monkeypatch.setattr(st.p115, "list_dir", Mock(wraps=svc.list_dir))
    url = "/web/api/115/missed-sync"
    assert c.get(url).status_code == 401
    assert c.get(url, headers=h).json()["checked_at"] is None
    result = c.post(url + "/check", headers=h).json()
    assert result["checked_at"] and not result["error"]
    assert sorted(i["remote"] for i in result["items"]) == ["/影視/劇集2", "/影視/動畫"]
    calls = st.p115.list_dir.call_args_list
    assert sorted(call.args[0] for call in calls) == [100, 101, 102] and all(call.kwargs["partial"] for call in calls)
    body = {"remote": "/影視/動畫", "ignored": True}
    hidden = c.post(url + "/ignore", headers=h, json=body).json()
    assert hidden["ignored_count"] == 1 and len(hidden["items"]) == 1
    all_items = c.get(url + "?show_ignored=true", headers=h).json()["items"]
    assert [item for item in all_items if item["ignored"]] == [{**body, "parent": "/影視"}]
    assert len(c.post(url + "/ignore", headers=h, json={**body, "ignored": False}).json()["items"]) == 2
    assert len(calls) == 3
    st.p115.breaker.trip("限流")
    assert c.post(url + "/check", headers=h).status_code == 409
    sync.cfg.tasks = []
    assert c.post(url + "/check", headers=h).status_code == 400


def test_full_updates_missed_once_and_preserves_result_on_error(tmp_path, monkeypatch):
    fake = Fake115()
    sync = make(tmp_path, fake)
    fake.dirs[104] = ("動畫", 100)
    sync.cfg.tasks = [StrmTask("/影視/電影", str(tmp_path / "movies")), StrmTask("/影視/劇集", str(tmp_path / "shows"))]
    assert not sync.run(FULL).errors
    assert [p["cid"] for path, p in fake.calls if path == "/files" and p.get("cur") == "1" and p["limit"] != "1"] == ["100"]
    expected = [{"remote": "/影視/動畫", "parent": "/影視", "ignored": False}]
    assert StrmSync(sync.p115, sync.cfg).missed_status()["items"] == expected
    monkeypatch.setattr(sync.p115, "list_dir", Mock(side_effect=P115Error("讀取失敗 token=secret")))
    assert not sync.run(FULL).errors
    status = sync.missed_status()
    assert status["items"] == expected and status["error"] == "讀取失敗 token=***"


def test_held_folders_api(tmp_path):
    c, h = _client(tmp_path)
    sync = c.app.state.strm_sync
    task = sync.tasks[0]
    paths = {f"劇/Season {n:02}/E01.strm" for n in range(25)}
    paths.update(f"劇/Season 01/E{n:02}.strm" for n in range(2, 7))
    sync._set_held(task, paths, 100)
    [held] = c.get("/p115/strm/status", headers=h).json()["held"]
    assert held["folder_count"] == 25 and len(held["folders"]) == 20
    assert held["folders"][0] == {"path": "劇/Season 01", "count": 6}
    url = f"/p115/strm/held/{held['id']}/folders"
    assert c.get(url).status_code == 401
    page = c.get(url + "?q=season&offset=0&limit=2", headers=h).json()
    assert (page["total"], page["files"], len(page["items"])) == (25, 30, 2)
    assert page["items"][0]["sample"] == ["E01.strm", "E02.strm", "E03.strm"]
    assert c.get(url + "?q=e03", headers=h).json()["items"] == [
        {"path": "劇/Season 01", "count": 1, "sample": ["E03.strm"]}]
    assert c.get(url + "?offset=24", headers=h).json()["items"][0]["path"] == "劇/Season 24"
    assert c.get(url.replace(held["id"], "other"), headers=h).status_code == 404
    assert task_key(task) in sync._held
    sync.cfg.delete_stale = False
    assert c.get(url, headers=h).status_code == 404


def test_plugin_transfer_event(monkeypatch):
    register, logger = Mock(return_value=lambda fn: fn), Mock()
    for name, module in {
        "app.sdk.plugin": SimpleNamespace(_PluginBase=object),
        "app.sdk.logging": SimpleNamespace(logger=logger),
        "app.sdk.events": SimpleNamespace(Event=object, eventmanager=SimpleNamespace(register=register)),
        "app.schemas.types": SimpleNamespace(EventType=SimpleNamespace(TransferComplete="transfer.complete")),
    }.items():
        monkeypatch.setitem(sys.modules, name, module)
    path = Path(__file__).parents[1] / "moviepilot-plugin/plugins.v3/mi302organizer/__init__.py"
    spec = importlib.util.spec_from_file_location("mi302organizer", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    register.assert_called_once_with("transfer.complete")
    plugin = module.Mi302Organizer()
    assert not plugin.get_form()[1]["notify_enabled"]
    assert [api["path"] for api in plugin.get_api()] == ["/status", "/names", "/rename", "/job", "/cancel"]
    post = Mock()
    monkeypatch.setattr(httpx, "post", post)
    target = "/影視/劇集/Dark/S01E01.mkv"
    event = SimpleNamespace(event_data={"transferinfo": {"target_item": {"path": target}}})
    plugin.init_plugin({"enabled": True})
    plugin.transfer_complete(event)
    post.assert_not_called()
    plugin.init_plugin({"enabled": True, "notify_enabled": True, "notify_url": "http://nas/", "notify_api_key": "key"})
    plugin.transfer_complete(event)
    post.assert_called_once_with("http://nas/p115/strm/notify", json={"paths": [target]},
                                 headers={"X-Emby-Token": "key"}, timeout=5)
    post.side_effect = httpx.ConnectError("無法連線")
    plugin.transfer_complete(SimpleNamespace(event_data={"transferinfo": Mock(model_dump=lambda: {"file_list_new": [target]})}))
    logger.warning.assert_called_once()
