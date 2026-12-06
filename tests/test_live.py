"""直播访问边界、持久状态和连接撤销；不依赖真实流媒体服务器。"""
import base64
import json
import time

import pytest
from fastapi.testclient import TestClient

import app as appmod
from live_stream import LiveError, LiveService
from scripts.configure_live import config


@pytest.fixture
def live(tmp_path, monkeypatch):
    users = {"one": {"role": "admin"}, "two": {"role": "member"}}
    env = {"DL_LIVE_ENABLED": "1", "DL_LIVE_PUBLISH_URL": "rtmp://live.example:1935",
           "DL_LIVE_PLAYBACK_URL": "rtspt://live.example:8554", "DL_LIVE_AUTH_SECRET": "a" * 64}
    service = LiveService(tmp_path, lambda: users, env)
    calls = []
    def media(method, path, **kwargs):
        calls.append((method, path))
        if path.startswith("paths/get/"):
            return None
        return {}
    monkeypatch.setattr(service, "_api", media)
    monkeypatch.setattr(appmod, "live_service", service)
    monkeypatch.setattr(appmod, "USERS", {"secret": "pytest", "users": users})
    monkeypatch.setattr(appmod, "valid_session", lambda cookie: cookie if cookie in users and not users[cookie].get("disabled") else None)
    return service, users, calls


@pytest.fixture
def client(live):
    # 不进入 lifespan：不启动下载 worker，也不接触账号文件。
    c = TestClient(appmod.app)
    c.cookies.set(appmod.SESSION_COOKIE, "one")
    return c


def auth_header(service):
    return {"Authorization": "Basic " + base64.b64encode(("live-auth:" + service.secret).encode()).decode()}


def payload(path, action="read", protocol="rtsp", **extra):
    return {"path": path, "action": action, "protocol": protocol, "ip": "203.0.113.1", **extra}


def test_disabled_is_safe_default(tmp_path):
    service = LiveService(tmp_path, lambda: {"one": {}}, {})
    assert service.describe("one") == {"configured": False, "channel": None}
    assert not service.internal_ok("")
    with pytest.raises(LiveError):
        service.change("one", "create")
    assert not service.state_file.exists()


@pytest.mark.parametrize("path,method", [
    ("/live.html", "get"), ("/assets/%2e%2e/live.html", "get"),
    ("/api/live", "get"), ("/api/live/credentials", "post"),
    ("/api/live/create", "post"), ("/api/live/enable", "post"),
    ("/api/live/pause", "post"), ("/api/live/rotate", "post"),
])
def test_admin_only_blocks_member_page_and_all_controls(client, live, path, method):
    service, _, _ = live
    service.admin_only = True
    client.cookies.set(appmod.SESSION_COOKIE, "two")
    assert getattr(client, method)(path).status_code == 403
    assert not service.state_file.exists()
    assert client.get("/api/me").json()["live_access"] is False
    assert client.get("/api/jobs").status_code == 200


def test_public_asset_prefix_cannot_bypass_live_page_login(client, live):
    service, _, _ = live
    service.admin_only = True
    client.cookies.clear()
    assert client.get("/assets/%2e%2e/live.html", follow_redirects=False).status_code == 303


def test_admin_only_allows_admin_and_revokes_demoted_channel(client, live, monkeypatch):
    service, users, _ = live
    service.admin_only = True
    assert client.get("/api/me").json()["live_access"] is True
    assert client.get("/live.html").status_code == 200
    assert client.post("/api/live/create").status_code == 200
    incoming, outgoing = service._paths(service._load()["one"])
    # 朋友凭观看链接即可播放，不要求网页登录。
    client.cookies.clear()
    assert client.post("/api/live/_auth", json=payload(outgoing), headers=auth_header(service)).status_code == 200
    users["one"]["role"] = "member"
    kicked = []
    monkeypatch.setattr(service, "_disconnect", lambda channel, snapshot=None: kicked.append(channel))
    service.expire()
    assert len(kicked) == 1
    for body in (payload(incoming, "publish", "rtmp"), payload(outgoing)):
        assert client.post("/api/live/_auth", json=body, headers=auth_header(service)).status_code == 403
    with pytest.raises(LiveError) as error:
        service.change("one", "enable")
    assert error.value.status == 403


def test_admin_only_rejects_existing_member_channel(client, live):
    service, _, _ = live
    service.change("two", "create")
    channel = service._load()["two"]
    service.admin_only = True
    with pytest.raises(LiveError):
        service.authorize(payload("in/" + channel["publish_token"], "publish", "rtmp"))
    for fn in (service.describe, service.credentials):
        with pytest.raises(LiveError) as error:
            fn("two")
        assert error.value.status == 403


def test_staging_admin_only_configuration():
    from pathlib import Path
    env, _ = config(Path("/home/ubuntu/projects/dl-site-staging"), "a" * 64,
                    "live.example", admin_only=True)
    assert env["DL_LIVE_ADMIN_ONLY"] == "1"
    unit = Path("deploy/systemd/dl-site-staging.service").read_text()
    assert "Environment=DL_LIVE_ADMIN_ONLY=1" in unit


def test_requires_login_and_no_secret_in_status(client, live):
    service, _, _ = live
    client.cookies.clear()
    assert client.get("/api/live").status_code == 401
    assert client.post("/api/live/create").status_code == 401
    assert client.get("/live.html", follow_redirects=False).status_code == 303
    client.cookies.set(appmod.SESSION_COOKIE, "one")
    r = client.post("/api/live/create")
    assert r.status_code == 200
    original = service._load()["one"]
    assert original["publish_token"] not in r.text
    assert service.secret not in r.text
    assert original["view_token"] in r.text
    assert r.headers["cache-control"] == "no-store"
    r = client.post("/api/live/credentials")
    assert r.json()["stream_key"] == original["publish_token"]
    assert r.headers["cache-control"] == "no-store"
    assert client.get("/api/live/credentials").status_code == 404  # GET 落入站点静态文件路由


def test_owner_isolation_idempotency_and_capacity(client, live):
    service, _, _ = live
    assert client.post("/api/live/create").status_code == 200
    saved = service._load()
    assert client.post("/api/live/create").status_code == 200
    assert service._load() == saved
    client.cookies.set(appmod.SESSION_COOKIE, "two")
    assert client.get("/api/live").json()["channel"] is None
    assert client.post("/api/live/credentials").status_code == 404
    assert client.post("/api/live/pause").status_code == 404
    assert client.post("/api/live/create").status_code == 409
    client.cookies.set(appmod.SESSION_COOKIE, "one")
    assert client.post("/api/live/pause").status_code == 200
    client.cookies.set(appmod.SESSION_COOKIE, "two")
    assert client.post("/api/live/create").status_code == 200


def test_publish_and_view_permissions(live):
    service, users, _ = live
    service.change("one", "create")
    channel = service._load()["one"]
    incoming, outgoing = service._paths(channel)
    assert "expireAt" in service.authorize(payload(incoming, "publish", "rtmp"))
    assert "expireAt" in service.authorize(payload(outgoing))
    bridge = {"ip": "127.0.0.1", "user": "bridge", "password": service.secret}
    assert service.authorize(payload(incoming, **bridge))
    assert service.authorize(payload(outgoing, "publish", **bridge))
    denied = [payload(incoming), payload(outgoing, "publish", "rtmp"), payload(outgoing, "publish"),
              payload(outgoing, "read", "hls"), payload(outgoing, "api"), payload(incoming, "publish", "rtsp"),
              payload("live/" + "0" * 48), payload(outgoing + "/../"),
              payload(outgoing, "publish", user="bridge", password=service.secret)]
    for p in denied:
        with pytest.raises(LiveError):
            service.authorize(p)
    users["one"]["disabled"] = True
    with pytest.raises(LiveError):
        service.authorize(payload(outgoing))


def test_expiry_and_persistence(live):
    service, users, _ = live
    service.change("one", "create")
    data = service._load()
    assert data["one"]["expires"] <= time.time() + 4 * 3600
    second = LiveService(service.state_file.parent, lambda: users, {})
    assert second._load() == data
    data["one"]["expires"] = int(time.time()) - 1
    service._save(data)
    assert not service.describe("one")["channel"]["enabled"]
    with pytest.raises(LiveError):
        service.authorize(payload("live/" + data["one"]["view_token"]))


def test_pause_kicks_broadcaster_bridge_and_viewer(client, live, monkeypatch):
    service, _, calls = live
    service.change("one", "create")
    incoming, outgoing = service._paths(service._load()["one"])
    pub, bridge, viewer = [f"00000000-0000-0000-0000-{i:012d}" for i in range(3)]
    def media(method, path, **kwargs):
        calls.append((method, path))
        if path == "paths/list":
            return {"items": [
                {"name": incoming, "source": {"type": "rtmpConn", "id": pub}, "readers": []},
                {"name": outgoing, "source": {"type": "rtspSession", "id": bridge},
                 "readers": [{"type": "rtspSession", "id": viewer}]},
            ]}
        return {}
    monkeypatch.setattr(service, "_api", media)
    assert client.post("/api/live/pause").status_code == 200
    assert not service._load()["one"]["enabled"]
    for group, identifier in [("rtmpconns", pub), ("rtspsessions", bridge), ("rtspsessions", viewer)]:
        assert ("POST", group + "/kick/" + identifier) in calls
    with pytest.raises(LiveError):
        service.authorize(payload(outgoing))


def test_failure_revokes_new_access_without_claiming_disconnect(client, live, monkeypatch):
    service, _, _ = live
    service.change("one", "create")
    def offline(*args, **kwargs):
        raise LiveError("serverUnavailable")
    monkeypatch.setattr(service, "_api", offline)
    r = client.post("/api/live/pause")
    assert r.status_code == 503
    assert not service._load()["one"]["enabled"]
    status = client.get("/api/live").json()
    assert status["channel"]["state"] == "unknown"
    assert status["channel"]["viewers"] is None


def test_rotate_disconnects_and_invalidates_both_tokens(client, live):
    service, _, _ = live
    client.post("/api/live/create")
    previous = service._load()["one"]
    assert client.post("/api/live/rotate").status_code == 200
    current = service._load()["one"]
    assert current["publish_token"] != previous["publish_token"]
    assert current["view_token"] != previous["view_token"]
    assert not current["enabled"]
    client.post("/api/live/enable")
    for p in service._paths(previous):
        with pytest.raises(LiveError):
            service.authorize(payload(p))


def test_internal_callbacks_cannot_use_browser_session(client, live):
    service, _, _ = live
    client.post("/api/live/create")
    incoming, outgoing = service._paths(service._load()["one"])
    body = payload(outgoing)
    assert client.post("/api/live/_auth", json=body).status_code == 403
    assert client.post("/api/live/_bridge", json={"path": incoming}).status_code == 403
    assert client.post("/api/live/_auth", json=body, headers=auth_header(service)).status_code == 200
    r = client.post("/api/live/_bridge", json={"path": incoming}, headers=auth_header(service))
    assert r.status_code == 200 and "bridge:" in r.json()["input"]
    assert r.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("action", ["create", "pause", "enable", "rotate", "credentials"])
def test_cross_site_live_mutations_rejected(client, action):
    assert client.post("/api/live/" + action, headers={"Origin": "https://evil.example"}).status_code == 403


def test_corrupt_state_fails_closed(client, live):
    service, _, _ = live
    service.state_file.write_text('{"one": null}')
    assert client.post("/api/live/create").status_code == 503
    assert service.state_file.read_text() == '{"one": null}'
    assert client.get("/api/live").status_code == 503


@pytest.mark.parametrize("name,value", [
    ("DL_LIVE_API", "http://example.com:9997"),
    ("DL_LIVE_LOCAL_RTSP", "rtsp://example.com:8554"),
    ("DL_LIVE_PUBLISH_URL", "rtmp://host/injected/path"),
    ("DL_LIVE_PLAYBACK_URL", "https://example.com"),
    ("DL_LIVE_AUTH_SECRET", "short"),
])
def test_invalid_configuration_rejected(live, tmp_path, name, value):
    env = {"DL_LIVE_ENABLED": "1", "DL_LIVE_PUBLISH_URL": "rtmp://example.com:1935",
           "DL_LIVE_PLAYBACK_URL": "rtspt://example.com:8554", "DL_LIVE_AUTH_SECRET": "a" * 64, name: value}
    with pytest.raises(ValueError):
        LiveService(tmp_path, lambda: {}, env)


def test_generated_media_config_has_no_anonymous_publish_or_recording():
    from pathlib import Path
    env, media = config(Path("/home/ubuntu/projects/dl-site"), "a" * 64, "live.example")
    assert env["DL_LIVE_PUBLISH_URL"] == "rtmp://live.example:1935"
    assert media["apiAddress"] == "127.0.0.1:9997"
    assert media["authMethod"] == "http"
    assert media["authHTTPExclude"] == [{"action": "api"}]
    assert media["pathDefaults"]["overridePublisher"] is False
    assert media["pathDefaults"]["record"] is False
    assert media["rtspTransports"] == ["tcp"]
    assert not media["hls"] and not media["webrtc"] and not media["srt"]
    assert media["paths"]["~^live/[a-f0-9]{48}$"]["maxReaders"] == 4


def test_watchdog_disconnects_expired_and_disabled_channels(live, monkeypatch):
    service, users, _ = live
    service.change("one", "create")
    kicked = []
    monkeypatch.setattr(service, "_disconnect", lambda channel, snapshot=None: kicked.append(channel["view_token"]))
    service.expire()
    assert not kicked
    data = service._load()
    data["one"]["expires"] = int(time.time()) - 1
    service._save(data)
    service.expire()
    assert kicked == [data["one"]["view_token"]]
    kicked.clear()
    data["one"]["expires"] = int(time.time()) + 100
    service._save(data)
    users["one"]["disabled"] = True
    service.expire()
    assert kicked == [data["one"]["view_token"]]
