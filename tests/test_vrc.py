"""VRChat 直链功能测试。

运行：cd /home/ubuntu/projects/dl-site-staging && venv/bin/python -m pytest tests/test_vrc.py -v
module 级 fixture 备份还原 auth.json / .auth_password / users.json；
downloads/ 与 vrc/ 下的 pytest-* 文件由用例自行清理。
"""
import json
import pathlib
import sys

import pytest
from fastapi.testclient import TestClient

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

AUTH_FILE = BASE / "auth.json"
PW_FILE = BASE / ".auth_password"
USERS_FILE = BASE / "users.json"
OWNERS_FILE = BASE / ".owners.json"
PW_KEY_FILE = BASE / ".pw_key"
DL_DIR = BASE / "downloads"
VRC_DIR = BASE / "vrc"


@pytest.fixture(scope="module", autouse=True)
def _backup_state():
    paths = [AUTH_FILE, PW_FILE, USERS_FILE, OWNERS_FILE, PW_KEY_FILE]
    backups = {p: (p.read_bytes() if p.exists() else None) for p in paths}
    try:
        yield
    finally:
        for p, data in backups.items():
            try:
                if data is None:
                    if p.exists():
                        p.unlink()
                else:
                    p.write_bytes(data)
                    p.chmod(0o600)
            except Exception as e:
                print(f"WARN: state restore failed for {p.name}: {e}", file=sys.stderr)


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


def _cleanup_token(token):
    for suf in (".mp4", ".json"):
        p = VRC_DIR / f"{token}{suf}"
        if p.exists():
            p.unlink()


def test_vrc_api_requires_auth(client):
    assert client.get("/api/vrc").status_code == 401
    assert client.delete("/api/vrc/deadbeefdeadbeef").status_code == 401


def test_vrc_serve_unknown_token_404_not_redirect(client):
    r = client.get("/vrc/deadbeefdeadbeef.mp4", follow_redirects=False)
    assert r.status_code == 404  # 不是 303 → 免登录放行生效


def test_vrc_serve_traversal_blocked(client):
    assert client.get("/vrc/..%2Fapp.py", follow_redirects=False).status_code == 404


def test_publish_serve_range_delete(authed, monkeypatch):
    import app as appmod
    monkeypatch.setattr(appmod, "ensure_faststart", lambda p: None)  # 假文件不做 ffmpeg
    src = DL_DIR / "pytest-vrc-src.mp4"
    src.write_bytes(b"\x00" * 4096)
    token = appmod.publish_vrc_file(src, "测试视频", "https://example.com/v")
    try:
        mp4 = VRC_DIR / f"{token}.mp4"
        meta = VRC_DIR / f"{token}.json"
        assert len(token) == 16 and mp4.exists() and meta.exists()
        assert json.loads(meta.read_text())["title"] == "测试视频"
        # 列表（需登录）
        r = authed.get("/api/vrc")
        assert r.status_code == 200
        assert any(l["token"] == token for l in r.json()["links"])
        # 匿名播放：200 + 正确 Content-Type
        anon = TestClient(appmod.app)
        r = anon.get(f"/vrc/{token}.mp4")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("video/mp4")
        # Range：206 + Content-Range
        r = anon.get(f"/vrc/{token}.mp4", headers={"Range": "bytes=0-99"})
        assert r.status_code == 206, r.status_code
        assert r.headers.get("content-range", "").startswith("bytes 0-99/")
        # HEAD：仅返回头
        r = anon.head(f"/vrc/{token}.mp4")
        assert r.status_code == 200 and int(r.headers["content-length"]) == 4096
        # 删除（需登录）
        assert authed.delete(f"/api/vrc/{token}").status_code == 200
        assert not mp4.exists() and not meta.exists()
    finally:
        _cleanup_token(token)
        if src.exists():
            src.unlink()


def test_vrc_download_enqueue(authed, monkeypatch):
    import app as appmod

    async def noop_put(_):
        return None

    monkeypatch.setattr(appmod.queue, "put", noop_put)
    r = authed.post("/api/vrc", json={
        "url": "https://www.bilibili.com/video/BV1xx411c7mD",
        "title": "t",
        "option": {"id": "b360", "kind": "video", "label": "360P", "height": 360},
    })
    assert r.status_code == 200, r.text
    jid = r.json()["id"]
    assert appmod.jobs[jid]["vrc"] is True
    appmod.jobs.pop(jid, None)
    # 仅音频 → 422
    r = authed.post("/api/vrc", json={
        "url": "https://www.bilibili.com/video/BV1xx411c7mD",
        "option": {"id": "ba", "kind": "audio", "label": "仅音频"},
    })
    assert r.status_code == 422
