"""管理员 /admin 监控面板、fail2ban 受控解封、流量统计与存储清理测试（里程碑 3）。"""
import datetime
import json
import pathlib
import sys
import time

import pytest
from fastapi.testclient import TestClient

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import admin_monitor as mon  # noqa: E402
import app as appmod  # noqa: E402

AUTH_FILE = BASE / "auth.json"
PW_FILE = BASE / ".auth_password"
USERS_FILE = BASE / "users.json"
OWNERS_FILE = BASE / ".owners.json"
PW_KEY_FILE = BASE / ".pw_key"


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
                    p.unlink(missing_ok=True)
                else:
                    p.write_bytes(data)
                    p.chmod(0o600)
            except Exception as e:
                print(f"WARN restore {p.name}: {e}", file=sys.stderr)
        appmod.jobs.clear()


@pytest.fixture(autouse=True)
def _isolated_dirs(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    vrc = tmp_path / "vrc"
    up = tmp_path / "uploads"
    dl = tmp_path / "downloads"
    work = tmp_path / "work"
    for d in (logs, vrc, up, dl, work):
        d.mkdir()
    monkeypatch.setattr(appmod, "LOG_DIR", logs)
    monkeypatch.setattr(appmod, "AUTH_LOG", logs / "auth.log")
    monkeypatch.setattr(appmod, "VRC_DIR", vrc)
    monkeypatch.setattr(appmod, "UPLOAD_DIR", up)
    monkeypatch.setattr(appmod, "DL_DIR", dl)
    monkeypatch.setattr(appmod, "WORK_DIR", work)
    monkeypatch.setattr(appmod, "VRC_TRAFFIC", mon.VrcTrafficStore(logs / "vrc_traffic.json"))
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


def test_admin_routes_require_admin():
    anon = TestClient(appmod.app)
    assert anon.get("/admin", follow_redirects=False).status_code == 303
    assert anon.get("/admin.html", follow_redirects=False).status_code == 303
    assert anon.get("/api/admin/overview").status_code == 401
    assert anon.post("/api/admin/fail2ban/unban", json={"ip": "1.2.3.4"}).status_code == 401
    assert anon.post("/api/admin/cleanup", json={"target": "all"}).status_code == 401

    guest = _guest_client()
    assert guest.get("/admin", follow_redirects=False).status_code == 403
    assert guest.get("/admin.html", follow_redirects=False).status_code == 403
    assert guest.get("/api/admin/overview").status_code == 403
    assert guest.post("/api/admin/fail2ban/unban", json={"ip": "1.2.3.4"}).status_code == 403
    assert guest.post("/api/admin/cleanup", json={"target": "all"}).status_code == 403


def test_parse_auth_log_counts_and_top_ips(tmp_path):
    now = time.time()
    ts_old = datetime.datetime.fromtimestamp(now - 90000).strftime("%Y-%m-%d %H:%M:%S")
    ts_new1 = datetime.datetime.fromtimestamp(now - 120).strftime("%Y-%m-%d %H:%M:%S")
    ts_new2 = datetime.datetime.fromtimestamp(now - 60).strftime("%Y-%m-%d %H:%M:%S")
    log = tmp_path / "auth.log"
    log.write_text(
        f"{ts_old} AUTH-FAIL ip=9.9.9.9\n"
        f"{ts_new1} AUTH-FAIL ip=185.220.101.4\n"
        f"{ts_new1} AUTH-FAIL ip=185.220.101.4\n"
        f"{ts_new2} AUTH-LOCK ip=185.220.101.4\n"
        f"{ts_new2} AUTH-OK ip=10.0.0.2 user=kelvin\n"
        f"{ts_new2} COOKIES-BREAKER platform=youtube\n",
        encoding="utf-8",
    )
    res = mon.parse_auth_log(log, now=now)
    assert res["fail_24h"] == 3
    assert res["lock_24h"] == 1
    assert res["ok_24h"] == 1
    assert res["breaker_24h"] == 1
    assert res["top_fail_ips"] == [{"ip": "185.220.101.4", "count": 3}]
    assert res["recent"][0]["event"] == "COOKIES-BREAKER"


def test_fail2ban_parse_and_ip_validation(monkeypatch):
    sample = (
        "Status for the jail: dl-site\n"
        "|- Filter\n"
        "|  |- Currently failed:\t2\n"
        "|  |- Total failed:\t18\n"
        "`- Actions\n"
        "   |- Currently banned:\t2\n"
        "   |- Total banned:\t5\n"
        "   `- Banned IP list:\t185.220.101.4 2001:db8::1\n"
    )
    parsed = mon.parse_fail2ban_status_output(sample)
    assert parsed["available"] is True
    assert parsed["currently_banned"] == 2
    assert parsed["banned_ips"] == ["185.220.101.4", "2001:db8::1"]

    for bad in ("", "not-an-ip", "1.2.3.4; rm -rf /", "-v", "127.0.0.1 && id"):
        with pytest.raises(ValueError):
            mon.unban_fail2ban_ip(bad)

    seen = []

    class FakeProc:
        def __init__(self, rc=0, stdout="", stderr=""):
            self.returncode, self.stdout, self.stderr = rc, stdout, stderr

    monkeypatch.setattr(mon.subprocess, "run", lambda cmd, **kw: (seen.append(cmd), FakeProc(0, "1\n"))[1])
    assert mon.unban_fail2ban_ip("2001:0db8::1", ctl_cmd=["sudo", "-n", "dl-fail2ban-ctl", "unban"]) == "2001:db8::1"
    assert seen[-1] == ["sudo", "-n", "dl-fail2ban-ctl", "unban", "2001:db8::1"]

    admin = _admin_client()
    assert admin.post("/api/admin/fail2ban/unban", json={"ip": "bad;ip"}).status_code == 422

    monkeypatch.setattr(appmod, "unban_fail2ban_ip", lambda ip: ip)
    monkeypatch.setattr(appmod, "get_fail2ban_status", lambda: {
        "available": True, "jail": "dl-site", "currently_failed": 0, "total_failed": 1,
        "currently_banned": 0, "total_banned": 1, "banned_ips": [], "reason": "",
    })
    r = admin.post("/api/admin/fail2ban/unban", json={"ip": "185.220.101.4"})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert "FAIL2BAN-UNBAN" in appmod.AUTH_LOG.read_text(encoding="utf-8")


def test_egress_parse_and_vrc_traffic_counting(tmp_path):
    eg = tmp_path / "egress.log"
    al = tmp_path / "egress_alert.txt"
    eg.write_text(
        "2026-11-20 23:55:00 当日出站 2.50 GiB（累计 40.0 GiB）\n"
        "2026-11-21 23:55:00 当日出站 11.40 GiB（累计 51.4 GiB）\n",
        encoding="utf-8",
    )
    al.write_text("[2026-11-21] 下载站出站流量异常：当日 11.40 GiB（阈值 10 GiB）\n", encoding="utf-8")
    tr = mon.parse_egress_log(eg, al)
    assert tr["latest_gib"] == 11.4 and tr["cumulative_gib"] == 51.4
    assert tr["daily"][1]["alert"] is True
    assert len(tr["alerts"]) == 1

    src = tmp_path / "v.mp4"
    payload = b"0123456789" * 200
    src.write_bytes(payload)
    appmod.ensure_faststart = lambda p: None
    token = appmod.publish_vrc_file(src, "流量测试视频", "", "kelvin", ttl_s=appmod.VRC_UPLOAD_TTL_S, source="upload", move=True)

    anon = TestClient(appmod.app)
    assert anon.head(f"/vrc/{token}.mp4").status_code == 200
    assert appmod.VRC_TRAFFIC.snapshot() == {}  # HEAD 不记播放次数

    r = anon.get(f"/vrc/{token}.mp4")
    assert r.status_code == 200
    r2 = anon.get(f"/vrc/{token}.mp4", headers={"Range": "bytes=0-99"})
    assert r2.status_code == 206
    r3 = anon.get(f"/vrc/{token}.mp4", headers={"Range": "bytes=100-199"})
    assert r3.status_code == 206

    snap = appmod.VRC_TRAFFIC.snapshot()
    assert snap[token]["hits"] == 2
    assert snap[token]["bytes"] == len(payload) + 200


def test_vrc_traffic_aborts_disk_read_on_client_disconnect(tmp_path):
    import asyncio

    big = tmp_path / "big.mp4"
    big.write_bytes(b"x" * (512 * 1024))  # 8 个 64KB chunk
    resp = appmod.VrcTrafficFileResponse(big, media_type="video/mp4", token="abortedtok123456")

    disconnect_ev = asyncio.Event()
    chunks_sent = 0

    async def fake_receive():
        await disconnect_ev.wait()
        return {"type": "http.disconnect"}

    async def fake_send(msg):
        nonlocal chunks_sent
        if msg.get("type") == "http.response.body":
            chunks_sent += 1
            if chunks_sent == 2:
                disconnect_ev.set()
                await asyncio.sleep(0)

    scope = {"type": "http", "method": "GET", "headers": [(b"range", b"bytes=0-")]}
    asyncio.run(resp(scope, fake_receive, fake_send))

    snap = appmod.VRC_TRAFFIC.snapshot()
    # 第 2 个 chunk 发送期间断开：第 2 个 chunk 不计入已送达字节，且不会继续读完剩余 6 个 chunk
    assert chunks_sent == 2
    assert snap["abortedtok123456"]["hits"] == 1
    assert snap["abortedtok123456"]["bytes"] == 65536


def test_admin_overview_and_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(appmod, "ensure_faststart", lambda p: None)
    monkeypatch.setattr(appmod, "get_fail2ban_status", lambda: {
        "available": False, "jail": "dl-site", "currently_failed": 0, "total_failed": 0,
        "currently_banned": 0, "total_banned": 0, "banned_ips": [], "reason": "linux_only",
    })
    src = tmp_path / "alive.mp4"
    src.write_bytes(b"vrc-bytes-12345")
    tok_alive = appmod.publish_vrc_file(src, "72h片源", "", "kelvin", ttl_s=appmod.VRC_UPLOAD_TTL_S, source="upload", move=True)

    # 再造一个已过期的 VRC 和一个超期废弃上传目录
    expired_tok = "deadbeefdeadbeef"
    (appmod.VRC_DIR / f"{expired_tok}.mp4").write_bytes(b"old")
    (appmod.VRC_DIR / f"{expired_tok}.json").write_text(
        json.dumps({"token": expired_tok, "created": 1000, "ttl_s": 86400, "expires_at": 87400}),
        encoding="utf-8",
    )
    stale_up = appmod.UPLOAD_DIR / "aaaaaaaaaaaaaaaa"
    stale_up.mkdir()
    (stale_up / "meta.json").write_text("{}", encoding="utf-8")
    import os
    old_ts = time.time() - appmod.UPLOAD_STALE_S - 120
    os.utime(stale_up / "meta.json", (old_ts, old_ts))

    anon = TestClient(appmod.app)
    assert anon.get(f"/vrc/{tok_alive}.mp4").status_code == 200

    admin = _admin_client()
    assert admin.get("/admin").status_code == 200
    ov = admin.get("/api/admin/overview")
    assert ov.status_code == 200, ov.text
    body = ov.json()
    assert set(body.keys()) == {"now", "security", "traffic", "storage", "system"}
    assert isinstance(body["security"]["guest_answer_default"], bool)
    assert body["traffic"]["vrc_total_hits"] == 1
    assert body["traffic"]["vrc_total_bytes"] == len(b"vrc-bytes-12345")
    assert any(x["token"] == tok_alive and x["hits"] == 1 for x in body["storage"]["vrc_links"])

    cl = admin.post("/api/admin/cleanup", json={"target": "all"})
    assert cl.status_code == 200
    assert cl.json() == {"ok": True, "removed_vrc": 1, "removed_uploads": 1}
    assert not (appmod.VRC_DIR / f"{expired_tok}.mp4").exists()
    assert not stale_up.exists()
    assert (appmod.VRC_DIR / f"{tok_alive}.mp4").is_file()
