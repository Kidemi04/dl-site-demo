"""任务阶段 / 总进度 / yt-dlp 输出解析 / ffmpeg 进度 / B站 分段下载。

运行：cd /home/ubuntu/projects/dl-site-staging && venv/bin/python -m pytest tests/test_progress.py -v
"""
import pathlib
import subprocess
import sys

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import app as appmod


def test_progress_is_monotonic_across_video_then_audio():
    job = {"stages": ["prepare", "video", "audio", "merging"], "progress": 0.0}
    seen = []
    appmod.set_stage(job, "prepare")
    seen.append(job["progress"])
    for f in (0.0, 0.5, 1.0):
        appmod.set_stage(job, "video", f)
        seen.append(job["progress"])
    for f in (0.0, 0.5, 1.0):          # 旧版在这里会从 100% 跳回 0%
        appmod.set_stage(job, "audio", f)
        seen.append(job["progress"])
    appmod.set_stage(job, "merging")
    seen.append(job["progress"])
    assert seen == sorted(seen)
    assert seen[-1] <= 99.0
    assert job["status"] == "merging" and job["stage_progress"] is None


def test_unknown_stage_inserted_in_order():
    job = {"stages": ["prepare", "video", "publishing"]}
    appmod.set_stage(job, "transcoding", 0.5)
    assert job["stages"] == ["prepare", "video", "transcoding", "publishing"]
    assert job["stage_progress"] == 50.0


def test_upload_stage_weights_without_download_stages():
    job = {"stages": ["prepare", "transcoding", "publishing"], "progress": 0.0}
    appmod.set_stage(job, "transcoding", 0.95)
    assert job["progress"] == 90.5
    assert job["stage_progress"] == 95.0

    direct = {"stages": ["prepare", "publishing"], "progress": 0.0}
    appmod.set_stage(direct, "publishing", 0.5)
    assert direct["progress"] == 52.5


def test_download_stage_keeps_bytes_post_stage_clears_them():
    job = {"stages": ["prepare", "download", "merging"]}
    appmod.set_stage(job, "download", 0.25, bytes_done=25, bytes_total=100, speed_bps=10, eta_s=7)
    assert (job["bytes_done"], job["bytes_total"], job["eta_s"]) == (25, 100, 7)
    appmod.set_stage(job, "merging", 0.1)
    assert job["bytes_done"] is None and job["speed_bps"] is None


def test_stage_timings_accumulate_and_close_on_finish(tmp_path):
    job = {"stages": ["prepare", "video"], "progress": 0.0}
    appmod.set_stage(job, "prepare")
    job["stage_started"] -= 2.0                    # 假装准备阶段花了 2 秒
    appmod.set_stage(job, "video", 0.1)
    appmod.set_stage(job, "video", 0.5)            # 同阶段更新不重置计时
    job["stage_started"] -= 3.0
    f = tmp_path / "o.mp4"
    f.write_bytes(b"x" * 10)
    appmod.finish_job(job, f)
    assert abs(job["timings"]["prepare"] - 2.0) < 0.5
    assert abs(job["timings"]["video"] - 3.0) < 0.5
    assert job["status"] == "done" and job["size"] == 10 and job["finished"]


def test_fail_job_and_timing_log_line(tmp_path, monkeypatch):
    log = tmp_path / "timing.log"
    monkeypatch.setattr(appmod, "TIMING_LOG", log)
    job = {"id": "j1", "owner": "kelvin", "platform": "youtube", "opt": {"id": "v720"},
           "stages": ["prepare"], "created": 100.0, "started": 101.0, "progress": 0.0}
    appmod.set_stage(job, "prepare")
    appmod.fail_job(job, "boom")
    appmod.log_job_timing(job)
    line = log.read_text(encoding="utf-8")
    assert job["status"] == "error" and job["error"] == "boom"
    assert "JOB id=j1 user=kelvin platform=youtube opt=v720 result=error wait=1.0" in line
    assert "prepare=" in line


YTDLP_LINES = [
    "[youtube] Extracting URL: https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "[info] dQw4w9WgXcQ: Downloading 1 format(s): 136+140",
    "[download] Destination: /x/downloads/Rick [dQw4w9WgXcQ].f136.mp4",
    "DLP 1048576 26214400 NA 5242880.0 5",
    "DLP 26214400 26214400 NA 5242880.0 0",
    "[download] Destination: /x/downloads/Rick [dQw4w9WgXcQ].f140.m4a",
    "DLP 1000000 NA 3400000 2000000.0 1",
    "DLP 3400000 3400000 NA 2000000.0 0",
    '[Merger] Merging formats into "/x/downloads/Rick [dQw4w9WgXcQ].mp4"',
]


def test_ytdlp_progress_lines():
    job = {"stages": ["prepare", "video", "audio", "merging"], "progress": 0.0}
    prog = appmod.YtProgress(job, audio_only=False)
    history = []
    for line in YTDLP_LINES:
        prog.feed(line)
        history.append((job.get("stage"), job["progress"]))
        if line.startswith("DLP 1048576"):
            assert job["stage"] == "video"
            assert (job["bytes_done"], job["bytes_total"]) == (1048576, 26214400)
            assert job["speed_bps"] == 5242880 and job["eta_s"] == 5
        if line.startswith("DLP 1000000"):
            assert job["stage"] == "audio"
            assert job["bytes_total"] == 3400000          # 用 total_bytes_estimate 兜底
    assert job["stage"] == "merging"
    progresses = [p for _, p in history]
    assert progresses == sorted(progresses)


def test_ytdlp_single_file_format_drops_audio_and_merge():
    job = {"stages": ["prepare", "video", "audio", "merging"], "progress": 0.0}
    prog = appmod.YtProgress(job, audio_only=False)
    prog.feed("[info] ChRtyT4jZTe: Downloading 1 format(s): 8")
    assert job["stages"] == ["prepare", "video"]


def test_ytdlp_audio_only():
    job = {"stages": ["prepare", "audio", "transcoding"], "progress": 0.0}
    prog = appmod.YtProgress(job, audio_only=True)
    prog.feed("[download] Destination: /x/a.webm")
    prog.feed("DLP 50 100 NA 10.0 5")
    assert job["stage"] == "audio" and job["stage_progress"] == 50.0
    prog.feed("[ExtractAudio] Destination: /x/a.mp3")
    assert job["stage"] == "transcoding"


def test_run_ffmpeg_reports_progress(tmp_path):
    out = tmp_path / "o.mp4"
    fracs = []
    rc, err = appmod.run_ffmpeg(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=2:size=64x64:rate=10",
         "-c:v", "mpeg4", str(out)], 2.0, fracs.append)
    assert rc == 0, err
    assert fracs and fracs[-1] > 0.9 and fracs == sorted(fracs)


def test_run_ffmpeg_failure_returns_stderr(tmp_path):
    rc, err = appmod.run_ffmpeg(["ffmpeg", "-v", "error", "-i", str(tmp_path / "missing.mp4"),
                                 str(tmp_path / "o.mp4")], 1.0)
    assert rc != 0 and err


class _FakeResp:
    def __init__(self, data, status=200, headers=None):
        self.data, self.status_code, self.headers = data, status, headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size):
        for i in range(0, len(self.data), chunk_size):
            yield self.data[i:i + chunk_size]


def _fake_cdn(data, ranges_seen, support_range=True):
    def get(url, headers=None, **kw):
        rg = (headers or {}).get("Range")
        if rg and support_range:
            start, end = (int(x) for x in rg.split("=")[1].split("-"))
            ranges_seen.append((start, end))
            return _FakeResp(data[start:end + 1], 206, {"Content-Range": f"bytes {start}-{end}/{len(data)}"})
        return _FakeResp(data)
    return get


def test_bili_ranged_download_reassembles(monkeypatch, tmp_path):
    data = bytes(range(256)) * (5 * 4096 + 7)          # ~5 MB，不能被 4 整除
    seen = []
    monkeypatch.setattr(appmod.requests, "get", _fake_cdn(data, seen))
    assert appmod.bili_stream_size("https://upos.example/v.m4s") == len(data)
    dest = tmp_path / "v.m4s"
    counter = appmod.ByteCounter()
    appmod.bili_stream_download("https://upos.example/v.m4s", dest, len(data), counter)
    assert dest.read_bytes() == data
    assert counter.done == len(data)
    assert len([r for r in seen if r != (0, 0)]) == appmod.BILI_PARTS


def test_bili_download_falls_back_to_single_stream(monkeypatch, tmp_path):
    data = b"x" * (5 * 1048576)
    monkeypatch.setattr(appmod.requests, "get", _fake_cdn(data, [], support_range=False))
    dest = tmp_path / "v.m4s"
    counter = appmod.ByteCounter()
    appmod.bili_stream_download("https://upos.example/v.m4s", dest, len(data), counter)
    assert dest.read_bytes() == data and counter.done == len(data)
