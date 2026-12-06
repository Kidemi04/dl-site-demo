"""防滥用（Layers 2/3/4）、WebAuthn 修复（Modern Web #2）与结构加固（4A）测试。"""
import asyncio
import json
import pathlib
import sys
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from webauthn.helpers import bytes_to_base64url

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import app as appmod  # noqa: E402

PW_FILE = BASE / ".auth_password"
USERS_FILE = BASE / "users.json"


@pytest.fixture(scope="module", autouse=True)
def _backup_users_and_jobs():
    u_bak = USERS_FILE.read_bytes() if USERS_FILE.exists() else None
    try:
        yield
    finally:
        if u_bak is None:
            USERS_FILE.unlink(missing_ok=True)
        else:
            USERS_FILE.write_bytes(u_bak)
            USERS_FILE.chmod(0o600)
        if USERS_FILE.exists():
            appmod.USERS = appmod._load_users()
        appmod.jobs.clear()


def _guest_client(ip: str | None = None):
    c = TestClient(appmod.app)
    headers = {"X-Real-IP": ip} if ip else {}
    r = c.post("/api/guest/verify", json={"answer": appmod.DL_GUEST_ANSWER}, headers=headers)
    assert r.status_code == 200, r.text
    return c


def _admin_client():
    c = TestClient(appmod.app)
    pw = PW_FILE.read_text().strip()
    r = c.post("/api/login", json={"password": pw})
    assert r.status_code == 200, r.text
    return c


# ------------------------------------------------------------------ Layer 2: 限流与并发
def test_parse_dual_dimension_rate_limit(monkeypatch):
    async def fake_parse(url):
        return {"title": "t", "cover": None, "duration": 10, "owner": "", "source": "bilibili",
                "url": url, "bvid": "BV1xx411c7mD", "options": []}

    monkeypatch.setattr(appmod, "_parse", fake_parse)
    monkeypatch.setattr(appmod, "_timing_log", lambda *a: None)

    now = [1_700_000_000.0]
    monkeypatch.setattr(appmod.time, "time", lambda: now[0])

    g1 = _guest_client("10.0.0.1")
    url = "https://www.bilibili.com/video/BV1xx411c7mD"
    # 同 IP + 同 guest：每分钟最多 6 次
    for _ in range(6):
        assert g1.post("/api/parse", json={"url": url}, headers={"X-Real-IP": "10.0.0.1"}).status_code == 200
    assert g1.post("/api/parse", json={"url": url}, headers={"X-Real-IP": "10.0.0.1"}).status_code == 429

    # 换新 IP 但仍用同一 guest cookie → 仍受 per-guest 6/min 限制
    assert g1.post("/api/parse", json={"url": url}, headers={"X-Real-IP": "10.0.0.2"}).status_code == 429

    # 换新 guest 但同一 IP 10.0.0.1 → 仍受 per-IP 6/min 限制
    g2 = _guest_client("10.0.0.3")
    assert g2.post("/api/parse", json={"url": url}, headers={"X-Real-IP": "10.0.0.1"}).status_code == 429

    # 推进时间超过 1 分钟，累计测试每小时 25 次上限
    appmod._rate_limiter.clear()
    g3 = _guest_client("10.0.0.9")
    for batch in range(4):
        for _ in range(6):
            assert g3.post("/api/parse", json={"url": url}, headers={"X-Real-IP": "10.0.0.9"}).status_code == 200
        now[0] += 61.0
    assert g3.post("/api/parse", json={"url": url}, headers={"X-Real-IP": "10.0.0.9"}).status_code == 200  # 第 25 次
    assert g3.post("/api/parse", json={"url": url}, headers={"X-Real-IP": "10.0.0.9"}).status_code == 429  # 第 26 次超小时上限

    # admin 不受限流影响
    admin = _admin_client()
    for _ in range(10):
        assert admin.post("/api/parse", json={"url": url}, headers={"X-Real-IP": "10.0.0.9"}).status_code == 200


def test_download_and_vrc_combined_rate_limit(monkeypatch):
    async def noop_put(_):
        return None

    monkeypatch.setattr(appmod.queue, "put", noop_put)
    monkeypatch.setattr(appmod, "MAX_QUEUE", 100)
    now = [1_700_000_000.0]
    monkeypatch.setattr(appmod.time, "time", lambda: now[0])

    g = _guest_client("10.1.0.1")
    dl_payload = {"url": "https://www.bilibili.com/video/BV1xx411c7mD", "title": "t",
                  "option": {"id": "b360", "kind": "video", "label": "360P", "height": 360}}
    created = []
    try:
        for i in range(15):
            ep = "/api/vrc" if i % 2 else "/api/download"
            r = g.post(ep, json=dl_payload, headers={"X-Real-IP": "10.1.0.1"})
            assert r.status_code == 200, (i, r.text)
            created.append(r.json()["id"])
        assert g.post("/api/download", json=dl_payload, headers={"X-Real-IP": "10.1.0.1"}).status_code == 429
        assert g.post("/api/vrc", json=dl_payload, headers={"X-Real-IP": "10.1.0.1"}).status_code == 429

        # 推进到下一个小时，测单日 50 次上限（共 4 个小时段：15+15+15+5=50）
        appmod._rate_limiter.clear()
        g_day = _guest_client("10.1.0.2")
        for _ in range(3):
            for _ in range(15):
                r = g_day.post("/api/download", json=dl_payload, headers={"X-Real-IP": "10.1.0.2"})
                assert r.status_code == 200
                created.append(r.json()["id"])
            now[0] += 3601.0
        for _ in range(5):
            r = g_day.post("/api/vrc", json=dl_payload, headers={"X-Real-IP": "10.1.0.2"})
            assert r.status_code == 200
            created.append(r.json()["id"])
        assert g_day.post("/api/download", json=dl_payload, headers={"X-Real-IP": "10.1.0.2"}).status_code == 429

        # admin 不受限
        admin = _admin_client()
        r = admin.post("/api/download", json=dl_payload, headers={"X-Real-IP": "10.1.0.2"})
        assert r.status_code == 200
        created.append(r.json()["id"])
    finally:
        for jid in created:
            appmod.jobs.pop(jid, None)


def test_parse_semaphore_limits_concurrency_and_cache_bypasses(monkeypatch, tmp_path):
    monkeypatch.setattr(appmod, "WORK_DIR", tmp_path)
    info = {"title": "cached", "duration": 10, "webpage_url": "https://www.youtube.com/watch?v=abcdefghijk",
            "formats": [{"format_id": "18", "height": 360, "width": 640, "vcodec": "avc1", "acodec": "mp4a", "ext": "mp4"}]}
    appmod.save_info("https://www.youtube.com/watch?v=abcdefghijk", info)

    async def scenario():
        active = 0
        peak = 0
        release = asyncio.Event()
        entered_3 = asyncio.Event()

        async def fake_subproc(args, timeout=180):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if active == 3:
                entered_3.set()
            await release.wait()
            active -= 1
            return 0, json.dumps(info)

        monkeypatch.setattr(appmod, "yt_run_subprocess", fake_subproc)
        # 发起 4 个未命中缓存的解析：同一时刻最多 3 个进入 subprocess
        tasks = [
            asyncio.create_task(appmod.yt_parse(f"https://www.youtube.com/watch?v=vid0000000{i}"))
            for i in range(4)
        ]
        await asyncio.wait_for(entered_3.wait(), timeout=2.0)
        assert peak == 3
        # 此时信号量已满，但命中缓存的解析应直接返回不被卡住
        cached_res = await asyncio.wait_for(
            appmod.yt_parse("https://youtu.be/abcdefghijk"), timeout=1.0
        )
        assert cached_res["cached"] is True
        release.set()
        await asyncio.gather(*tasks)
        assert peak == 3

    asyncio.run(scenario())


# ------------------------------------------------------------------ Layer 3: 解析缓存 / 熔断 / Lambda L2
def test_parse_cache_dedup_yt_ig_bili(monkeypatch, tmp_path):
    monkeypatch.setattr(appmod, "WORK_DIR", tmp_path)
    yt_calls = []
    ig_calls = []
    bili_calls = []

    async def fake_subproc(args, timeout=180):
        url = args[-1]
        if "instagram.com" in url:
            ig_calls.append(url)
            return 0, json.dumps({
                "title": "ig", "description": "desc", "channel": "ch", "duration": 12,
                "webpage_url": "https://www.instagram.com/reel/ChRtyT4jZTe/",
                "formats": [{"format_id": "1", "height": 720, "width": 720, "vcodec": "vp09", "acodec": "mp4a", "ext": "mp4"}],
            })
        yt_calls.append(url)
        return 0, json.dumps({
            "title": "yt", "duration": 20,
            "webpage_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "formats": [{"format_id": "18", "height": 360, "width": 640, "vcodec": "avc1", "acodec": "mp4a", "ext": "mp4"}],
        })

    monkeypatch.setattr(appmod, "yt_run_subprocess", fake_subproc)
    monkeypatch.setattr(appmod, "ig_fill_sizes", lambda info: None)
    monkeypatch.setattr(appmod, "bili_fetch_meta", lambda bv: (bili_calls.append(bv), {"bvid": bv, "title": "bt", "cover": None, "duration": 30, "aid": 1, "cid": 2, "owner": "up"})[1])
    monkeypatch.setattr(appmod, "bili_fetch_playurl", lambda bv, cid: {"timelength": 30000, "dash": {"video": [{"height": 720, "width": 1280, "codecs": "avc1", "bandwidth": 1000}], "audio": []}})

    # YouTube: 不同 URL 形态命中同一缓存
    r1 = asyncio.run(appmod.yt_parse("https://www.youtube.com/watch?v=dQw4w9WgXcQ"))
    r2 = asyncio.run(appmod.yt_parse("https://youtu.be/dQw4w9WgXcQ"))
    assert len(yt_calls) == 1 and r1.get("cached") is None and r2["cached"] is True

    # Instagram: 带 query 参数的 URL 命中规范路径缓存
    i1 = asyncio.run(appmod.ig_parse("https://www.instagram.com/reel/ChRtyT4jZTe/?igsh=abc"))
    i2 = asyncio.run(appmod.ig_parse("https://www.instagram.com/reels/ChRtyT4jZTe/"))
    assert len(ig_calls) == 1 and i1.get("cached") is None and i2["cached"] is True

    # Bilibili: 内存缓存命中且不会污染 options
    b1 = asyncio.run(appmod._parse("https://www.bilibili.com/video/BV1xx411c7mD"))
    b2 = asyncio.run(appmod._parse("https://m.bilibili.com/video/BV1xx411c7mD?p=1"))
    assert len(bili_calls) == 1 and b1.get("cached") is None and b2["cached"] is True
    assert b1["options"] is not b2["options"]


def test_cookies_circuit_breaker(monkeypatch, tmp_path):
    log_file = tmp_path / "auth.log"
    monkeypatch.setattr(appmod, "AUTH_LOG", log_file)
    monkeypatch.setattr(appmod, "WORK_DIR", tmp_path)
    monkeypatch.setattr(appmod, "DL_BREAKER_YT_HOURLY", 3)
    monkeypatch.setattr(appmod, "DL_BREAKER_IG_HOURLY", 2)
    monkeypatch.setattr(appmod, "_timing_log", lambda *a: None)

    async def fake_yt(url):
        return {"title": "yt", "cover": None, "duration": 10, "owner": "", "source": "youtube",
                "url": url, "options": []}

    async def fake_ig(url):
        return {"title": "ig", "cover": None, "duration": 10, "owner": "", "source": "instagram",
                "url": url, "options": []}

    async def fake_bili(url):
        return {"title": "b", "cover": None, "duration": 10, "owner": "", "source": "bilibili",
                "url": url, "bvid": "BV1xx411c7mD", "options": []}

    monkeypatch.setattr(appmod, "yt_parse", fake_yt)
    monkeypatch.setattr(appmod, "ig_parse", fake_ig)

    g = _guest_client("10.2.0.1")
    for i in range(3):
        assert g.post("/api/parse", json={"url": f"https://www.youtube.com/watch?v=vid0000000{i}"}).status_code == 200
    # 第 4 次非缓存 YT 请求应被熔断器拦下（503）
    r_trip = g.post("/api/parse", json={"url": "https://www.youtube.com/watch?v=vid00000009"})
    assert r_trip.status_code == 503
    assert "COOKIES-BREAKER platform=youtube" in log_file.read_text(encoding="utf-8")
    # 下载未缓存 YT 链接同样 503
    assert g.post("/api/download", json={"url": "https://www.youtube.com/watch?v=vid00000009",
                                         "option": {"id": "v360"}}).status_code == 503

    # 已缓存的 YT 解析即使熔断也放行
    appmod.save_info("https://www.youtube.com/watch?v=cached12345", {
        "title": "c", "duration": 5, "webpage_url": "https://www.youtube.com/watch?v=cached12345", "formats": []
    })
    assert g.post("/api/parse", json={"url": "https://www.youtube.com/watch?v=cached12345"}).status_code == 200

    # IG 独立熔断器不影响、且自身达阈值后也熔断（换新 guest/IP 避免触发 6/min 解析限流）
    g_ig = _guest_client("10.2.0.2")
    for i in range(2):
        assert g_ig.post("/api/parse", json={"url": f"https://www.instagram.com/reel/Code{i}ab/"},
                         headers={"X-Real-IP": "10.2.0.2"}).status_code == 200
    assert g_ig.post("/api/parse", json={"url": "https://www.instagram.com/reel/Code9ab/"},
                     headers={"X-Real-IP": "10.2.0.2"}).status_code == 503

    # admin 不受熔断器影响
    admin = _admin_client()
    assert admin.post("/api/parse", json={"url": "https://www.youtube.com/watch?v=vid00000009"}).status_code == 200


def test_guest_max_duration_parse_and_server_side_enforcement(monkeypatch, tmp_path):
    monkeypatch.setattr(appmod, "DL_GUEST_MAX_DURATION_S", 1500)
    monkeypatch.setattr(appmod, "_timing_log", lambda *a: None)

    async def fake_parse(url):
        return {"title": "long", "cover": None, "duration": 1501, "owner": "",
                "source": "youtube", "url": url, "options": []}

    monkeypatch.setattr(appmod, "_parse", fake_parse)
    g = _guest_client("10.3.0.1")
    assert g.post("/api/parse", json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}).status_code == 422

    admin = _admin_client()
    assert admin.post("/api/parse", json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}).status_code == 200

    # 绕过 /api/parse 直接请求 _enqueue_job 或在转码探测时才发现超时长
    with pytest.raises(HTTPException) as err:
        appmod._enqueue_job("https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                            {"option": {"id": "v360"}, "duration": 1501}, "guest:aaaaaaaaaaaa")
    assert err.value.status_code == 422

    src = tmp_path / "long_h264.mp4"
    src.write_bytes(b"data")
    monkeypatch.setattr(appmod, "probe_video",
                        lambda p: {"codec": "h264", "width": 1280, "height": 720, "fps": 30.0, "duration": 1501.0})
    with pytest.raises(RuntimeError, match="25"):
        appmod.maybe_transcode_h264(src, {"id": "j1", "owner": "guest:aaaaaaaaaaaa"})
    # admin 同文件放行
    appmod.maybe_transcode_h264(src, {"id": "j2", "owner": "kelvin"})

    # Bilibili 服务端在下载前拦截超长视频
    monkeypatch.setattr(appmod, "bili_fetch_meta", lambda bv: {"title": "t", "cid": 1, "duration": 1501})
    monkeypatch.setattr(appmod, "bili_fetch_playurl", lambda bv, cid: {"timelength": 1501_000, "dash": {"video": [{"height": 720, "codecs": "avc1"}], "audio": []}})
    monkeypatch.setattr(appmod, "bili_pick_streams", lambda d, h, a: ({"baseUrl": "u"}, None))
    with pytest.raises(RuntimeError, match="25"):
        appmod.bili_run_job({"id": "jb", "bvid": "BV1xx411c7mD", "opt": {"id": "b720", "height": 720}, "owner": "guest:aaaaaaaaaaaa"})


def test_yt_run_job_guest_match_filter(monkeypatch, tmp_path):
    dl = tmp_path / "dl"
    work = tmp_path / "work"
    dl.mkdir()
    work.mkdir()
    monkeypatch.setattr(appmod, "DL_DIR", dl)
    monkeypatch.setattr(appmod, "WORK_DIR", work)
    monkeypatch.setattr(appmod, "DL_GUEST_MAX_DURATION_S", 1500)
    monkeypatch.setattr(appmod, "maybe_transcode_h264", lambda *a: None)

    captured_guest = []

    async def fake_dl_guest(args, progress, timeout=600):
        captured_guest.append(list(args))
        return 0, ["[download] long does not pass filter (!is_live & duration<=?1500), skipping .."]

    monkeypatch.setattr(appmod, "_ytdlp_download", fake_dl_guest)
    guest_job = {
        "id": "jgmatch1",
        "url": "https://www.youtube.com/watch?v=abcdefghijk",
        "platform": "youtube",
        "opt": {"id": "v360", "kind": "video", "height": 360},
        "owner": "guest:aaaaaaaaaaaa",
    }
    with pytest.raises(appmod.JobError, match="25 minutes") as err:
        asyncio.run(appmod.yt_run_job(guest_job))
    assert err.value.code == "guest_live_or_duration"
    assert err.value.params == {"minutes": 25}
    assert len(captured_guest) == 1
    idx = captured_guest[0].index("--match-filter")
    assert captured_guest[0][idx + 1] == "!is_live & duration<=?1500"

    captured_admin = []

    async def fake_dl_admin(args, progress, timeout=600):
        captured_admin.append(list(args))
        out = dl / "Video [abcdefghijk] [v360].mp4"
        out.write_bytes(b"video")
        path_file = pathlib.Path(args[args.index("--print-to-file") + 2])
        path_file.write_text(str(out), encoding="utf-8")
        return 0, []

    monkeypatch.setattr(appmod, "_ytdlp_download", fake_dl_admin)
    admin_job = {
        "id": "jamatch1",
        "url": "https://www.youtube.com/watch?v=abcdefghijk",
        "platform": "youtube",
        "opt": {"id": "v360", "kind": "video", "height": 360},
        "owner": "kelvin",
    }
    res = asyncio.run(appmod.yt_run_job(admin_job))
    assert res.name == "Video [abcdefghijk] [v360].mp4"
    assert len(captured_admin) == 1
    assert "--match-filter" not in captured_admin[0]


def test_guest_daily_lambda_cap_and_utc_rollover(monkeypatch, tmp_path):
    monkeypatch.setattr(appmod, "DL_GUEST_LAMBDA_DAILY", 2)
    monkeypatch.setattr(appmod, "TRANSCODE_MODE", "lambda")
    monkeypatch.setattr(appmod, "TRANSCODE_URL", "https://example.lambda-url")
    sec = tmp_path / ".transcode_secret"
    sec.write_text("s")
    monkeypatch.setattr(appmod, "TRANSCODE_SECRET_FILE", sec)
    monkeypatch.setattr(appmod, "_timing_log", lambda *a: None)
    monkeypatch.setattr(appmod, "probe_video",
                        lambda p: {"codec": "vp9", "width": 1280, "height": 720, "fps": 30.0, "duration": 10.0})

    calls = []

    def fake_lambda(path, tmp, duration, job, **kw):
        calls.append(("lambda", job["owner"]))
        tmp.write_bytes(b"h264-l")
        return True

    def fake_local(path, tmp, duration, job, *a):
        calls.append(("local", job["owner"]))
        tmp.write_bytes(b"h264-c")
        return True

    monkeypatch.setattr(appmod, "_transcode_lambda", fake_lambda)
    monkeypatch.setattr(appmod, "_transcode_local", fake_local)

    orig_gmtime = time.gmtime
    day = [orig_gmtime(1_700_000_000)]
    monkeypatch.setattr(appmod.time, "gmtime", lambda *a: day[0])

    for i in range(2):
        f = tmp_path / f"g{i}.mp4"
        f.write_bytes(b"vp9")
        job = {"id": f"jg{i}", "owner": "guest:111111111111", "stages": [], "timings": {}}
        appmod.maybe_transcode_h264(f, job)

    # 第 3 次 guest 命中日限额 → 跳过 Lambda，直接退回本地并标记 guest-cap→local
    f3 = tmp_path / "g3.mp4"
    f3.write_bytes(b"vp9")
    j3 = {"id": "jg3", "owner": "guest:222222222222", "stages": [], "timings": {}}
    appmod.maybe_transcode_h264(f3, j3)
    assert j3["transcode"] == "guest-cap→local"

    # admin 永不受限
    fa = tmp_path / "admin.mp4"
    fa.write_bytes(b"vp9")
    ja = {"id": "ja", "owner": "kelvin", "stages": [], "timings": {}}
    appmod.maybe_transcode_h264(fa, ja)

    # UTC 跨天重置配额
    day[0] = orig_gmtime(1_700_000_000 + 86400)
    f4 = tmp_path / "g4.mp4"
    f4.write_bytes(b"vp9")
    j4 = {"id": "jg4", "owner": "guest:222222222222", "stages": [], "timings": {}}
    appmod.maybe_transcode_h264(f4, j4)

    assert calls == [
        ("lambda", "guest:111111111111"),
        ("lambda", "guest:111111111111"),
        ("local", "guest:222222222222"),
        ("lambda", "kelvin"),
        ("lambda", "guest:222222222222"),
    ]


# ------------------------------------------------------------------ Layer 4: 磁盘守卫 / 超时清理
def test_disk_guard_returns_507(monkeypatch):
    monkeypatch.setattr(appmod.shutil, "disk_usage", lambda p: SimpleNamespace(total=10**11, used=10**11 - 1024, free=1024))
    g = _guest_client("10.4.0.1")
    r1 = g.post("/api/download", json={"url": "https://www.bilibili.com/video/BV1xx411c7mD", "option": {"id": "b360"}})
    r2 = g.post("/api/vrc", json={"url": "https://www.bilibili.com/video/BV1xx411c7mD", "option": {"id": "b360", "kind": "video"}})
    assert r1.status_code == 507 and r2.status_code == 507


def test_subprocess_timeouts_kill_and_wait(monkeypatch):
    events = []

    class FakeProc:
        def __init__(self):
            self.returncode = None

            class _InfiniteStdout:
                def __aiter__(self):
                    return self

                async def __anext__(self):
                    await asyncio.sleep(10)
                    return b""

            self.stdout = _InfiniteStdout()

        async def communicate(self):
            await asyncio.sleep(10)
            return b"", b""

        def kill(self):
            events.append("kill")
            self.returncode = -9

        async def wait(self):
            events.append("wait")
            return -9

    async def fake_exec(*args, **kwargs):
        return FakeProc()

    monkeypatch.setattr(appmod.asyncio, "create_subprocess_exec", fake_exec)

    with pytest.raises(appmod.JobError, match="timed out") as err1:
        asyncio.run(appmod.yt_run_subprocess(["yt-dlp"], timeout=0.02))
    assert err1.value.code == "download_timeout"
    assert events == ["kill", "wait"]

    events.clear()
    job = {"stages": [], "progress": 0.0}
    with pytest.raises(appmod.JobError, match="timed out") as err2:
        asyncio.run(appmod._ytdlp_download(["yt-dlp"], appmod.YtProgress(job, False), timeout=0.02))
    assert err2.value.code == "download_timeout"
    assert events == ["kill", "wait"]


# ------------------------------------------------------------------ Modern Web #2: WebAuthn
def test_webauthn_concurrent_challenges_unknown_404_and_uv(monkeypatch):
    admin = _admin_client()
    r1 = admin.post("/api/webauthn/login/begin").json()
    r2 = admin.post("/api/webauthn/login/begin").json()
    assert r1["challenge"] != r2["challenge"]
    assert r1["userVerification"] == "preferred"
    assert len(appmod._wa_challenges) == 2

    # 先完成第一个 challenge（不被第二个覆盖）→ 未知凭据应返回 404（供前端调用 signalUnknownCredential）
    cd1 = bytes_to_base64url(json.dumps({"challenge": r1["challenge"]}).encode())
    res1 = admin.post("/api/webauthn/login/complete", json={"rawId": "unknown-cred-1", "response": {"clientDataJSON": cd1}})
    assert res1.status_code == 404
    # 同一 challenge 不能重放
    res1_replay = admin.post("/api/webauthn/login/complete", json={"rawId": "unknown-cred-1", "response": {"clientDataJSON": cd1}})
    assert res1_replay.status_code == 400
    # 第二个 challenge 仍然有效
    cd2 = bytes_to_base64url(json.dumps({"challenge": r2["challenge"]}).encode())
    res2 = admin.post("/api/webauthn/login/complete", json={"rawId": "unknown-cred-2", "response": {"clientDataJSON": cd2}})
    assert res2.status_code == 404

    # 验证 registration & authentication 均使用 require_user_verification=False
    seen_uv = []

    def fake_verify_reg(**kw):
        seen_uv.append(("reg", kw["require_user_verification"]))
        return SimpleNamespace(credential_id=b"cid1", credential_public_key=b"pk1", sign_count=0)

    def fake_verify_auth(**kw):
        seen_uv.append(("auth", kw["require_user_verification"]))
        return SimpleNamespace(new_sign_count=1)

    monkeypatch.setattr(appmod, "verify_registration_response", fake_verify_reg)
    monkeypatch.setattr(appmod, "verify_authentication_response", fake_verify_auth)

    reg_opts = admin.post("/api/webauthn/register/begin").json()
    reg_cd = bytes_to_base64url(json.dumps({"challenge": reg_opts["challenge"]}).encode())
    assert admin.post("/api/webauthn/register/complete", json={"response": {"clientDataJSON": reg_cd}}).status_code == 200

    auth_opts = admin.post("/api/webauthn/login/begin").json()
    auth_cd = bytes_to_base64url(json.dumps({"challenge": auth_opts["challenge"]}).encode())
    assert admin.post("/api/webauthn/login/complete", json={
        "rawId": bytes_to_base64url(b"cid1"),
        "response": {"clientDataJSON": auth_cd},
    }).status_code == 200
    assert seen_uv == [("reg", False), ("auth", False)]

    # 挑战队列容量上限 64
    for i in range(80):
        appmod._store_wa_challenge(f"ch-{i}".encode(), "auth", None)
    assert len(appmod._wa_challenges) == 64


# ------------------------------------------------------------------ 4A: 原子写 / 目标并发锁 / jobs 截断
def test_atomic_write_json_leaves_no_tmp(tmp_path):
    target = tmp_path / "state.json"
    appmod._atomic_write_json(target, {"ok": True, "n": 42}, mode=0o600)
    assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True, "n": 42}
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


def test_per_target_file_concurrency_lock(monkeypatch, tmp_path):
    dl = tmp_path / "downloads"
    work = tmp_path / "work"
    dl.mkdir()
    work.mkdir()
    monkeypatch.setattr(appmod, "DL_DIR", dl)
    monkeypatch.setattr(appmod, "WORK_DIR", work)
    monkeypatch.setattr(appmod, "maybe_transcode_h264", lambda *a: None)

    dl_calls = []

    async def fake_dl(args, progress, timeout=600):
        dl_calls.append(args[-1])
        await asyncio.sleep(0.05)
        out = dl / "Video [dQw4w9WgXcQ] [v360].mp4"
        out.write_bytes(b"video")
        path_file = pathlib.Path(args[args.index("--print-to-file") + 2])
        path_file.write_text(str(out), encoding="utf-8")
        return 0, []

    monkeypatch.setattr(appmod, "_ytdlp_download", fake_dl)

    async def scenario():
        j1 = {"id": "11111111", "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "platform": "youtube",
              "opt": {"id": "v360", "kind": "video", "height": 360}, "owner": "guest:aaaaaaaaaaaa"}
        j2 = {"id": "22222222", "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "platform": "youtube",
              "opt": {"id": "v360", "kind": "video", "height": 360}, "owner": "guest:bbbbbbbbbbbb"}
        p1, p2 = await asyncio.gather(appmod.yt_run_job(j1), appmod.yt_run_job(j2))
        assert p1 == p2 and len(dl_calls) == 1

    asyncio.run(scenario())


def test_prune_jobs_bounded_retention(monkeypatch):
    monkeypatch.setattr(appmod, "jobs", {})
    now = 1_700_000_000.0
    # 进行中任务永不被清理
    appmod.jobs["active1"] = {"id": "active1", "status": "downloading", "created": 1.0}
    # 超过 2 小时（7200s）的已完成任务被清理
    appmod.jobs["old_done"] = {"id": "old_done", "status": "done", "created": now - 9000, "finished": now - 7201}
    appmod.jobs["old_err"] = {"id": "old_err", "status": "error", "created": now - 9000, "finished": now - 7201}
    # 210 个最近完成任务 → 最多保留 200 个最新的
    for i in range(210):
        appmod.jobs[f"f{i:03d}"] = {"id": f"f{i:03d}", "status": "done", "created": now - 1000 + i, "finished": now - 1000 + i}

    appmod.prune_jobs(now=now)
    assert "active1" in appmod.jobs
    assert "old_done" not in appmod.jobs and "old_err" not in appmod.jobs
    assert len([j for j in appmod.jobs.values() if j["status"] in ("done", "error")]) == 200
    assert "f000" not in appmod.jobs and "f209" in appmod.jobs


def test_b1_error_code_and_job_error_serialization(monkeypatch):
    monkeypatch.setattr(appmod, "DL_GUEST_MAX_DURATION_S", 1500)
    monkeypatch.setattr(appmod, "_timing_log", lambda *a: None)

    async def fake_parse(url):
        return {"title": "long", "cover": None, "duration": 1501, "owner": "",
                "source": "bilibili", "url": url, "options": []}

    monkeypatch.setattr(appmod, "_parse", fake_parse)
    g = _guest_client("10.5.0.1")

    r_dur = g.post("/api/parse", json={"url": "https://www.bilibili.com/video/BV1xx411c7mD"},
                   headers={"X-Real-IP": "10.5.0.1"})
    assert r_dur.status_code == 422
    assert r_dur.json() == {
        "detail": "Guest videos cannot exceed 25 minutes",
        "code": "guest_duration_limit",
        "params": {"minutes": 25},
    }

    # 触发每分钟 6 次 parse 限流 → 返回英文 detail + code
    for _ in range(5):
        g.post("/api/parse", json={"url": "https://www.bilibili.com/video/BV1xx411c7mD"},
               headers={"X-Real-IP": "10.5.0.1"})
    r_lim = g.post("/api/parse", json={"url": "https://www.bilibili.com/video/BV1xx411c7mD"},
                   headers={"X-Real-IP": "10.5.0.1"})
    assert r_lim.status_code == 429
    assert r_lim.json() == {
        "detail": "Too many parse requests — please try again later",
        "code": "parse_rate_limit",
    }

    # fail_job + /api/jobs 透传 error_code 与 error_params
    jid = "jb1err01"
    appmod.jobs[jid] = {
        "id": jid, "url": "https://www.youtube.com/watch?v=abcdefghijk", "platform": "youtube",
        "title": "t", "opt": {"id": "v360"}, "status": "downloading", "progress": 0.0,
        "stage": "download", "stages": ["prepare", "download"], "stage_progress": None,
        "bytes_done": None, "bytes_total": None, "speed_bps": None, "eta_s": None,
        "filename": None, "size": None, "size_h": None, "error": None,
        "error_code": None, "error_params": None, "created": time.time(),
        "started": time.time(), "stage_started": time.time(), "finished": None,
        "timings": {}, "info_cache": None, "transcode": None, "owner": "guest:111111111111",
    }
    try:
        err = appmod.JobError("guest_live_or_duration", "Guests cannot download livestreams or videos longer than 25 minutes", {"minutes": 25})
        appmod.fail_job(appmod.jobs[jid], str(err), code=err.code, params=err.params)
        r_jobs = _guest_client("10.5.0.2")
        # 该 job 属于 guest:111111111111，用 admin 查看 /api/jobs
        admin = _admin_client()
        recent = admin.get("/api/jobs").json()["recent"]
        hit = next(j for j in recent if j["id"] == jid)
        assert hit["error_code"] == "guest_live_or_duration"
        assert hit["error_params"] == {"minutes": 25}
        assert "25 minutes" in hit["error"]
    finally:
        appmod.jobs.pop(jid, None)
