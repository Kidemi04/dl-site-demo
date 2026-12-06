"""转码后端切换（Lambda / 本地）测试：mock 掉网络和 ffmpeg，不需要 AWS。

运行：venv/bin/python -m pytest tests/test_transcode.py -v
"""
import importlib.util
import json
import shutil
import subprocess
import pathlib
import sys
import time
import threading

import pytest

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import app as appmod

_spec = importlib.util.spec_from_file_location("transcode_handler", BASE / "infra" / "transcode" / "src" / "handler.py")
handler = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(handler)


def _job():
    return {"id": "t1", "stage": "queued", "stages": [], "progress": 0.0, "timings": {}, "transcode": None}


@pytest.fixture
def vp9(tmp_path, monkeypatch):
    """假装 ffprobe 说这是 VP9，时长 10 秒。"""
    src = tmp_path / "clip.mp4"
    src.write_bytes(b"vp9-original")

    class P:
        stdout = json.dumps({"streams": [{"codec_name": "vp9"}], "format": {"duration": "10"}}).encode()

    monkeypatch.setattr(appmod.subprocess, "run", lambda *a, **k: P())
    return src


def _fake_local(result: bool, calls: list):
    def f(path, tmp, duration, job, *a):
        calls.append("local")
        if result:
            tmp.write_bytes(b"h264-local")
        return result
    return f


def _fake_lambda(result, calls: list):
    def f(path, tmp, duration, job, **kw):
        calls.append("lambda")
        if isinstance(result, Exception):
            raise result
        if result:
            tmp.write_bytes(b"h264-lambda")
        return result
    return f


def _setup(monkeypatch, mode, lam, local, configured=True, tmp_path=None):
    calls = []
    monkeypatch.setattr(appmod, "TRANSCODE_MODE", mode)
    monkeypatch.setattr(appmod, "TRANSCODE_URL", "https://example.lambda-url" if configured else "")
    secret = tmp_path / ".transcode_secret"
    if configured:
        secret.write_text("s")
    monkeypatch.setattr(appmod, "TRANSCODE_SECRET_FILE", secret)
    monkeypatch.setattr(appmod, "_transcode_lambda", _fake_lambda(lam, calls))
    monkeypatch.setattr(appmod, "_transcode_local", _fake_local(local, calls))
    monkeypatch.setattr(appmod, "_timing_log", lambda line: None)
    return calls


def test_local_mode_never_calls_lambda(vp9, monkeypatch, tmp_path):
    calls = _setup(monkeypatch, "local", True, True, tmp_path=tmp_path)
    job = _job()
    appmod.maybe_transcode_h264(vp9, job)
    assert calls == ["local"]
    assert vp9.read_bytes() == b"h264-local"
    assert job["transcode"] == "local"


def test_auto_uses_lambda_when_configured(vp9, monkeypatch, tmp_path):
    calls = _setup(monkeypatch, "auto", True, True, tmp_path=tmp_path)
    appmod.maybe_transcode_h264(vp9, _job())
    assert calls == ["lambda"]
    assert vp9.read_bytes() == b"h264-lambda"
    assert not vp9.with_name("clip.h264.mp4").exists()


def test_auto_without_config_goes_local(vp9, monkeypatch, tmp_path):
    calls = _setup(monkeypatch, "auto", True, True, configured=False, tmp_path=tmp_path)
    appmod.maybe_transcode_h264(vp9, _job())
    assert calls == ["local"]


def test_auto_falls_back_to_local_on_lambda_error(vp9, monkeypatch, tmp_path):
    calls = _setup(monkeypatch, "auto", RuntimeError("boom"), True, tmp_path=tmp_path)
    job = _job()
    appmod.maybe_transcode_h264(vp9, job)
    assert calls == ["lambda", "local"]
    assert vp9.read_bytes() == b"h264-local"
    assert job["transcode"] == "lambda→local"


def test_lambda_mode_failure_keeps_original(vp9, monkeypatch, tmp_path):
    calls = _setup(monkeypatch, "lambda", RuntimeError("boom"), True, tmp_path=tmp_path)
    job = _job()
    appmod.maybe_transcode_h264(vp9, job)
    assert calls == ["lambda"]
    assert vp9.read_bytes() == b"vp9-original"
    assert job["transcode"].startswith("lambda-failed")


def test_h264_source_is_untouched(tmp_path, monkeypatch):
    src = tmp_path / "ok.mp4"
    src.write_bytes(b"h264")

    class P:
        stdout = json.dumps({"streams": [{"codec_name": "h264"}], "format": {"duration": "5"}}).encode()

    monkeypatch.setattr(appmod.subprocess, "run", lambda *a, **k: P())
    calls = _setup(monkeypatch, "auto", True, True, tmp_path=tmp_path)
    appmod.maybe_transcode_h264(src, _job())
    assert calls == []


def test_signature_matches_lambda_handler():
    secret, ts, body = b"k" * 32, str(int(time.time())), b'{"action":"upload"}'
    sig = appmod.transcode_sign(secret, ts, body)
    assert sig == handler.sign(secret, ts, body)
    assert handler.verify(secret, ts, sig, body, time.time())


@pytest.mark.parametrize("ts_shift,sig_ok,body_ok", [(-400, True, True), (0, False, True), (0, True, False)])
def test_handler_rejects_bad_requests(ts_shift, sig_ok, body_ok):
    secret, now = b"k" * 32, time.time()
    ts = str(int(now) + ts_shift)
    body = b'{"action":"upload"}'
    sig = handler.sign(secret if sig_ok else b"wrong", ts, body)
    assert not handler.verify(secret, ts, sig, body if body_ok else b'{"action":"x"}', now)


def test_handler_403_without_signature(monkeypatch):
    monkeypatch.setattr(handler, "_secret", b"k" * 32)
    monkeypatch.setattr(handler, "_secret_at", time.time())
    resp = handler.lambda_handler({"body": '{"action":"upload"}', "headers": {}}, None)
    assert resp["statusCode"] == 403


def test_transcode_lambda_flow_with_fake_http(tmp_path, monkeypatch):
    """真实的 _transcode_lambda：签名请求 → 预签名 PUT（带长度、读完整个文件）→ 远端 → 下载。"""
    src, tmp = tmp_path / "a.mp4", tmp_path / "a.h264.mp4"
    src.write_bytes(b"x" * (3 << 20))
    secret = tmp_path / ".transcode_secret"
    secret.write_text("k" * 64)
    monkeypatch.setattr(appmod, "TRANSCODE_SECRET_FILE", secret)
    monkeypatch.setattr(appmod, "TRANSCODE_URL", "https://fn.example")
    seen = {}

    class R:
        def __init__(self, data=None, content=b""):
            self.data, self.content = data, content
            self.headers = {"Content-Length": str(len(content))}

        def raise_for_status(self):
            pass

        def json(self):
            return self.data

        def iter_content(self, n):
            yield self.content

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    def post(url, data, timeout, headers):
        assert handler.verify(b"k" * 64, headers["X-Ts"], headers["X-Sig"], data, time.time())
        req = json.loads(data)
        if req["action"] == "upload":
            return R({"key": "in/" + "0" * 32 + ".mp4", "put_url": "https://s3/put"})
        seen["duration"] = req["duration"]
        return R({"get_url": "https://s3/get", "secs": 1.2})

    def put(url, data, timeout):
        seen["len"] = len(data)
        body = b""
        while True:
            c = data.read(1 << 20)
            if not c:
                break
            body += c
        seen["body"] = len(body)
        return R()

    monkeypatch.setattr(appmod.requests, "post", post)
    monkeypatch.setattr(appmod.requests, "put", put)
    monkeypatch.setattr(appmod.requests, "get", lambda url, stream, timeout: R(content=b"h264-out"))
    job = _job()
    assert appmod._transcode_lambda(src, tmp, 10.0, job) is True
    assert tmp.read_bytes() == b"h264-out"
    assert seen == {"len": 3 << 20, "body": 3 << 20, "duration": 10.0}
    assert job["transcode"].startswith("lambda(") and job["progress"] > 0


# ------------------------------------------------------------------ 分段并行（D）+ 编码参数（A）
def test_x264_args_match_lambda_handler():
    assert appmod.X264_ARGS == handler.X264_ARGS
    assert "veryfast" in appmod.X264_ARGS
    assert "-maxrate" in appmod.X264_ARGS
    assert "yuv420p" in appmod.X264_ARGS


def test_build_segment_cmd():
    first = handler.build_segment_cmd("in.mp4", "o.ts", 0, 600, 24.0)
    assert "-ss" not in first and first[first.index("-frames:v") + 1] == "600"
    mid = handler.build_segment_cmd("in.mp4", "o.ts", 600, 600, 24.0)
    assert mid[mid.index("-ss") + 1] == "25.000000" and mid.index("-ss") < mid.index("-i")   # 输入端 seek
    last = handler.build_segment_cmd("in.mp4", "o.ts", 1200, 0, 24.0)
    assert "-frames:v" not in last and "-an" in last and last[-3:] == ["-f", "mpegts", "o.ts"]
    scaled = handler.build_segment_cmd("in.mp4", "o.ts", 0, 10, 24.0, "-2:1080")
    assert scaled[scaled.index("-vf") + 1] == "scale=-2:1080"
    bad = handler.build_segment_cmd("in.mp4", "o.ts", 0, 10, 24.0, "iw:ih;rm -rf /")
    assert "-vf" not in bad                                          # 不合法的 scale 直接忽略

    sub_first = handler.build_segment_cmd("in.mp4", "o.ts", 0, 600, 24.0, None, "/tmp/sub.ass")
    vf_first = sub_first[sub_first.index("-vf") + 1]
    assert "ass=filename=/tmp/sub.ass" in vf_first and "setpts=" not in vf_first

    sub_mid = handler.build_segment_cmd("in.mp4", "o.ts", 600, 600, 24.0, "-2:1080", "/tmp/sub.ass")
    vf_mid = sub_mid[sub_mid.index("-vf") + 1]
    assert vf_mid.startswith("scale=-2:1080,setpts=PTS+25.000000/TB,ass=filename=/tmp/sub.ass")
    assert vf_mid.endswith(",setpts=PTS-STARTPTS")


@pytest.mark.parametrize("payload", [
    {"action": "segment", "key": "in/" + "0" * 32 + ".mp4", "idx": 99, "start_frame": 0, "frames": 1, "fps": 30},
    {"action": "segment", "key": "../etc/passwd", "idx": 0, "start_frame": 0, "frames": 1, "fps": 30},
    {"action": "segment", "key": "in/" + "0" * 32 + ".mp4", "idx": 0, "start_frame": -5, "frames": 1, "fps": 30},
    {"action": "segment", "key": "in/" + "0" * 32 + ".mp4", "idx": 0, "start_frame": 0, "frames": 1, "fps": 0},
    {"action": "cleanup", "key": "in/" + "0" * 32 + ".mp4", "n": 500},
])
def test_handler_rejects_bad_segment_requests(monkeypatch, payload):
    import types
    secret = b"k" * 32
    monkeypatch.setattr(handler, "_secret", secret)
    monkeypatch.setattr(handler, "_secret_at", time.time())
    # 本地 / CI 没装 boto3：塞一个假的，参数校验在碰到 S3 之前就该返回 400
    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=lambda *a, **k: object()))
    monkeypatch.setitem(sys.modules, "botocore", types.SimpleNamespace())
    monkeypatch.setitem(sys.modules, "botocore.config", types.SimpleNamespace(Config=lambda **k: None))
    body = json.dumps(payload).encode()
    ts = str(int(time.time()))
    ev = {"body": body.decode(), "headers": {"X-Ts": ts, "X-Sig": handler.sign(secret, ts, body)}}
    assert handler.lambda_handler(ev, None)["statusCode"] == 400


def _seg_env(tmp_path, monkeypatch):
    secret = tmp_path / ".transcode_secret"
    secret.write_text("k" * 64)
    monkeypatch.setattr(appmod, "TRANSCODE_SECRET_FILE", secret)
    monkeypatch.setattr(appmod, "TRANSCODE_URL", "https://fn.example")
    monkeypatch.setattr(appmod, "WORK_DIR", tmp_path)
    monkeypatch.setattr(appmod.time, "sleep", lambda s: None)
    src, tmp = tmp_path / "a.mp4", tmp_path / "a.h264.mp4"
    src.write_bytes(b"x" * 1000)

    class R:
        status_code = 200

        def raise_for_status(self):
            pass

    monkeypatch.setattr(appmod.requests, "put", lambda url, data, timeout: (data.read(), R())[1])
    monkeypatch.setattr(appmod, "_download",
                        lambda url, dest, on_progress=None: pathlib.Path(dest).write_bytes(url.encode()))
    return src, tmp


UPLOAD = {"key": "in/" + "0" * 32 + ".mp4", "put_url": "https://s3/put"}


def test_segments_all_succeed_and_concat(tmp_path, monkeypatch):
    src, tmp = _seg_env(tmp_path, monkeypatch)
    calls, concat = [], {}

    def call(secret, payload, timeout):
        calls.append(payload["action"])
        if payload["action"] == "upload":
            return UPLOAD
        if payload["action"] == "segment":
            return {"get_url": f"seg{payload['idx']}", "secs": 1.0}
        return {}

    def fake_concat(files, source, dest):
        concat["order"] = [pathlib.Path(f).read_text() for f in files]
        dest.write_bytes(b"h264")
        return True

    monkeypatch.setattr(appmod, "_lambda_call", call)
    monkeypatch.setattr(appmod, "concat_segments", fake_concat)
    job = _job()
    assert appmod._transcode_lambda(src, tmp, 200.0, job, fps=24.0) is True
    n = len(appmod.plan_segments(200.0, 24.0))
    assert calls.count("segment") == n and "transcode" not in calls and calls[-1] == "cleanup"
    assert concat["order"] == [f"seg{i}" for i in range(n)]          # 按顺序拼接
    assert job["transcode"].startswith(f"lambda×{n}(")


def test_segment_download_overlaps_encoding(tmp_path, monkeypatch):
    src, tmp = _seg_env(tmp_path, monkeypatch)
    downloaded = threading.Event()

    def call(secret, payload, timeout):
        if payload["action"] == "upload":
            return UPLOAD
        if payload["action"] == "segment":
            if payload["idx"] == 1:
                assert downloaded.wait(5), "第一段应在其他段仍编码时下载"
            return {"get_url": f"seg{payload['idx']}", "secs": 1.0}
        return {}

    def download(url, dest, on_progress=None):
        dest.write_text(url)
        if url == "seg0":
            downloaded.set()

    def concat(files, source, dest):
        assert [f.read_text() for f in files] == [f"seg{i}" for i in range(len(files))]
        dest.write_bytes(b"ok")
        return True

    monkeypatch.setattr(appmod, "_lambda_call", call)
    monkeypatch.setattr(appmod, "_download", download)
    monkeypatch.setattr(appmod, "concat_segments", concat)
    job = _job()
    assert appmod._transcode_lambda(src, tmp, 200.0, job, fps=24.0)
    assert downloaded.is_set() and "down_tail=" in job["transcode"]


def test_segment_download_failure_falls_back_to_single(tmp_path, monkeypatch):
    src, tmp = _seg_env(tmp_path, monkeypatch)

    def call(secret, payload, timeout):
        if payload["action"] == "upload":
            return UPLOAD
        return {"get_url": "single" if payload["action"] == "transcode" else "seg", "secs": 1.0}

    def download(url, dest, on_progress=None):
        if url == "seg":
            raise ConnectionError("download interrupted")
        dest.write_bytes(b"ok")

    monkeypatch.setattr(appmod, "_lambda_call", call)
    monkeypatch.setattr(appmod, "_download", download)
    job = _job()
    assert appmod._transcode_lambda(src, tmp, 200.0, job, fps=24.0)
    assert tmp.read_bytes() == b"ok" and job["transcode"].endswith("·seg-fallback")
    assert not list(tmp_path.glob("seg-*"))


def test_segment_retry_then_success(tmp_path, monkeypatch):
    src, tmp = _seg_env(tmp_path, monkeypatch)
    failed = set()

    def call(secret, payload, timeout):
        if payload["action"] == "upload":
            return UPLOAD
        if payload["action"] == "segment":
            if payload["idx"] == 1 and 1 not in failed:
                failed.add(1)
                raise ConnectionError("blip")
            return {"get_url": f"seg{payload['idx']}", "secs": 1.0}
        return {}

    monkeypatch.setattr(appmod, "_lambda_call", call)
    monkeypatch.setattr(appmod, "concat_segments", lambda f, s, d: (d.write_bytes(b"ok"), True)[1])
    assert appmod._transcode_lambda(src, tmp, 200.0, _job(), fps=24.0) is True
    assert failed == {1}


def test_segment_failure_falls_back_to_single(tmp_path, monkeypatch):
    src, tmp = _seg_env(tmp_path, monkeypatch)
    calls = []

    def call(secret, payload, timeout):
        calls.append(payload["action"])
        if payload["action"] == "upload":
            return UPLOAD
        if payload["action"] == "segment":
            raise ConnectionError("down")
        if payload["action"] == "transcode":
            return {"get_url": "single", "secs": 9.0}
        return {}

    monkeypatch.setattr(appmod, "_lambda_call", call)
    job = _job()
    assert appmod._transcode_lambda(src, tmp, 200.0, job, fps=24.0) is True
    assert "transcode" in calls and tmp.read_bytes() == b"single"
    assert job["transcode"].endswith("·seg-fallback")


def test_short_video_uses_single_call(tmp_path, monkeypatch):
    src, tmp = _seg_env(tmp_path, monkeypatch)
    calls = []

    def call(secret, payload, timeout):
        calls.append(payload["action"])
        return UPLOAD if payload["action"] == "upload" else {"get_url": "single", "secs": 1}

    monkeypatch.setattr(appmod, "_lambda_call", call)
    assert appmod._transcode_lambda(src, tmp, 3.0, _job(), fps=30.0) is True
    assert calls == ["upload", "transcode"]


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="需要 ffmpeg")
def test_concat_segments_real_ffmpeg(tmp_path):
    """真实拼接：3 段同参数编码的 ts + 源文件音轨 → 帧数 = 各段之和，时长和源一致（音画同步）。"""
    ff = ["ffmpeg", "-v", "error", "-y"]
    src = tmp_path / "src.mp4"
    subprocess.run(ff + ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24:duration=6",
                         "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
                         "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", str(src)], check=True)
    files = []
    for i, start in enumerate((0, 48, 96)):
        cmd = handler.build_segment_cmd(str(src), str(tmp_path / f"{i}.ts"), start, 0 if i == 2 else 48, 24.0)
        cmd[0] = "ffmpeg"
        subprocess.run(cmd, check=True)
        files.append(tmp_path / f"{i}.ts")
    out = tmp_path / "out.mp4"
    assert appmod.concat_segments(files, src, out)

    def probe(entries, extra=()):
        r = subprocess.run(["ffprobe", "-v", "error", *extra, "-show_entries", entries, "-of", "csv=p=0", str(out)],
                           capture_output=True, text=True, check=True)
        return r.stdout.strip()

    assert int(probe("stream=nb_read_frames", ("-count_frames", "-select_streams", "v:0"))) == 144
    assert abs(float(probe("format=duration")) - 6.0) < 0.2
    streams = probe("stream=codec_name,codec_type")
    assert "h264,video" in streams and "aac,audio" in streams

    # 非 AAC 音轨（flac）在拼接时自动转为 AAC
    src_flac = tmp_path / "src_flac.mkv"
    subprocess.run(ff + ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24:duration=2",
                         "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                         "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "flac", "-shortest", str(src_flac)], check=True)
    out_aac = tmp_path / "out_aac.mp4"
    assert appmod.concat_segments(files[:1], src_flac, out_aac, audio_codec="flac")
    r_aud = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,codec_type", "-of", "csv=p=0", str(out_aac)],
                           capture_output=True, text=True, check=True)
    assert "aac,audio" in r_aud.stdout


@pytest.mark.parametrize("admin,expected", [(False, "-2:1080"), (True, None)])
def test_member_4k_is_scaled_to_1080_server_side(tmp_path, monkeypatch, admin, expected):
    src = tmp_path / "4k.mp4"
    src.write_bytes(b"vp9")
    seen = {}
    monkeypatch.setattr(appmod, "probe_video",
                        lambda p: {"codec": "vp9", "width": 3840, "height": 2160, "fps": 30.0, "duration": 60.0})
    monkeypatch.setattr(appmod, "is_admin_user", lambda name: admin)
    monkeypatch.setattr(appmod, "TRANSCODE_MODE", "lambda")

    def fake_lambda(path, tmp, duration, job, **kw):
        seen.update(kw)
        tmp.write_bytes(b"h264")
        return True

    monkeypatch.setattr(appmod, "_transcode_lambda", fake_lambda)
    appmod.maybe_transcode_h264(src, _job())
    assert seen["scale"] == expected
    # 自我校准 / 切段用的是输出像素：缩放后约为原来的 1/4
    full = 3840 * 2160 * 60 * 30
    assert seen["px"] == (full / 4 if expected else full)


def test_transcode_lambda_with_ass_checks_capability_and_sends_ass(tmp_path, monkeypatch):
    src, tmp = _seg_env(tmp_path, monkeypatch)
    ass = tmp_path / "burn.ass"
    ass.write_text("[Script Info]\nTitle: test\n", encoding="utf-8")

    # 1) 旧版 Lambda 未声明 ass 能力 → 上传前即拒绝并抛错，供上层回退本地烧录
    put_called = []
    monkeypatch.setattr(appmod.requests, "put", lambda *a, **k: put_called.append(True))
    monkeypatch.setattr(appmod, "_lambda_call", lambda secret, payload, timeout: UPLOAD)
    with pytest.raises(RuntimeError, match="ass capability"):
        appmod._transcode_lambda(src, tmp, 200.0, _job(), fps=24.0, ass_path=ass)
    assert put_called == []

    # 2) 新版 Lambda 返回 caps=["ass", "audio_transcode"] → 正常分段并行传 ass
    class R:
        status_code = 200

        def raise_for_status(self):
            pass

    monkeypatch.setattr(appmod.requests, "put", lambda url, data, timeout: (data.read(), R())[1])
    seen_payloads = []

    def call_with_caps(secret, payload, timeout):
        seen_payloads.append(payload)
        if payload["action"] == "upload":
            return {**UPLOAD, "caps": ["ass", "audio_transcode"]}
        if payload["action"] == "segment":
            return {"get_url": f"seg{payload['idx']}", "secs": 1.0}
        return {}

    monkeypatch.setattr(appmod, "_lambda_call", call_with_caps)
    monkeypatch.setattr(appmod, "concat_segments", lambda f, s, d, **kw: (d.write_bytes(b"ok"), True)[1])
    assert appmod._transcode_lambda(src, tmp, 200.0, _job(), fps=24.0, ass_path=ass, audio_codec="flac") is True
    seg_payloads = [p for p in seen_payloads if p["action"] == "segment"]
    assert seg_payloads and all(p.get("ass") == "[Script Info]\nTitle: test\n" for p in seg_payloads)


def test_handler_upload_returns_caps_and_rejects_bad_ass(monkeypatch):
    import types
    secret = b"k" * 32
    monkeypatch.setattr(handler, "_secret", secret)
    monkeypatch.setattr(handler, "_secret_at", time.time())

    class FakeS3:
        def generate_presigned_url(self, *a, **k):
            return "https://s3/put"

    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=lambda *a, **k: FakeS3()))
    monkeypatch.setitem(sys.modules, "botocore", types.SimpleNamespace())
    monkeypatch.setitem(sys.modules, "botocore.config", types.SimpleNamespace(Config=lambda **k: None))

    def invoke(payload):
        body = json.dumps(payload).encode()
        ts = str(int(time.time()))
        ev = {"body": body.decode(), "headers": {"X-Ts": ts, "X-Sig": handler.sign(secret, ts, body)}}
        return handler.lambda_handler(ev, None)

    up_resp = invoke({"action": "upload"})
    assert up_resp["statusCode"] == 200
    assert set(json.loads(up_resp["body"])["caps"]) >= {"ass", "audio_transcode"}

    bad_empty = invoke({"action": "transcode", "key": "in/" + "0" * 32 + ".mp4", "ass": ""})
    assert bad_empty["statusCode"] == 400
    bad_seg = invoke({"action": "segment", "key": "in/" + "0" * 32 + ".mp4", "idx": 0, "start_frame": 0, "frames": 10, "fps": 24, "ass": "x" * (handler.MAX_ASS_BYTES + 1)})
    assert bad_seg["statusCode"] == 400


def test_seg_max_within_lambda_limit():
    # app 切的段数不能超过 Lambda 接受的上限，否则多出来的段会被 400 拒绝、整体退回单次转码
    assert appmod.SEG_MAX == 32
    assert handler.MAX_SEGMENTS == 32
    assert appmod.LAMBDA_CONCURRENCY == 96
    assert appmod.SEG_MAX <= handler.MAX_SEGMENTS


def test_build_segment_cmd_http_reconnect_and_seek():
    cmd = handler.build_segment_cmd("https://s3.example/in.mp4?sig=1", "o.ts", 600, 300, 30.0)
    assert "-reconnect" in cmd and cmd[cmd.index("-reconnect") + 1] == "1"
    assert "-reconnect_streamed" in cmd and cmd[cmd.index("-reconnect_streamed") + 1] == "1"
    assert cmd.index("-reconnect") < cmd.index("-ss") < cmd.index("-i")


def test_segment_uses_presigned_get_url_instead_of_download_file(tmp_path, monkeypatch):
    seen = {"download_called": False, "cmd": None}

    class FakeS3:
        def download_file(self, *a, **k):
            seen["download_called"] = True
            raise AssertionError("should not download whole file")

        def generate_presigned_url(self, op, Params=None, ExpiresIn=None):
            return f"https://s3.example/{Params['Key']}?op={op}"

        def upload_file(self, local, bucket, key):
            seen["uploaded"] = (local, key)

    def fake_run(cmd, **kw):
        seen["cmd"] = list(cmd)
        dst = pathlib.Path(cmd[-1])
        dst.write_bytes(b"ts-segment")

        class P:
            returncode = 0
            stderr = b""
        return P()

    monkeypatch.setattr(handler.subprocess, "run", fake_run)
    # 避免写 /tmp（Windows 兼容）
    monkeypatch.setattr(handler, "BUCKET", "test-bucket")
    orig_join = handler.build_segment_cmd

    def wrapped_cmd(src, dst, *a, **k):
        return orig_join(src, str(tmp_path / "seg-0.ts"), *a, **k)

    monkeypatch.setattr(handler, "build_segment_cmd", wrapped_cmd)
    # 统一将 /tmp/seg-0.ts 映射到 tmp_path（Windows 与 Linux 行为一致）
    real_exists = handler.os.path.exists
    real_getsize = handler.os.path.getsize
    real_remove = handler.os.remove
    win_dst = str(tmp_path / "seg-0.ts")
    monkeypatch.setattr(handler.os.path, "exists", lambda p: real_exists(win_dst) if p == "/tmp/seg-0.ts" else real_exists(p))
    monkeypatch.setattr(handler.os.path, "getsize", lambda p: real_getsize(win_dst) if p == "/tmp/seg-0.ts" else real_getsize(p))
    monkeypatch.setattr(handler.os, "remove", lambda p: real_remove(win_dst) if p == "/tmp/seg-0.ts" else real_remove(p))

    resp = handler._segment(FakeS3(), "in/" + "0" * 32 + ".mp4", 0, 300, 300, 30.0)
    assert resp["statusCode"] == 200
    assert seen["download_called"] is False
    assert seen["cmd"][seen["cmd"].index("-i") + 1].startswith("https://s3.example/in/")
    assert "-reconnect" in seen["cmd"]
