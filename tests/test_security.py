"""链接白名单、yt-dlp 安全参数、安全响应头。

运行：cd /home/ubuntu/projects/dl-site-staging && venv/bin/python -m pytest tests/test_security.py -v
"""
import pathlib
import sys

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import app as appmod


@pytest.mark.parametrize("url", [
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://youtu.be/dQw4w9WgXcQ",
    "https://m.youtube.com/shorts/dQw4w9WgXcQ",
    "https://www.instagram.com/reel/ChRtyT4jZTe/",
    "https://www.bilibili.com/video/BV1xx411c7mD",
    "https://m.bilibili.com/video/BV1xx411c7mD?p=1",
])
def test_allowed_sites_pass(url):
    assert appmod.sanitize_url(url) == url


@pytest.mark.parametrize("url", [
    "https://example.com/youtube.com",            # 站点名只出现在路径里
    "https://example.com/?u=instagram.com",       # 站点名只出现在参数里
    "https://notyoutube.com/watch?v=x",           # 相似域名
    "https://youtube.com.example.org/watch",      # 站点名作为前缀
    "ftp://www.youtube.com/watch?v=x",            # 非 http(s)
    "https://[bad/",                              # 解析失败
    "",
])
def test_other_urls_rejected(url):
    with pytest.raises(HTTPException) as e:
        appmod.sanitize_url(url)
    assert e.value.status_code == 422


def test_platform_detection_uses_hostname():
    assert appmod.is_youtube("https://www.youtube.com/watch?v=x")
    assert not appmod.is_youtube("https://example.com/?q=youtube.com")
    assert appmod.is_instagram("https://instagram.com/p/x/")
    assert not appmod.is_instagram("https://example.com/instagram.com")


def test_ytdlp_generic_extractor_disabled():
    assert appmod.YTDLP_SAFE == ["--use-extractors", "default,-generic"]


def test_security_headers():
    with TestClient(appmod.app) as c:
        r = c.get("/login", headers={"x-forwarded-proto": "https"})
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["x-frame-options"] == "DENY"
        assert r.headers["referrer-policy"] == "same-origin"
        assert r.headers["x-robots-tag"] == "noindex, nofollow, noarchive"
        assert "max-age" in r.headers["strict-transport-security"]
        csp = r.headers["content-security-policy"]
        assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp
        assert "challenges.cloudflare.com" not in csp
        assert "camera=()" in r.headers["permissions-policy"]
        # 未登录被拦下的 API 同样带头
        r = c.get("/api/jobs")
        assert r.status_code == 401 and r.headers["x-frame-options"] == "DENY"


def test_robots_txt():
    with TestClient(appmod.app) as c:
        r = c.get("/robots.txt")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/plain")
        assert r.text == "User-agent: *\nDisallow: /\n"


def test_dynamic_csp_for_turnstile(monkeypatch):
    monkeypatch.setattr(appmod, "DL_TURNSTILE_SITE_KEY", "0x4AAAAAAA_test")
    with TestClient(appmod.app) as c:
        r = c.get("/login")
        csp = r.headers["content-security-policy"]
        assert "script-src 'self' https://challenges.cloudflare.com" in csp
        assert "frame-src https://challenges.cloudflare.com" in csp


def test_same_origin_csrf_guard():
    with TestClient(appmod.app) as c:
        assert c.post("/api/guest/verify", json={"answer": appmod.DL_GUEST_ANSWER},
                      headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
        assert c.post("/api/guest/verify", json={"answer": appmod.DL_GUEST_ANSWER},
                      headers={"Origin": "https://evil.example"}).status_code == 403
        r = c.post("/api/guest/verify", json={"answer": appmod.DL_GUEST_ANSWER},
                   headers={"Origin": "https://dl.example", "Host": "dl.example", "X-Forwarded-Proto": "https"})
        assert r.status_code == 200


def test_live_disabled_returns_404(monkeypatch):
    monkeypatch.setattr(appmod.live_service, "enabled", False)
    with TestClient(appmod.app) as c:
        c.post("/api/guest/verify", json={"answer": appmod.DL_GUEST_ANSWER})
        for path, method in (("/live.html", "get"), ("/assets/%2e%2e/live.html", "get"),
                             ("/api/live", "get"), ("/api/live/create", "post")):
            assert getattr(c, method)(path).status_code == 404, (method, path)
        assert c.get("/api/me").json()["live_access"] is False


def test_api_docs_disabled():
    """FastAPI 自带的接口文档不对外暴露（登录后也没有）。"""
    assert appmod.app.docs_url is None and appmod.app.redoc_url is None and appmod.app.openapi_url is None
    with TestClient(appmod.app) as c:
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert c.get(path, follow_redirects=False).status_code in (303, 404)


def test_no_inline_scripts_in_static_html():
    """CSP 是 script-src 'self'：静态页里不能有内联 <script> 或 on* 事件属性。"""
    import re
    for page in (BASE / "static").glob("*.html"):
        html = page.read_text(encoding="utf-8")
        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html), page.name
        assert not re.search(r"\son[a-z]+\s*=", html), page.name
