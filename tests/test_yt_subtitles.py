"""YouTube VRC 字幕选择、滚动去重、DeepSeek 翻译与双语烧录测试（里程碑 2）。"""
import asyncio
import json
import pathlib
import shutil
import subprocess
import sys
import threading

import pytest
from fastapi.testclient import TestClient

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import app as appmod  # noqa: E402
import subtitles as submod  # noqa: E402

AUTH_FILE = BASE / "auth.json"
PW_FILE = BASE / ".auth_password"
USERS_FILE = BASE / "users.json"
OWNERS_FILE = BASE / ".owners.json"
PW_KEY_FILE = BASE / ".pw_key"
DS_KEY_FILE = BASE / ".deepseek_key"


@pytest.fixture(scope="module", autouse=True)
def _backup_state():
    paths = [AUTH_FILE, PW_FILE, USERS_FILE, OWNERS_FILE, PW_KEY_FILE, DS_KEY_FILE]
    backups = {p: (p.read_bytes() if p.exists() else None) for p in paths}
    try:
        yield
    finally:
        for p, data in backups.items():
            try:
                if data is None:
                    p.unlink(missing_ok=True)
                else:
                    p.write_bytes(data)
                    p.chmod(0o600)
            except Exception as e:
                print(f"WARN restore {p.name}: {e}", file=sys.stderr)
        appmod.jobs.clear()


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    vrc = tmp_path / "vrc"
    work = tmp_path / "work"
    dl = tmp_path / "downloads"
    vrc.mkdir()
    work.mkdir()
    dl.mkdir()
    monkeypatch.setattr(appmod, "VRC_DIR", vrc)
    monkeypatch.setattr(appmod, "WORK_DIR", work)
    monkeypatch.setattr(appmod, "DL_DIR", dl)
    monkeypatch.setattr(appmod, "DEEPSEEK_KEY_FILE", tmp_path / ".deepseek_key")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    appmod._login_fails.clear()
    appmod._guest_fails.clear()
    appmod.jobs.clear()
    yield


def _admin_client():
    c = TestClient(appmod.app)
    pw = PW_FILE.read_text().strip()
    r = c.post("/api/login", json={"password": pw})
    assert r.status_code == 200, r.text
    return c


def _guest_client():
    c = TestClient(appmod.app)
    r = c.post("/api/guest/verify", json={"answer": appmod.DL_GUEST_ANSWER})
    assert r.status_code == 200, r.text
    return c


def test_extract_yt_subtitle_tracks_filtering_and_ordering():
    noise_auto = {f"lang-{i}": [{"name": f"Lang {i}", "ext": "vtt"}] for i in range(150)}
    noise_auto["en-orig"] = [{"name": "English (auto)", "ext": "vtt"}]
    noise_auto["live_chat"] = [{"name": "Live Chat", "ext": "json"}]
    info = {
        "language": "en",
        "subtitles": {
            "ja": [{"name": "Japanese", "ext": "vtt"}],
            "en": [{"name": "English", "ext": "vtt"}],
            "zh-Hans": [{"name": "Chinese (Simplified)", "ext": "vtt"}],
            "live_chat": [{"name": "Live Chat", "ext": "json"}],
            "empty": [],
        },
        "automatic_captions": noise_auto,
    }
    tracks = submod.extract_yt_subtitle_tracks(info)
    assert [(t["lang"], t["auto"]) for t in tracks] == [
        ("zh-Hans", False),
        ("en", False),
        ("ja", False),
        ("en-orig", True),
    ]
    assert tracks[0]["is_zh"] is True and tracks[1]["is_zh"] is False

    # 无 -orig 或 language 字段时按优先语言兜底，最多 3 条
    fallback = submod.extract_yt_subtitle_tracks({
        "automatic_captions": {
            "fr": [{"name": "French"}], "en": [{"name": "English"}],
            "ja": [{"name": "Japanese"}], "ko": [{"name": "Korean"}], "zh": [{"name": "Chinese"}],
        }
    })
    assert len(fallback) == 3
    assert [t["lang"] for t in fallback] == ["zh", "en", "ja"]


def test_parse_srt_and_dedupe_rolling_cues():
    srt = (
        "\ufeff1\r\n00:00:01,000 --> 00:00:03,000\r\n<i>Line A</i>\r\n{\\an8}Line B\r\n\r\n"
        "2\r\n00:00:03,000 --> 00:00:05,000\r\nLine B\r\nLine C\r\n\r\n"
        "3\r\n00:00:05,000 --> 00:00:07,000\r\nLine C\r\n\r\n"
        "4\r\n00:00:07,500 --> 00:00:09,000\r\nLine D\r\n\r\n"
        "5\r\n00:00:09,000 --> 00:00:11,000\r\nLine D\r\n"
    )
    cues = submod.parse_srt_cues(srt)
    assert len(cues) == 5
    assert cues[0]["text"] == "Line A\nLine B"

    deduped = submod.dedupe_rolling_cues(cues)
    assert [(c["start"], c["end"], c["text"]) for c in deduped] == [
        ("00:00:01,000", "00:00:03,000", "Line A\nLine B"),
        ("00:00:03,000", "00:00:07,000", "Line C"),
        ("00:00:07,500", "00:00:11,000", "Line D"),
    ]
    assert [c["index"] for c in deduped] == [1, 2, 3]


def test_parse_vtt_word_cues_sync_and_no_overlap():
    vtt = (
        "WEBVTT\nKind: captions\nLanguage: en\n\n"
        "00:00:00.040 --> 00:00:02.200 align:start position:0%\n"
        "it<00:00:00.280><c> was</c><00:00:00.480><c> 15</c><00:00:00.840><c> minutes.</c>\n\n"
        "00:00:02.200 --> 00:00:02.210 align:start position:0%\n"
        "it was 15 minutes.\n\n"
        "00:00:02.210 --> 00:00:04.100 align:start position:0%\n"
        "it was 15 minutes.\n"
        "until<00:00:02.450><c> our</c><00:00:02.700><c> flight</c><00:00:03.000><c> back</c>\n\n"
        "00:00:04.100 --> 00:00:04.110 align:start position:0%\n"
        "until our flight back\n\n"
        "00:00:04.110 --> 00:00:06.500 align:start position:0%\n"
        "until our flight back\n"
        "from<00:00:04.350><c> China</c><00:00:05.600><c> arrived</c><00:00:05.900><c> safely.</c>\n"
    )
    cues = submod.parse_subtitle_cues(vtt, auto=True, portrait=True)
    assert len(cues) >= 3
    joined = " ".join(c["text"] for c in cues)
    assert "it was 15 minutes." in joined
    assert joined.count("it was 15 minutes.") == 1
    assert joined.count("until our flight back") == 1
    for i, c in enumerate(cues):
        dur = submod._ts_to_s(c["end"]) - submod._ts_to_s(c["start"])
        assert 0.05 <= dur <= 3.0 + 1e-6
        if i > 0:
            assert submod._ts_to_s(cues[i - 1]["end"]) <= submod._ts_to_s(c["start"]) + 1e-6


def test_vtt_whitespace_line_after_timing_keeps_words():
    # YouTube 自动字幕：静音 / [Music] 之后的第一个块，时间行下面先是一行纯空格（#16）
    vtt = (
        "WEBVTT\nKind: captions\nLanguage: en\n\n"
        "00:00:01.190 --> 00:00:06.190 align:start position:0%\n \n[Music]\n\n"
        "00:00:06.190 --> 00:00:06.200 align:start position:0%\n \n \n\n"
        "00:00:06.200 --> 00:00:08.709 align:start position:0%\n \n"
        "why<00:00:06.319><c> do</c><00:00:06.440><c> we</c><00:00:06.600><c> need</c><00:00:06.759><c> the</c>"
        "<00:00:07.040><c> dog</c>\n\n"
        "00:00:08.709 --> 00:00:08.719 align:start position:0%\n"
        "why do we need the dog\n \n\n"
        "00:00:08.719 --> 00:00:10.500 align:start position:0%\n"
        "why do we need the dog\n"
        "it's<00:00:09.000><c> not</c><00:00:09.300><c> the</c><00:00:09.600><c> dog</c>\n"
    )
    joined = " ".join(c["text"] for c in submod.parse_subtitle_cues(vtt, auto=True))
    assert "why do we need the dog" in joined
    assert joined.count("why do we need the dog") == 1
    assert "it's not the dog" in joined
    srt_cues = submod.parse_srt_cues(vtt)
    assert any(c["start"] == "00:00:06,200" and c["text"].startswith("why") for c in srt_cues)


def test_clamp_overlapping_cues():
    raw = (
        "1\n00:00:01,000 --> 00:00:05,000\nFirst line\n\n"
        "2\n00:00:03,000 --> 00:00:03,020\nTiny overlap\n\n"
        "3\n00:00:03,020 --> 00:00:06,000\nSecond line\n"
    )
    cues = submod.dedupe_rolling_cues(submod.parse_srt_cues(raw))
    assert [(c["start"], c["end"], c["text"]) for c in cues] == [
        ("00:00:01,000", "00:00:03,000", "First line"),
        ("00:00:03,020", "00:00:06,000", "Second line"),
    ]


def test_build_ass_portrait_vs_landscape_layout(tmp_path):
    cues = [
        {"index": 1, "start": "00:00:01,000", "end": "00:00:05,000",
         "orig": "Long line one", "zh": "今天天气真的非常好，我们等会儿一起出去散步吧"},
        {"index": 2, "start": "00:00:03,500", "end": "00:00:06,000",
         "orig": "Line two", "zh": "第二句"},
    ]
    ass_p = submod.build_ass_from_cues(cues, tmp_path / "p.ass", style="zh", play_res=(608, 1080))
    txt_p = ass_p.read_text(encoding="utf-8")
    assert "WrapStyle: 0" in txt_p
    assert "Style: Default,Noto Sans CJK SC,36," in txt_p
    assert ",151,1" in txt_p
    # 重叠时间被截断（5.0s -> 3.5s）且竖屏按 12 字断行
    assert "Dialogue: 0,0:00:01.00,0:00:03.50,Default,,0,0,0,,今天天气真的非常好，\\N我们等会儿一起出去散步吧" in txt_p

    ass_l = submod.build_ass_from_cues(cues, tmp_path / "l.ass", style="zh", play_res=(1920, 1080))
    txt_l = ass_l.read_text(encoding="utf-8")
    assert "Style: Default,Noto Sans CJK SC,52," in txt_l
    assert ",96,96,54,1" in txt_l


class _FakeResp:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body
        self.text = json.dumps(body)

    def json(self):
        return self._body


def _call_kind(payload: dict) -> str:
    sys_msg = payload["messages"][0]["content"]
    if "planner" in sys_msg:
        return "context"
    if "editor" in sys_msg:
        return "revise"
    return "translate"


def test_translate_cues_deepseek_mocked(monkeypatch):
    calls = []
    monkeypatch.setattr(submod.time, "sleep", lambda _: None)

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append((url, headers, json))
        kind = _call_kind(json)
        if kind == "context":
            return _FakeResp(200, {"choices": [{"message": {"content": globals_json.dumps({"summary": "测试", "glossary": []})}}]})
        req_items = globals_json.loads(json["messages"][1]["content"])["items"]
        # 故意漏掉 id=2 测试原文兜底
        trans = [{"ids": [it["id"]], "text": f"译文:{it['text']}"} for it in req_items if it["id"] != 2]
        return _FakeResp(200, {"choices": [{"message": {"content": globals_json.dumps({"translations": trans})}}]})

    globals_json = json
    monkeypatch.setattr(submod.requests, "post", fake_post)
    cues = [
        {"index": 1, "start": "00:00:00,000", "end": "00:00:01,000", "text": "Hello"},
        {"index": 2, "start": "00:00:01,000", "end": "00:00:02,000", "text": "World"},
        {"index": 3, "start": "00:00:02,000", "end": "00:00:03,000", "text": "VRChat"},
    ]
    prog = []
    out = submod.translate_cues_deepseek(cues, "sk-test-key-1234", batch_size=2, on_progress=prog.append)
    assert len(calls) >= 2
    assert all(c[1]["Authorization"] == "Bearer sk-test-key-1234" for c in calls)
    assert prog[-1] == 1.0 and prog == sorted(prog)
    assert out[0]["zh"] == "译文:Hello" and out[0]["orig"] == "Hello"
    assert out[1]["zh"] == "World"  # 缺失 ID（修订也漏掉）退回原文
    assert out[2]["zh"] == "译文:VRChat"

    monkeypatch.setattr(submod.requests, "post", lambda *a, **k: _FakeResp(500, {"error": "boom"}))
    with pytest.raises(RuntimeError):
        submod.translate_cues_deepseek(cues, "sk-test-key-1234")


def test_translate_subtitles_merge_and_span_validation(monkeypatch):
    monkeypatch.setattr(submod.time, "sleep", lambda _: None)

    def fake_post(url, headers=None, json=None, timeout=None):
        kind = _call_kind(json)
        if kind == "context":
            return _FakeResp(200, {"choices": [{"message": {"content": globals_json.dumps({"summary": "摘要", "glossary": []})}}]})
        if kind == "revise":
            items = globals_json.loads(json["messages"][1]["content"])["items"]
            trans = [{"id": it["id"], "text": f"拆译{it['id']}"} for it in items]
            return _FakeResp(200, {"choices": [{"message": {"content": globals_json.dumps({"translations": trans})}}]})
        # 1+2 合法合并（2.5秒）；3+4 跨度 8.0秒（>7s 非法，应拆开进入修订）；5+6+7+8 共 4 条（>3 非法，应拆开）
        trans = [
            {"ids": [1, 2], "text": "你好世界"},
            {"ids": [3, 4], "text": "跨度太长"},
            {"ids": [5, 6, 7, 8], "text": "太多条"},
        ]
        return _FakeResp(200, {"choices": [{"message": {"content": globals_json.dumps({"translations": trans})}}]})

    globals_json = json
    monkeypatch.setattr(submod.requests, "post", fake_post)
    cues = [
        {"index": 1, "start": "00:00:00,000", "end": "00:00:01,200", "text": "Hello"},
        {"index": 2, "start": "00:00:01,200", "end": "00:00:02,500", "text": "world"},
        {"index": 3, "start": "00:00:03,000", "end": "00:00:05,000", "text": "Too"},
        {"index": 4, "start": "00:00:05,000", "end": "00:00:11,000", "text": "long"},
        {"index": 5, "start": "00:00:12,000", "end": "00:00:13,000", "text": "A"},
        {"index": 6, "start": "00:00:13,000", "end": "00:00:14,000", "text": "B"},
        {"index": 7, "start": "00:00:14,000", "end": "00:00:15,000", "text": "C"},
        {"index": 8, "start": "00:00:15,000", "end": "00:00:16,000", "text": "D"},
    ]
    out = submod.translate_subtitles(cues, "sk-k", allow_merge=True)
    assert len(out) == 7
    assert out[0]["start"] == "00:00:00,000" and out[0]["end"] == "00:00:02,500"
    assert out[0]["orig"] == "Hello world" and out[0]["zh"] == "你好世界"
    assert [o["zh"] for o in out[1:]] == ["拆译3", "拆译4", "拆译5", "拆译6", "拆译7", "拆译8"]


def test_translate_subtitles_qa_glossary_and_retries(monkeypatch):
    monkeypatch.setattr(submod.time, "sleep", lambda _: None)
    seen_payloads = []
    attempt = {"n": 0}

    def fake_post(url, headers=None, json=None, timeout=None):
        kind = _call_kind(json)
        body = globals_json.loads(json["messages"][1]["content"])
        seen_payloads.append((kind, body))
        if kind == "context":
            return _FakeResp(200, {"choices": [{"message": {"content": globals_json.dumps({
                "summary": "VRChat 教程",
                "glossary": [{"src": "VRChat", "zh": "VRC"}],
            })}}]})
        if kind == "translate":
            attempt["n"] += 1
            if attempt["n"] == 1:
                return _FakeResp(429, {"error": "rate limit"})
            return _FakeResp(200, {"choices": [{"message": {"content": globals_json.dumps({"translations": [
                {"ids": [1], "text": "Just raw English text"},     # 未译
                {"ids": [2], "text": "欢迎来到虚拟世界"},            # 漏掉 glossary: VRChat -> VRC
                {"ids": [3], "text": "今天天气真好"},                # 正常
            ]})}}]})
        # revise
        return _FakeResp(200, {"choices": [{"message": {"content": globals_json.dumps({"translations": [
            {"id": 1, "text": "纯正中文译文"},
            {"id": 2, "text": "欢迎来到 VRC"},
        ]})}}]})

    globals_json = json
    monkeypatch.setattr(submod.requests, "post", fake_post)
    cues = [
        {"index": 1, "start": "00:00:00,000", "end": "00:00:02,000", "text": "Just raw English text"},
        {"index": 2, "start": "00:00:02,000", "end": "00:00:04,000", "text": "Welcome to VRChat"},
        {"index": 3, "start": "00:00:04,000", "end": "00:00:06,000", "text": "Nice day"},
    ]
    out = submod.translate_subtitles(cues, "sk-k", title="VRC Intro", description="Guide")
    assert attempt["n"] == 2  # 429 重试一次成功
    assert [o["zh"] for o in out] == ["纯正中文译文", "欢迎来到 VRC", "今天天气真好"]
    trans_body = [b for k, b in seen_payloads if k == "translate"][0]
    assert trans_body["glossary"] == [{"src": "VRChat", "zh": "VRC"}]
    rev_body = [b for k, b in seen_payloads if k == "revise"][0]
    assert [it["id"] for it in rev_body["items"]] == [1, 2]

    # 摘要失败不中断，400 非 429 不重试直接抛错
    calls_400 = {"n": 0}

    def post_ctx_fail_then_400(url, headers=None, json=None, timeout=None):
        kind = _call_kind(json)
        if kind == "context":
            return _FakeResp(500, {"error": "ctx fail"})
        calls_400["n"] += 1
        return _FakeResp(400, {"error": "bad request"})

    monkeypatch.setattr(submod.requests, "post", post_ctx_fail_then_400)
    with pytest.raises(RuntimeError):
        submod.translate_subtitles(cues, "sk-k", retries=2)
    assert calls_400["n"] == 1


def test_translate_subtitles_context_failure_does_not_abort_and_cancel(monkeypatch):
    monkeypatch.setattr(submod.time, "sleep", lambda _: None)

    def post_ctx_boom(url, headers=None, json=None, timeout=None):
        if _call_kind(json) == "context":
            raise RuntimeError("ctx network err")
        items = globals_json.loads(json["messages"][1]["content"])["items"]
        trans = [{"ids": [it["id"]], "text": "没问题"} for it in items]
        return _FakeResp(200, {"choices": [{"message": {"content": globals_json.dumps({"translations": trans})}}]})

    globals_json = json
    monkeypatch.setattr(submod.requests, "post", post_ctx_boom)
    cues = [{"index": 1, "start": "00:00:00,000", "end": "00:00:01,000", "text": "Hello"}]
    out = submod.translate_subtitles(cues, "sk-k")
    assert out[0]["zh"] == "没问题"

    ev = threading.Event()
    ev.set()
    with pytest.raises(RuntimeError, match="cancelled"):
        submod.translate_subtitles(cues, "sk-k", cancel=ev)


def test_wrap_zh_edges():
    assert submod.wrap_zh("短句不动") == "短句不动"
    assert submod.wrap_zh("已经换过\n行了的句子不要再动") == "已经换过\n行了的句子不要再动"
    punct = submod.wrap_zh("今天天气真的非常好，我们等会儿一起出去散步吧")
    assert punct == "今天天气真的非常好，\n我们等会儿一起出去散步吧"
    hard = submod.wrap_zh("甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳午未申酉")
    assert "\n" in hard and len(hard.splitlines()) == 2
    assert hard.replace("\n", "") == "甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳午未申酉"


def test_build_ass_from_cues_and_real_ffmpeg_burn(tmp_path):
    cues = [
        {"index": 1, "start": "00:00:00,100", "end": "00:00:01,800", "orig": "Hello VRChat", "zh": "你好 VRChat"},
    ]
    ass_zh = submod.build_ass_from_cues(cues, tmp_path / "zh.ass", style="zh", play_res=(320, 180))
    txt_zh = ass_zh.read_text(encoding="utf-8")
    assert "Noto Sans CJK SC" in txt_zh
    assert "你好 VRChat" in txt_zh and "Hello VRChat" not in txt_zh

    ass_bi = submod.build_ass_from_cues(cues, tmp_path / "bi.ass", style="bilingual", play_res=(320, 180))
    txt_bi = ass_bi.read_text(encoding="utf-8")
    assert r"你好 VRChat\N{\rSecondary}Hello VRChat" in txt_bi

    src = tmp_path / "src.mp4"
    out = tmp_path / "burned.mp4"
    subprocess.run([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "testsrc=size=320x180:rate=24:duration=2",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(src),
    ], check=True, timeout=60)
    ok = submod.burn_subtitles_local(src, out, ass_bi, 2.0, appmod.run_ffmpeg, appmod.X264_ARGS)
    assert ok and out.is_file() and out.stat().st_size > 0
    assert appmod.probe_video(out)["codec"] == "h264"


def test_deepseek_key_endpoints_and_admin_only():
    anon = TestClient(appmod.app)
    assert anon.post("/api/deepseek/key", json={"key": "sk-1234567890"}).status_code == 401

    guest = _guest_client()
    assert guest.post("/api/deepseek/key", json={"key": "sk-1234567890"}).status_code == 403
    assert guest.delete("/api/deepseek/key").status_code == 403

    admin = _admin_client()
    assert admin.get("/api/status").json()["deepseek_configured"] is False
    assert admin.post("/api/deepseek/key", json={"key": "short"}).status_code == 422

    r = admin.post("/api/deepseek/key", json={"key": "sk-valid-secret-key-01"})
    assert r.status_code == 200 and "sk-valid" not in r.text
    st = admin.get("/api/status").json()
    assert st["deepseek_configured"] is True and st["deepseek_source"] == "file"

    assert admin.delete("/api/deepseek/key").status_code == 200
    st2 = admin.get("/api/status").json()
    assert st2["deepseek_configured"] is False and st2["deepseek_source"] == "none"


def test_parse_and_vrc_subtitle_isolation_and_burn(tmp_path, monkeypatch):
    async def fake_parse(url):
        return {
            "title": "YT Test", "cover": None, "duration": 120, "owner": "Uploader",
            "source": "youtube", "url": url,
            "options": [{"id": "v720", "kind": "video", "label": "720P", "height": 720, "transcode": False, "est_s": 0}],
            "subtitles": [{"lang": "en", "name": "English", "auto": False, "is_zh": False}],
        }

    async def noop_put(_):
        return None

    monkeypatch.setattr(appmod, "_parse", fake_parse)
    monkeypatch.setattr(appmod.queue, "put", noop_put)

    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    guest = _guest_client()
    gr = guest.post("/api/parse", json={"url": url})
    assert gr.status_code == 200
    assert "subtitles" not in gr.json()
    assert "deepseek_configured" not in gr.json()

    # 访客不能传 subtitle 参数
    gv = guest.post("/api/vrc", json={
        "url": url, "title": "t",
        "option": {"id": "v720", "kind": "video", "label": "720P", "height": 720},
        "subtitle": {"lang": "en", "auto": False, "translate": False, "style": "zh"},
    })
    assert gv.status_code == 403

    admin = _admin_client()
    ar = admin.post("/api/parse", json={"url": url})
    assert ar.status_code == 200
    assert len(ar.json()["subtitles"]) == 1
    assert ar.json()["deepseek_configured"] is False

    # 未配置 DeepSeek Key 时选 translate=True → 422
    v_unconf = admin.post("/api/vrc", json={
        "url": url, "title": "t",
        "option": {"id": "v720", "kind": "video", "label": "720P", "height": 720},
        "subtitle": {"lang": "en", "auto": False, "translate": True, "style": "bilingual"},
    })
    assert v_unconf.status_code == 422
    assert v_unconf.json()["code"] == "deepseek_not_configured"

    # 配置 DeepSeek Key 后入队并测试 burn_yt_vrc_subtitles（不覆盖 DL_DIR 原文件）
    assert admin.post("/api/deepseek/key", json={"key": "sk-admin-key-123456"}).status_code == 200
    v_ok = admin.post("/api/vrc", json={
        "url": url, "title": "YT Sub",
        "option": {"id": "v720", "kind": "video", "label": "720P", "height": 720},
        "subtitle": {"lang": "en", "auto": True, "translate": True, "style": "bilingual"},
    })
    assert v_ok.status_code == 200
    jid = v_ok.json()["id"]
    job = appmod.jobs[jid]
    assert job["yt_sub"] == {"lang": "en", "auto": True, "translate": True, "style": "bilingual"}

    dl_orig = appmod.DL_DIR / "YT Test [dQw4w9WgXcQ] [v720].mp4"
    subprocess.run([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "testsrc=size=320x180:rate=24:duration=2",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(dl_orig),
    ], check=True, timeout=60)
    orig_bytes = dl_orig.read_bytes()

    async def fake_dl_sub(u, lang, auto, work_dir):
        p = work_dir / f"sub.{lang}.srt"
        p.write_text("1\n00:00:00,100 --> 00:00:01,500\nHello\n", encoding="utf-8")
        return p

    monkeypatch.setattr(appmod, "download_yt_subtitle", fake_dl_sub)
    seen_trans_kw = {}

    def fake_trans(cues, key, **kw):
        seen_trans_kw.update(kw)
        return [{**c, "orig": c["text"], "zh": "你好", "text": "你好"} for c in cues]

    monkeypatch.setattr(appmod, "translate_subtitles", fake_trans)

    cues = asyncio.run(appmod.prepare_yt_sub_cues(job, threading.Event()))
    assert seen_trans_kw["allow_merge"] is False
    assert seen_trans_kw["line_width"] == 18
    burned = asyncio.run(appmod.burn_yt_vrc_subtitles(dl_orig, job, cues))
    assert burned.is_file() and burned.parent != appmod.DL_DIR
    assert dl_orig.read_bytes() == orig_bytes  # DL_DIR 原文件毫发无损

    tok = appmod.publish_vrc_file(burned, "YT Sub", url, "kelvin", ttl_s=appmod.VRC_DEFAULT_TTL_S, source="youtube-sub", move=True)
    assert (appmod.VRC_DIR / f"{tok}.mp4").is_file()
    meta = json.loads((appmod.VRC_DIR / f"{tok}.json").read_text(encoding="utf-8"))
    assert meta["source"] == "youtube-sub" and meta["ttl_s"] == 86400 and meta["file"] is None
    shutil.rmtree(appmod.WORK_DIR / f"ytsub-{jid}", ignore_errors=True)


def test_yt_sub_skips_maybe_transcode_and_runs_parallel(tmp_path, monkeypatch):
    transcode_calls = []
    monkeypatch.setattr(appmod, "maybe_transcode_h264", lambda *a, **k: transcode_calls.append(a))

    async def fake_dl(args, progress, timeout=600):
        dest = appmod.DL_DIR / "Clip [dQw4w9WgXcQ] [v1080].mp4"
        dest.write_bytes(b"vp9-bytes")
        path_file = pathlib.Path(args[args.index("--print-to-file") + 2])
        path_file.write_text(str(dest), encoding="utf-8")
        return 0, []

    monkeypatch.setattr(appmod, "_ytdlp_download", fake_dl)
    job = {
        "id": "ytsub1", "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "platform": "youtube",
        "opt": {"id": "v1080", "kind": "video", "height": 1080, "format_id": "248"},
        "yt_sub": {"lang": "en", "auto": False, "translate": True, "style": "zh"},
        "owner": "kelvin", "progress": 0.0, "stage": "queued", "stages": [], "timings": {}, "sub_progress": None,
    }
    out = asyncio.run(appmod.yt_run_job(job))
    assert out.is_file()
    assert transcode_calls == []
    assert job["transcode"] == "skip(yt-sub)"

    # worker 并行跑 prepare_yt_sub_cues + yt_run_job；当 yt_run_job 失败时取消 sub_task 且不漏未捕获异常
    events = []
    seen_cancel = []

    async def run_worker_cancel():
        q = asyncio.Queue()
        monkeypatch.setattr(appmod, "queue", q)
        monkeypatch.setattr(appmod, "job_thumb", lambda *a: None)
        monkeypatch.setattr(appmod, "_timing_log", lambda *a: None)

        async def slow_sub(j, cancel):
            events.append("sub_start")
            try:
                await asyncio.sleep(5)
            finally:
                seen_cancel.append(cancel.is_set())
            return []

        async def fail_yt(j):
            events.append("yt_start")
            await asyncio.sleep(0.05)
            raise appmod.JobError("yt_download_failed", "boom")

        monkeypatch.setattr(appmod, "prepare_yt_sub_cues", slow_sub)
        monkeypatch.setattr(appmod, "yt_run_job", fail_yt)

        jfail = {
            "id": "ytsub2", "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "platform": "youtube",
            "opt": {"id": "v1080", "kind": "video", "height": 1080},
            "yt_sub": {"lang": "en", "auto": False, "translate": True, "style": "zh"},
            "vrc": True, "owner": "kelvin", "status": "queued", "progress": 0.0,
            "stage": "queued", "stages": [], "timings": {}, "created": 1.0, "sub_progress": None,
        }
        appmod.jobs["ytsub2"] = jfail
        await q.put("ytsub2")
        w = asyncio.create_task(appmod.worker())
        await q.join()
        w.cancel()
        await asyncio.gather(w, return_exceptions=True)
        return jfail

    jfail = asyncio.run(run_worker_cancel())
    assert set(events) == {"sub_start", "yt_start"}
    assert seen_cancel == [True]
    assert jfail["status"] == "error" and jfail["error_code"] == "yt_download_failed"


def test_burn_yt_vrc_subtitles_uses_lambda_and_falls_back(tmp_path, monkeypatch):
    src = tmp_path / "yt.mp4"
    src.write_bytes(b"video")
    secret = tmp_path / ".secret"
    secret.write_text("s", encoding="utf-8")
    monkeypatch.setattr(appmod, "TRANSCODE_MODE", "auto")
    monkeypatch.setattr(appmod, "TRANSCODE_URL", "https://fn.example")
    monkeypatch.setattr(appmod, "TRANSCODE_SECRET_FILE", secret)
    monkeypatch.setattr(appmod, "probe_video_and_subs", lambda *a, **k: {
        "width": 1920, "height": 1080, "duration": 60.0, "fps": 30.0, "audio_codec": "aac",
    })
    cues = [{"index": 1, "start": "00:00:00,000", "end": "00:00:01,500", "orig": "Hi", "zh": "你好"}]
    job = {"id": "ytlam1", "yt_sub": {"lang": "en", "auto": False, "translate": True, "style": "zh"},
           "stages": ["prepare", "transcoding"], "timings": {}, "progress": 0.0}

    seen = []

    def ok_lambda(s, dst, dur, j, **kw):
        seen.append(kw)
        dst.write_bytes(b"lambda-yt-sub")
        j["transcode"] = "lambda×4(test)"
        return True

    monkeypatch.setattr(appmod, "_transcode_lambda", ok_lambda)
    out = asyncio.run(appmod.burn_yt_vrc_subtitles(src, job, cues))
    assert out.read_bytes() == b"lambda-yt-sub"
    assert seen[0]["ass_path"].name == "burn.ass" and seen[0]["px"] == 1920 * 1080 * 60.0 * 30.0

    # Lambda 失败 → auto 模式回退 _burn_yt_locked
    monkeypatch.setattr(appmod, "_transcode_lambda", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(appmod, "_burn_yt_locked", lambda s, o, ass, d, ac, j: (o.write_bytes(b"local-yt"), True)[1])
    out2 = asyncio.run(appmod.burn_yt_vrc_subtitles(src, job, cues))
    assert out2.read_bytes() == b"local-yt"
    assert job["transcode"] == "lambda→local-yt-sub"
