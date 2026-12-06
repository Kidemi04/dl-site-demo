"""dl-site 设定页 API 测试。

运行：cd /home/ubuntu/projects/dl-site && venv/bin/python -m pytest tests/ -v

本文件会临时改动 auth.json / .auth_password / youtube_cookies.txt / instagram_cookies.txt /
downloads/ 下的 pytest-* 文件；模块级 fixture 做字节级备份与还原，
downloads 里的测试文件由各用例自行清理。fixture 还会把 downloads/ 中
真实视频文件临时移入 downloads/.pytest-moved/，防止 test_files_clear 误删。
"""
import pathlib
import re
import shutil
import sys

import pytest
from fastapi.testclient import TestClient

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

AUTH_FILE = BASE / "auth.json"
PW_FILE = BASE / ".auth_password"
USERS_FILE = BASE / "users.json"
PW_KEY_FILE = BASE / ".pw_key"
YT_FILE = BASE / "youtube_cookies.txt"
IG_FILE = BASE / "instagram_cookies.txt"
BILI_FILE = BASE / "bilibili_cookies.txt"
DL_DIR = BASE / "downloads"
STASH_DIR = DL_DIR / ".pytest-moved"
VIDEO_EXTS = (".mp4", ".mp3", ".mkv", ".webm", ".m4a")


@pytest.fixture(scope="module", autouse=True)
def _backup_state():
    backups = {p: (p.read_bytes() if p.exists() else None) for p in (AUTH_FILE, PW_FILE, USERS_FILE, PW_KEY_FILE, YT_FILE, IG_FILE, BILI_FILE)}
    stashed = []  # 已暂存到 .pytest-moved/ 的文件名
    if DL_DIR.is_dir():
        try:
            STASH_DIR.mkdir(exist_ok=True)
            # 先回收上次异常退场可能遗留的暂存文件，避免同名冲突
            for f in sorted(STASH_DIR.iterdir()):
                if f.is_file():
                    try:
                        shutil.move(str(f), str(DL_DIR / f.name))
                    except Exception as e:
                        print(f"WARN: leftover stash restore failed for {f.name}: {e}", file=sys.stderr)
            for f in sorted(DL_DIR.iterdir()):
                if f.is_file() and f.suffix.lower() in VIDEO_EXTS:
                    try:
                        shutil.move(str(f), str(STASH_DIR / f.name))
                        stashed.append(f.name)
                    except Exception as e:
                        print(f"WARN: downloads stash failed for {f.name}: {e}", file=sys.stderr)
        except Exception as e:
            print(f"WARN: downloads protection setup failed: {e}", file=sys.stderr)
    try:
        yield
    finally:
        # 还原 downloads/ 中被暂存的真实文件
        for name in stashed:
            try:
                shutil.move(str(STASH_DIR / name), str(DL_DIR / name))
            except Exception as e:
                print(f"WARN: downloads restore failed for {name}: {e}", file=sys.stderr)
        try:
            if STASH_DIR.is_dir() and not any(STASH_DIR.iterdir()):
                STASH_DIR.rmdir()
        except Exception as e:
            print(f"WARN: stash dir cleanup failed: {e}", file=sys.stderr)
        for p, data in backups.items():
            try:
                if data is None:
                    if p.exists():
                        p.unlink()
                else:
                    p.write_bytes(data)
                    p.chmod(0o600)
            except Exception as e:
                print(f"WARN: state restore failed: {e}", file=sys.stderr)


@pytest.fixture(scope="module")
def client():
    import app as appmod

    with TestClient(appmod.app) as c:
        yield c


@pytest.fixture(scope="module")
def authed(client):
    pw = PW_FILE.read_text().strip()
    r = client.post("/api/login", json={"password": pw})
    assert r.status_code == 200, r.text
    return client


def test_status_requires_auth(client):
    assert client.get("/api/status").status_code == 401


def test_status_version_is_pride_semver(authed):
    # VERSION = PROUD.DEFAULT.SHAME；设置页显示 "1.0.0 (提交哈希 日期)"
    ver = (BASE / "VERSION").read_text(encoding="utf-8").strip()
    assert re.fullmatch(r"\d+\.\d+\.\d+", ver)
    assert authed.get("/api/status").json()["version"].startswith(ver)


def test_version_public(client):
    # 免登录，且只给版本号（不带 cookies 状态等）
    r = client.get("/api/version")
    assert r.status_code == 200
    ver = (BASE / "VERSION").read_text(encoding="utf-8").strip()
    assert list(r.json()) == ["version"] and r.json()["version"].startswith(ver)


def test_file_delete(authed):
    f = BASE / "downloads" / "pytest-delete.mp4"
    f.write_bytes(b"0" * 4096)
    r = authed.delete("/api/file/pytest-delete.mp4")
    assert r.status_code == 200, r.text
    assert not f.exists()


def test_file_delete_traversal_blocked(authed):
    r = authed.delete("/api/file/..%2Fapp.py")
    assert r.status_code == 404


def test_files_clear(authed):
    (BASE / "downloads" / "pytest-a.mp4").write_bytes(b"x")
    (BASE / "downloads" / "pytest-b.mp3").write_bytes(b"x")
    r = authed.post("/api/files/clear")
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] >= 2
    assert not list((BASE / "downloads").glob("pytest-*"))


def test_cookies_delete(authed):
    YT_FILE.write_text("# Netscape HTTP Cookie File\nyoutube.com\tTRUE\t/\tTRUE\t0\tx\ty\n")
    r = authed.delete("/api/cookies/youtube")
    assert r.status_code == 200, r.text
    assert not YT_FILE.exists()


# 注意：test_password_change 会轮换会话密钥（旧会话全部失效），
# 所以所有依赖共享 authed 会话的测试都必须排在它前面。
def test_api_parse_routes_instagram(authed, monkeypatch):
    import app as appmod

    async def fake_ig_parse(url):
        return {"title": "x", "cover": None, "duration": 0, "owner": "",
                "source": "instagram", "url": url, "options": []}

    monkeypatch.setattr(appmod, "ig_parse", fake_ig_parse)
    r = authed.post("/api/parse", json={"url": "https://www.instagram.com/reel/ChRtyT4jZTe/"})
    assert r.status_code == 200, r.text
    assert r.json()["source"] == "instagram"


def test_api_download_platform_instagram(authed, monkeypatch):
    import app as appmod

    async def noop_put(_):
        return None

    monkeypatch.setattr(appmod.queue, "put", noop_put)
    r = authed.post("/api/download", json={
        "url": "https://www.instagram.com/reel/ChRtyT4jZTe/",
        "title": "t",
        "option": {"id": "v1280", "kind": "video", "label": "720P", "height": 1280},
    })
    assert r.status_code == 200, r.text
    jid = r.json()["id"]
    assert appmod.jobs[jid]["platform"] == "instagram"
    appmod.jobs.pop(jid, None)


def test_ig_cookies_upload_delete(authed):
    payload = b"# Netscape HTTP Cookie File\n.instagram.com\tTRUE\t/\tTRUE\t0\tsessionid\tx\n"
    r = authed.post("/api/cookies/instagram", files={"file": ("ig.txt", payload, "text/plain")})
    assert r.status_code == 200, r.text
    assert IG_FILE.exists()
    assert authed.get("/api/status").json()["instagram_cookies"] == "ok"
    # 内容不对 → 422
    r = authed.post("/api/cookies/instagram", files={"file": ("bad.txt", b"nope", "text/plain")})
    assert r.status_code == 422
    # 未登录 → 401（中间件兜底）
    import app as appmod
    from fastapi.testclient import TestClient
    anon = TestClient(appmod.app)
    assert anon.post("/api/cookies/instagram", files={"file": ("ig.txt", payload, "text/plain")}).status_code == 401
    # 删除 → 状态回落
    r = authed.delete("/api/cookies/instagram")
    assert r.status_code == 200
    assert not IG_FILE.exists()
    assert authed.get("/api/status").json()["instagram_cookies"] == "missing"


def test_bili_cookies_upload_delete(authed):
    payload = b"# Netscape HTTP Cookie File\n.bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\tx\n"
    r = authed.post("/api/cookies/bilibili", files={"file": ("bili.txt", payload, "text/plain")})
    assert r.status_code == 200, r.text
    assert BILI_FILE.exists()
    assert authed.get("/api/status").json()["bilibili_cookies"] == "ok"
    # 内容不对 → 422
    r = authed.post("/api/cookies/bilibili", files={"file": ("bad.txt", b"nope", "text/plain")})
    assert r.status_code == 422
    # 未登录 → 401
    import app as appmod
    anon = TestClient(appmod.app)
    assert anon.post("/api/cookies/bilibili", files={"file": ("bili.txt", payload, "text/plain")}).status_code == 401
    # 删除 → 状态回落
    r = authed.delete("/api/cookies/bilibili")
    assert r.status_code == 200
    assert not BILI_FILE.exists()
    assert authed.get("/api/status").json()["bilibili_cookies"] == "missing"


def test_password_change(authed):
    import app as appmod

    pw = PW_FILE.read_text().strip()
    new_pw = pw + "-tmp9"
    # 旧密码错误 → 401
    r = authed.post("/api/password/change", json={"old": "definitely-wrong", "new": "abcdefgh9"})
    assert r.status_code == 401
    # 新密码太短 → 422（校验发生在密钥轮换之前，会话仍有效）
    assert authed.post("/api/password/change", json={"old": pw, "new": "short"}).status_code == 422
    # 捕获当前会话 token，供轮换后失效断言
    old_cookie = authed.cookies.get("dlsession")
    # 正确修改 → 200 且要求重登
    r = authed.post("/api/password/change", json={"old": pw, "new": new_pw})
    assert r.status_code == 200 and r.json().get("relogin") is True
    # 旧会话已失效（secret 轮换）：新 client 旧密码失败、新密码成功
    c2 = TestClient(appmod.app)
    assert c2.post("/api/login", json={"password": pw}).status_code == 401
    assert c2.post("/api/login", json={"password": new_pw}).status_code == 200
    # 旧 cookie token 直接带在请求头上 → 401（证明 secret 轮换真实生效）
    c3 = TestClient(appmod.app)
    r = c3.get("/api/status", headers={"Cookie": f"dlsession={old_cookie}"})
    assert r.status_code == 401
    # 改回原密码（测试收尾，磁盘最终状态由 fixture 兜底）
    r = c2.post("/api/password/change", json={"old": new_pw, "new": pw})
    assert r.status_code == 200


def _login_assets():
    """登录页引用的打包文件（web/ 构建产物，文件名带哈希）。"""
    html = (BASE / "static" / "login.html").read_text(encoding="utf-8")
    return re.findall(r'(?:src|href)="(/assets/[^"]+)"', html) + ["/theme-boot.js"]


def test_login_assets_public():
    """未登录也能取到登录页需要的 JS / CSS（否则登录页是白屏）。"""
    import app as appmod
    anon = TestClient(appmod.app)
    assets = _login_assets()
    assert any(a.endswith(".js") for a in assets) and any(a.endswith(".css") for a in assets), assets
    for path in assets:
        r = anon.get(path, follow_redirects=False)
        assert r.status_code == 200, (path, r.status_code, r.text[:200])


def test_login_page_is_built_app():
    import app as appmod
    r = TestClient(appmod.app).get("/login", follow_redirects=False)
    assert r.status_code == 200
    assert 'id="root"' in r.text
    assert re.search(r'<script type="module"[^>]*src="/assets/login-[^"]+\.js"', r.text)


@pytest.mark.parametrize("path", ["/", "/index.html", "/settings.html", "/security.html", "/login", "/login.html", "/robots.txt"])
def test_public_pages_accessible(path):
    """公开页面与 robots.txt 允许匿名访问。"""
    import app as appmod
    r = TestClient(appmod.app).get(path, follow_redirects=False)
    assert r.status_code == 200, (path, r.status_code)


@pytest.mark.parametrize("path", ["/api/files", "/api/jobs", "/api/status", "/api/vrc"])
def test_protected_apis_need_auth_or_guest(path):
    """/assets/ 与公开页面放行不能顺带放行受保护 API。"""
    import app as appmod
    r = TestClient(appmod.app).get(path, follow_redirects=False)
    assert r.status_code == 401, (path, r.status_code)
