"""#15 可靠性与小项清单测试：转码失败告警/VRC失败、临时错误重试、活跃任务计数、非VRC跳过faststart、dashy开关。"""
import asyncio
import json
from pathlib import Path

import pytest

import app as appmod


def test_transcode_failure_sets_warning_and_alerts_for_normal_job(tmp_path, monkeypatch):
    src = tmp_path / "clip.mp4"
    src.write_bytes(b"vp9")

    class P:
        stdout = json.dumps({"streams": [{"codec_name": "vp9"}], "format": {"duration": "10"}}).encode()

    monkeypatch.setattr(appmod.subprocess, "run", lambda *a, **k: P())
    monkeypatch.setattr(appmod, "TRANSCODE_MODE", "local")
    monkeypatch.setattr(appmod, "_transcode_local", lambda *a, **k: False)
    alerts = []
    monkeypatch.setattr(appmod, "_send_telegram_alert", lambda msg: alerts.append(msg))

    job = {"id": "tf1", "stage": "queued", "stages": [], "progress": 0.0, "timings": {}, "transcode": None, "vrc": False, "warning": None}
    appmod.maybe_transcode_h264(src, job)
    assert job["warning"] == "transcode_failed"
    assert len(alerts) == 1
    assert src.read_bytes() == b"vp9"


def test_transcode_failure_raises_for_vrc_job(tmp_path, monkeypatch):
    src = tmp_path / "clip.mp4"
    src.write_bytes(b"vp9")

    class P:
        stdout = json.dumps({"streams": [{"codec_name": "vp9"}], "format": {"duration": "10"}}).encode()

    monkeypatch.setattr(appmod.subprocess, "run", lambda *a, **k: P())
    monkeypatch.setattr(appmod, "TRANSCODE_MODE", "local")
    monkeypatch.setattr(appmod, "_transcode_local", lambda *a, **k: False)

    job = {"id": "tf2", "stage": "queued", "stages": [], "progress": 0.0, "timings": {}, "transcode": None, "vrc": True, "warning": None}
    with pytest.raises(appmod.JobError) as exc:
        appmod.maybe_transcode_h264(src, job)
    assert exc.value.code == "transcode_failed"


def test_is_retryable_job_error():
    assert appmod._is_retryable_job_error(appmod.BiliCDNError("all cdn failed")) is True
    assert appmod._is_retryable_job_error(appmod.JobError("download_timeout", "t")) is True
    assert appmod._is_retryable_job_error(appmod.JobError("ffmpeg_merge_failed", "m")) is True
    assert appmod._is_retryable_job_error(TimeoutError("net")) is True
    # 登录 / 限流 / 风控 / 转码失败不重试
    assert appmod._is_retryable_job_error(appmod.JobError("yt_cookies_required", "ck")) is False
    assert appmod._is_retryable_job_error(appmod.JobError("ig_cookies_required", "ig")) is False
    assert appmod._is_retryable_job_error(appmod.JobError("transcode_failed", "tx")) is False
    assert appmod._is_retryable_job_error(appmod.JobError("guest_duration_limit", "dur")) is False


def test_active_jobs_file_tracking(tmp_path, monkeypatch):
    af = tmp_path / "active_jobs"
    monkeypatch.setattr(appmod, "ACTIVE_JOBS_FILE", af)
    appmod._write_active_jobs_count(reset=0)
    assert af.read_text(encoding="utf-8").strip() == "0"
    appmod._write_active_jobs_count(+1)
    assert af.read_text(encoding="utf-8").strip() == "1"
    appmod._write_active_jobs_count(-1)
    assert af.read_text(encoding="utf-8").strip() == "0"


def test_non_vrc_yt_skips_faststart_and_optional_dashy_flags(tmp_path, monkeypatch):
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    monkeypatch.setattr(appmod, "WORK_DIR", tmp_path)
    monkeypatch.setattr(appmod, "DL_DIR", dl_dir)
    monkeypatch.setattr(appmod, "YT_COOKIES", tmp_path / "none.txt")
    monkeypatch.setattr(appmod, "DL_YT_DASHY", True)
    monkeypatch.setattr(appmod, "DL_YT_FRAGMENTS", 4)

    captured = []

    async def fake_dl(args, progress, timeout=600):
        captured.append(list(args))
        out_file = dl_dir / "Vid [dQw4w9WgXcQ] [v1080].mp4"
        out_file.write_bytes(b"mp4")
        path_file = Path(args[args.index("--print-to-file") + 2])
        path_file.write_text(str(out_file), encoding="utf-8")
        return 0, []

    monkeypatch.setattr(appmod, "_ytdlp_download", fake_dl)
    monkeypatch.setattr(appmod, "maybe_transcode_h264", lambda p, job: None)

    job = {
        "id": "dashy1", "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "platform": "youtube", "owner": "kelvin", "vrc": False,
        "opt": {"id": "v1080", "kind": "video", "label": "1080P", "height": 1080, "format_id": "137"},
        "stages": [], "stage": None, "timings": {}, "stage_started": None,
        "progress": 0.0, "status": "downloading", "detail": "", "info_cache": None,
    }
    asyncio.run(appmod.yt_run_job(job))
    args = captured[0]
    assert "Merger+ffmpeg:-movflags -faststart" in args
    assert "youtube:formats=dashy" in args
    assert "-N" in args and args[args.index("-N") + 1] == "4"
