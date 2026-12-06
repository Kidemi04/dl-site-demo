"""封面缩略图（#3）：抓取 / 缩放、host 白名单、接口权限、列表字段、清理。

module 级 fixture 备份还原 auth.json/.auth_password/users.json/.owners.json；
缩略图目录换成临时目录，downloads/ 与 vrc/ 下的 pytest-* 文件由用例自行清理。
"""
import os
import pathlib
import subprocess
import sys
import time

import pytest
from fastapi.testclient import TestClient

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import app as appmod  # noqa: E402

PW_FILE = BASE / ".auth_password"
STATE = [BASE / "auth.json", PW_FILE, BASE / "users.json", BASE / ".owners.json", BASE / ".pw_key"]
DL_DIR = BASE / "downloads"
VRC_DIR = BASE / "vrc"


@pytest.fixture(scope="module", autouse=True)
def _backup_state():
    backups = {p: (p.read_bytes() if p.exists() else None) for p in STATE}
    try:
        yield
    finally:
        for name in list(appmod.USERS["users"]):
            if name.startswith("pytestthumb"):
                appmod.USERS["users"].pop(name, None)
        for p, data in backups.items():
            if data is None:
                if p.exists():
                    p.unlink()
            else:
                p.write_bytes(data)
                p.chmod(0o600)


@pytest.fixture(autouse=True)
def thumb_dir(tmp_path, monkeypatch):
    d = tmp_path / "thumbs"
    monkeypatch.setattr(appmod, "THUMB_DIR", d)
    appmod._login_fails.clear()
    appmod._guest_fails.clear()
    return d


@pytest.fixture(scope="module")
def authed():
    with TestClient(appmod.app) as c:
        r = c.post("/api/login", json={"password": PW_FILE.read_text().strip()})
        assert r.status_code == 200, r.text
        yield c


def _guest():
    c = TestClient(appmod.app)
    r = c.post("/api/guest/verify", json={"answer": appmod.DL_GUEST_ANSWER})
    assert r.status_code == 200, r.text
    return r.json()["username"], c


def _jpeg(tmp_path, w=1280, h=720) -> bytes:
    p = tmp_path / "src.jpg"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c=red:s={w}x{h}",
                    "-frames:v", "1", str(p)], check=True)
    return p.read_bytes()


class FakeResp:
    def __init__(self, body: bytes, status=200):
        self.body, self.status = body, status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError(self.status)

    def iter_content(self, n):
        for i in range(0, len(self.body), n):
            yield self.body[i:i + n]


def _put_thumb(key: str) -> pathlib.Path:
    p = appmod.thumb_path(key)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\xff\xd8jpg")
    return p


# ------------------------------------------------------------------ 抓取 / 缩放

def test_make_thumb_scales_to_width(tmp_path, monkeypatch, thumb_dir):
    body = _jpeg(tmp_path)
    seen = {}

    def fake_get(url, **kw):
        seen["url"], seen["redirects"] = url, kw.get("allow_redirects")
        return FakeResp(body)
    monkeypatch.setattr(appmod.requests, "get", fake_get)
    dest = appmod.thumb_path("abcd1234")
    assert appmod.make_thumb("http://i0.hdslb.com/bfs/archive/x.jpg", dest)
    assert seen["url"].startswith("https://")             # http → https
    assert seen["redirects"] is False                      # 不跟随跳转（白名单只看第一个 host）
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=width,height", "-of", "csv=p=0", str(dest)],
                         capture_output=True, text=True).stdout.strip()
    assert out == "320,180"
    assert sorted(p.name for p in thumb_dir.iterdir()) == ["j-abcd1234.jpg"]   # 临时文件已清掉


def test_make_thumb_rejects_unlisted_host(monkeypatch):
    monkeypatch.setattr(appmod.requests, "get", lambda *a, **k: pytest.fail("不该发请求"))
    for url in ("https://evil.example/x.jpg", "https://ytimg.com.evil.example/x.jpg",
                "file:///etc/passwd", "https://127.0.0.1/x.jpg", ""):
        assert not appmod.make_thumb(url, appmod.thumb_path("abcd1234"))


def test_make_thumb_size_cap_and_failures(monkeypatch, thumb_dir):
    monkeypatch.setattr(appmod, "THUMB_MAX_BYTES", 1000)
    monkeypatch.setattr(appmod.requests, "get", lambda *a, **k: FakeResp(b"x" * 5000))
    dest = appmod.thumb_path("abcd1234")
    assert not appmod.make_thumb("https://i.ytimg.com/vi/x/hq.jpg", dest)
    monkeypatch.setattr(appmod, "THUMB_MAX_BYTES", 5_000_000)
    assert not appmod.make_thumb("https://i.ytimg.com/vi/x/hq.jpg", dest)      # 不是图片 → ffmpeg 失败
    monkeypatch.setattr(appmod.requests, "get", lambda *a, **k: FakeResp(b"", 404))
    assert not appmod.make_thumb("https://i.ytimg.com/vi/x/hq.jpg", dest)
    assert not dest.exists() and list(thumb_dir.iterdir()) == []


def test_job_thumb_only_sets_prebuilt_key(monkeypatch):
    monkeypatch.setattr(appmod, "make_thumb", lambda cover, dest: (_put_thumb("abcd1234"), True)[1])
    jid = appmod._enqueue_job("https://www.youtube.com/watch?v=dQw4w9WgXcQ", {"option": {"id": "v1"}}, "kelvin")
    try:
        job = appmod.jobs[jid]
        assert "thumb" in job and job["thumb"] is None       # 预建
        keys = set(job)
        job["id"] = "abcd1234"
        appmod.job_thumb(job, "https://i.ytimg.com/x.jpg")
        assert job["thumb"] == "/api/thumb/abcd1234" and set(job) == keys
        job["thumb"] = None
        appmod.job_thumb(job, None)                          # 没封面：什么都不做
        assert job["thumb"] is None
    finally:
        appmod.jobs.pop(jid, None)


def test_remember_cover_bounded():
    appmod._cover_urls.clear()
    for i in range(250):
        appmod.remember_cover(f"https://youtu.be/{i}", f"https://i.ytimg.com/{i}.jpg")
    appmod.remember_cover("https://youtu.be/x", None)
    assert len(appmod._cover_urls) == 200 and "https://youtu.be/0" not in appmod._cover_urls
    assert appmod._cover_urls["https://youtu.be/249"] == "https://i.ytimg.com/249.jpg"
    appmod._cover_urls.clear()


def test_parse_remembers_server_cover(authed, monkeypatch):
    async def fake_parse(url):
        return {"title": "t", "cover": "https://i.ytimg.com/vi/abc/hq.jpg", "source": "youtube",
                "url": "https://www.youtube.com/watch?v=abcdefghijk", "options": []}
    monkeypatch.setattr(appmod, "_parse", fake_parse)
    appmod._cover_urls.clear()
    r = authed.post("/api/parse", json={"url": "https://youtu.be/abcdefghijk"})
    assert r.status_code == 200, r.text
    assert appmod._cover_urls == {u: "https://i.ytimg.com/vi/abc/hq.jpg"
                                  for u in ("https://youtu.be/abcdefghijk", "https://www.youtube.com/watch?v=abcdefghijk")}
    appmod._cover_urls.clear()


# ------------------------------------------------------------------ 接口权限

def test_thumb_endpoint_isolation(authed, monkeypatch):
    monkeypatch.setattr(appmod, "ensure_faststart", lambda p: None)
    me, guest = _guest()
    mine, other = "pytest-thumb-mine.mp4", "pytest-thumb-other.mp4"
    files = [DL_DIR / mine, DL_DIR / other]
    for f in files:
        f.write_bytes(b"x" * 32)
    appmod._record_owner(mine, me)
    appmod._record_owner(other, "kelvin")
    appmod.jobs["aaaa0001"] = {"id": "aaaa0001", "owner": me, "status": "done"}
    appmod.jobs["aaaa0002"] = {"id": "aaaa0002", "owner": "kelvin", "status": "done"}
    for k in (mine, other, "aaaa0001", "aaaa0002"):
        _put_thumb(k)
    token = None
    try:
        assert guest.get(f"/api/thumb/{mine}").status_code == 200
        assert guest.get("/api/thumb/aaaa0001").headers["content-type"] == "image/jpeg"
        assert guest.get(f"/api/thumb/{other}").status_code == 404     # 别人的：当作不存在
        assert guest.get("/api/thumb/aaaa0002").status_code == 404
        assert authed.get(f"/api/thumb/{mine}").status_code == 200     # admin 看全部
        assert authed.get("/api/thumb/aaaa0001").status_code == 200
        for bad in ("..%2Fapp.py", "x.jpg", "aaaa000", "pytest-thumb-none.mp4"):
            assert authed.get(f"/api/thumb/{bad}").status_code == 404
        assert TestClient(appmod.app).get(f"/api/thumb/{mine}", follow_redirects=False).status_code in (303, 401)
        # 文件删掉后，自己的 VRC 链接还在 → 缩略图仍可看、不被删
        token = appmod.publish_vrc_file(DL_DIR / mine, "t", "", owner=me)
        assert guest.delete(f"/api/file/{mine}").status_code == 200
        assert appmod.thumb_path(mine).is_file()
        assert guest.get(f"/api/thumb/{mine}").status_code == 200
    finally:
        for jid in ("aaaa0001", "aaaa0002"):
            appmod.jobs.pop(jid, None)
        for f in files:
            if f.exists():
                f.unlink()
        if token:
            for suf in (".mp4", ".json"):
                (VRC_DIR / f"{token}{suf}").unlink(missing_ok=True)


def test_listings_carry_thumb_and_delete_drops_it(authed, monkeypatch):
    monkeypatch.setattr(appmod, "ensure_faststart", lambda p: None)
    name, bare = "pytest-thumb-list 中文 [abc] [v1].mp4", "pytest-thumb-bare.mp4"
    files = [DL_DIR / name, DL_DIR / bare]
    for f in files:
        f.write_bytes(b"x" * 32)
    appmod._record_owner(name, "kelvin")
    appmod._record_owner(bare, "kelvin")
    _put_thumb(name)
    token = appmod.publish_vrc_file(DL_DIR / name, "t", "", owner="kelvin")
    try:
        listed = {f["name"]: f for f in authed.get("/api/files").json()["files"]}
        assert listed[bare]["thumb"] is None
        url = listed[name]["thumb"]
        assert url and authed.get(url).status_code == 200                 # 中文 / 空格 / 方括号能正确编码
        link = next(l for l in authed.get("/api/vrc").json()["links"] if l["token"] == token)
        assert link["thumb"] == url
        for suf in (".mp4", ".json"):
            (VRC_DIR / f"{token}{suf}").unlink()
        token = None
        assert authed.delete(f"/api/file/{name}").status_code == 200
        assert not appmod.thumb_path(name).exists()                        # 没有 VRC 链接在用 → 一起删
    finally:
        for f in files:
            if f.exists():
                f.unlink()
        if token:
            for suf in (".mp4", ".json"):
                (VRC_DIR / f"{token}{suf}").unlink(missing_ok=True)


def test_files_clear_drops_thumbs(authed):
    me, guest = _guest()
    name = "pytest-thumb-clear.mp4"
    (DL_DIR / name).write_bytes(b"x")
    appmod._record_owner(name, me)
    _put_thumb(name)
    try:
        assert guest.post("/api/files/clear").json()["deleted"] == 1
        assert not appmod.thumb_path(name).exists()
    finally:
        (DL_DIR / name).unlink(missing_ok=True)


def test_prune_thumbs_by_age():
    old, new = _put_thumb("aaaa0003"), _put_thumb("aaaa0004")
    past = time.time() - appmod.THUMB_TTL - 60
    os.utime(old, (past, past))
    appmod.prune_thumbs()
    assert not old.exists() and new.exists()


def test_file_thumb_copies_job_thumb():
    appmod.file_thumb("aaaa0005", "pytest-none.mp4")                   # 没有任务缩略图：不报错
    assert not appmod.thumb_path("pytest-none.mp4").exists()
    _put_thumb("aaaa0005")
    appmod.file_thumb("aaaa0005", "pytest-x.mp4")
    assert appmod.thumb_path("pytest-x.mp4").read_bytes() == appmod.thumb_path("aaaa0005").read_bytes()
