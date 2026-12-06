"""#11 纯音频 M4A 直通（默认推荐）+ MP3 快速档测试。"""
import asyncio
from pathlib import Path

import app as appmod


def test_yt_build_includes_m4a_recommended_before_mp3():
    info = {
        "title": "Song",
        "duration": 180,
        "formats": [
            {"format_id": "137", "height": 1080, "width": 1920, "vcodec": "avc1.640028", "acodec": "none", "ext": "mp4", "filesize": 10_000_000},
            {"format_id": "140", "vcodec": "none", "acodec": "mp4a.40.2", "ext": "m4a", "abr": 128, "filesize": 3_000_000},
            {"format_id": "251", "vcodec": "none", "acodec": "opus", "ext": "webm", "abr": 160, "filesize": 3_500_000},
        ],
    }
    res = appmod.yt_build(info)
    aud_opts = [o for o in res["options"] if o["kind"] == "audio"]
    assert [o["id"] for o in aud_opts] == ["am4a", "a"]
    assert aud_opts[0]["audio_format"] == "m4a"
    assert aud_opts[0]["audio_recommended"] is True
    assert aud_opts[0]["transcode"] is False
    assert aud_opts[1]["audio_format"] == "mp3"
    assert aud_opts[1]["transcode"] is True


def test_bili_build_options_includes_m4a_recommended_before_mp3():
    meta = {"title": "Bili Song", "duration": 120}
    data = {
        "timelength": 120000,
        "dash": {
            "video": [{"height": 1080, "width": 1920, "codecs": "avc1.640028", "bandwidth": 2_000_000}],
            "audio": [{"bandwidth": 128_000, "baseUrl": "https://a.bilivideo.com/a.m4s"}],
        },
    }
    opts = appmod.bili_build_options(meta, data)
    aud_opts = [o for o in opts if o["kind"] == "audio"]
    assert [o["id"] for o in aud_opts] == ["bam4a", "ba"]
    assert aud_opts[0]["audio_format"] == "m4a"
    assert aud_opts[0]["audio_recommended"] is True
    assert aud_opts[0]["transcode"] is False
    assert aud_opts[1]["audio_format"] == "mp3"


def test_yt_run_job_m4a_uses_m4a_and_no_mp3_reencode(tmp_path, monkeypatch):
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    monkeypatch.setattr(appmod, "WORK_DIR", tmp_path)
    monkeypatch.setattr(appmod, "DL_DIR", dl_dir)
    monkeypatch.setattr(appmod, "YT_COOKIES", tmp_path / "none.txt")

    captured = []

    async def fake_dl(args, progress, timeout=600):
        captured.append(list(args))
        out_file = dl_dir / "Song [dQw4w9WgXcQ] [am4a].m4a"
        out_file.write_bytes(b"m4adata")
        path_file = Path(args[args.index("--print-to-file") + 2])
        path_file.write_text(str(out_file), encoding="utf-8")
        return 0, []

    monkeypatch.setattr(appmod, "_ytdlp_download", fake_dl)

    job = {
        "id": "jobm4a", "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "platform": "youtube", "owner": "kelvin",
        "opt": {"id": "am4a", "kind": "audio", "audio_format": "m4a", "label": "仅音频"},
        "stages": [], "stage": None, "timings": {}, "stage_started": None,
        "progress": 0.0, "status": "downloading", "detail": "", "info_cache": None,
    }
    out = asyncio.run(appmod.yt_run_job(job))
    assert out.suffix == ".m4a"
    args = captured[0]
    assert "--audio-format" in args
    assert args[args.index("--audio-format") + 1] == "m4a"
    assert "mp3" not in args
    fmt = args[args.index("-f") + 1]
    assert "ba[acodec^=mp4a]" in fmt


def test_yt_run_job_mp3_uses_fast_profile(tmp_path, monkeypatch):
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    monkeypatch.setattr(appmod, "WORK_DIR", tmp_path)
    monkeypatch.setattr(appmod, "DL_DIR", dl_dir)
    monkeypatch.setattr(appmod, "YT_COOKIES", tmp_path / "none.txt")

    captured = []

    async def fake_dl(args, progress, timeout=600):
        captured.append(list(args))
        out_file = dl_dir / "Song [dQw4w9WgXcQ] [a].mp3"
        out_file.write_bytes(b"mp3data")
        path_file = Path(args[args.index("--print-to-file") + 2])
        path_file.write_text(str(out_file), encoding="utf-8")
        return 0, []

    monkeypatch.setattr(appmod, "_ytdlp_download", fake_dl)

    job = {
        "id": "jobmp3", "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "platform": "youtube", "owner": "kelvin",
        "opt": {"id": "a", "kind": "audio", "audio_format": "mp3", "label": "仅音频"},
        "stages": [], "stage": None, "timings": {}, "stage_started": None,
        "progress": 0.0, "status": "downloading", "detail": "", "info_cache": None,
    }
    out = asyncio.run(appmod.yt_run_job(job))
    assert out.suffix == ".mp3"
    args = captured[0]
    assert args[args.index("--audio-format") + 1] == "mp3"
    assert args[args.index("--audio-quality") + 1] == "2"
    assert any("-compression_level 7" in a for a in args)


def test_bili_run_job_m4a_uses_stream_copy(tmp_path, monkeypatch):
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    monkeypatch.setattr(appmod, "WORK_DIR", tmp_path)
    monkeypatch.setattr(appmod, "DL_DIR", dl_dir)
    appmod._bili_parse_cache.clear()

    meta = {"title": "Bili Audio", "duration": 60, "cid": 123, "cover": "", "owner": "up"}
    data = {
        "timelength": 60000,
        "dash": {"video": [], "audio": [{"bandwidth": 128000, "baseUrl": "https://upos.bilivideo.com/a.m4s"}]},
    }
    monkeypatch.setattr(appmod, "bili_fetch_meta", lambda bvid: meta)
    monkeypatch.setattr(appmod, "bili_fetch_playurl", lambda bvid, cid: data)
    monkeypatch.setattr(appmod, "bili_stream_size", lambda url: 1000)
    monkeypatch.setattr(appmod, "bili_download_any", lambda s, dest, size, c, jid="-": dest.write_bytes(b"m4s"))

    ffmpeg_cmds = []

    def fake_ffmpeg(cmd, dur, cb):
        ffmpeg_cmds.append(list(cmd))
        Path(cmd[-1]).write_bytes(b"m4a")
        return 0, ""

    monkeypatch.setattr(appmod, "run_ffmpeg", fake_ffmpeg)

    job = {
        "id": "bjob1", "bvid": "BV1xx411c7mD", "url": "https://www.bilibili.com/video/BV1xx411c7mD",
        "platform": "bilibili", "owner": "kelvin",
        "opt": {"id": "bam4a", "kind": "audio", "audio_format": "m4a", "label": "仅音频"},
        "stages": [], "stage": None, "timings": {}, "stage_started": None,
        "progress": 0.0, "status": "downloading", "detail": "", "info_cache": None,
    }
    out = appmod.bili_run_job(job)
    assert out.suffix == ".m4a"
    assert "-c:a" in ffmpeg_cmds[0] and "copy" in ffmpeg_cmds[0]
