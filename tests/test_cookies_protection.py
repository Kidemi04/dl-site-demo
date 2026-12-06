"""#9 cookies 防失效测试：临时副本、缓存命中免 cookies、原子写、被动检测 + 限频告警。"""
import asyncio
import json
from pathlib import Path

import app as appmod


def test_cookies_temp_copy_preserves_original_and_cleans_up(tmp_path, monkeypatch):
    monkeypatch.setattr(appmod, "WORK_DIR", tmp_path)
    orig = tmp_path / "youtube_cookies.txt"
    raw = b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\torig123\n"
    orig.write_bytes(raw)

    seen_path = None
    with appmod.cookies_temp_copy(orig) as ck:
        assert ck is not None
        seen_path = ck
        assert ck != orig
        assert ck.exists()
        assert ck.read_bytes() == raw
        # 模拟 yt-dlp 写回损坏副本
        ck.write_bytes(b"corrupted-by-ytdlp")

    assert not seen_path.exists()
    assert orig.read_bytes() == raw


def test_cookies_temp_copy_missing_file_yields_none(tmp_path, monkeypatch):
    monkeypatch.setattr(appmod, "WORK_DIR", tmp_path)
    with appmod.cookies_temp_copy(tmp_path / "missing.txt") as ck:
        assert ck is None


def test_cookies_expired_detection_recovery_and_alert_cooldown(tmp_path, monkeypatch):
    yt_ck = tmp_path / "youtube_cookies.txt"
    yt_ck.write_text("# Netscape\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tx\n", encoding="utf-8")
    state_file = tmp_path / "cookies_state.json"
    monkeypatch.setattr(appmod, "YT_COOKIES", yt_ck)
    monkeypatch.setattr(appmod, "COOKIES_STATE_FILE", state_file)

    alerts = []
    monkeypatch.setattr(appmod, "_send_telegram_alert", lambda msg: alerts.append(msg))

    assert appmod.cookies_status("youtube") == "ok"

    # 第一次失效 → 变 expired 并推 1 次告警
    appmod.mark_cookies_expired("youtube", "Sign in to confirm you're not a bot")
    assert appmod.cookies_status("youtube") == "expired"
    assert len(alerts) == 1
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["youtube"]["state"] == "expired"

    # 冷却期内再次失效 → 不重复推告警
    appmod.mark_cookies_expired("youtube", "HTTP Error 403")
    assert appmod.cookies_status("youtube") == "expired"
    assert len(alerts) == 1

    # 成功一次后恢复为 ok
    appmod.mark_cookies_ok("youtube")
    assert appmod.cookies_status("youtube") == "ok"


def test_yt_parse_uses_temp_copy_and_detects_expired(tmp_path, monkeypatch):
    yt_ck = tmp_path / "youtube_cookies.txt"
    yt_ck.write_text("# Netscape\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tx\n", encoding="utf-8")
    monkeypatch.setattr(appmod, "YT_COOKIES", yt_ck)
    monkeypatch.setattr(appmod, "WORK_DIR", tmp_path)
    monkeypatch.setattr(appmod, "COOKIES_STATE_FILE", tmp_path / "cookies_state.json")
    alerts = []
    monkeypatch.setattr(appmod, "_send_telegram_alert", lambda msg: alerts.append(msg))

    captured = []

    async def fake_subproc(args, timeout=300):
        captured.append(list(args))
        idx = args.index("--cookies")
        ck_path = Path(args[idx + 1])
        assert ck_path != yt_ck
        assert ck_path.exists()
        assert "--no-warnings" not in args
        return 1, "ERROR: Sign in to confirm you're not a bot"

    monkeypatch.setattr(appmod, "yt_run_subprocess", fake_subproc)

    try:
        asyncio.run(appmod.yt_parse("https://www.youtube.com/watch?v=dQw4w9WgXcQ"))
        assert False, "should raise"
    except appmod.AppError as e:
        assert e.code == "yt_cookies_required"

    assert appmod.cookies_status("youtube") == "expired"
    assert len(alerts) == 1
    assert not list(tmp_path.glob("ck-*.txt"))


def test_yt_run_job_skips_cookies_on_cache_hit_and_uses_copy_on_retry(tmp_path, monkeypatch):
    yt_ck = tmp_path / "youtube_cookies.txt"
    yt_ck.write_text("# Netscape\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tx\n", encoding="utf-8")
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    monkeypatch.setattr(appmod, "YT_COOKIES", yt_ck)
    monkeypatch.setattr(appmod, "WORK_DIR", tmp_path)
    monkeypatch.setattr(appmod, "DL_DIR", dl_dir)
    monkeypatch.setattr(appmod, "COOKIES_STATE_FILE", tmp_path / "cookies_state.json")

    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    appmod.save_info(url, {"id": "dQw4w9WgXcQ", "title": "Test", "duration": 10})

    calls = []

    async def fake_dl(args, progress, timeout=600):
        calls.append(list(args))
        if len(calls) == 1:
            # 第一次走缓存命中：不应传 --cookies
            assert "--load-info-json" in args
            assert "--cookies" not in args
            return 1, ["HTTP Error 403"]
        # 重试时使用临时副本
        assert "--cookies" in args
        ck_path = Path(args[args.index("--cookies") + 1])
        assert ck_path != yt_ck
        out_file = dl_dir / "Test [dQw4w9WgXcQ] [720P].mp4"
        out_file.write_bytes(b"mp4data")
        path_file = Path(args[args.index("--print-to-file") + 2])
        path_file.write_text(str(out_file), encoding="utf-8")
        return 0, []

    monkeypatch.setattr(appmod, "_ytdlp_download", fake_dl)
    monkeypatch.setattr(appmod, "maybe_transcode_h264", lambda p, job, **kw: p)

    job = {
        "id": "jobck1", "url": url, "platform": "youtube", "owner": "kelvin",
        "opt": {"id": "v720", "kind": "video", "label": "720P", "height": 720, "format_id": "18"},
        "stages": [], "stage": None, "timings": {}, "stage_started": None,
        "progress": 0.0, "status": "downloading", "detail": "", "info_cache": None,
    }
    res = asyncio.run(appmod.yt_run_job(job))
    assert res.exists()
    assert len(calls) == 2
    assert job["info_cache"] == "retry"
    assert not list(tmp_path.glob("ck-*.txt"))


def test_atomic_write_text_replaces_cleanly(tmp_path):
    target = tmp_path / "youtube_cookies.txt"
    target.write_text("old", encoding="utf-8")
    appmod._atomic_write_text(target, "new-content", mode=0o600)
    assert target.read_text(encoding="utf-8") == "new-content"
    assert not list(tmp_path.glob("*.tmp"))
