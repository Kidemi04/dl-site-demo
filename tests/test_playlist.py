"""播放列表：受限发现、单视频语义、用户隔离和批量排队。无需外网。"""
import asyncio
import json
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import app as mod


URL = "https://www.youtube.com/watch?v=abcdefghijk&list=PLtest"
IDS = ["abcdefghijk", "lmnopqrstuv"]


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(mod, "jobs", {})
    monkeypatch.setattr(mod, "queue", mod.FairQueue())
    monkeypatch.setattr(mod, "_playlists", {})


def request(name="alice", role="admin"):
    return SimpleNamespace(state=SimpleNamespace(username=name, user={"role": role}), headers={}, client=None)


def snapshot():
    return {"owner": "alice", "created": time.time(), "title": "list", "entries": [
        {"url": f"https://www.youtube.com/watch?v={vid}", "title": vid} for vid in IDS],
        "options": [{"id": "v720", "kind": "video", "height": 720, "format_id": "137", "size": 42},
                    {"id": "a", "kind": "audio"}]}


def run(awaitable):
    return asyncio.run(awaitable)


def test_discover_is_bounded_safe_and_deduplicates(monkeypatch):
    async def subprocess(args, timeout):
        assert "--yes-playlist" in args and "--flat-playlist" in args
        assert args[args.index("--playlist-end") + 1] == str(mod.MAX_PLAYLIST + 1)
        assert all(arg in args for arg in mod.YTDLP_SAFE)
        return 0, json.dumps({"title": "list", "entries": [
            {"id": IDS[0], "url": "http://127.0.0.1/private"}, {"id": IDS[0]},
            {"id": IDS[1]}, {"id": "bad"}, None, {"id": "private1234", "availability": "private"}]})
    monkeypatch.setattr(mod, "yt_run_subprocess", subprocess)
    out = run(mod.yt_playlist(URL))
    assert len(out["entries"]) == 2 and out["skipped"] == 4
    assert out["entries"][0]["url"] == "https://www.youtube.com/watch?v=abcdefghijk"


@pytest.mark.parametrize("output", [
    {"entries": [{"id": IDS[0]}] * (mod.MAX_PLAYLIST + 1)}, {"playlist_count": 500, "entries": [{"id": IDS[0]}]},
    {"entries": []},
])
def test_reject_oversized_or_empty(monkeypatch, output):
    async def subprocess(*args, **kwargs):
        return 0, json.dumps(output)
    monkeypatch.setattr(mod, "yt_run_subprocess", subprocess)
    with pytest.raises(HTTPException):
        run(mod.yt_playlist(URL))


@pytest.mark.parametrize("count,first_only", [(101, False), (25, False), (1, True)])
def test_mix_is_bounded_snapshot_not_oversized_playlist(monkeypatch, count, first_only):
    async def subprocess(args, **kwargs):
        assert args[args.index("--playlist-end") + 1] == ("1" if first_only else str(mod.MAX_PLAYLIST))
        return 0, json.dumps({"title": "Mix", "playlist_count": 10000,
                              "entries": [{"id": f"{i % 45:011d}"} for i in range(count)]})
    monkeypatch.setattr(mod, "yt_run_subprocess", subprocess)
    out = run(mod.yt_playlist("https://www.youtube.com/watch?v=rpGIXmaQ2Ak&list=RDrpGIXmaQ2Ak&start_radio=1", first_only))
    assert out["is_mix"] is True
    assert len(out["entries"]) == len({i % 45 for i in range(min(count, mod.MAX_PLAYLIST))})
    assert out["skipped"] == min(count, mod.MAX_PLAYLIST) - len(out["entries"])


def test_plain_playlist_is_not_a_mix(monkeypatch):
    async def subprocess(*args, **kwargs):
        return 0, json.dumps({"entries": [{"id": IDS[0]}]})
    monkeypatch.setattr(mod, "yt_run_subprocess", subprocess)
    assert run(mod.yt_playlist(URL))["is_mix"] is False


@pytest.mark.parametrize("url", ["https://example.org/?list=a", "https://instagram.com/p/a?list=a", "https://youtube.com/watch?v=abcdefghijk"])
def test_reject_non_youtube_playlist(url):
    with pytest.raises(HTTPException):
        run(mod.yt_playlist(url))


def test_single_watch_url_does_not_expand(monkeypatch):
    async def subprocess(args, **kwargs):
        assert "--no-playlist" in args and args[-1] == "https://www.youtube.com/watch?v=abcdefghijk"
        return 0, json.dumps({"webpage_url": args[-1]})
    monkeypatch.setattr(mod, "yt_run_subprocess", subprocess)
    monkeypatch.setattr(mod, "save_info", lambda *args: None)
    run(mod.yt_parse(URL))


def test_pure_playlist_single_resolves_first(monkeypatch):
    async def playlist(url, first_only=False):
        assert first_only
        return {"entries": [{"url": "https://www.youtube.com/watch?v=abcdefghijk"}]}
    monkeypatch.setattr(mod, "yt_playlist", playlist)
    async def subprocess(args, **kwargs):
        assert args[-1] == "https://www.youtube.com/watch?v=abcdefghijk"
        return 0, json.dumps({"webpage_url": args[-1]})
    monkeypatch.setattr(mod, "yt_run_subprocess", subprocess)
    monkeypatch.setattr(mod, "save_info", lambda *args: None)
    run(mod.yt_parse("https://www.youtube.com/playlist?list=PLtest"))


def test_batch_jobs_are_owned_independent_and_single_use():
    mod._playlists["token"] = snapshot()
    out = run(mod.api_playlist_download({"token": "token", "option_id": "v720"}, request()))
    assert len(out["ids"]) == 2 and mod.queue.qsize() == 2
    assert all(j["owner"] == "alice" and j["playlist_id"] == "token" for j in mod.jobs.values())
    assert all("format_id" not in j["opt"] and "list=" not in j["url"] for j in mod.jobs.values())
    with pytest.raises(HTTPException):
        run(mod.api_playlist_download({"token": "token", "option_id": "v720"}, request()))


@pytest.mark.parametrize("change,payload,user", [
    ({"owner": "bob"}, {"option_id": "v720"}, "alice"),
    ({"created": 0}, {"option_id": "v720"}, "alice"),
    ({}, {"option_id": "v2160"}, "alice"),
    ({}, {"option_id": "a", "vrc": True}, "alice"),
])
def test_invalid_batch_never_partially_queues(change, payload, user):
    mod._playlists["token"] = {**snapshot(), **change}
    with pytest.raises(HTTPException):
        run(mod.api_playlist_download({"token": "token", **payload}, request(user)))
    assert not mod.jobs and mod.queue.empty()


def test_playlist_counts_as_one_slot_and_respects_full_queue():
    snap = snapshot()
    snap["entries"] *= 5
    mod._playlists["token"] = snap
    run(mod.api_playlist_download({"token": "token", "option_id": "v720", "vrc": True}, request()))
    assert len(mod.jobs) == 10 and all(j["vrc"] for j in mod.jobs.values())
    for _ in range(mod.MAX_QUEUE - 1):
        mod._enqueue_job(URL, {"option": {"id": "a"}}, "alice")
    before = len(mod.jobs)
    mod._playlists["next"] = snapshot()
    with pytest.raises(HTTPException) as err:
        run(mod.api_playlist_download({"token": "next", "option_id": "a"}, request()))
    assert err.value.status_code == 429 and len(mod.jobs) == before and "next" in mod._playlists


def test_parse_returns_owner_scoped_snapshot_and_no_misleading_estimates(monkeypatch):
    async def playlist(url):
        return {"title": "list", "entries": snapshot()["entries"], "skipped": 1}
    async def parse(url):
        assert url == snapshot()["entries"][0]["url"]
        return {"url": url, "options": [{"id": "v720", "kind": "video", "height": 720,
                "size": 100, "est_s": 30, "transcode": True}]}
    monkeypatch.setattr(mod, "yt_playlist", playlist)
    monkeypatch.setattr(mod, "_parse", parse)
    monkeypatch.setattr(mod, "_timing_log", lambda *args: None)
    out = run(mod.api_parse({"url": URL, "playlist": True}, request()))
    token = out["playlist"]["token"]
    assert out["playlist"]["count"] == 2 and out["playlist"]["skipped"] == 1
    assert mod._playlists[token]["owner"] == "alice"
    assert all(k not in out["options"][0] for k in ("size", "transcode", "est_s"))


@pytest.mark.parametrize("retry", [False, True])
def test_playlist_video_download_uses_quality_ceiling(monkeypatch, tmp_path, retry):
    downloads, work = tmp_path / "downloads", tmp_path / "work"
    downloads.mkdir()
    work.mkdir()
    monkeypatch.setattr(mod, "DL_DIR", downloads)
    monkeypatch.setattr(mod, "WORK_DIR", work)
    monkeypatch.setattr(mod, "maybe_transcode_h264", lambda *args: None)
    async def download(args, progress):
        fmt = args[args.index("-f") + 1]
        assert "bv*[height<=720]" in fmt and "--no-playlist" in args
        assert "137+" not in fmt
        dest = downloads / "video.mp4"
        dest.write_bytes(b"test")
        (work / "job.path").write_text(str(dest), encoding="utf-8")
        return 0, []
    monkeypatch.setattr(mod, "_ytdlp_download", download)
    job = {"id": "job", "url": "https://www.youtube.com/watch?v=abcdefghijk", "playlist_id": None if retry else "list",
           "opt": {"id": "v720", "kind": "video", "height": 720, "quality_ceiling": retry}, "progress": 0, "stage": "queued"}
    assert run(mod.yt_run_job(job)).name == "video.mp4"


def test_user_playlist_limit():
    for i in range(mod.MAX_USER_PLAYLISTS):
        mod._playlists[f"t{i}"] = snapshot()
        run(mod.api_playlist_download({"token": f"t{i}", "option_id": "v720"}, request()))
    before = len(mod.jobs)
    mod._playlists["over"] = snapshot()
    with pytest.raises(HTTPException) as err:
        run(mod.api_playlist_download({"token": "over", "option_id": "v720"}, request()))
    assert err.value.status_code == 429 and len(mod.jobs) == before and "over" in mod._playlists
    # 别人不受影响；前面的列表下完就能再排
    mod._playlists["bob"] = {**snapshot(), "owner": "bob"}
    run(mod.api_playlist_download({"token": "bob", "option_id": "v720"}, request("bob")))
    for j in mod.jobs.values():
        if j["playlist_id"] == "t0":
            j["status"] = "done"
    run(mod.api_playlist_download({"token": "over", "option_id": "v720"}, request()))


def _job(jid, owner, playlist_id=None):
    mod.jobs[jid] = {"id": jid, "owner": owner, "playlist_id": playlist_id, "status": "queued"}
    mod.queue.put_nowait(jid)


def test_fair_queue_takes_turns_between_users(monkeypatch):
    monkeypatch.setattr(mod, "PLAYLIST_GAP", (0, 0))
    for i in range(3):
        _job(f"a{i}", "alice", "list")
    _job("b0", "bob")
    _job("b1", "bob")
    async def drain():
        return [await mod.queue.get() for _ in range(5)]
    assert run(drain()) == ["a0", "b0", "a1", "b1", "a2"]
    assert mod.queue.empty()


def test_fair_queue_spaces_same_playlist(monkeypatch):
    monkeypatch.setattr(mod, "PLAYLIST_GAP", (0.2, 0.2))
    _job("a0", "alice", "list")
    _job("a1", "alice", "list")
    async def scenario():
        assert await mod.queue.get() == "a0"
        t0 = time.monotonic()
        getter = asyncio.create_task(mod.queue.get())
        await asyncio.sleep(0.05)
        _job("b0", "bob")                            # 间隔期内别人的任务不用等
        assert await asyncio.wait_for(getter, 0.1) == "b0"
        assert await mod.queue.get() == "a1"
        return time.monotonic() - t0
    assert run(scenario()) >= 0.15


def _zip_setup(monkeypatch, tmp_path, statuses=("done", "done", "error")):
    monkeypatch.setattr(mod, "DL_DIR", tmp_path)
    owners = {}
    for i, status in enumerate(statuses):
        name = f"v{i} [vid{i:08d}] [v720].mp4"
        if status == "done":
            (tmp_path / name).write_bytes(bytes([i]) * (1000 + i))
            owners[name] = "alice"
        mod.jobs[f"j{i}"] = {"id": f"j{i}", "owner": "alice", "playlist_id": "pl", "playlist_title": "My/列表",
                             "status": status, "filename": name if status == "done" else None, "created": i}
    monkeypatch.setattr(mod, "_owners", lambda: owners)
    monkeypatch.setattr(mod, "_timing_log", lambda *a: None)
    monkeypatch.setattr(mod, "_client_ip", lambda r: "1.2.3.4")


def _body(resp):
    async def collect():
        return b"".join([c if isinstance(c, bytes) else c.encode() async for c in resp.body_iterator])
    return run(collect())


def test_playlist_zip_streams_done_files(monkeypatch, tmp_path):
    import io, zipfile
    _zip_setup(monkeypatch, tmp_path)
    resp = run(mod.api_playlist_zip("pl", request()))
    assert "filename*=UTF-8''My_%E5%88%97%E8%A1%A8.zip" in resp.headers["content-disposition"]
    zf = zipfile.ZipFile(io.BytesIO(_body(resp)))
    assert zf.testzip() is None
    assert sorted(zf.namelist()) == ["v0 [vid00000000] [v720].mp4", "v1 [vid00000001] [v720].mp4"]
    assert zf.read("v1 [vid00000001] [v720].mp4") == b"\x01" * 1001


def test_playlist_zip_owner_and_state_checks(monkeypatch, tmp_path):
    _zip_setup(monkeypatch, tmp_path)
    with pytest.raises(HTTPException) as err:
        run(mod.api_playlist_zip("pl", request("bob", role="guest")))
    assert err.value.status_code == 404
    assert run(mod.api_playlist_zip("pl", request("bob", role="admin"))).status_code == 200
    mod.jobs["j2"]["status"] = "queued"
    with pytest.raises(HTTPException) as err:
        run(mod.api_playlist_zip("pl", request()))
    assert err.value.status_code == 409


def test_playlist_zip_skips_files_not_owned_or_cleaned(monkeypatch, tmp_path):
    _zip_setup(monkeypatch, tmp_path, statuses=("done",))
    (tmp_path / mod.jobs["j0"]["filename"]).unlink()
    with pytest.raises(HTTPException) as err:
        run(mod.api_playlist_zip("pl", request()))
    assert err.value.status_code == 404


def test_jobs_api_summarises_whole_playlist(monkeypatch, tmp_path):
    _zip_setup(monkeypatch, tmp_path, statuses=("done",) * 35 + ("error",))
    for j in mod.jobs.values():
        j.setdefault("filename", None)
    out = run(mod.api_jobs(request()))
    assert out["playlists"] == [{"id": "pl", "title": "My/列表", "total": 36, "done": 35, "error": 1, "created": 0}]
    assert run(mod.api_jobs(request("bob", role="guest")))["playlists"] == []


def test_guest_banned_from_playlists():
    mod._playlists["token"] = snapshot()
    with pytest.raises(HTTPException) as err1:
        run(mod.api_parse({"url": URL, "playlist": True}, request("guest:111111111111", role="guest")))
    assert err1.value.status_code == 403
    with pytest.raises(HTTPException) as err2:
        run(mod.api_playlist_download({"token": "token", "option_id": "v720"}, request("guest:111111111111", role="guest")))
    assert err2.value.status_code == 403


def test_retry_rejoins_own_playlist_only():
    mod._playlists["token"] = snapshot()
    run(mod.api_playlist_download({"token": "token", "option_id": "v720"}, request()))
    assert mod._retry_group({"playlist_id": "token"}, "alice") == {"playlist_id": "token", "playlist_title": "list"}
    assert mod._retry_group({"playlist_id": "token"}, "bob") == {}
    assert mod._retry_group({"playlist_id": "forged"}, "alice") == {}
