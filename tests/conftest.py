"""所有测试共用：转码吞吐量的自我校准写到临时文件，不碰仓库里的 logs/transcode_rates.json。"""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import app as appmod  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_rates(tmp_path, monkeypatch):
    monkeypatch.setattr(appmod, "RATES_FILE", tmp_path / "transcode_rates.json")
    monkeypatch.setattr(appmod, "_rates_cache", None)
    appmod._rate_limiter.clear()
    appmod._cookies_breaker.clear()
    appmod._bili_parse_cache.clear()
    appmod._wa_challenges.clear()
    monkeypatch.setattr(appmod, "_guest_lambda_day", "")
    monkeypatch.setattr(appmod, "_guest_lambda_count", 0)
