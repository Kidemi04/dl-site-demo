"""画质选项的智能判断：AI 放大识别、源格式优先级、要不要转码、预估秒数、默认推荐。

运行：venv/bin/python -m pytest tests/test_formats.py -v
"""
import pathlib
import sys

import pytest

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import app as appmod


@pytest.fixture(autouse=True)
def local_backend(monkeypatch):
    # 预估按本地吞吐量算，结果不依赖机器上有没有 Lambda 配置
    monkeypatch.setattr(appmod, "TRANSCODE_MODE", "local")


def _yt_info(formats, duration=200):
    audio = {"format_id": "140", "vcodec": "none", "acodec": "mp4a.40.2", "abr": 128, "ext": "m4a", "filesize": 3_000_000}
    return {"title": "t", "duration": duration, "webpage_url": "https://www.youtube.com/watch?v=x",
            "formats": formats + [audio]}


def _v(fid, h, vcodec, w=None, tbr=500, note=""):
    return {"format_id": fid, "height": h, "width": w or h * 16 // 9, "vcodec": vcodec, "acodec": "none",
            "tbr": tbr, "fps": 24, "ext": "mp4", "format_note": note}


def _opt(out, oid):
    return next(o for o in out["options"] if o["id"] == oid)


def test_ai_upscaled_height_is_flagged_and_native_is_recommended():
    # 像 cBDAByi4m3A：1080 只有 AI 放大的 VP9/AV1 → 整档不列；720/360 原生保留
    out = appmod.yt_build(_yt_info([
        _v("248-sr", 1080, "vp9", tbr=89, note="1080p, AI-upscaled"),
        _v("399-sr", 1080, "av01.0.08M.08", tbr=68, note="1080p, AI-upscaled"),
        _v("247", 720, "vp9"),
        _v("18", 360, "avc1.42001E"),
    ]))
    ids = [o["id"] for o in out["options"]]
    assert "v1080" not in ids
    o720, o360 = _opt(out, "v720"), _opt(out, "v360")
    assert not o720["upscaled"] and o720["transcode"]
    assert not o360["transcode"] and o360["est_s"] == 0
    expected = "v720" if o720["est_s"] <= appmod.RECOMMEND_MAX_EST_S else "v360"
    assert [o["id"] for o in out["options"] if o.get("recommended")] == [expected]


def test_all_upscaled_formats_fallback_lists_them():
    out = appmod.yt_build(_yt_info([
        _v("248-sr", 1080, "vp9", tbr=89, note="1080p, AI-upscaled"),
        _v("398-sr", 720, "av01.0.05M.08", tbr=50, note="720p, AI-upscaled"),
    ]))
    vids = [o for o in out["options"] if o["kind"] == "video"]
    assert [o["id"] for o in vids] == ["v1080", "v720"]
    assert all(o["upscaled"] for o in vids)


def test_yt_run_job_fallback_excludes_sr_and_extractor_args(monkeypatch, tmp_path):
    import asyncio
    dl = tmp_path / "dl"
    work = tmp_path / "work"
    dl.mkdir()
    work.mkdir()
    monkeypatch.setattr(appmod, "DL_DIR", dl)
    monkeypatch.setattr(appmod, "WORK_DIR", work)
    monkeypatch.setattr(appmod, "maybe_transcode_h264", lambda *a: None)
    monkeypatch.setattr(appmod, "YT_EXTRACTOR_ARGS", ["--extractor-args", "youtube:player_client=tv"])

    seen = []

    async def fake_dl(args, progress, timeout=600):
        seen.append(list(args))
        dest = dl / "Video [dQw4w9WgXcQ] [v1080].mp4"
        dest.write_bytes(b"mp4")
        path_file = pathlib.Path(args[args.index("--print-to-file") + 2])
        path_file.write_text(str(dest), encoding="utf-8")
        return 0, []

    monkeypatch.setattr(appmod, "_ytdlp_download", fake_dl)

    job_yt = {
        "id": "jy1", "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "platform": "youtube",
        "opt": {"id": "v1080", "kind": "video", "height": 1080, "format_id": "137"},
        "progress": 0.0, "stage": "queued", "owner": "kelvin",
    }
    asyncio.run(appmod.yt_run_job(job_yt))
    fmt_yt = seen[0][seen[0].index("-f") + 1]
    assert fmt_yt.startswith("137+ba[acodec^=mp4a][format_note*=original]/137+ba[acodec^=mp4a]/")
    assert "bv[height=1080][format_id!$=-sr][vcodec^=avc1]+ba[acodec^=mp4a][format_note*=original]" in fmt_yt
    assert "bv*[height=1080][format_id!$=-sr][vcodec^=avc1]+ba[acodec^=mp4a]" in fmt_yt
    assert "bv[height=1080][format_id!$=-sr]+ba" in fmt_yt
    assert "youtube:player_client=tv" in seen[0]

    # 合流 format_id（has_audio=True）：直接单流下载，不额外拼 +ba
    seen.clear()
    (dl / "Video [dQw4w9WgXcQ] [v1080].mp4").unlink()
    job_combined = {
        "id": "jy2", "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "platform": "youtube",
        "opt": {"id": "v1080", "kind": "video", "height": 1080, "format_id": "96-9", "has_audio": True},
        "progress": 0.0, "stage": "queued", "owner": "kelvin",
    }
    asyncio.run(appmod.yt_run_job(job_combined))
    fmt_comb = seen[0][seen[0].index("-f") + 1]
    assert fmt_comb.startswith("96-9/bv[height=1080]")

    # 仅音频：优先原声轨，再回退
    seen.clear()
    (dl / "Video [dQw4w9WgXcQ] [v1080].mp4").unlink()
    job_aud = {
        "id": "jy3", "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "platform": "youtube",
        "opt": {"id": "a", "kind": "audio"},
        "progress": 0.0, "stage": "queued", "owner": "kelvin",
    }
    asyncio.run(appmod.yt_run_job(job_aud))
    fmt_aud = seen[0][seen[0].index("-f") + 1]
    assert fmt_aud == "ba[format_note*=original]/ba[language_preference>=0]/ba/b"

    # IG 不带 YouTube extractor args
    seen.clear()
    (dl / "Video [dQw4w9WgXcQ] [v1080].mp4").unlink()
    job_ig = {
        "id": "ji1", "url": "https://www.instagram.com/reel/ChRtyT4jZTe/", "platform": "instagram",
        "opt": {"id": "v1080", "kind": "video", "height": 1080},
        "progress": 0.0, "stage": "queued", "owner": "kelvin",
    }
    asyncio.run(appmod.yt_run_job(job_ig))
    assert "youtube:player_client=tv" not in seen[0]
    fmt_ig = seen[0][seen[0].index("-f") + 1]
    assert "[format_id!$=-sr]" in fmt_ig


def test_native_preferred_over_upscaled_at_same_height():
    out = appmod.yt_build(_yt_info([_v("248-sr", 1080, "vp9", note="AI-upscaled"), _v("137", 1080, "avc1.640028")]))
    o = _opt(out, "v1080")
    assert o["format_id"] == "137" and not o["upscaled"] and not o["transcode"]
    assert o.get("recommended")


def test_avc1_preferred_and_needs_no_transcode():
    out = appmod.yt_build(_yt_info([_v("248", 1080, "vp9", tbr=3000), _v("137", 1080, "avc1.640028", tbr=2000)]))
    o = _opt(out, "v1080")
    assert o["format_id"] == "137" and o["transcode"] is False and o["est_s"] == 0


def _vid(oid, transcode, est, upscaled=False):
    return {"id": oid, "kind": "video", "transcode": transcode, "est_s": est, "upscaled": upscaled}


def _rec(opts):
    appmod.mark_recommended(opts)
    return [o["id"] for o in opts if o.get("recommended")]


def test_recommend_highest_when_transcode_is_quick():
    assert _rec([_vid("v1080", True, 10), _vid("v720", False, 0)]) == ["v1080"]


def test_recommend_instant_h264_when_transcode_is_slow():
    assert _rec([_vid("v1080", True, 30), _vid("v720", True, 25), _vid("v480", False, 0)]) == ["v480"]


def test_recommend_highest_when_everything_needs_transcode():
    # 典型的 IG：全部只有 VP9
    assert _rec([_vid("v1920", True, 60), _vid("v1280", True, 30)]) == ["v1920"]


def test_recommend_skips_upscaled():
    assert _rec([_vid("v1080", True, 5, upscaled=True), _vid("v360", False, 0)]) == ["v360"]


def test_audio_only_list_recommends_audio():
    opts = [{"id": "a", "kind": "audio"}]
    assert _rec(opts) == ["a"]


def test_estimate_scales_with_pixels_and_duration():
    small = appmod.estimate_transcode_s(640, 360, 30, 60, backend="local")
    big = appmod.estimate_transcode_s(1920, 1080, 30, 60, backend="local")
    longer = appmod.estimate_transcode_s(1920, 1080, 30, 600, backend="local")
    assert 1 <= small < big < longer
    # Lambda 分段并行：长视频的预估明显低于本地
    assert appmod.estimate_transcode_s(1920, 1080, 30, 600, backend="lambda") < longer


@pytest.mark.parametrize("duration,fps,px", [(10, 30, 1920 * 1080), (3, 30, 3840 * 2160), (40, 30, 640 * 360),
                                             (200, 24, 1920 * 1080), (600, 29.97, 1920 * 1080), (3600, 60, 3840 * 2160)])
def test_plan_segments_covers_every_frame(duration, fps, px):
    segs = appmod.plan_segments(duration, fps, px)
    total = int(round(duration * fps))
    assert 1 <= len(segs) <= appmod.SEG_MAX
    assert segs[0][0] == 0 and segs[-1][1] == 0          # 最后一段到结尾
    if len(segs) == 1:
        return
    for (s, n), (s2, _) in zip(segs, segs[1:]):          # 首尾相接、不重叠
        assert s + n == s2 and n > 0
        assert n / fps >= appmod.SEG_MIN_S - 0.5          # 每段不会短得离谱
    assert segs[-1][0] < total


def test_plan_segments_scales_with_work():
    # 同样 60 秒：4K60 比 720p30 切得多；很短的视频不切
    assert len(appmod.plan_segments(60, 60, 3840 * 2160)) > len(appmod.plan_segments(60, 30, 1280 * 720))
    assert len(appmod.plan_segments(3, 30, 3840 * 2160)) == 1
    assert len(appmod.plan_segments(30, 30, 1920 * 1080)) >= 2       # IG 常见的 30 秒 1080p 也值得切


def test_capped_size():
    assert appmod.capped_size(3840, 2160, True) == (1920, 1080)
    assert appmod.capped_size(2160, 3840, True) == (1080, 1920)      # 竖屏按短边
    assert appmod.capped_size(1080, 1920, True) == (1080, 1920)      # 本来就不超
    assert appmod.capped_size(3840, 2160, False) == (3840, 2160)     # admin 不限


def test_user_caps_hide_big_transcodes_for_members():
    opts = [{"id": "v2160", "kind": "video", "width": 3840, "height": 2160, "transcode": True, "est_s": 90},
            {"id": "v1080", "kind": "video", "width": 1920, "height": 1080, "transcode": True, "est_s": 15},
            {"id": "v720", "kind": "video", "width": 1280, "height": 720, "transcode": False, "est_s": 0},
            {"id": "a", "kind": "audio"}]
    member = appmod.apply_user_caps([dict(o) for o in opts], is_admin=False)
    assert [o["id"] for o in member] == ["v1080", "v720", "a"]
    assert [o["id"] for o in member if o.get("recommended")] == ["v1080"]
    admin = appmod.apply_user_caps([dict(o) for o in opts], is_admin=True)
    assert [o["id"] for o in admin] == ["v2160", "v1080", "v720", "a"]
    # 4K 本来就是 H.264（不用转码）：成员也照样可以下
    native4k = [{"id": "v2160", "kind": "video", "width": 3840, "height": 2160, "transcode": False, "est_s": 0}]
    assert [o["id"] for o in appmod.apply_user_caps(native4k, False)] == ["v2160"]


def test_ig_duration_inferred_for_estimate():
    info = {"title": "reel", "duration": None, "webpage_url": "https://www.instagram.com/reel/x/",
            "formats": [{"format_id": "v1", "height": 1920, "width": 1080, "vcodec": "vp09", "acodec": "none",
                         "tbr": 2000, "filesize": 15_000_000, "ext": "mp4"}]}
    out = appmod.yt_build(info, source="instagram")
    o = out["options"][0]
    assert o["transcode"] and o["est_s"] >= 5            # 60 秒的 1080x1920（以前时长当 0，预估只有 1–2 秒）


def test_bili_hevc_only_height_needs_transcode():
    data = {"timelength": 120_000, "dash": {
        "video": [{"height": 1080, "width": 1920, "codecs": "hev1.1.6.L120.90", "bandwidth": 2_000_000, "frameRate": "30"},
                  {"height": 720, "width": 1280, "codecs": "avc1.640028", "bandwidth": 1_000_000, "frameRate": "30"}],
        "audio": [{"bandwidth": 128_000}]}}
    opts = appmod.bili_build_options({"duration": 120}, data)
    o1080 = next(o for o in opts if o["id"] == "b1080")
    o720 = next(o for o in opts if o["id"] == "b720")
    assert o1080["transcode"] and o1080["est_s"] > 0
    assert not o720["transcode"]
    assert sum(1 for o in opts if o.get("recommended")) == 1


def test_bili_run_job_transcodes_after_merge(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(appmod, "bili_fetch_meta", lambda bv: {"title": "t", "cid": 1, "duration": 5})
    monkeypatch.setattr(appmod, "bili_fetch_playurl", lambda bv, cid: {"timelength": 5000})
    monkeypatch.setattr(appmod, "bili_pick_streams", lambda d, h, a: ({"baseUrl": "v", "bandwidth": 1}, {"baseUrl": "a", "bandwidth": 1}))
    monkeypatch.setattr(appmod, "bili_stream_size", lambda url: 10)
    monkeypatch.setattr(appmod, "bili_download_any", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "run_ffmpeg", lambda *a, **k: (0, ""))
    monkeypatch.setattr(appmod, "maybe_transcode_h264", lambda path, job: calls.append(path.name))
    job = {"id": "j1", "bvid": "BV1xx411c7mD", "opt": {"id": "b1080", "kind": "video", "height": 1080},
           "stage": "queued", "stages": [], "progress": 0.0, "timings": {}}
    out = appmod.bili_run_job(job)
    assert calls == [out.name]
    # 文件名带上画质：同一视频不同画质同时下载不会互相覆盖
    assert out.name.endswith("[BV1xx411c7mD] [b1080].mp4")


def test_bili_fetch_resumes_after_cdn_drop(tmp_path, monkeypatch):
    """CDN 中途断开（IncompleteRead）→ 用 Range 从断点续传，文件完整、计数不重复。"""
    data = bytes(range(256)) * 400                       # 102400 字节
    calls = []

    class Resp:
        def __init__(self, start, end, fail_after):
            self.start, self.end, self.fail_after = start, end, fail_after
            self.status_code = 206
            self.headers = {"Content-Range": f"bytes {start}-{end}/{len(data)}"}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def raise_for_status(self):
            pass

        def iter_content(self, chunk_size):
            body = data[self.start:self.end + 1]
            sent = 0
            for i in range(0, len(body), 10000):
                if self.fail_after is not None and sent >= self.fail_after:
                    raise appmod.requests.exceptions.ChunkedEncodingError("IncompleteRead")
                yield body[i:i + 10000]
                sent += 10000

    def fake_get(url, headers, stream, timeout):
        a, _, b = headers["Range"][len("bytes="):].partition("-")
        start, end = int(a), int(b) if b else len(data) - 1
        calls.append((start, end))
        return Resp(start, end, 30000 if len(calls) == 1 else None)   # 第一次断在 3 万字节

    monkeypatch.setattr(appmod.requests, "get", fake_get)
    monkeypatch.setattr(appmod.time, "sleep", lambda s: None)
    dest = tmp_path / "v.m4s"
    dest.write_bytes(b"\0" * len(data))
    counter = appmod.ByteCounter()
    appmod._bili_fetch("u", dest, counter, 0, len(data) - 1)
    assert dest.read_bytes() == data
    assert counter.done == len(data)
    assert calls[0] == (0, len(data) - 1) and calls[1][0] == 30000    # 第二次从断点开始


def _mux(fid, h, vcodec, tbr, lang="", note="", pref=None):
    f = {"format_id": fid, "height": h, "width": h * 16 // 9, "vcodec": vcodec, "acodec": "mp4a.40.2",
         "tbr": tbr, "fps": 30, "ext": "mp4", "format_note": note, "language": lang}
    if pref is not None:
        f["language_preference"] = pref
    return f


def test_yt_build_prefers_video_only_over_higher_tbr_dubbed_hls():
    # 实测 Ya_LluCl16k 场景：外语配音 HLS 合流 tbr 高于纯视频流 137，必须选 137
    info = _yt_info([
        _mux("96-8", 1080, "avc1.640028", tbr=4726.43, lang="pt-BR"),
        _mux("96-5", 1080, "avc1.640028", tbr=4726.32, lang="hi"),
        _mux("96-9", 1080, "avc1.640028", tbr=4726.30, lang="en-US", note="(original)"),
        _v("137", 1080, "avc1.640028", tbr=2932.98),
    ])
    info["language"] = "en-US"
    out = appmod.yt_build(info)
    o = _opt(out, "v1080")
    assert o["format_id"] == "137"
    assert "has_audio" not in o
    assert o["transcode"] is False


def test_yt_build_prefers_original_h264_mux_over_vp9_video_only():
    # 没有 137 时：优先选原声 H.264 合流免转码，绝不选外语配音合流
    info = _yt_info([
        _mux("96-8", 1080, "avc1.640028", tbr=4726.43, lang="pt-BR"),
        _mux("96-9", 1080, "avc1.640028", tbr=4726.30, lang="en-US", note="(original)"),
        _v("248", 1080, "vp9", tbr=1603.24),
    ])
    info["language"] = "en-US"
    out = appmod.yt_build(info)
    o = _opt(out, "v1080")
    assert o["format_id"] == "96-9"
    assert o["has_audio"] is True
    assert o["transcode"] is False


def test_yt_build_avoids_dubbed_h264_mux_when_only_vp9_is_original():
    # 仅有外语配音 H.264 合流 + VP9 纯视频流：宁可 VP9 转码也不用外语配音
    info = _yt_info([
        _mux("96-8", 1080, "avc1.640028", tbr=4726.43, lang="pt-BR", pref=-1),
        _v("248", 1080, "vp9", tbr=1603.24),
    ])
    info["language"] = "en-US"
    out = appmod.yt_build(info)
    o = _opt(out, "v1080")
    assert o["format_id"] == "248"
    assert "has_audio" not in o
    assert o["transcode"] is True


def test_yt_build_audio_option_prefers_original_track_size():
    # 仅音频选项估算大小：优先原声轨而非更高码率的外语配音 opus 轨
    info = {
        "title": "t", "duration": 200, "language": "en-US",
        "webpage_url": "https://www.youtube.com/watch?v=x",
        "formats": [
            {"format_id": "251-7", "vcodec": "none", "acodec": "opus", "abr": 148.9, "ext": "webm",
             "language": "id", "language_preference": -1, "filesize": 4_000_000},
            {"format_id": "140-8", "vcodec": "none", "acodec": "mp4a.40.2", "abr": 129.5, "ext": "m4a",
             "language": "en-US", "language_preference": 10, "format_note": "English (US) original (default)",
             "filesize": 3_200_000},
        ],
    }
    out = appmod.yt_build(info)
    assert _opt(out, "a")["size"] == 3_200_000


def test_segment_caps_fit_lambda_pool():
    # 10 分钟 1080p 要用上提高后的段数上限；名额池够 WORKERS 个任务同时满段跑
    assert len(appmod.plan_segments(600, 30, 1920 * 1080)) > 8
    assert appmod.LAMBDA_CONCURRENCY >= appmod.SEG_MAX * appmod.WORKERS
    # 短视频（60 秒 1080p）段数不超过 60 / SEG_MIN_S，避免关键帧太多让文件变大
    assert len(appmod.plan_segments(60, 25, 1920 * 1080)) <= 60 // appmod.SEG_MIN_S
