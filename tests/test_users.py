"""单管理员（1A）与签名访客会话（2A）及多所有者隔离测试。

module 级 fixture 备份还原 auth.json/.auth_password/users.json/.owners.json；
downloads/ 与 vrc/ 下的 pytest-* 文件由用例自行清理。
"""
import json
import pathlib
import re
import sys
import time

import pytest
from fastapi.testclient import TestClient

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

AUTH_FILE = BASE / "auth.json"
PW_FILE = BASE / ".auth_password"
USERS_FILE = BASE / "users.json"
DL_DIR = BASE / "downloads"
OWNERS_FILE = BASE / ".owners.json"
VRC_DIR = BASE / "vrc"


def _anon():
    import app as appmod
    return TestClient(appmod.app)


def _guest(answer=None):
    import app as appmod
    c = _anon()
    r = c.post("/api/guest/verify", json={"answer": appmod.DL_GUEST_ANSWER if answer is None else answer})
    assert r.status_code == 200, r.text
    return r.json()["username"], c


@pytest.fixture(scope="module", autouse=True)
def _backup_state():
    paths = [AUTH_FILE, PW_FILE, USERS_FILE, OWNERS_FILE]
    backups = {p: (p.read_bytes() if p.exists() else None) for p in paths}
    try:
        yield
    finally:
        import app as appmod
        for p, data in backups.items():
            try:
                if data is None:
                    if p.exists():
                        p.unlink()
                else:
                    p.write_bytes(data)
                    p.chmod(0o600)
            except Exception as e:
                print(f"WARN restore {p.name}: {e}", file=sys.stderr)
        if USERS_FILE.exists():
            appmod.USERS = appmod._load_users()


@pytest.fixture(autouse=True)
def _fresh_locks():
    import app as appmod
    appmod._login_fails.clear()
    appmod._guest_fails.clear()
    yield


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


def _mkjob(jid, owner, status="done", created=None):
    """在内存 jobs 字典里造一条任务（字段形状与 worker 产出一致）。"""
    import app as appmod
    appmod.jobs[jid] = {"id": jid, "url": "https://example.com/x", "platform": "youtube",
                        "bvid": None, "title": f"job {jid}", "opt": {}, "status": status,
                        "progress": 100.0 if status == "done" else 0.0, "speed": "", "eta": "",
                        "filename": None, "size_h": None, "error": None,
                        "created": created if created is not None else time.time(),
                        "vrc": False, "owner": owner}


def _rmjobs(*jids):
    import app as appmod
    for jid in jids:
        appmod.jobs.pop(jid, None)


def _cleanup_vrc(*tokens):
    for token in tokens:
        for suf in (".mp4", ".json"):
            p = VRC_DIR / f"{token}{suf}"
            if p.exists():
                p.unlink()


def test_users_endpoints_removed(authed):
    assert authed.get("/api/users").status_code == 404
    assert authed.post("/api/users", json={"name": "x"}).status_code in (404, 405)
    assert authed.post("/api/users/kelvin/reset").status_code in (404, 405)
    assert authed.delete("/api/users/bob").status_code in (404, 405)
    import app as appmod
    for name in ("_pw_fernet", "_store_pw_enc", "_read_pw", "PW_KEY_FILE", "WORDLIST", "_gen_password", "_slugify"):
        assert not hasattr(appmod, name)


def test_legacy_migration_keeps_kelvin_and_ignores_members(monkeypatch):
    import app as appmod
    data = appmod._load_users()
    kelvin = data["users"]["kelvin"]
    assert kelvin["role"] == "admin"
    assert kelvin["hash"] and kelvin["salt"]
    assert "secret" in data

    # 模拟旧生产 users.json 中的 member 条目：不能登录、不能用旧 session、passkey 不计入
    salt = b"0123456789abcdef"
    pw = "legacy-member-pw-9"
    fake_users = {
        "secret": data["secret"],
        "users": {
            "kelvin": dict(kelvin),
            "bob": {
                "name": "Bob", "role": "member",
                "salt": salt.hex(), "hash": appmod._hash_password(pw, salt),
                "epoch": 1, "disabled": False,
                "passkeys": [{"id": "bob-key", "pk": "AAAA", "sign_count": 0, "name": "Mac", "created": 1}],
            },
        },
    }
    monkeypatch.setattr(appmod, "USERS", fake_users)
    bob_tok = appmod.make_session("bob", 1)
    kelvin_tok = appmod.make_session("kelvin", kelvin.get("epoch", 1))
    assert appmod.valid_session(bob_tok) is None
    assert appmod.valid_session(kelvin_tok) == "kelvin"
    c = _anon()
    assert c.post("/api/login", json={"password": pw}).status_code == 401
    assert c.post("/api/login", json={"username": "bob", "password": pw}).status_code == 401
    assert c.get("/api/webauthn/status").json()["count"] == len(kelvin.get("passkeys", []))


def test_me_shapes_anonymous_guest_admin(authed, monkeypatch):
    import app as appmod
    monkeypatch.setattr(appmod.live_service, "enabled", False)

    # anonymous
    anon = _anon()
    r = anon.get("/api/me")
    assert r.status_code == 200
    assert appmod.DL_GUEST_QUESTION == "What is the mystery number?"
    assert r.json() == {
        "authenticated": False,
        "role": "anonymous",
        "username": None,
        "name": None,
        "live_access": False,
        "guest_verified": False,
        "turnstile_site_key": appmod.DL_TURNSTILE_SITE_KEY,
        "guest_question": appmod.DL_GUEST_QUESTION,
        "guest_question_en": appmod.DL_GUEST_QUESTION_EN,
        "guest_question_zh": appmod.DL_GUEST_QUESTION_ZH,
    }

    # guest
    gid, guest = _guest()
    assert re.fullmatch(r"guest:[0-9a-f]{12}", gid)
    r2 = guest.get("/api/me")
    assert r2.status_code == 200
    assert r2.json() == {
        "authenticated": False,
        "role": "guest",
        "username": gid,
        "name": None,
        "live_access": False,
        "guest_verified": True,
        "turnstile_site_key": appmod.DL_TURNSTILE_SITE_KEY,
        "guest_question": appmod.DL_GUEST_QUESTION,
        "guest_question_en": appmod.DL_GUEST_QUESTION_EN,
        "guest_question_zh": appmod.DL_GUEST_QUESTION_ZH,
    }

    # admin
    r3 = authed.get("/api/me")
    assert r3.status_code == 200
    me = r3.json()
    assert me["authenticated"] is True
    assert me["role"] == "admin" and me["username"] == "kelvin"
    assert me["guest_verified"] is True
    assert me["live_access"] is False


def test_guest_verify_wrong_answer_lockout_and_cookie(monkeypatch, tmp_path):
    import app as appmod
    log_file = tmp_path / "auth.log"
    monkeypatch.setattr(appmod, "AUTH_LOG", log_file)
    monkeypatch.setattr(appmod.asyncio, "sleep", _noop_sleep)

    c = _anon()
    for _ in range(appmod.LOCK_MAX):
        r = c.post("/api/guest/verify", json={"answer": "wrong"})
        assert r.status_code == 401
    r_lock = c.post("/api/guest/verify", json={"answer": appmod.DL_GUEST_ANSWER})
    assert r_lock.status_code == 429
    log_text = log_file.read_text(encoding="utf-8")
    assert "GUEST-FAIL ip=" in log_text
    assert "GUEST-LOCK ip=" in log_text
    assert "AUTH-FAIL" not in log_text   # 不进 fail2ban 过滤器

    # 换 IP（或清空锁定）验证成功：不区分大小写 & 去除首尾空格
    appmod._login_fails.clear()
    appmod._guest_fails.clear()
    monkeypatch.setattr(appmod, "DL_GUEST_ANSWER", "SecretCode")
    r_ok = c.post("/api/guest/verify", json={"answer": "  secretcode  "})
    assert r_ok.status_code == 200
    gid = r_ok.json()["username"]
    assert r_ok.json()["role"] == "guest" and r_ok.json()["guest_verified"] is True
    tok = c.cookies.get(appmod.GUEST_COOKIE)
    assert appmod.valid_guest_session(tok) == gid
    # 再次验证复用已有 guest_id
    r_ok2 = c.post("/api/guest/verify", json={"answer": "secretcode"})
    assert r_ok2.status_code == 200 and r_ok2.json()["username"] == gid
    # 篡改或伪造 cookie 被拒绝
    assert appmod.valid_guest_session(tok + "x") is None
    assert appmod.valid_guest_session("guest:1234.9999999999.bad") is None


def test_guest_and_admin_fail_counters_are_independent(monkeypatch, tmp_path):
    import app as appmod
    monkeypatch.setattr(appmod, "AUTH_LOG", tmp_path / "auth.log")
    monkeypatch.setattr(appmod.asyncio, "sleep", _noop_sleep)
    appmod._login_fails.clear()
    appmod._guest_fails.clear()
    c = _anon()
    # 访客答错到锁定，不影响管理员登录
    for _ in range(appmod.LOCK_MAX):
        assert c.post("/api/guest/verify", json={"answer": "x"}).status_code == 401
    assert c.post("/api/guest/verify", json={"answer": "x"}).status_code == 429
    assert c.post("/api/login", json={"password": "definitely-wrong"}).status_code == 401
    assert len(appmod._login_fails) == 1
    # 管理员密码错若干次后，访客验证成功不清零管理员计数
    ip = next(iter(appmod._login_fails))
    appmod._guest_fails.clear()
    before = len(appmod._login_fails[ip])
    assert c.post("/api/guest/verify", json={"answer": appmod.DL_GUEST_ANSWER}).status_code == 200
    assert len(appmod._login_fails[ip]) == before
    # 管理员失败不进访客计数
    assert not appmod._guest_fails.get(ip)


def test_guest_session_revocation_by_answer(monkeypatch):
    import app as appmod
    gid, c = _guest()
    tok = c.cookies.get(appmod.GUEST_COOKIE)
    assert appmod.valid_guest_session(tok) == gid
    # 旧格式（gid.exp.sig）被拒
    exp = int(time.time()) + 3600
    import hmac as _h, hashlib as _hl
    sig = _h.new(bytes.fromhex(appmod.USERS["secret"]), f"{gid}.{exp}".encode(), _hl.sha256).hexdigest()
    assert appmod.valid_guest_session(f"{gid}.{exp}.{sig}") is None
    # 管理员会话
    admin = next(n for n, u in appmod.USERS["users"].items() if u.get("role") == "admin")
    admin_tok = appmod.make_session(admin, appmod.USERS["users"][admin].get("epoch", 1))
    # 改答案 → 访客会话失效
    monkeypatch.setattr(appmod, "DL_GUEST_ANSWER", "another-answer")
    assert appmod.valid_guest_session(tok) is None
    assert appmod.valid_session(admin_tok) == admin


async def _noop_sleep(_):
    return None


def test_guest_verify_turnstile_mock(monkeypatch):
    import app as appmod
    monkeypatch.setattr(appmod, "DL_TURNSTILE_SECRET", "ts-secret")

    class FakeResp:
        def __init__(self, ok):
            self._ok = ok

        def json(self):
            return {"success": self._ok}

    calls = []

    def fake_post(url, data, timeout):
        calls.append((url, data))
        return FakeResp(data["response"] == "good-token")

    monkeypatch.setattr(appmod.requests, "post", fake_post)
    c = _anon()
    # 缺少 token → 403
    assert c.post("/api/guest/verify", json={"answer": appmod.DL_GUEST_ANSWER}).status_code == 403
    # 校验失败 → 403
    assert c.post("/api/guest/verify", json={"answer": appmod.DL_GUEST_ANSWER, "turnstile_token": "bad"}).status_code == 403
    # 校验通过 + 答案正确 → 200
    r = c.post("/api/guest/verify", json={"answer": appmod.DL_GUEST_ANSWER, "turnstile_token": "good-token"})
    assert r.status_code == 200 and r.json()["guest_verified"] is True
    assert any("challenges.cloudflare.com/turnstile" in u for u, _ in calls)


def test_logout_deletes_dlsession_and_keeps_dlguest():
    import app as appmod
    pw = PW_FILE.read_text().strip()
    c = _anon()
    r_g = c.post("/api/guest/verify", json={"answer": appmod.DL_GUEST_ANSWER})
    assert r_g.status_code == 200
    gid = r_g.json()["username"]
    assert c.post("/api/login", json={"password": pw}).status_code == 200
    assert c.get("/api/me").json()["role"] == "admin"

    assert c.post("/api/logout").status_code == 200
    assert c.cookies.get(appmod.SESSION_COOKIE) is None
    assert c.cookies.get(appmod.GUEST_COOKIE) is not None
    me = c.get("/api/me").json()
    assert me["authenticated"] is False and me["role"] == "guest" and me["username"] == gid


def test_guest_admin_gating_403():
    _, guest = _guest()
    assert guest.post("/api/cookies/youtube", files={"file": ("x.txt", b"youtube", "text/plain")}).status_code == 403
    assert guest.delete("/api/cookies/instagram").status_code == 403
    assert guest.post("/api/password/change", json={"old": "x", "new": "12345678"}).status_code == 403
    assert guest.get("/api/webauthn/keys").status_code == 403
    assert guest.post("/api/webauthn/register/begin").status_code == 403


def test_guest_files_owner_filtering(authed):
    import app as appmod
    gid, guest = _guest()
    mine = DL_DIR / "pytest-mine.mp4"
    others = DL_DIR / "pytest-others.mp4"
    legacy = DL_DIR / "pytest-legacy.mp4"
    for f in (mine, others, legacy):
        f.write_bytes(b"x" * 32)
    appmod._record_owner("pytest-mine.mp4", "kelvin")
    appmod._record_owner("pytest-others.mp4", "someoneelse")
    try:
        admin_names = {f["name"] for f in authed.get("/api/files").json()["files"]}
        guest_names = {f["name"] for f in guest.get("/api/files").json()["files"]}
        assert {"pytest-mine.mp4", "pytest-others.mp4", "pytest-legacy.mp4"} <= admin_names
        assert "pytest-mine.mp4" not in guest_names
        assert "pytest-legacy.mp4" not in guest_names
        assert gid not in admin_names
    finally:
        for f in (mine, others, legacy):
            if f.exists():
                f.unlink()


def test_webauthn_keys_and_register_user_handle(authed):
    from webauthn.helpers import bytes_to_base64url
    r = authed.post("/api/webauthn/register/begin")
    assert r.status_code == 200, r.text
    assert r.json()["user"]["id"] == bytes_to_base64url(b"dl-kelvin")
    rk = authed.get("/api/webauthn/keys")
    assert rk.status_code == 200
    data = rk.json()
    assert data["rpId"] == __import__("app").RP_ID
    assert data["userId"] == bytes_to_base64url(b"dl-kelvin")
    assert isinstance(data["keys"], list)


def test_jobs_scoped_per_guest_and_admin(authed):
    gid1, guest1 = _guest()
    gid2, guest2 = _guest()
    ids = ["pytestjob-kdone", "pytestjob-kact", "pytestjob-g1", "pytestjob-g2"]
    try:
        _mkjob("pytestjob-kdone", "kelvin", "done")
        _mkjob("pytestjob-kact", "kelvin", "downloading")
        _mkjob("pytestjob-g1", gid1, "done")
        _mkjob("pytestjob-g2", gid2, "queued")
        g1 = guest1.get("/api/jobs").json()
        g2 = guest2.get("/api/jobs").json()
        assert {j["id"] for j in g1["active"]} | {j["id"] for j in g1["recent"]} == {"pytestjob-g1"}
        assert {j["id"] for j in g2["active"]} | {j["id"] for j in g2["recent"]} == {"pytestjob-g2"}
        ak = authed.get("/api/jobs").json()
        a_all = {j["id"] for j in ak["active"]} | {j["id"] for j in ak["recent"]}
        assert set(ids) <= a_all
    finally:
        _rmjobs(*ids)


def test_multi_owner_shared_file_safe_deletion(authed, monkeypatch):
    import app as appmod
    monkeypatch.setattr(appmod, "THUMB_DIR", DL_DIR / ".thumbs")
    gid1, guest1 = _guest()
    gid2, guest2 = _guest()
    shared = DL_DIR / "pytest-shared.mp4"
    other = DL_DIR / "pytest-other-only.mp4"
    shared.write_bytes(b"S" * 32)
    other.write_bytes(b"O" * 32)
    thumb = appmod.thumb_path(shared.name)
    thumb.parent.mkdir(parents=True, exist_ok=True)
    thumb.write_bytes(b"\xff\xd8jpg")

    # 兼容旧版单字符串 .owners.json 格式 + 追加多所有者
    appmod._atomic_write_json(OWNERS_FILE, {shared.name: gid1, other.name: "kelvin"}, mode=0o600)
    assert appmod._owners()[shared.name] == [gid1]
    appmod._record_owner(shared.name, gid2)
    assert appmod._owners()[shared.name] == [gid1, gid2]

    try:
        # guest1 无法删 kelvin 的文件
        assert guest1.delete(f"/api/file/{other.name}").status_code == 403
        assert other.exists()
        # guest1 删除共享文件：只移除 guest1 归属，物理文件与缩略图保留给 guest2
        assert guest1.delete(f"/api/file/{shared.name}").status_code == 200
        assert shared.exists() and thumb.exists()
        assert guest1.get(f"/api/file/{shared.name}").status_code == 403
        assert guest2.get(f"/api/file/{shared.name}").status_code == 200
        assert appmod._owners()[shared.name] == [gid2]

        # guest2 一键清空：最后一个归属者移除 → 物理文件与缩略图一并删除
        r = guest2.post("/api/files/clear")
        assert r.status_code == 200 and r.json()["deleted"] == 1
        assert not shared.exists() and not thumb.exists()
        assert shared.name not in appmod._owners()

        # admin 删除多所有者文件 → 无条件立即删除物理文件并清理归属
        shared.write_bytes(b"S2" * 16)
        appmod._record_owner(shared.name, gid1)
        appmod._record_owner(shared.name, gid2)
        assert authed.delete(f"/api/file/{shared.name}").status_code == 200
        assert not shared.exists() and shared.name not in appmod._owners()
    finally:
        for f in (shared, other, thumb):
            if f.exists():
                f.unlink()


def test_guest_cannot_delete_others_vrc_and_scoped_list(authed, monkeypatch):
    import app as appmod
    monkeypatch.setattr(appmod, "ensure_faststart", lambda p: None)
    gid1, guest1 = _guest()
    gid2, guest2 = _guest()
    src = DL_DIR / "pytest-vrc-del-src.mp4"
    src.write_bytes(b"\x00" * 1024)
    tk = appmod.publish_vrc_file(src, "kelvin", "https://example.com/k", owner="kelvin")
    tg1 = appmod.publish_vrc_file(src, "g1", "https://example.com/1", owner=gid1)
    tg2 = appmod.publish_vrc_file(src, "g2", "https://example.com/2", owner=gid2)
    try:
        assert {l["token"] for l in guest1.get("/api/vrc").json()["links"]} == {tg1}
        assert {l["token"] for l in guest2.get("/api/vrc").json()["links"]} == {tg2}
        assert {tk, tg1, tg2} <= {l["token"] for l in authed.get("/api/vrc").json()["links"]}
        assert guest1.delete(f"/api/vrc/{tk}").status_code == 403
        assert guest1.delete(f"/api/vrc/{tg2}").status_code == 403
        assert guest1.delete(f"/api/vrc/{tg1}").status_code == 200
        assert not (VRC_DIR / f"{tg1}.mp4").exists()
    finally:
        _cleanup_vrc(tk, tg1, tg2)
        if src.exists():
            src.unlink()


def test_guest_cannot_download_others_file(authed):
    import app as appmod
    gid, guest = _guest()
    mine = DL_DIR / "pytest-dl-mine.mp4"
    others = DL_DIR / "pytest-dl-other.mp4"
    mine.write_bytes(b"A" * 32)
    others.write_bytes(b"B" * 32)
    appmod._record_owner("pytest-dl-mine.mp4", gid)
    appmod._record_owner("pytest-dl-other.mp4", "kelvin")
    try:
        r = guest.get("/api/file/pytest-dl-other.mp4")
        assert r.status_code == 403 and r.headers["content-type"].startswith("application/json")
        r_zh = guest.get("/api/file/pytest-dl-other.mp4",
                         headers={"Accept": "text/html", "Accept-Language": "zh-CN"})
        assert r_zh.status_code == 403 and "只能下载自己的文件" in r_zh.text
        r_en = guest.get("/api/file/pytest-dl-other.mp4", headers={"Accept": "text/html"})
        assert r_en.status_code == 403 and "You can only download your own files" in r_en.text
        assert guest.get("/api/file/pytest-dl-mine.mp4").content == b"A" * 32
        assert authed.get("/api/file/pytest-dl-other.mp4").content == b"B" * 32
    finally:
        for f in (mine, others):
            if f.exists():
                f.unlink()


def test_guest_jobs_survive_many_recent_jobs(authed):
    gid, guest = _guest()
    base = time.time()
    made = []
    try:
        _mkjob("pytestjob-mine", gid, "done", created=base - 1000)
        for i in range(65):
            jid = f"pytestjob-k{i:02d}"
            _mkjob(jid, "kelvin", "done", created=base + i)
            made.append(jid)
        mk = guest.get("/api/jobs").json()
        m_all = {j["id"] for j in mk["active"]} | {j["id"] for j in mk["recent"]}
        assert m_all == {"pytestjob-mine"}
    finally:
        _rmjobs("pytestjob-mine", *made)


def test_queue_limit_per_guest_and_admin(authed, monkeypatch):
    import app as appmod

    async def noop_put(_):
        return None

    monkeypatch.setattr(appmod.queue, "put", noop_put)
    _, guest = _guest()
    payload = {"url": "https://www.bilibili.com/video/BV1xx411c7mD", "title": "t",
               "option": {"id": "b360", "kind": "video", "label": "360P", "height": 360}}
    ids = []
    try:
        for _ in range(appmod.MAX_QUEUE):
            r = guest.post("/api/download", json=payload)
            assert r.status_code == 200, r.text
            ids.append(r.json()["id"])
        assert guest.post("/api/download", json=payload).status_code == 429
        r_admin = authed.post("/api/download", json=payload)
        assert r_admin.status_code == 200
        ids.append(r_admin.json()["id"])
    finally:
        _rmjobs(*ids)


def test_file_to_vrc_link(authed, monkeypatch):
    import app as appmod
    monkeypatch.setattr(appmod, "ensure_faststart", lambda p: None)
    gid, guest = _guest()
    mine = DL_DIR / "pytest-fv-mine [abc123].mp4"
    audio = DL_DIR / "pytest-fv-audio.mp3"
    others = DL_DIR / "pytest-fv-other.mp4"
    for f in (mine, audio, others):
        f.write_bytes(b"\x00" * 1024)
    appmod._record_owner(mine.name, gid)
    appmod._record_owner(audio.name, gid)
    appmod._record_owner(others.name, "kelvin")
    tokens = []
    try:
        r = guest.post(f"/api/file/{mine.name}/vrc")
        assert r.status_code == 200, r.text
        token = r.json()["token"]
        tokens.append(token)
        assert r.json()["vrc_url"] == f"/vrc/{token}.mp4"
        meta = json.loads((VRC_DIR / f"{token}.json").read_text())
        assert meta["owner"] == gid and meta["file"] == mine.name and meta["title"] == "pytest-fv-mine"
        assert guest.post(f"/api/file/{mine.name}/vrc").json()["token"] == token
        assert token in {l["token"] for l in guest.get("/api/vrc").json()["links"]}
        assert _anon().get(f"/vrc/{token}.mp4").status_code == 200
        assert guest.post(f"/api/file/{others.name}/vrc").status_code == 403
        assert guest.post(f"/api/file/{audio.name}/vrc").status_code == 422
        assert authed.post("/api/file/pytest-fv-missing.mp4/vrc").status_code == 404
        assert guest.post("/api/file/..%2Fapp.py/vrc").status_code in (404, 405)
        r2 = authed.post(f"/api/file/{others.name}/vrc")
        assert r2.status_code == 200
        tokens.append(r2.json()["token"])
        assert json.loads((VRC_DIR / f"{r2.json()['token']}.json").read_text())["owner"] == "kelvin"
    finally:
        _cleanup_vrc(*tokens)
        for f in (mine, audio, others):
            if f.exists():
                f.unlink()


def test_accept_language_and_error_contract(authed, monkeypatch):
    from types import SimpleNamespace
    import app as appmod
    assert appmod._accept_lang("") == "en"
    assert appmod._accept_lang("ja-JP,ja;q=0.9") == "en"
    assert appmod._accept_lang("en-US,en;q=0.9,zh-CN;q=0.8") == "en"
    assert appmod._accept_lang("zh-CN,zh;q=0.9,en;q=0.8") == "zh"
    assert appmod._accept_lang("fr;q=0.9,zh-TW;q=0.5") == "zh"

    c = _anon()
    r = c.post("/api/guest/verify", json={"answer": "wrong"})
    assert r.status_code == 401
    assert r.json() == {"detail": "Wrong answer", "code": "wrong_answer"}

    _, guest = _guest()
    r2 = guest.post("/api/parse", json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "playlist": True})
    assert r2.status_code == 403
    assert r2.json() == {"detail": "Playlists are restricted to administrators", "code": "playlist_admin_only"}

    monkeypatch.setattr(appmod.shutil, "disk_usage", lambda p: SimpleNamespace(total=10**11, used=10**11 - 1024, free=1024))
    r3 = guest.post("/api/download", json={"url": "https://www.bilibili.com/video/BV1xx411c7mD", "option": {"id": "b360"}})
    assert r3.status_code == 507
    assert r3.json()["code"] == "disk_full" and "disk space" in r3.json()["detail"].lower()
