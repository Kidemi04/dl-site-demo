"""B站 管线纯函数测试（不联网）。

运行：cd /home/ubuntu/projects/dl-site-staging && venv/bin/python -m pytest tests/test_bili.py -v
"""
import pathlib
import sys
import time

import pytest

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import app as appmod


def test_playurl_requests_try_look(monkeypatch):
    # 不带 try_look=1 时匿名只给 480P
    seen = {}

    class Resp:
        def json(self):
            return {"code": 0, "data": {"dash": {}}}

    def fake_get(url, **kw):
        seen["url"] = url
        return Resp()

    monkeypatch.setattr(appmod.requests, "get", fake_get)
    appmod.bili_fetch_playurl("BV1xx411c7mD", 62131)
    assert "try_look=1" in seen["url"]


def test_bili_fetch_meta_view_api_and_html_fallback(monkeypatch):
    monkeypatch.setattr(appmod, "_bili_cookie_cache", (time.monotonic(), {"buvid3": "b3", "buvid4": "b4"}))
    calls = []

    class Resp:
        def __init__(self, payload=None, text="", status_code=200):
            self._payload = payload
            self.text = text
            self.status_code = status_code

        def json(self):
            return self._payload

    def fake_get_ok(url, **kw):
        calls.append((url, kw.get("timeout"), kw.get("cookies")))
        return Resp({
            "code": 0,
            "data": {
                "title": "API Title",
                "pic": "http://i0.hdslb.com/bfs/archive/cover.jpg",
                "duration": 95,
                "aid": 123,
                "cid": 456,
                "owner": {"name": "UPName"},
            },
        })

    monkeypatch.setattr(appmod.requests, "get", fake_get_ok)
    meta = appmod.bili_fetch_meta("BV1xx411c7mD")
    assert meta == {
        "bvid": "BV1xx411c7mD",
        "title": "API Title",
        "cover": "https://i0.hdslb.com/bfs/archive/cover.jpg",
        "duration": 95,
        "aid": 123,
        "cid": 456,
        "owner": "UPName",
    }
    assert "x/web-interface/view" in calls[0][0] and calls[0][1] == 10
    assert calls[0][2] == {"buvid3": "b3", "buvid4": "b4"}

    # 接口异常或 code != 0 时退回 HTML 抓取
    html_calls = []

    def fake_get_fail(url, **kw):
        if "web-interface/view" in url:
            return Resp({"code": -404, "message": "nothing"})
        html_calls.append(url)
        return Resp(text='"title":"HTML Title","pic":"https:\\/\\/x\\/a.jpg","duration":12,"aid":9,"cid":88,"owner":{"mid":1,"name":"HUP"}')

    monkeypatch.setattr(appmod.requests, "get", fake_get_fail)
    meta2 = appmod.bili_fetch_meta("BV1xx411c7mD")
    assert len(html_calls) == 1 and "m.bilibili.com/video/BV1xx411c7mD" in html_calls[0]
    assert meta2["title"] == "HTML Title" and meta2["cid"] == 88 and meta2["owner"] == "HUP"


def test_bili_412_refreshes_buvid_cookies(monkeypatch):
    monkeypatch.setattr(appmod, "_bili_cookie_cache", None)
    spi_count = 0
    seen_cookies = []

    class Resp:
        def __init__(self, payload=None, status_code=200):
            self._payload = payload
            self.status_code = status_code

        def json(self):
            return self._payload

    def fake_get(url, **kw):
        nonlocal spi_count
        if "finger/spi" in url:
            spi_count += 1
            return Resp({"code": 0, "data": {"b_3": f"b3_{spi_count}", "b_4": f"b4_{spi_count}"}})
        seen_cookies.append(kw.get("cookies"))
        if len(seen_cookies) == 1:
            return Resp(status_code=412)
        return Resp({"code": 0, "data": {"title": "OK", "cid": 77, "duration": 10}})

    monkeypatch.setattr(appmod.requests, "get", fake_get)
    meta = appmod.bili_fetch_meta("BV1xx411c7mD")
    assert meta["title"] == "OK" and meta["cid"] == 77
    assert spi_count == 2
    assert seen_cookies == [
        {"buvid3": "b3_1", "buvid4": "b4_1"},
        {"buvid3": "b3_2", "buvid4": "b4_2"},
    ]


def test_bili_user_cookies_merge_and_anonymous_fallback(monkeypatch, tmp_path):
    ck_file = tmp_path / "bilibili_cookies.txt"
    ck_file.write_text("# Netscape HTTP Cookie File\n.bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\tvip_sess\n", encoding="utf-8")
    monkeypatch.setattr(appmod, "BILI_COOKIES", ck_file)
    monkeypatch.setattr(appmod, "_bili_cookie_cache", (time.monotonic(), {"buvid3": "b3", "buvid4": "b4"}))

    calls = []

    class Resp:
        def __init__(self, payload, status_code=200):
            self._payload = payload
            self.status_code = status_code

        def json(self):
            return self._payload

    def fake_get(url, **kw):
        calls.append((url, kw.get("cookies")))
        if len(calls) == 1:
            return Resp({"code": -101, "message": "not logged in"})
        return Resp({"code": 0, "data": {"dash": {"video": [], "audio": []}}})

    monkeypatch.setattr(appmod.requests, "get", fake_get)
    data = appmod.bili_fetch_playurl("BV1xx411c7mD", 62131)
    assert data == {"dash": {"video": [], "audio": []}}
    assert "qn=120" in calls[0][0]
    assert calls[0][1] == {"buvid3": "b3", "buvid4": "b4", "SESSDATA": "vip_sess"}
    assert "qn=80" in calls[1][0]
    assert calls[1][1] == {"buvid3": "b3", "buvid4": "b4"}


def test_bili_run_job_uses_parse_cache_and_retries_once_on_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(appmod, "DL_DIR", tmp_path / "dl")
    monkeypatch.setattr(appmod, "WORK_DIR", tmp_path / "work")
    appmod.DL_DIR.mkdir()
    appmod.WORK_DIR.mkdir()

    meta = {"bvid": "BV1xx411c7mD", "title": "Cached Video", "cover": None, "duration": 5, "aid": 1, "cid": 2, "owner": "up"}
    data = {
        "timelength": 5000,
        "dash": {
            "video": [{"height": 720, "width": 1280, "codecs": "avc1.640028", "bandwidth": 1000, "baseUrl": "https://v"}],
            "audio": [{"codecs": "mp4a.40.2", "bandwidth": 128, "baseUrl": "https://a"}],
        },
    }
    appmod._bili_parse_cache["BV1xx411c7mD"] = (time.time(), meta, data)

    def boom(*a, **k):
        raise AssertionError("should not fetch on cache hit")

    monkeypatch.setattr(appmod, "bili_fetch_meta", boom)
    monkeypatch.setattr(appmod, "bili_fetch_playurl", boom)
    monkeypatch.setattr(appmod, "bili_stream_size", lambda url: 10)
    monkeypatch.setattr(appmod, "bili_download_any", lambda s, dest, *a: dest.write_bytes(b"ok"))
    monkeypatch.setattr(appmod, "run_ffmpeg", lambda cmd, *a, **k: (pathlib.Path(cmd[-1]).write_bytes(b"mp4"), 0, "")[1:])
    monkeypatch.setattr(appmod, "maybe_transcode_h264", lambda *a: None)

    job = {"id": "bc1", "bvid": "BV1xx411c7mD", "opt": {"id": "b720", "kind": "video", "height": 720},
           "stage": "queued", "stages": [], "progress": 0.0, "timings": {}, "owner": "kelvin"}
    out = appmod.bili_run_job(job)
    assert out.is_file() and out.name.endswith("[BV1xx411c7mD] [b720].mp4")
    assert job["info_cache"] == "hit"

    # 命中缓存但下载失败（疑似直链过期）→ 删缓存、重新拉取、仅重试一次
    for p in (tmp_path / "dl").iterdir():
        p.unlink()
    appmod._bili_parse_cache["BV1xx411c7mD"] = (time.time(), meta, data)
    fetch_calls = []
    fresh_data = {
        "timelength": 5000,
        "dash": {
            "video": [{"height": 720, "width": 1280, "codecs": "avc1.640028", "bandwidth": 1000, "baseUrl": "https://fresh-v"}],
            "audio": [{"codecs": "mp4a.40.2", "bandwidth": 128, "baseUrl": "https://fresh-a"}],
        },
    }

    monkeypatch.setattr(appmod, "bili_fetch_meta", lambda bv: (fetch_calls.append("meta"), meta)[1])
    monkeypatch.setattr(appmod, "bili_fetch_playurl", lambda bv, cid: (fetch_calls.append("play"), fresh_data)[1])

    def flaky_dl(s, dest, *a):
        if "fresh-" not in s["baseUrl"]:
            raise appmod.BiliCDNError("403 expired")
        dest.write_bytes(b"fresh")

    monkeypatch.setattr(appmod, "bili_download_any", flaky_dl)
    job2 = {"id": "bc2", "bvid": "BV1xx411c7mD", "opt": {"id": "b720", "kind": "video", "height": 720},
            "stage": "queued", "stages": [], "progress": 0.0, "timings": {}, "owner": "kelvin"}
    out2 = appmod.bili_run_job(job2)
    assert out2.is_file()
    assert fetch_calls == ["meta", "play"]
    assert job2["info_cache"] == "retry"
    assert "BV1xx411c7mD" not in appmod._bili_parse_cache

    # 再次失败时不会死循环（只重试一次）
    for p in (tmp_path / "dl").iterdir():
        p.unlink()
    appmod._bili_parse_cache["BV1xx411c7mD"] = (time.time(), meta, data)
    fetch_calls.clear()
    monkeypatch.setattr(appmod, "bili_download_any", lambda *a: (_ for _ in ()).throw(appmod.BiliCDNError("403")))
    job3 = {"id": "bc3", "bvid": "BV1xx411c7mD", "opt": {"id": "b720", "kind": "video", "height": 720},
            "stage": "queued", "stages": [], "progress": 0.0, "timings": {}, "owner": "kelvin"}
    with pytest.raises(appmod.BiliCDNError):
        appmod.bili_run_job(job3)
    assert fetch_calls == ["meta", "play"]
    assert job3["info_cache"] == "retry"


def test_bili_build_options_portrait_labels():
    def vid(w, h, codec, bw):
        return {"width": w, "height": h, "codecs": codec, "bandwidth": bw, "baseUrl": "x"}

    data = {
        "timelength": 100_000,
        "dash": {
            "video": [
                vid(1080, 1920, "avc1.640033", 1_500_000), vid(1080, 1920, "hev1.1.6.L120.90", 900_000),
                vid(720, 1280, "avc1.640028", 800_000),
                vid(480, 852, "avc1.64001F", 400_000),
            ],
            "audio": [{"codecs": "mp4a.40.2", "bandwidth": 130_000, "baseUrl": "a"}],
        },
    }
    opts = appmod.bili_build_options({"duration": 100}, data)
    assert [o["label"] for o in opts] == ["1080P", "720P", "480P", "仅音频", "仅音频"]  # 竖屏按短边；含 M4A + MP3
    assert opts[0]["height"] == 1920 and opts[0]["id"] == "b1920"          # 取流仍按真实高度
    assert opts[0]["size"] == 1_500_000 * 100 // 8                        # 优先 AVC
    v, a = appmod.bili_pick_streams(data, opts[0]["height"], False)
    assert v["codecs"].startswith("avc") and a["codecs"] == "mp4a.40.2"
