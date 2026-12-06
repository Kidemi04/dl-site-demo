"""模拟 CDN 低速、拒绝 Range 和截断；不访问 B站。"""
import pytest

import app as appmod


class Response:
    def __init__(self, body=b"0123456789", status=200, headers=None, before_chunk=None):
        self.body, self.status_code = body, status
        self.headers = headers or {}
        self.before_chunk = before_chunk

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise appmod.requests.HTTPError("HTTP error", response=self)

    def iter_content(self, chunk_size):
        if self.before_chunk:
            self.before_chunk()
        yield self.body


def test_permanent_http_failure_is_not_retried_four_times(monkeypatch, tmp_path):
    calls = []
    def get(*args, **kwargs):
        calls.append(kwargs)
        return Response(status=403)
    monkeypatch.setattr(appmod.requests, "get", get)
    monkeypatch.setattr(appmod.time, "sleep", lambda _: None)
    with pytest.raises(Exception):
        appmod._bili_fetch("https://cdn.example/file", tmp_path / "file", appmod.ByteCounter())
    assert len(calls) == 1


def test_slow_trickle_does_not_wait_for_entire_file(monkeypatch, tmp_path):
    clock = [0.0]
    def chunk():
        clock[0] += 9.0
    monkeypatch.setattr(appmod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(appmod.requests, "get", lambda *a, **k: Response(before_chunk=chunk))
    with pytest.raises(RuntimeError):
        appmod._bili_fetch("https://cdn.example/file", tmp_path / "file", appmod.ByteCounter())


def test_wrong_content_range_cannot_corrupt_other_segment(monkeypatch, tmp_path):
    dest = tmp_path / "file"
    dest.write_bytes(b"x" * 10)
    monkeypatch.setattr(appmod.requests, "get", lambda *a, **k:
                        Response(b"12345", 206, {"Content-Range": "bytes 0-4/10"}))
    with pytest.raises(Exception):
        appmod._bili_fetch("https://cdn.example/file", dest, appmod.ByteCounter(), 5, 9)
    assert dest.read_bytes() == b"x" * 10


def test_silent_short_body_is_not_reported_as_success(monkeypatch, tmp_path):
    monkeypatch.setattr(appmod.requests, "get", lambda *a, **k:
                        Response(b"123", 200, {"Content-Length": "10"}))
    monkeypatch.setattr(appmod.time, "sleep", lambda _: None)
    with pytest.raises(Exception):
        appmod._bili_fetch("https://cdn.example/file", tmp_path / "file", appmod.ByteCounter())


def test_fast_start_cannot_hide_later_slow_window(monkeypatch, tmp_path):
    clock = [0.0]
    class Trickle(Response):
        def iter_content(self, chunk_size):
            for at, body in [(1, b"x" * 1048576), (8, b"x" * 1048576), (17, b"x")]:
                clock[0] = at
                yield body
    monkeypatch.setattr(appmod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(appmod.requests, "get", lambda *a, **k: Trickle())
    with pytest.raises(appmod.BiliCDNError, match="持续低速"):
        appmod._bili_fetch("https://cdn.example/file", tmp_path / "file", appmod.ByteCounter())


def test_whole_file_request_sends_range_because_cdn_rejects_plain_get(monkeypatch, tmp_path):
    """B站 CDN 2026-12 起：不带 Range 的整文件请求 cosov 回 567、Akamai 回 403；带 bytes=0- 才回 206。"""
    def get(url, headers=None, **kwargs):
        if headers.get("Range") != "bytes=0-":
            return Response(status=567)
        return Response(b"0123456789", 206, {"Content-Range": "bytes 0-9/10"})
    monkeypatch.setattr(appmod.requests, "get", get)
    dest = tmp_path / "file"
    appmod._bili_fetch("https://cdn.example/file", dest, appmod.ByteCounter())
    assert dest.read_bytes() == b"0123456789"


def test_whole_file_still_accepts_200_when_cdn_ignores_range(monkeypatch, tmp_path):
    monkeypatch.setattr(appmod.requests, "get", lambda *a, **k: Response(b"0123456789", 200, {"Content-Length": "10"}))
    dest = tmp_path / "file"
    appmod._bili_fetch("https://cdn.example/file", dest, appmod.ByteCounter())
    assert dest.read_bytes() == b"0123456789"


def test_failed_segment_does_not_redownload_same_cdn_as_single(monkeypatch, tmp_path):
    calls = []
    def fetch(*args, **kwargs):
        calls.append(args)
        raise appmod.BiliCDNError("CDN HTTP 403")
    monkeypatch.setattr(appmod, "_bili_fetch", fetch)
    with pytest.raises(appmod.BiliCDNError):
        appmod.bili_stream_download("https://cdn.example/file", tmp_path / "file", 5 * 1048576, appmod.ByteCounter())
    assert calls and all(len(call) == 5 for call in calls)  # 只发分段，没有随后再跑一个全文件请求


def test_switches_to_backup_and_logs_host_without_signed_url(monkeypatch, tmp_path):
    logs, tried = [], []
    def download(url, dest, size, counter):
        tried.append(url)
        if "primary" in url:
            counter.add(3)
            raise appmod.BiliCDNError("CDN 持续低速")
        dest.write_bytes(b"backup")
        counter.add(6)
    monkeypatch.setattr(appmod, "bili_stream_download", download)
    monkeypatch.setattr(appmod, "_timing_log", logs.append)
    primary = "https://primary.bilivideo.com/v?token=private-signature"
    backup = "https://backup.bilivideo.com/v?token=another-signature"
    counter = appmod.ByteCounter()
    target = tmp_path / "file"
    appmod.bili_download_any({"baseUrl": primary, "backupUrl": [primary, backup]}, target, 6, counter, "job1")
    assert tried == [primary, backup]
    assert target.read_bytes() == b"backup" and counter.done == 6
    assert len(logs) == 2 and "primary.bilivideo.com" in logs[0] and "result=ok" in logs[1]
    assert "signature" not in " ".join(logs) and "?token=" not in " ".join(logs)
