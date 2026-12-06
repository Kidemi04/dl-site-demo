"""Instagram 支持相关纯函数测试。

运行：cd /home/ubuntu/projects/dl-site-staging && venv/bin/python -m pytest tests/test_instagram.py -v
"""
import pathlib
import sys

import pytest

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import app as appmod


@pytest.mark.parametrize("url", [
    "https://www.instagram.com/reel/ChRtyT4jZTe/",
    "https://www.instagram.com/reels/ChRtyT4jZTe/",
    "https://www.instagram.com/p/ChRtyT4jZTe/",
    "https://www.instagram.com/tv/ChRtyT4jZTe/",
    "https://instagram.com/reel/ChRtyT4jZTe/?igsh=abc",
])
def test_is_instagram_true(url):
    assert appmod.is_instagram(url) is True


@pytest.mark.parametrize("url", [
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://www.bilibili.com/video/BV1xx411c7mD",
    "https://example.com/",
])
def test_is_instagram_false(url):
    assert appmod.is_instagram(url) is False


@pytest.mark.parametrize("url,expected", [
    ("https://www.instagram.com/reel/ChRtyT4jZTe/", "ChRtyT4jZTe"),
    ("https://www.instagram.com/reels/AbC-123_x/", "AbC-123_x"),
    ("https://www.instagram.com/p/XyZ_9/?utm=1", "XyZ_9"),
    ("https://www.instagram.com/", None),
])
def test_extract_ig_code(url, expected):
    assert appmod.extract_ig_code(url) == expected


def test_yt_build_portrait_labels():
    info = {
        "title": "Test Reel",
        "thumbnail": "https://example.com/t.jpg",
        "duration": 12.0,
        "uploader": "tester",
        "webpage_url": "https://www.instagram.com/reel/ChRtyT4jZTe/",
        "formats": [
            {"height": 1280, "width": 720, "vcodec": "avc1.4d401e", "acodec": "none", "tbr": 1627.7, "ext": "mp4"},
            {"height": 854, "width": 480, "vcodec": "avc1.42c01e", "acodec": "none", "tbr": 876.2, "ext": "mp4"},
            {"height": None, "width": None, "vcodec": "none", "acodec": "mp4a.40.5", "abr": 80.1, "tbr": 80.1, "ext": "m4a"},
        ],
    }
    out = appmod.yt_build(info, source="instagram")
    assert out["source"] == "instagram"
    labels = [o["label"] for o in out["options"]]
    assert labels[0] == "720P"        # 720x1280 → 短边
    assert "480P" in labels
    assert labels[-1] == "仅音频"
    assert out["options"][0]["height"] == 1280 and out["options"][0]["size"] > 0


def test_ig_error_hint():
    msg = appmod.ig_error_hint("ERROR: [Instagram] ChRtyT4jZTe: Requested content is not available, rate-limit reached or login required.")
    assert "cookies" in msg
    assert appmod.ig_error_hint("some other fatal error") == ""


def test_ig_fill_sizes(monkeypatch):
    class FakeResp:
        status_code = 200
        headers = {"Content-Length": "12345"}

    calls = []

    def fake_head(url, **kwargs):
        assert kwargs.get("timeout") == 3
        calls.append(url)
        return FakeResp()

    monkeypatch.setattr(appmod.requests, "head", fake_head)
    info = {"formats": [
        {"format_id": "dash-1v", "url": "https://scontent.cdninstagram.com/v.mp4", "vcodec": "avc1", "height": 720, "tbr": 100},
        {"format_id": "dash-1a", "url": "https://scontent.cdninstagram.com/a.m4a", "vcodec": "none", "acodec": "mp4a", "tbr": 80},
        # 同 URL（如 1/2/3 渐进格式与 dash 视频同链）应复用结果、不重复请求
        {"format_id": "1", "url": "https://scontent.cdninstagram.com/v.mp4", "vcodec": "avc1"},
        # 无 URL → 跳过
        {"format_id": "no-url", "vcodec": "none"},
    ]}
    appmod.ig_fill_sizes(info)
    assert info["formats"][0]["filesize"] == 12345
    assert info["formats"][1]["filesize"] == 12345
    assert info["formats"][2]["filesize"] == 12345
    assert "filesize" not in info["formats"][3]
    assert len(calls) == 2


def test_ig_fill_sizes_failure_safe(monkeypatch):
    def boom(url, **kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr(appmod.requests, "head", boom)
    info = {"formats": [{"format_id": "dash-1v", "url": "https://scontent.cdninstagram.com/v.mp4", "vcodec": "avc1", "tbr": 100}]}
    appmod.ig_fill_sizes(info)  # 不应抛异常
    assert "filesize" not in info["formats"][0]


def test_ig_fill_sizes_probe_cap(monkeypatch):
    class FakeResp:
        status_code = 200
        headers = {"Content-Length": "100"}

    calls = []

    def fake_head(url, **kwargs):
        assert kwargs.get("timeout") == 3
        calls.append(url)
        return FakeResp()

    monkeypatch.setattr(appmod.requests, "head", fake_head)
    info = {"formats": [{"format_id": f"f{i}", "url": f"https://scontent.cdninstagram.com/{i}.mp4", "vcodec": "vp09"} for i in range(15)]}
    appmod.ig_fill_sizes(info)
    assert len(calls) == 12
    assert info["formats"][11].get("filesize") == 100
    assert info["formats"][14].get("filesize") is None


def test_ig_fill_sizes_only_probes_ig_cdn(monkeypatch):
    calls = []
    monkeypatch.setattr(appmod.requests, "head", lambda url, **kw: calls.append(url))
    info = {"formats": [{"format_id": "x", "url": "https://example.com/v.mp4", "vcodec": "avc1"}]}
    appmod.ig_fill_sizes(info)
    assert calls == []
    assert "filesize" not in info["formats"][0]


def test_maybe_transcode_h264_converts(tmp_path):
    import subprocess
    src = tmp_path / "in.mp4"
    subprocess.run([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "testsrc=duration=1:size=64x64:rate=10",
        "-f", "lavfi", "-i", "sine=duration=1",
        "-c:v", "mpeg4", "-c:a", "aac", "-shortest", str(src),
    ], check=True)
    appmod.maybe_transcode_h264(src, {})
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(src)],
        capture_output=True, text=True)
    assert probe.stdout.strip() == "h264"
    assert not (tmp_path / "in.h264.mp4").exists()


def test_maybe_transcode_h264_skips_h264(tmp_path):
    import hashlib
    import subprocess
    src = tmp_path / "in.mp4"
    subprocess.run([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "testsrc=duration=1:size=64x64:rate=10",
        "-f", "lavfi", "-i", "sine=duration=1",
        "-c:v", "libx264", "-c:a", "aac", "-shortest", str(src),
    ], check=True)
    before = hashlib.md5(src.read_bytes()).hexdigest()
    appmod.maybe_transcode_h264(src, {})
    assert hashlib.md5(src.read_bytes()).hexdigest() == before


def test_ig_display_title():
    assert appmod.ig_display_title({"channel": "deniz_talks", "description": "第一行\n第二行"}) == "deniz_talks - 第一行"
    assert appmod.ig_display_title({"channel": "x", "description": ""}) == "x"
    assert appmod.ig_display_title({"uploader": "Display Name", "description": None}) == "Display Name"
    assert appmod.ig_display_title({"channel": "c", "description": "a  b\tc"}) == "c - a b c"
    long_desc = appmod.ig_display_title({"channel": "a", "description": "y" * 100})
    assert long_desc == "a - " + "y" * 60
