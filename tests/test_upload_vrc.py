"""管理员本地上传转 VRC、字幕探测/烧录与 72 小时 TTL 清理测试。"""
import json
import pathlib
import shutil
import subprocess
import sys
import time

import pytest
from fastapi.testclient import TestClient

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import app as appmod  # noqa: E402
import subtitles as submod  # noqa: E402

AUTH_FILE = BASE / "auth.json"
PW_FILE = BASE / ".auth_password"
USERS_FILE = BASE / "users.json"
OWNERS_FILE = BASE / ".owners.json"
PW_KEY_FILE = BASE / ".pw_key"


@pytest.fixture(scope="module", autouse=True)
def _backup_state():
    paths = [AUTH_FILE, PW_FILE, USERS_FILE, OWNERS_FILE, PW_KEY_FILE]
    backups = {p: (p.read_bytes() if p.exists() else None) for p in paths}
    try:
        yield
    finally:
        for p, data in backups.items():
            try:
                if data is None:
                    p.unlink(missing_ok=True)
                else:
                    p.write_bytes(data)
                    p.chmod(0o600)
            except Exception as e:
                print(f"WARN restore {p.name}: {e}", file=sys.stderr)
        appmod.jobs.clear()


@pytest.fixture(autouse=True)
def _isolated_dirs(tmp_path, monkeypatch):
    up = tmp_path / "uploads"
    vrc = tmp_path / "vrc"
    up.mkdir()
    vrc.mkdir()
    monkeypatch.setattr(appmod, "UPLOAD_DIR", up)
    monkeypatch.setattr(appmod, "VRC_DIR", vrc)
    appmod._login_fails.clear()
    appmod._guest_fails.clear()
    appmod.jobs.clear()
    yield


@pytest.fixture(scope="module")
def client():
    with TestClient(appmod.app) as c:
        yield c


def _admin_client():
    c = TestClient(appmod.app)
    pw = PW_FILE.read_text().strip()
    r = c.post("/api/login", json={"password": pw})
    assert r.status_code == 200, r.text
    return c


def _guest_client():
    c = TestClient(appmod.app)
    r = c.post("/api/guest/verify", json={"answer": appmod.DL_GUEST_ANSWER})
    assert r.status_code == 200, r.text
    return c


def _make_multitrack_mp4(tmp_path: pathlib.Path, high_bitrate: bool = False) -> pathlib.Path:
    """用 ffmpeg 合成 2 秒 H.264 + AAC 视频，内嵌简/繁两条 mov_text 字幕轨。"""
    s0 = tmp_path / "chs.srt"
    s1 = tmp_path / "cht.srt"
    s0.write_text("1\n00:00:00,000 --> 00:00:01,800\n简体测试台词\n", encoding="utf-8")
    s1.write_text("1\n00:00:00,000 --> 00:00:01,800\n繁體測試台詞\n", encoding="utf-8")
    out = tmp_path / "sample.mp4"
    src_spec = "testsrc=size=640x360:rate=24:duration=4" if high_bitrate else "testsrc=size=320x180:rate=24:duration=2"
    dur = "4" if high_bitrate else "2"
    v_rate = ["-qp", "4"] if high_bitrate else []
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", src_spec,
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={dur}",
        "-i", str(s0), "-i", str(s1),
        "-map", "0:v:0", "-map", "1:a:0", "-map", "2:0", "-map", "3:0",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", *v_rate,
        "-c:a", "aac", "-c:s", "mov_text",
        "-metadata:s:s:0", "language=zho", "-disposition:s:0", "default",
        "-metadata:s:s:1", "language=zho", "-disposition:s:1", "0",
        str(out),
    ]
    subprocess.run(cmd, check=True, timeout=60)
    return out


def test_upload_requires_admin(client):
    anon = TestClient(appmod.app)
    assert anon.post("/api/upload/init", json={"filename": "a.mp4", "size": 1024}).status_code == 401

    guest = _guest_client()
    assert guest.post("/api/upload/init", json={"filename": "a.mp4", "size": 1024}).status_code == 403
    assert guest.put("/api/upload/0123456789abcdef/chunk/0", content=b"123").status_code == 403
    assert guest.post("/api/upload/0123456789abcdef/complete", json={}).status_code == 403
    assert guest.post("/api/upload/0123456789abcdef/publish", json={"mode": "none"}).status_code == 403
    assert guest.delete("/api/upload/0123456789abcdef").status_code == 403


def test_probe_video_and_subs_multitrack(tmp_path):
    mp4 = _make_multitrack_mp4(tmp_path)
    info = submod.probe_video_and_subs(mp4)
    assert info["video_codec"] == "h264"
    assert info["audio_codec"] == "aac"
    assert info["width"] == 320 and info["height"] == 180
    assert info["needs_transcode"] is False
    subs = info["subtitles"]
    assert len(subs) == 2
    assert subs[0]["default"] is True and subs[0]["text_based"] is True
    assert subs[0]["preview"] == "简体测试台词"
    assert subs[1]["default"] is False and subs[1]["text_based"] is True
    assert subs[1]["preview"] == "繁體測試台詞"


def test_escape_ffmpeg_filter_path_and_gb18030(tmp_path):
    p = pathlib.Path(r"C:\work\dir [1]\sub's,a;b.ass")
    escaped = submod.escape_ffmpeg_filter_path(p)
    assert r"C\\:/" in escaped
    assert r"\[1\]" in escaped
    assert r"\\\'" in escaped
    assert r"\," in escaped
    assert r"\;" in escaped

    raw = "1\n00:00:00,000 --> 00:00:01,500\n你好世界\n".encode("gb18030")
    assert "你好世界" in submod.decode_subtitle_bytes(raw)


def _upload_via_api(admin: TestClient, src: pathlib.Path, chunk_size: int = 262144) -> tuple[str, dict]:
    data = src.read_bytes()
    r = admin.post("/api/upload/init", json={"filename": src.name, "size": len(data), "chunk_size": chunk_size})
    assert r.status_code == 200, r.text
    init = r.json()
    uid = init["upload_id"]
    cs = init["chunk_size"]
    for idx in range(init["total_chunks"]):
        part = data[idx * cs:(idx + 1) * cs]
        cr = admin.put(f"/api/upload/{uid}/chunk/{idx}", content=part)
        assert cr.status_code == 200, cr.text
    comp = admin.post(f"/api/upload/{uid}/complete", json={})
    assert comp.status_code == 200, comp.text
    return uid, comp.json()


def test_chunked_upload_publish_modes_and_burn(tmp_path, monkeypatch):
    async def noop_put(_):
        return None

    monkeypatch.setattr(appmod.queue, "put", noop_put)
    admin = _admin_client()
    src = _make_multitrack_mp4(tmp_path, high_bitrate=True)
    assert src.stat().st_size > 262144  # 确保拆成 >= 2 片真实测试分片合并

    # 1) mode="none"（直接封装转 VRC）
    uid_none, probe_none = _upload_via_api(admin, src)
    assert len(probe_none["subtitles"]) == 2
    pub = admin.post(f"/api/upload/{uid_none}/publish", json={"mode": "none", "title": "直出测试"})
    assert pub.status_code == 200, pub.text
    jid_none = pub.json()["id"]
    out_none = appmod.upload_run_job(appmod.jobs[jid_none])
    tok_none = appmod.publish_vrc_file(
        out_none, "直出测试", "", "kelvin", ttl_s=appmod.VRC_UPLOAD_TTL_S, source="upload", move=True,
    )
    assert (appmod.VRC_DIR / f"{tok_none}.mp4").is_file()
    shutil.rmtree(appmod.UPLOAD_DIR / uid_none, ignore_errors=True)

    # 2) mode="embedded"（烧录第 2 条繁体内嵌字幕）
    uid_emb, _ = _upload_via_api(admin, src)
    pub_emb = admin.post(f"/api/upload/{uid_emb}/publish", json={"mode": "embedded", "sub_index": 1, "title": "内嵌烧录"})
    assert pub_emb.status_code == 200, pub_emb.text
    jid_emb = pub_emb.json()["id"]
    out_emb = appmod.upload_run_job(appmod.jobs[jid_emb])
    assert out_emb.is_file() and out_emb.stat().st_size > 0
    tok_emb = appmod.publish_vrc_file(
        out_emb, "内嵌烧录", "", "kelvin", ttl_s=appmod.VRC_UPLOAD_TTL_S, source="upload", move=True,
    )
    probed_emb = appmod.probe_video(appmod.VRC_DIR / f"{tok_emb}.mp4")
    assert probed_emb["codec"] == "h264"
    shutil.rmtree(appmod.UPLOAD_DIR / uid_emb, ignore_errors=True)

    # 3) mode="external"（上传 GB18030 外挂 .srt 并烧录）
    uid_ext, _ = _upload_via_api(admin, src)
    gb_srt = "1\n00:00:00,000 --> 00:00:01,800\n外挂简体字幕\n".encode("gb18030")
    sr = admin.post(f"/api/upload/{uid_ext}/subtitle", files={"file": ("sub_gb.srt", gb_srt, "text/plain")})
    assert sr.status_code == 200, sr.text
    assert sr.json()["filename"] == "sub_gb.srt"
    pub_ext = admin.post(f"/api/upload/{uid_ext}/publish", json={"mode": "external", "title": "外挂烧录"})
    assert pub_ext.status_code == 200, pub_ext.text
    jid_ext = pub_ext.json()["id"]
    out_ext = appmod.upload_run_job(appmod.jobs[jid_ext])
    assert out_ext.is_file() and out_ext.stat().st_size > 0
    tok_ext = appmod.publish_vrc_file(
        out_ext, "外挂烧录", "", "kelvin", ttl_s=appmod.VRC_UPLOAD_TTL_S, source="upload", move=True,
    )
    assert (appmod.VRC_DIR / f"{tok_ext}.mp4").is_file()
    shutil.rmtree(appmod.UPLOAD_DIR / uid_ext, ignore_errors=True)


def test_vrc_72h_vs_24h_ttl_and_prune(tmp_path, monkeypatch):
    monkeypatch.setattr(appmod, "ensure_faststart", lambda p: None)
    up_src = tmp_path / "up.mp4"
    dl_src = tmp_path / "dl.mp4"
    up_src.write_bytes(b"upload-video")
    dl_src.write_bytes(b"download-video")

    tok_up = appmod.publish_vrc_file(
        up_src, "72h视频", "", "kelvin", ttl_s=appmod.VRC_UPLOAD_TTL_S, source="upload", move=True,
    )
    tok_dl = appmod.publish_vrc_file(dl_src, "24h视频", "https://example.com/v", "kelvin")

    up_meta = json.loads((appmod.VRC_DIR / f"{tok_up}.json").read_text(encoding="utf-8"))
    assert up_meta["ttl_s"] == 259200
    assert up_meta["expires_at"] == up_meta["created"] + 259200
    assert up_meta["source"] == "upload"
    assert up_meta["file"] is None

    dl_meta = json.loads((appmod.VRC_DIR / f"{tok_dl}.json").read_text(encoding="utf-8"))
    assert dl_meta["ttl_s"] == 86400
    assert dl_meta["source"] == "download"

    # +48 小时：普通 24h 被清，上传 72h 保留
    appmod.prune_expired_vrc(now=up_meta["created"] + 48 * 3600)
    assert not (appmod.VRC_DIR / f"{tok_dl}.mp4").exists()
    assert not (appmod.VRC_DIR / f"{tok_dl}.json").exists()
    assert (appmod.VRC_DIR / f"{tok_up}.mp4").is_file()
    assert any(item["token"] == tok_up and item["source"] == "upload" for item in appmod.list_vrc_links("kelvin"))

    # +73 小时：上传 72h 也被清
    appmod.prune_expired_vrc(now=up_meta["created"] + 73 * 3600)
    assert not (appmod.VRC_DIR / f"{tok_up}.mp4").exists()
    assert not (appmod.VRC_DIR / f"{tok_up}.json").exists()


def test_prune_stale_uploads_skips_active():
    stale = appmod.UPLOAD_DIR / "aaaaaaaaaaaaaaaa"
    active = appmod.UPLOAD_DIR / "bbbbbbbbbbbbbbbb"
    stale.mkdir()
    active.mkdir()
    (stale / "meta.json").write_text("{}", encoding="utf-8")
    (active / "meta.json").write_text("{}", encoding="utf-8")
    appmod.jobs["j1"] = {"id": "j1", "platform": "upload", "upload_id": "bbbbbbbbbbbbbbbb", "status": "merging"}

    removed = appmod.prune_stale_uploads(now=time.time() + appmod.UPLOAD_STALE_S + 60)
    assert removed == 1
    assert not stale.exists()
    assert active.exists()


def _seed_upload(upload_id: str, ext: str, probe: dict, size: int = 10_000_000) -> tuple[pathlib.Path, dict]:
    d = appmod.UPLOAD_DIR / upload_id
    d.mkdir(parents=True, exist_ok=True)
    src = d / f"video{ext}"
    src.write_bytes(b"fake-video-bytes")
    meta = {
        "upload_id": upload_id, "owner": "kelvin", "filename": f"ep{ext}", "title": "ep",
        "ext": ext, "size": size, "chunk_size": 8388608, "total_chunks": 1, "received": [0],
        "completed": True, "probe": probe, "external_sub": None, "external_sub_name": None,
        "published_job_id": None, "created": time.time(),
    }
    appmod._save_upload_meta(upload_id, meta)
    return src, meta


def test_upload_quality_routing_direct_vs_lambda_and_fallback(tmp_path, monkeypatch):
    # 1) <=1080p 8-bit H.264/AAC 且 <= 5 Mbps → 1080p 默认也直接秒出，不触发 Lambda / ffmpeg
    uid_ok = "1111111111111111"
    src_ok, meta_ok = _seed_upload(uid_ok, ".mp4", {
        "duration": 60.0, "width": 1920, "height": 1080, "fps": 24.0, "bitrate_bps": 3_000_000,
        "video_codec": "h264", "pix_fmt": "yuv420p", "audio_codec": "aac", "needs_transcode": False, "subtitles": [],
    })
    jid_ok = appmod._enqueue_upload_job(meta_ok, "none", None, "ok", "kelvin", quality="1080p")
    assert appmod.jobs[jid_ok]["stages"] == ["prepare", "publishing"]
    monkeypatch.setattr(appmod, "_transcode_lambda", lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not call lambda")))
    assert appmod.upload_run_job(appmod.jobs[jid_ok]) == src_ok

    # 2) >5 Mbps 的 1080p H.264：1080p 走 Lambda 压缩；切到 original 则直接秒出
    uid_hi = "2222222222222222"
    src_hi, meta_hi = _seed_upload(uid_hi, ".mp4", {
        "duration": 60.0, "width": 1920, "height": 1080, "fps": 24.0, "bitrate_bps": 12_000_000,
        "video_codec": "h264", "pix_fmt": "yuv420p", "audio_codec": "aac", "needs_transcode": False, "subtitles": [],
    })
    jid_orig = appmod._enqueue_upload_job(meta_hi, "none", None, "orig", "kelvin", quality="original")
    assert appmod.jobs[jid_orig]["stages"] == ["prepare", "publishing"]
    assert appmod.upload_run_job(appmod.jobs[jid_orig]) == src_hi

    monkeypatch.setattr(appmod, "TRANSCODE_MODE", "lambda")
    monkeypatch.setattr(appmod, "TRANSCODE_URL", "https://fn.example")
    monkeypatch.setattr(appmod, "TRANSCODE_SECRET_FILE", tmp_path / ".secret")
    (tmp_path / ".secret").write_text("s", encoding="utf-8")
    seen_lambda = []

    def fake_lambda(path, out, duration, job, **kw):
        seen_lambda.append(kw)
        out.write_bytes(b"compressed-h264")
        job["transcode"] = "lambda×8(test)"
        return True

    monkeypatch.setattr(appmod, "_transcode_lambda", fake_lambda)
    jid_comp = appmod._enqueue_upload_job(meta_hi, "none", None, "comp", "kelvin", quality="1080p")
    assert appmod.jobs[jid_comp]["stages"] == ["prepare", "transcoding", "publishing"]
    out_comp = appmod.upload_run_job(appmod.jobs[jid_comp])
    assert out_comp.read_bytes() == b"compressed-h264"
    assert len(seen_lambda) == 1 and seen_lambda[0]["scale"] is None

    # 3) 外挂字幕烧录走 Lambda 并行，失败时（auto 模式）自动回退 burn_subtitles_local
    uid_sub = "3333333333333333"
    _, meta_sub = _seed_upload(uid_sub, ".mkv", {
        "duration": 120.0, "width": 3840, "height": 2160, "fps": 24.0, "bitrate_bps": 15_000_000,
        "video_codec": "hevc", "pix_fmt": "yuv420p10le", "audio_codec": "flac", "needs_transcode": True, "subtitles": [],
    })
    (appmod.UPLOAD_DIR / uid_sub / "external.ass").write_text("[Script Info]\nTitle: x\n", encoding="utf-8")
    meta_sub["external_sub"] = "external.ass"
    appmod._save_upload_meta(uid_sub, meta_sub)

    seen_lambda.clear()
    jid_sub = appmod._enqueue_upload_job(meta_sub, "external", None, "sub", "kelvin", quality="1080p")
    out_sub = appmod.upload_run_job(appmod.jobs[jid_sub])
    assert out_sub.read_bytes() == b"compressed-h264"
    assert seen_lambda[0]["scale"] == "-2:1080"
    assert seen_lambda[0]["ass_path"].name == "burn.ass"
    assert seen_lambda[0]["audio_codec"] == "flac"

    # auto 回退本地烧录
    monkeypatch.setattr(appmod, "TRANSCODE_MODE", "auto")
    monkeypatch.setattr(appmod, "_transcode_lambda", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("lambda down")))
    local_calls = []

    def fake_burn_local(src, dst, ass_path, dur, run_fn, x264, **kw):
        local_calls.append(kw)
        dst.write_bytes(b"local-burned")
        return True

    monkeypatch.setattr(appmod, "burn_subtitles_local", fake_burn_local)
    out_fb = appmod.upload_run_job(appmod.jobs[jid_sub])
    assert out_fb.read_bytes() == b"local-burned"
    assert appmod.jobs[jid_sub]["transcode"] == "lambda→local-sub"
    assert local_calls[0]["scale"] == "-2:1080" and local_calls[0]["audio_codec"] == "flac"


def test_upload_audio_only_transcode_skips_transcode_lock(monkeypatch):
    uid = "4444444444444444"
    _, meta = _seed_upload(uid, ".mkv", {
        "duration": 30.0, "width": 1920, "height": 1080, "fps": 24.0, "bitrate_bps": 3_000_000,
        "video_codec": "h264", "pix_fmt": "yuv420p", "audio_codec": "flac", "needs_transcode": True, "subtitles": [],
    })
    jid = appmod._enqueue_upload_job(meta, "none", None, "aud", "kelvin", quality="1080p")
    locked = appmod._transcode_lock.acquire(blocking=False)
    assert locked
    try:
        seen_cmd = []

        def fake_ff(cmd, dur, on_prog=None, timeout=600):
            seen_cmd.extend(cmd)
            pathlib.Path(cmd[-1]).write_bytes(b"aac-remuxed")
            return 0, ""

        monkeypatch.setattr(appmod, "run_ffmpeg", fake_ff)
        out = appmod.upload_run_job(appmod.jobs[jid])
        assert out.read_bytes() == b"aac-remuxed"
        assert appmod.jobs[jid]["transcode"] == "audio-only"
        assert "-c:v" in seen_cmd and seen_cmd[seen_cmd.index("-c:v") + 1] == "copy"
        assert "-c:a" in seen_cmd and seen_cmd[seen_cmd.index("-c:a") + 1] == "aac"
    finally:
        appmod._transcode_lock.release()


def _run_worker_once(jid: str):
    """真实 worker 跑完一个任务后取消（队列绑定当前事件循环，用独立队列避免串扰）。"""
    import asyncio

    async def go():
        appmod.queue = appmod.FairQueue()
        await appmod.queue.put(jid)
        t = asyncio.create_task(appmod.worker())
        for _ in range(200):
            if appmod.jobs[jid]["status"] in ("done", "error"):
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.1)
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)

    asyncio.run(go())


def test_upload_dir_kept_on_failure_removed_on_success_and_republish(tmp_path, monkeypatch):
    async def noop_put(_):
        return None

    old_queue = appmod.queue
    monkeypatch.setattr(appmod.queue, "put", noop_put)
    admin = _admin_client()
    src = _make_multitrack_mp4(tmp_path)
    uid, _probe = _upload_via_api(admin, src)
    pub = admin.post(f"/api/upload/{uid}/publish", json={"mode": "none", "title": "重试测试"})
    assert pub.status_code == 200, pub.text
    jid1 = pub.json()["id"]
    monkeypatch.setattr(appmod, "queue", old_queue)

    real_run = appmod.upload_run_job

    def boom(job):
        raise appmod.JobError("ffmpeg_merge_failed", "boom", {"detail": "x"})

    monkeypatch.setattr(appmod, "upload_run_job", boom)
    _run_worker_once(jid1)
    assert appmod.jobs[jid1]["status"] == "error"
    assert (appmod.UPLOAD_DIR / uid).is_dir()          # 失败保留

    # 失败后可直接重新发布（前一个任务已不在活动状态）
    monkeypatch.setattr(appmod, "upload_run_job", real_run)
    monkeypatch.setattr(appmod, "queue", old_queue)
    monkeypatch.setattr(appmod.queue, "put", noop_put)
    pub2 = admin.post(f"/api/upload/{uid}/publish", json={"mode": "none", "title": "重试测试"})
    assert pub2.status_code == 200, pub2.text
    jid2 = pub2.json()["id"]
    assert jid2 != jid1
    monkeypatch.setattr(appmod, "queue", old_queue)
    _run_worker_once(jid2)
    assert appmod.jobs[jid2]["status"] == "done"
    assert not (appmod.UPLOAD_DIR / uid).exists()      # 成功后清理
