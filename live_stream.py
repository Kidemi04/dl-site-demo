"""OBS / MediaMTX 直播控制。媒体不经过 FastAPI，视频始终不重新编码。"""
import asyncio
import base64
import hmac
import json
import os
import posixpath
import re
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse


TOKEN = re.compile(r"[a-f0-9]{48}")
INTERNAL_PATHS = {"/api/live/_auth", "/api/live/_bridge"}


def is_live_path(path):
    path = posixpath.normpath("/" + path.lstrip("/"))
    return path == "/live.html" or path == "/api/live" or path.startswith("/api/live/")


class LiveError(Exception):
    def __init__(self, code: str, status: int = 503):
        self.code, self.status = code, status


class LiveService:
    def __init__(self, base: Path, users, env=None):
        env = os.environ if env is None else env
        self.enabled = env.get("DL_LIVE_ENABLED") == "1"
        self.admin_only = env.get("DL_LIVE_ADMIN_ONLY") == "1"
        self.publish_base = env.get("DL_LIVE_PUBLISH_URL", "").rstrip("/")
        self.playback_base = env.get("DL_LIVE_PLAYBACK_URL", "").rstrip("/")
        self.api_base = env.get("DL_LIVE_API", "http://127.0.0.1:9997").rstrip("/")
        self.rtsp_base = env.get("DL_LIVE_LOCAL_RTSP", "rtsp://127.0.0.1:8554").rstrip("/")
        self.secret = env.get("DL_LIVE_AUTH_SECRET", "")
        self.state_file = base / ".live_channels.json"
        self.users = users
        self.lock = threading.RLock()
        self.max_channels = max(1, min(4, int(env.get("DL_LIVE_MAX_CHANNELS", "1"))))
        self.max_readers = max(1, min(20, int(env.get("DL_LIVE_MAX_READERS", "4"))))
        self.session_hours = max(1, min(12, int(env.get("DL_LIVE_SESSION_HOURS", "4"))))
        self.http = requests.Session()
        self.http.trust_env = False  # 本地管理请求绝不经过系统代理
        if self.enabled:
            for value, schemes, local in (
                (self.publish_base, {"rtmp", "rtmps"}, False),
                (self.playback_base, {"rtsp", "rtspt"}, False),
                (self.api_base, {"http"}, True),
                (self.rtsp_base, {"rtsp"}, True),
            ):
                u = urlsplit(value)
                if (u.scheme not in schemes or not u.hostname or u.username or u.password
                        or u.query or u.fragment or u.path not in ("", "/")
                        or (local and u.hostname not in {"127.0.0.1", "::1"})):
                    raise ValueError("Invalid live service URL configuration")
            if not re.fullmatch(r"[a-f0-9]{64}", self.secret):
                raise ValueError("DL_LIVE_AUTH_SECRET must contain 64 random hex characters")

    def _load(self):
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError()
            for owner, channel in data.items():
                if (not isinstance(owner, str) or not isinstance(channel, dict)
                        or not TOKEN.fullmatch(channel.get("publish_token", ""))
                        or not TOKEN.fullmatch(channel.get("view_token", ""))
                        or not isinstance(channel.get("enabled"), bool)
                        or not isinstance(channel.get("expires"), int)):
                    raise ValueError()
            return data
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, TypeError):
            raise LiveError("stateUnavailable") from None

    def _save(self, data):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_name(self.state_file.name + "." + secrets.token_hex(4))
        try:
            fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                json.dump(data, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.state_file)
            self.state_file.chmod(0o600)
        finally:
            tmp.unlink(missing_ok=True)

    def _require(self):
        if not self.enabled:
            raise LiveError("notConfigured")

    def _active(self, owner, channel):
        return bool(self.can_manage(owner) and channel["enabled"]
                    and channel["expires"] > time.time())

    def can_manage(self, owner):
        user = self.users().get(owner)
        return bool(user is not None and not user.get("disabled")
                    and (not self.admin_only or user.get("role") == "admin"))

    def _require_owner(self, owner):
        if not self.can_manage(owner):
            raise LiveError("denied", 403)

    def _api(self, method, path, *, missing=False):
        try:
            r = self.http.request(method, self.api_base + "/v3/" + path,
                                  timeout=(1, 2), allow_redirects=False)
            if r.status_code == 404 and missing:
                return None
            r.raise_for_status()
            return r.json() if r.content else {}
        except (requests.RequestException, ValueError):
            raise LiveError("serverUnavailable") from None

    @staticmethod
    def _paths(channel):
        return "in/" + channel["publish_token"], "live/" + channel["view_token"]

    def _snapshot(self):
        data = self._api("GET", "paths/list")
        return {item["name"]: item for item in data.get("items", [])}

    def expire(self):
        """不依赖流媒体版本的认证缓存行为，最多 5 秒内踢掉到期或已禁用账号。"""
        if not self.enabled:
            return
        with self.lock:
            data = self._load()
            expired = [c for owner, c in data.items() if not self._active(owner, c)]
            if expired:
                snapshot = self._snapshot()
                for channel in expired:
                    self._disconnect(channel, snapshot)

    def _disconnect(self, channel, snapshot=None):
        # 先在持久状态撤销权限，再踢掉现存连接；旧连接不靠下次认证才失效。
        paths = self._paths(channel)
        snapshot = self._snapshot() if snapshot is None else snapshot
        objects = [snapshot.get(path) for path in paths]
        kinds = {"rtmpConn": "rtmpconns", "rtspSession": "rtspsessions"}
        for obj in objects:
            if not obj:
                continue
            refs = [obj.get("source")] + obj.get("readers", [])
            for ref in refs:
                if not ref:
                    continue
                kind, identifier = kinds.get(ref.get("type")), ref.get("id", "")
                if not kind or not re.fullmatch(r"[a-f0-9-]{36}", identifier):
                    raise LiveError("disconnectFailed")
                self._api("POST", kind + "/kick/" + identifier, missing=True)

    def describe(self, owner):
        self._require_owner(owner)
        if not self.enabled:
            return {"configured": False, "channel": None}
        with self.lock:
            channel = self._load().get(owner)
            result = {"configured": True, "channel": None, "max_readers": self.max_readers,
                      "session_hours": self.session_hours}
            try:
                snapshot = self._snapshot()
                result["server_available"] = True
            except LiveError:
                result["server_available"] = False
            if not channel:
                return result
            active = self._active(owner, channel)
            incoming = outgoing = None
            if result["server_available"]:
                incoming, outgoing = [snapshot.get(p) for p in self._paths(channel)]
            ready = bool(active and outgoing and outgoing.get("ready"))
            result["channel"] = {
                "enabled": active, "expires": channel["expires"],
                "state": ("unknown" if not result["server_available"] else
                          "live" if ready else "preparing" if active and incoming and incoming.get("ready")
                          else "waiting" if active else "paused"),
                "viewers": len((outgoing or {}).get("readers", [])) if result["server_available"] else None,
                "publish_url": self.publish_base + "/in",
                "playback_url": self.playback_base + "/live/" + channel["view_token"],
                "vlc_url": self.playback_base.replace("rtspt:", "rtsp:") + "/live/" + channel["view_token"],
            }
            return result

    def credentials(self, owner):
        self._require_owner(owner)
        self._require()
        with self.lock:
            channel = self._load().get(owner)
            if not channel:
                raise LiveError("noChannel", 404)
            return {"stream_key": channel["publish_token"]}

    def change(self, owner, action):
        self._require_owner(owner)
        self._require()
        with self.lock:
            data = self._load()
            channel = data.get(owner)
            if action == "create" and channel:
                return
            if action != "create" and not channel:
                raise LiveError("noChannel", 404)
            if action in {"create", "enable"}:
                if sum(self._active(u, c) for u, c in data.items() if u != owner) >= self.max_channels:
                    raise LiveError("capacity", 409)
                self._api("GET", "config/global/get")
                if not channel:
                    channel = {"publish_token": secrets.token_hex(24), "view_token": secrets.token_hex(24),
                               "created": int(time.time()), "enabled": False, "expires": 0}
                    data[owner] = channel
                if not self._active(owner, channel):
                    # 过期连接可能尚在退出；重新开播之前清理，避免旧连接复活。
                    self._disconnect(channel)
                    channel.update(enabled=True, expires=int(time.time()) + self.session_hours * 3600)
                self._save(data)
            elif action in {"pause", "rotate"}:
                channel["enabled"] = False
                self._save(data)
                self._disconnect(channel)
                if action == "rotate":
                    channel.update(publish_token=secrets.token_hex(24), view_token=secrets.token_hex(24), expires=0)
                    self._save(data)
            else:
                raise LiveError("invalidAction", 422)

    def internal_ok(self, authorization):
        if not self.enabled:
            return False
        expected = "Basic " + base64.b64encode(("live-auth:" + self.secret).encode()).decode()
        return hmac.compare_digest(authorization or "", expected)

    def authorize(self, payload):
        self._require()
        path, action, protocol = payload.get("path"), payload.get("action"), payload.get("protocol")
        if not isinstance(path, str) or protocol not in {"rtmp", "rtsp"}:
            raise LiveError("denied", 403)
        local_bridge = (payload.get("ip") in {"127.0.0.1", "::1"}
                        and payload.get("user") == "bridge"
                        and hmac.compare_digest(str(payload.get("password", "")), self.secret))
        with self.lock:
            for owner, channel in self._load().items():
                if not self._active(owner, channel):
                    continue
                incoming, outgoing = self._paths(channel)
                allowed = ((path == incoming and action == "publish" and protocol == "rtmp")
                           or (path == incoming and action == "read" and local_bridge and protocol == "rtsp")
                           or (path == outgoing and action == "publish" and local_bridge and protocol == "rtsp")
                           or (path == outgoing and action == "read" and protocol == "rtsp"))
                if allowed:
                    return {"expireAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(channel["expires"]))}
        raise LiveError("denied", 403)

    def bridge(self, path):
        with self.lock:
            for owner, channel in self._load().items():
                incoming, outgoing = self._paths(channel)
                if path == incoming and self._active(owner, channel):
                    base = self.rtsp_base.replace("rtsp://", "rtsp://bridge:" + self.secret + "@", 1)
                    return {"input": base + "/" + incoming, "output": base + "/" + outgoing}
        raise LiveError("denied", 403)


def live_router(service):
    router = APIRouter()

    def response(fn):
        try:
            return JSONResponse(fn(), headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
        except LiveError as e:
            return JSONResponse({"detail": "live." + e.code}, status_code=e.status,
                                headers={"Cache-Control": "no-store"})

    def same_origin(request):
        origin = request.headers.get("origin")
        if request.headers.get("sec-fetch-site") == "cross-site":
            raise HTTPException(403, "live.denied")
        if origin:
            base = urlsplit(str(request.base_url))
            proto = (request.headers.get("x-forwarded-proto") or base.scheme or "http").split(",")[0].strip().lower()
            host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or base.netloc or "").split(",")[0].strip().lower()
            p = urlsplit(origin.strip())
            norm = f"{p.scheme.lower()}://{p.netloc.lower()}" if p.scheme and p.netloc else origin.strip().rstrip("/").lower()
            if norm != f"{proto}://{host}":
                raise HTTPException(403, "live.denied")

    @router.get("/api/live")
    def status(request: Request):
        return response(lambda: service().describe(request.state.username))

    @router.post("/api/live/credentials")
    def credentials(request: Request):
        same_origin(request)
        return response(lambda: service().credentials(request.state.username))

    @router.post("/api/live/{action}")
    def change(action: str, request: Request):
        if action not in {"create", "enable", "pause", "rotate"}:
            raise HTTPException(404)
        same_origin(request)
        def perform():
            service().change(request.state.username, action)
            return service().describe(request.state.username)
        return response(perform)

    # 固定路由必须在动态 action 前注册，否则 _auth 被动态路由抢走。
    @router.post("/api/live/_auth")
    def auth(payload: dict, request: Request):
        if not service().internal_ok(request.headers.get("authorization")):
            raise HTTPException(403)
        return response(lambda: service().authorize(payload))

    @router.post("/api/live/_bridge")
    def bridge(payload: dict, request: Request):
        if not service().internal_ok(request.headers.get("authorization")):
            raise HTTPException(403)
        return response(lambda: service().bridge(payload.get("path")))

    router.routes.sort(key=lambda route: "{" in route.path)
    return router


async def live_watchdog(service):
    while True:
        try:
            await asyncio.to_thread(service().expire)
        except (LiveError, OSError):
            pass  # 本机管理 API 暂不可用时继续重试，状态接口会明确显示 unknown。
        await asyncio.sleep(5)
