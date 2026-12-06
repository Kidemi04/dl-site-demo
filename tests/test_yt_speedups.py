"""#13 YouTube 解析/准备提速测试：INFO_TTL 拆分、requirements 钉版本、forkserver 开关与降级。"""
import asyncio
import os
import time
from pathlib import Path

import app as appmod


def test_info_ttl_split_youtube_2h_bili_30m(tmp_path, monkeypatch):
    assert appmod.INFO_TTL == 7200
    assert appmod.BILI_INFO_TTL == 1800

    monkeypatch.setattr(appmod, "WORK_DIR", tmp_path)
    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    appmod.save_info(url, {"id": "dQw4w9WgXcQ"})
    p = appmod._info_cache_path(url)
    # 60 分钟前：YouTube 缓存仍然有效（< 7200s）
    old_60m = time.time() - 3600
    os.utime(p, (old_60m, old_60m))
    assert appmod.fresh_info(url) is not None

    # 125 分钟前：YouTube 缓存过期
    old_125m = time.time() - 7500
    os.utime(p, (old_125m, old_125m))
    assert appmod.fresh_info(url) is None

    # B站缓存 35 分钟前过期（BILI_INFO_TTL=1800）
    appmod._bili_parse_cache["BV1xx411c7mD"] = (time.time() - 2100, {}, {})
    assert appmod._has_fresh_parse_cache("https://www.bilibili.com/video/BV1xx411c7mD", "bilibili") is False
    appmod._bili_parse_cache["BV1xx411c7mD"] = (time.time() - 600, {}, {})
    assert appmod._has_fresh_parse_cache("https://www.bilibili.com/video/BV1xx411c7mD", "bilibili") is True
    appmod._bili_parse_cache.pop("BV1xx411c7mD", None)


def test_requirements_pins_ytdlp_2026_11_23():
    req = (Path(appmod.BASE) / "requirements.txt").read_text(encoding="utf-8")
    assert "yt-dlp==2026.11.23" in req


def test_forkserver_respects_flag_and_binary_match(monkeypatch):
    monkeypatch.setattr(appmod, "DL_YTDLP_FORKSERVER", False)
    assert appmod._can_use_ytdlp_forkserver([appmod.YTDLP, "-J"]) is False

    monkeypatch.setattr(appmod, "DL_YTDLP_FORKSERVER", True)
    assert appmod._can_use_ytdlp_forkserver(["other-bin", "-J"]) is False

    monkeypatch.setattr(appmod.multiprocessing, "get_all_start_methods", lambda: ["spawn"])
    assert appmod._can_use_ytdlp_forkserver([appmod.YTDLP, "-J"]) is False

    monkeypatch.setattr(appmod.multiprocessing, "get_all_start_methods", lambda: ["forkserver", "spawn"])
    assert appmod._can_use_ytdlp_forkserver([appmod.YTDLP, "-J"]) is True


def test_yt_run_subprocess_dispatches_to_forkserver_when_enabled(monkeypatch):
    called = []

    async def fake_fs(argv, timeout=300):
        called.append((argv, timeout))
        return 0, b'{"ok": true}', b""

    monkeypatch.setattr(appmod, "_can_use_ytdlp_forkserver", lambda args: True)
    monkeypatch.setattr(appmod, "_ytdlp_run_forkserver_split", fake_fs)

    rc, out = asyncio.run(appmod.yt_run_subprocess([appmod.YTDLP, "-J", "https://youtu.be/x"], timeout=42))
    assert rc == 0
    assert out == '{"ok": true}'
    assert called == [(["-J", "https://youtu.be/x"], 42)]
