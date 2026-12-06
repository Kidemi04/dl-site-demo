"""#12 B站下载：探测 bug 修复 + CDN 对冲 + 坏节点记忆测试。"""
import time

import app as appmod


def _reset_bad_hosts():
    with appmod._bili_bad_hosts_lock:
        appmod._bili_bad_hosts.clear()


def test_bili_fallback_node_gets_segmented_download(tmp_path, monkeypatch):
    _reset_bad_hosts()
    size = 8 * 1048576  # 8MB >= 4MB 触发分段下载

    class FakeResp:
        def __init__(self, status_code, headers=None):
            self.status_code = status_code
            self.headers = headers or {}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_get(url, **kw):
        if "node1" in url:
            return FakeResp(403)
        return FakeResp(206, {"Content-Range": f"bytes 0-0/{size}"})

    monkeypatch.setattr(appmod.requests, "get", fake_get)

    seen_calls = []

    def fake_stream_download(url, dest, sz, counter, parts=appmod.BILI_PARTS):
        seen_calls.append((url, sz))
        dest.write_bytes(b"ok")

    monkeypatch.setattr(appmod, "bili_stream_download", fake_stream_download)

    stream = {
        "baseUrl": "https://node1.bilivideo.com/v.m4s",
        "backupUrl": ["https://node2.bilivideo.com/v.m4s"],
    }
    dest = tmp_path / "v.m4s"
    appmod.bili_download_any(stream, dest, 0, appmod.ByteCounter(), "j1")

    assert seen_calls == [("https://node2.bilivideo.com/v.m4s", size)]
    assert dest.read_bytes() == b"ok"


def test_bili_hedge_picks_fastest_when_primary_slow(tmp_path, monkeypatch):
    _reset_bad_hosts()
    monkeypatch.setattr(appmod, "BILI_HEDGE_WAIT_S", 0.05)

    def fake_size(url):
        if "slow" in url:
            time.sleep(0.25)
            return 5 * 1048576
        return 5 * 1048576

    monkeypatch.setattr(appmod, "bili_stream_size", fake_size)
    picked = appmod._bili_probe_hedged(
        ["https://slow.bilivideo.com/v.m4s", "https://fast.bilivideo.com/v.m4s"],
        hedge_wait_s=0.05,
    )
    assert picked[0][0] == "https://fast.bilivideo.com/v.m4s"
    assert picked[0][1] == 5 * 1048576


def test_bili_bad_host_memory_deprioritizes_failed_host(monkeypatch):
    _reset_bad_hosts()
    stream = {
        "baseUrl": "https://bad.bilivideo.com/v.m4s",
        "backupUrl": [
            "https://good.bilivideo.com/v.m4s",
            "https://cdn.akamaized.net/v.m4s",
        ],
    }
    assert appmod.bili_stream_urls(stream) == [
        "https://bad.bilivideo.com/v.m4s",
        "https://good.bilivideo.com/v.m4s",
        "https://cdn.akamaized.net/v.m4s",
    ]
    appmod._bili_mark_bad_host("bad.bilivideo.com")
    assert appmod.bili_stream_urls(stream) == [
        "https://good.bilivideo.com/v.m4s",
        "https://bad.bilivideo.com/v.m4s",
        "https://cdn.akamaized.net/v.m4s",
    ]
    _reset_bad_hosts()
