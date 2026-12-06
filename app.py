#!/usr/bin/env python3
"""dl-site — 自研视频下载站后端

- Bilibili: 自定义轻量管线（m 站页面取元数据 → playurl API 取流 → 下载 + ffmpeg 合并）
  无需登录 / 无惧 WAF；匿名画质上限 1080P（try_look 试看档；1080P+/4K 需大会员 cookies）。
- YouTube: yt-dlp 子进程（机房 IP 被风控，必须配合用户上传的浏览器 cookies）。
"""
import asyncio
import functools
import hashlib
import hmac
import json
import math
import multiprocessing
import os
import random
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from collections import deque
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout, as_completed
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from urllib.parse import quote, urlparse, parse_qs

import requests
from fastapi import FastAPI, HTTPException, UploadFile, File, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from admin_monitor import (VrcTrafficStore, collect_storage, collect_system, get_fail2ban_status,
                           parse_auth_log, parse_egress_log, read_nic_bytes, unban_fail2ban_ip)
from live_stream import INTERNAL_PATHS, LiveService, is_live_path, live_router, live_watchdog
from subtitles import (build_ass_from_cues, burn_subtitles_local, decode_subtitle_bytes,
                       dedupe_rolling_cues, extract_subtitle_to_ass, extract_subtitle_to_srt,
                       extract_yt_subtitle_tracks, normalize_subtitle_to_ass, parse_srt_cues,
                       parse_subtitle_cues, probe_video_and_subs, translate_cues_deepseek,
                       translate_subtitles)
from webauthn import (generate_registration_options, verify_registration_response,
                      generate_authentication_options, verify_authentication_response, options_to_json)
from webauthn.helpers import bytes_to_base64url, base64url_to_bytes
from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, PublicKeyCredentialDescriptor,
                                      ResidentKeyRequirement, UserVerificationRequirement)

BASE = Path(__file__).resolve().parent
DL_DIR = BASE / "downloads"
WORK_DIR = BASE / "work"
UPLOAD_DIR = WORK_DIR / "uploads"
STATIC_DIR = BASE / "static"
VRC_DIR = BASE / "vrc"
for d in (DL_DIR, WORK_DIR, UPLOAD_DIR, STATIC_DIR, VRC_DIR):
    d.mkdir(exist_ok=True)

YTDLP = str(BASE / "venv" / "bin" / "yt-dlp")
FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"
YT_COOKIES = BASE / "youtube_cookies.txt"
IG_COOKIES = BASE / "instagram_cookies.txt"
BILI_COOKIES = BASE / "bilibili_cookies.txt"

AUTH_FILE = BASE / "auth.json"
LOGIN_FILE = STATIC_DIR / "login.html"
LOG_DIR = BASE / "logs"
LOG_DIR.mkdir(exist_ok=True)
AUTH_LOG = LOG_DIR / "auth.log"
VRC_TRAFFIC = VrcTrafficStore(LOG_DIR / "vrc_traffic.json")
SESSION_COOKIE = "dlsession"
GUEST_COOKIE = "dlguest"
SESSION_DAYS = 90
_RAW_GUEST_QUESTION = os.environ.get("DL_GUEST_QUESTION", "").strip()
DL_GUEST_QUESTION_EN = os.environ.get("DL_GUEST_QUESTION_EN", "").strip() or _RAW_GUEST_QUESTION or "What is the mystery number?"
DL_GUEST_QUESTION_ZH = os.environ.get("DL_GUEST_QUESTION_ZH", "").strip() or _RAW_GUEST_QUESTION or "什么是神秘 number？"
DL_GUEST_QUESTION = _RAW_GUEST_QUESTION or DL_GUEST_QUESTION_EN
DL_GUEST_ANSWER = os.environ.get("DL_GUEST_ANSWER") or "676767"
DL_GUEST_ANSWER_DEFAULT = not os.environ.get("DL_GUEST_ANSWER")   # 未配置 → 用了公开默认答案
DL_TURNSTILE_SITE_KEY = os.environ.get("DL_TURNSTILE_SITE_KEY", "")
DL_TURNSTILE_SECRET = os.environ.get("DL_TURNSTILE_SECRET", "")
DL_GUEST_LAMBDA_DAILY = int(os.environ.get("DL_GUEST_LAMBDA_DAILY") or 15)
DL_GUEST_MAX_DURATION_S = int(os.environ.get("DL_GUEST_MAX_DURATION_S") or 1500)
DL_BREAKER_YT_HOURLY = int(os.environ.get("DL_BREAKER_YT_HOURLY") or 25)
DL_BREAKER_IG_HOURLY = int(os.environ.get("DL_BREAKER_IG_HOURLY") or 20)
MIN_FREE_BYTES = 2 * 1024**3
JOB_RETENTION_S = 7200
MAX_FINISHED_JOBS = 200
MAX_QUEUE = 5
WORKERS = 3               # 3 个人可同时下载；转码交给 Lambda（全站名额池），本地转码仍然同时只跑 1 个
MAX_PLAYLIST = 50         # 管理员单次播放列表上限（10-04 曾因连续 40+ 次 YouTube 下载触发风控）
MAX_USER_PLAYLISTS = 2    # 每人同时进行中的播放列表
PLAYLIST_GAP = (1.0, 2.0) # 同一列表相邻视频的开始间隔（秒，随机），降低风控概率（10-18 从 2–5 秒调到 1–2 秒）
_playlists: dict = {}     # 短期、按用户隔离的解析快照；客户端不能提交任意批量 URL
BILI_PARTS = 4            # B站 CDN 按连接限速 → 每条流分段并行下载
INFO_TTL = 7200           # YouTube / IG 解析结果（yt-dlp info json）复用窗口，秒（2 小时；过期有自动重试）
BILI_INFO_TTL = 1800      # B站解析结果复用窗口，秒（30 分钟）
DL_YTDLP_FORKSERVER = os.environ.get("DL_YTDLP_FORKSERVER", "1").strip().lower() not in ("0", "false", "no", "off")
YTDLP_SAFE = ["--use-extractors", "default,-generic"]   # 禁用 generic 提取器：只处理白名单站点
YT_CLIENTS_RE = re.compile(r"^[a-z0-9_,\-]+$")
YT_CLIENTS = os.environ.get("DL_YT_CLIENTS", "").strip()
_YT_CLIENTS_VALID = (not YT_CLIENTS) or bool(YT_CLIENTS_RE.fullmatch(YT_CLIENTS))
YT_EXTRACTOR_ARGS = (
    ["--extractor-args", f"youtube:player_client={YT_CLIENTS}"]
    if (YT_CLIENTS and _YT_CLIENTS_VALID) else []
)
# 实验性开关（默认关闭）：YouTube 大文件 dashy + 并发分片下载（有风控风险，实测后再在 .env 开启）
DL_YT_DASHY = os.environ.get("DL_YT_DASHY", "").strip().lower() in ("1", "true", "yes", "on")
DL_YT_FRAGMENTS = max(0, int(os.environ.get("DL_YT_FRAGMENTS") or 0))
_blocking_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="dl-block")


async def _run_blocking(fn, *args, **kwargs):
    """长耗时阻塞任务走专用线程池，避免占满 asyncio 默认 to_thread 池影响快速 API。"""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_blocking_pool, functools.partial(fn, *args, **kwargs))


ACTIVE_JOBS_FILE = LOG_DIR / "active_jobs"
_active_jobs_lock = threading.Lock()
_active_jobs_count = 0


def _write_active_jobs_count(delta: int = 0, *, reset: int | None = None) -> int:
    global _active_jobs_count
    with _active_jobs_lock:
        if reset is not None:
            _active_jobs_count = max(0, int(reset))
        else:
            _active_jobs_count = max(0, _active_jobs_count + delta)
        val = _active_jobs_count
        try:
            _atomic_write_text(ACTIVE_JOBS_FILE, f"{val}\n", mode=0o644)
        except OSError:
            pass
        return val
_transcode_lock = threading.Lock()                      # libx264 同时只跑一个（内存）
# 转码后端（README「转码」）：auto = 配好了就用 Lambda、失败退回本地 · lambda = 只用 Lambda · local = 只用本机
TRANSCODE_MODE = os.environ.get("DL_TRANSCODE", "auto")
TRANSCODE_URL = os.environ.get("DL_TRANSCODE_URL", "")
TRANSCODE_SECRET_FILE = BASE / ".transcode_secret"      # 与 Lambda 共享的 HMAC 密钥（600 · gitignore）
# 编码参数：本地与 Lambda 一致（handler.py 的 X264_ARGS，测试比对）。
# veryfast + crf 24 + 4.5M VBV 上限：比 ultrafast 体积小 60–70% 且开启 CABAC/B 帧，VRChat 加载更流畅
X264_ARGS = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-maxrate", "4.5M", "-bufsize", "9M", "-pix_fmt", "yuv420p"]
# 分段参数（2026-12-05 Lambda 10240MB 实测定，数据在 #1）：每段固定开销约 3 秒（调用 + 下载源文件），
# 每段编码再短也省不了多少；段越多文件越大（每段开头一个关键帧 + VBV 重新起步：60 秒 1080p 切 13 段 +9%，7 段 +3%）
SEG_TARGET_PX = 0.5e9      # 按工作量切（宽×高×帧数），每段约 0.5G 像素 ≈ 4 秒编码（10240MB）
SEG_MIN_S = 8              # 每段至少 8 秒：短视频少切几段，文件大小基本不变
SEG_MAX = 32               # 最多 32 段：长视频靠它提速（段长，关键帧占比小，文件几乎不变）；不能超过 Lambda 的 MAX_SEGMENTS
MAX_TRANSCODE_SIDE = 1080  # 非 admin 转码时短边上限（4K 转码代价太高，VRChat 里也容易卡）；admin 不限
LAMBDA_CONCURRENCY = 96    # 全站同时在跑的转码调用上限 = SEG_MAX × WORKERS（账号并发上限 400，2026-12-05 查）
RECOMMEND_MAX_EST_S = 20   # 最高画质预估转码超过这个秒数、且有可直接下载的 H.264 时，默认推荐后者
PX_RATE_LOCAL = 120e6      # 本机每秒编码像素数的默认值；运行中按实测自我校准（logs/transcode_rates.json）
PX_RATE_LAMBDA = 120e6     # 单个 Lambda（10240MB，veryfast）：2026-12-05 实测 1080p 高动态约 1.18e8（3008MB 时约 3.8e7）

RP_ID = os.environ.get("DL_RP_ID", "dl.example.com")
RP_ORIGIN = os.environ.get("DL_RP_ORIGIN", "https://dl.example.com")

UA_CHROME = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
UA_IPHONE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")

VIDEO_EXTS = (".mp4", ".mp3", ".mkv", ".webm", ".m4a")

UPLOAD_MAX_BYTES = 4 * 1024**3
UPLOAD_MAX_DIRECT_BPS = 5_000_000
UPLOAD_CHUNK_MAX = 16 * 1024**2
UPLOAD_CHUNK_DEFAULT = 8 * 1024**2
UPLOAD_STALE_S = 6 * 3600
UPLOAD_ALLOWED_EXTS = frozenset({".mp4", ".mkv", ".mov"})
UPLOAD_SUB_EXTS = frozenset({".srt", ".ass", ".ssa", ".vtt"})
UPLOAD_SUB_MAX_BYTES = 5 * 1024**2
UPLOAD_ID_RE = re.compile(r"^[0-9a-f]{16}$")
VRC_DEFAULT_TTL_S = 24 * 3600
VRC_UPLOAD_TTL_S = 72 * 3600
VRC_PRUNE_INTERVAL_S = 900
_upload_lock = threading.Lock()
DEEPSEEK_KEY_FILE = BASE / ".deepseek_key"
DEEPSEEK_MODEL = os.environ.get("DL_DEEPSEEK_MODEL", "deepseek-chat")
YT_SUB_LANG_RE = re.compile(r"^[A-Za-z0-9_-]{1,20}$")


def get_deepseek_api_key() -> str:
    try:
        if DEEPSEEK_KEY_FILE.is_file():
            val = DEEPSEEK_KEY_FILE.read_text(encoding="utf-8", errors="replace").strip()
            if val:
                return val
    except OSError:
        pass
    return os.environ.get("DEEPSEEK_API_KEY", "").strip()

def _git_version() -> str:
    """当前部署的提交（短哈希 + 日期），设置页显示，用来确认自动部署是否已生效。"""
    try:
        out = subprocess.run(["git", "-C", str(BASE), "log", "-1", "--format=%h %cs"],
                             capture_output=True, timeout=5)
        return out.stdout.decode(errors="replace").strip()
    except Exception:
        return ""


def _app_version() -> str:
    """版本号（VERSION 文件，Pride versioning：PROUD.DEFAULT.SHAME）+ 提交，如 "1.0.0 (7d0bb9b 2026-09-30)"。"""
    try:
        ver = (BASE / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        ver = ""
    commit = _git_version()
    if ver and commit:
        return f"{ver} ({commit})"
    return ver or commit


APP_VERSION = _app_version()
APP_STARTED = time.time()


async def _vrc_cleanup_loop():
    while True:
        try:
            await asyncio.to_thread(prune_expired_vrc)
            await asyncio.to_thread(prune_stale_uploads)
        except Exception:
            pass
        await asyncio.sleep(VRC_PRUNE_INTERVAL_S)


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not _YT_CLIENTS_VALID:
        _timing_log(f"WARN invalid DL_YT_CLIENTS={YT_CLIENTS!r}, ignored")
    if DL_GUEST_ANSWER_DEFAULT:
        _timing_log("WARN DL_GUEST_ANSWER not set, using the public default answer")
    app.state.workers = [asyncio.create_task(worker()) for _ in range(WORKERS)]
    app.state.cleanup_task = asyncio.create_task(_vrc_cleanup_loop())
    if live_service.enabled:
        app.state.live_watchdog = asyncio.create_task(live_watchdog(lambda: live_service))
    try:
        yield
    finally:
        tasks = list(getattr(app.state, "workers", []))
        ct = getattr(app.state, "cleanup_task", None)
        if ct is not None:
            tasks.append(ct)
        wd = getattr(app.state, "live_watchdog", None)
        if wd is not None:
            tasks.append(wd)
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(title="dl-site", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)   # 不暴露接口文档
live_service = LiveService(BASE, lambda: USERS["users"])
app.include_router(live_router(lambda: live_service))
jobs: dict = {}


class AppError(HTTPException):
    """带稳定错误码的业务 HTTP 异常：detail 默认英文，前端按 code + params 本地化。"""

    def __init__(self, status_code: int, code: str, detail: str, params: dict | None = None):
        super().__init__(status_code=status_code, detail=detail)
        self.code = code
        self.params = params or {}


class JobError(RuntimeError):
    """后台任务失败异常：携带稳定错误码，供 /api/jobs 返回 error_code / error_params。"""

    def __init__(self, code: str, message: str, params: dict | None = None):
        super().__init__(message)
        self.code = code
        self.params = params or {}


def _error_body(detail: str, code: str | None = None, params: dict | None = None) -> dict:
    body: dict = {"detail": detail}
    if code:
        body["code"] = code
    if params:
        body["params"] = params
    return body


@app.exception_handler(AppError)
async def _app_error_handler(request: Request, exc: AppError):
    return JSONResponse(_error_body(exc.detail, exc.code, exc.params), status_code=exc.status_code)


@app.exception_handler(JobError)
async def _job_error_handler(request: Request, exc: JobError):
    status = 504 if exc.code == "download_timeout" else 422
    return JSONResponse(_error_body(str(exc), exc.code, exc.params), status_code=status)


def _accept_lang(header: str) -> str:
    """解析 Accept-Language（含 q 权重）：仅当 zh 优先级高于 en 时返回 zh，其余默认 en。"""
    items: list[tuple[float, int, str]] = []
    for idx, part in enumerate((header or "").split(",")):
        seg = part.strip()
        if not seg:
            continue
        bits = [b.strip() for b in seg.split(";")]
        tag = bits[0].lower()
        q = 1.0
        for b in bits[1:]:
            if b.lower().startswith("q="):
                try:
                    q = float(b[2:])
                except ValueError:
                    q = 0.0
        if q > 0:
            items.append((-q, idx, tag))
    items.sort()
    for _, _, tag in items:
        if tag == "zh" or tag.startswith("zh-") or tag.startswith("zh_"):
            return "zh"
        if tag == "en" or tag.startswith("en-") or tag.startswith("en_"):
            return "en"
    return "en"


class FairQueue:
    """按用户轮流出队：大播放列表不会挡住别人的单个任务；同一列表的视频按 PLAYLIST_GAP 随机间隔开始。
    只实现 worker 和接口用到的 asyncio.Queue 方法。"""

    def __init__(self):
        self._users: dict = {}      # 用户 → deque(job id)；dict 保序，出队后移到末尾 = 轮流
        self._next_at: dict = {}    # playlist_id → 下一个视频最早的开始时间
        self._waiters: list = []

    def put_nowait(self, jid: str) -> None:
        owner = (jobs.get(jid) or {}).get("owner") or ""
        self._users.setdefault(owner, deque()).append(jid)
        self._wake()

    async def put(self, jid: str) -> None:
        self.put_nowait(jid)

    def qsize(self) -> int:
        return sum(len(d) for d in self._users.values())

    def empty(self) -> bool:
        return not self._users

    def task_done(self) -> None:
        pass

    def _wake(self) -> None:
        for fut in self._waiters:
            if not fut.done():
                fut.set_result(None)
                return

    def _pop_ready(self, now: float):
        """返回 (job id, None)；都还在间隔期就返回 (None, 最早可开始的时间)。"""
        soonest = None
        for user in list(self._users):
            dq = self._users[user]
            pid = (jobs.get(dq[0]) or {}).get("playlist_id")
            at = self._next_at.get(pid, 0) if pid else 0
            if at > now:
                soonest = at if soonest is None else min(soonest, at)
                continue
            jid = dq.popleft()
            del self._users[user]
            if dq:
                self._users[user] = dq
            if pid:
                for k in [k for k, v in self._next_at.items() if v < now]:
                    del self._next_at[k]
                self._next_at[pid] = now + random.uniform(*PLAYLIST_GAP)
            return jid, None
        return None, soonest

    async def get(self) -> str:
        while True:
            jid, soonest = self._pop_ready(time.time())
            if jid is not None:
                return jid
            fut = asyncio.get_running_loop().create_future()
            self._waiters.append(fut)
            try:
                await asyncio.wait({fut}, timeout=None if soonest is None else max(0.0, soonest - time.time()))
            finally:
                self._waiters.remove(fut)


queue = FairQueue()


# --------------------------------------------------------------------------- auth
def _hash_password(pw: str, salt: bytes) -> str:
    return hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32).hex()


USERS_FILE = BASE / "users.json"
_users_lock = threading.RLock()


def _atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    """原子写文本文件（同目录临时文件 + flush + fsync + os.replace），避免并发读到半截文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        try:
            path.chmod(mode)
        except OSError:
            pass
    finally:
        tmp.unlink(missing_ok=True)


def _atomic_write_json(path: Path, data, mode: int = 0o600) -> None:
    """原子写 JSON（同目录临时文件 + flush + fsync + os.replace），避免并发或断电留下半截文件。"""
    _atomic_write_text(path, json.dumps(data, ensure_ascii=False), mode=mode)


COOKIES_STATE_FILE = LOG_DIR / "cookies_state.json"
COOKIES_ALERT_COOLDOWN_S = 6 * 3600
_cookies_state_lock = threading.Lock()
_YT_EXPIRED_SIGNALS = ("sign in to confirm", "cookies are no longer valid", "http error 403")
_COOKIE_PLATFORM_LABELS = {"youtube": "YouTube", "instagram": "Instagram", "bilibili": "Bilibili"}


def _cookies_file(platform: str) -> Path:
    if platform == "instagram":
        return IG_COOKIES
    if platform == "bilibili":
        return BILI_COOKIES
    return YT_COOKIES


@contextmanager
def cookies_temp_copy(src: Path):
    """为单次 yt-dlp 运行创建只读原文件的临时副本（600），避免 yt-dlp 写回损坏原文件或并发截断。"""
    if not src or not src.exists():
        yield None
        return
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    tmp = WORK_DIR / f"ck-{secrets.token_hex(8)}.txt"
    try:
        tmp.write_bytes(src.read_bytes())
        try:
            tmp.chmod(0o600)
        except OSError:
            pass
        yield tmp
    finally:
        tmp.unlink(missing_ok=True)


def _load_cookies_state() -> dict:
    try:
        if COOKIES_STATE_FILE.is_file():
            data = json.loads(COOKIES_STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _send_telegram_alert(msg: str) -> None:
    script = BASE / "scripts" / "notify.sh"
    if not script.is_file():
        return
    try:
        subprocess.run([str(script), msg], capture_output=True, timeout=15)
    except Exception:
        pass


def cookies_status(platform: str) -> str:
    """返回某平台 cookies 状态：'ok' | 'expired' | 'missing'。"""
    if not _cookies_file(platform).exists():
        return "missing"
    with _cookies_state_lock:
        entry = _load_cookies_state().get(platform)
        if isinstance(entry, dict) and entry.get("state") == "expired":
            return "expired"
    return "ok"


def _detect_yt_cookies_expired(text: str) -> bool:
    low = (text or "").lower()
    return any(sig in low for sig in _YT_EXPIRED_SIGNALS)


def mark_cookies_expired(platform: str, error: str = "") -> None:
    """被动记录 cookies 失效并在冷却期外推一次 Telegram 告警（不增加任何平台请求）。"""
    if not _cookies_file(platform).exists():
        return
    now = time.time()
    should_alert = False
    with _cookies_state_lock:
        state = _load_cookies_state()
        prev = state.get(platform) if isinstance(state.get(platform), dict) else {}
        prev_alert = float(prev.get("alerted_at") or 0)
        since = float(prev.get("since") or now) if prev.get("state") == "expired" else now
        if now - prev_alert >= COOKIES_ALERT_COOLDOWN_S:
            should_alert = True
            alerted_at = now
        else:
            alerted_at = prev_alert
        state[platform] = {
            "state": "expired",
            "since": int(since),
            "last_error": str(error or "")[:200],
            "alerted_at": int(alerted_at),
        }
        try:
            _atomic_write_json(COOKIES_STATE_FILE, state, mode=0o600)
        except OSError:
            pass
    if should_alert:
        label = _COOKIE_PLATFORM_LABELS.get(platform, platform)
        _send_telegram_alert(f"⚠️ {label} cookies 已失效，请重新上传")


def mark_cookies_ok(platform: str) -> None:
    """平台成功响应或重新上传/删除后清除失效标记。"""
    with _cookies_state_lock:
        state = _load_cookies_state()
        if platform not in state:
            return
        state.pop(platform, None)
        try:
            _atomic_write_json(COOKIES_STATE_FILE, state, mode=0o600)
        except OSError:
            pass


def _load_users() -> dict:
    """users.json 优先；否则从旧 auth.json 迁移（kelvin/admin）；再否则全新初始化。"""
    if USERS_FILE.exists():
        return json.loads(USERS_FILE.read_text(encoding="utf-8"))
    if AUTH_FILE.exists():
        legacy = json.loads(AUTH_FILE.read_text(encoding="utf-8"))
        data = {"secret": legacy.get("secret") or secrets.token_hex(32),
                "users": {"kelvin": {"name": "Kelvin", "role": "admin",
                                     "salt": legacy["salt"], "hash": legacy["hash"], "epoch": 1,
                                     "created": int(time.time()), "last_login": None,
                                     "disabled": False, "passkeys": legacy.get("passkeys", [])}}}
    else:
        srt = BASE / ".auth_password"
        pw = srt.read_text().strip() if srt.exists() else secrets.token_urlsafe(12)
        salt = secrets.token_bytes(16)
        data = {"secret": secrets.token_hex(32),
                "users": {"kelvin": {"name": "Kelvin", "role": "admin",
                                     "salt": salt.hex(), "hash": _hash_password(pw, salt), "epoch": 1,
                                     "created": int(time.time()), "last_login": None,
                                     "disabled": False, "passkeys": []}}}
        if not srt.exists():
            srt.write_text(pw)
            srt.chmod(0o600)
    _atomic_write_json(USERS_FILE, data, mode=0o600)
    return data


USERS = _load_users()


def _save_users():
    with _users_lock:
        _atomic_write_json(USERS_FILE, USERS, mode=0o600)


def _set_password(user: dict, pw: str):
    """换密码：新 salt + 哈希 + epoch+1（所有已登录设备重新登录）。"""
    salt = secrets.token_bytes(16)
    user["salt"] = salt.hex()
    user["hash"] = _hash_password(pw, salt)
    user["epoch"] = user.get("epoch", 1) + 1


def make_session(username: str, epoch: int) -> str:
    exp = int(time.time()) + SESSION_DAYS * 86400
    payload = f"{username}.{epoch}.{exp}"
    sig = hmac.new(bytes.fromhex(USERS["secret"]), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def valid_session(token):
    """返回 admin username 或 None（忽略旧 users.json 中的非 admin 成员条目）。"""
    if not token:
        return None
    parts = token.split(".")
    if len(parts) != 4:
        return None
    username, epoch_s, exp_s, sig = parts
    payload = f"{username}.{epoch_s}.{exp_s}"
    good = hmac.new(bytes.fromhex(USERS["secret"]), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(good, sig):
        return None
    user = USERS["users"].get(username)
    if not user or user.get("disabled") or user.get("role") != "admin":
        return None
    try:
        if int(exp_s) <= time.time() or int(epoch_s) != user.get("epoch", 1):
            return None
    except ValueError:
        return None
    return username


def _guest_answer_fp() -> str:
    """当前访客答案的指纹；改 DL_GUEST_ANSWER 并重启即让所有访客会话失效（管理员会话不受影响）。"""
    ans = str(DL_GUEST_ANSWER or "").strip().lower()
    return hmac.new(bytes.fromhex(USERS["secret"]), b"guest-answer:" + ans.encode("utf-8"),
                    hashlib.sha256).hexdigest()[:8]


def make_guest_session(guest_id: str | None = None) -> str:
    gid = guest_id or f"guest:{secrets.token_hex(6)}"
    exp = int(time.time()) + SESSION_DAYS * 86400
    payload = f"{gid}.{_guest_answer_fp()}.{exp}"
    sig = hmac.new(bytes.fromhex(USERS["secret"]), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def valid_guest_session(token) -> str | None:
    """校验签名访客 Cookie，返回 'guest:<12hex>' 或 None。旧格式（无答案指纹）一律拒绝。"""
    if not token or not isinstance(token, str):
        return None
    parts = token.split(".")
    if len(parts) != 4:
        return None
    gid, ak, exp_s, sig = parts
    if not re.fullmatch(r"guest:[0-9a-f]{12}", gid):
        return None
    payload = f"{gid}.{ak}.{exp_s}"
    good = hmac.new(bytes.fromhex(USERS["secret"]), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(good, sig):
        return None
    if not hmac.compare_digest(ak, _guest_answer_fp()):
        return None
    try:
        if int(exp_s) <= time.time():
            return None
    except ValueError:
        return None
    return gid


_login_fails: dict = {}    # 管理员登录失败（按 IP）
_guest_fails: dict = {}    # 访客门禁答错（按 IP），与管理员登录互不影响
LOCK_WINDOW = 600
LOCK_MAX = 5


def _client_ip(request) -> str:
    headers = getattr(request, "headers", None)
    xr = headers.get("x-real-ip") if headers else None
    if xr:
        return xr.strip()
    client = getattr(request, "client", None)
    return client.host if client else "?"


def _auth_log(line: str):
    try:
        with open(AUTH_LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + line + "\n")
    except Exception:
        pass


def _expected_origin(request: Request) -> str:
    base = urlparse(str(request.base_url))
    proto = (request.headers.get("x-forwarded-proto") or base.scheme or "http").split(",")[0].strip().lower()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or base.netloc or "").split(",")[0].strip().lower()
    return f"{proto}://{host}"


def _check_same_origin(request: Request) -> None:
    if request.headers.get("sec-fetch-site", "").strip().lower() == "cross-site":
        raise AppError(403, "csrf_rejected", "Cross-origin request rejected")
    origin = request.headers.get("origin")
    if origin:
        p = urlparse(origin.strip())
        norm = f"{p.scheme.lower()}://{p.netloc.lower()}" if p.scheme and p.netloc else origin.strip().rstrip("/").lower()
        if norm != _expected_origin(request):
            raise AppError(403, "csrf_rejected", "Cross-origin request rejected")


PUBLIC_PATHS = {
    "/", "/index.html", "/settings.html", "/login", "/login.html", "/security.html",
    "/robots.txt",
    "/favicon.ico", "/favicon.svg", "/apple-touch-icon.png", "/site.webmanifest",
    "/icon-192.png", "/icon-512.png", "/theme-boot.js",
    "/api/version", "/api/me", "/api/guest/verify", "/api/login", "/api/logout",
    "/api/webauthn/status", "/api/webauthn/login/begin", "/api/webauthn/login/complete",
}
# 前端打包产物（web/ 构建到 static/assets/，文件名带哈希）：页面要先加载它们；只有代码和字体，不含数据
PUBLIC_PREFIXES = ("/vrc/", "/assets/")

ADMIN_PREFIXES = ("/api/cookies/", "/api/password/", "/api/webauthn/keys", "/api/webauthn/register/", "/api/upload/", "/api/deepseek/", "/api/admin/")


@app.middleware("http")
async def auth_guard(request: Request, call_next):
    path = request.url.path
    if path in INTERNAL_PATHS:
        return await call_next(request)
    if request.method in ("POST", "DELETE", "PUT", "PATCH"):
        try:
            _check_same_origin(request)
        except AppError as e:
            return JSONResponse(_error_body(e.detail, e.code, e.params), status_code=e.status_code)
        except HTTPException as e:
            return JSONResponse({"detail": e.detail}, status_code=e.status_code)
    live_path = is_live_path(path)
    if live_path:
        if not live_service.enabled:
            return JSONResponse({"detail": "Not found"}, status_code=404)
        username = valid_session(request.cookies.get(SESSION_COOKIE))
        if username:
            user = USERS["users"][username]
            if not live_service.can_manage(username):
                return JSONResponse(_error_body("Administrator permission required", "admin_required"), status_code=403)
            request.state.user = user
            request.state.username = username
            return await call_next(request)
        if valid_guest_session(request.cookies.get(GUEST_COOKIE)):
            return JSONResponse(_error_body("Administrator permission required", "admin_required"), status_code=403)
        if path.startswith("/api/"):
            return JSONResponse(_error_body("Session expired — please sign in again", "session_expired"), status_code=401)
        return RedirectResponse("/login", status_code=303)
    if path in ("/admin", "/admin.html"):
        username = valid_session(request.cookies.get(SESSION_COOKIE))
        if username:
            user = USERS["users"][username]
            if user.get("role") != "admin":
                return JSONResponse(_error_body("Administrator permission required", "admin_required"), status_code=403)
            request.state.user = user
            request.state.username = username
            return await call_next(request)
        if valid_guest_session(request.cookies.get(GUEST_COOKIE)):
            return JSONResponse(_error_body("Administrator permission required", "admin_required"), status_code=403)
        return RedirectResponse("/login", status_code=303)
    if path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES):
        return await call_next(request)
    username = valid_session(request.cookies.get(SESSION_COOKIE))
    if username:
        user = USERS["users"][username]
        if path.startswith(ADMIN_PREFIXES) and user.get("role") != "admin":
            return JSONResponse(_error_body("Administrator permission required", "admin_required"), status_code=403)
        request.state.user = user
        request.state.username = username
        return await call_next(request)
    guest_id = valid_guest_session(request.cookies.get(GUEST_COOKIE))
    if guest_id:
        if path.startswith(ADMIN_PREFIXES):
            return JSONResponse(_error_body("Administrator permission required", "admin_required"), status_code=403)
        request.state.user = {"role": "guest"}
        request.state.username = guest_id
        return await call_next(request)
    if path.startswith("/api/"):
        return JSONResponse(_error_body("Access verification required", "guest_required"), status_code=401)
    return RedirectResponse("/login", status_code=303)


def _build_csp() -> str:
    if DL_TURNSTILE_SITE_KEY:
        return ("default-src 'self'; script-src 'self' https://challenges.cloudflare.com; "
                "frame-src https://challenges.cloudflare.com; "
                "style-src 'self' 'unsafe-inline'; img-src 'self' data: https:; "
                "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
    return ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: https:; connect-src 'self'; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'self'")


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """后注册 = 最外层：auth_guard 的 401/303/403 也带上这些头。"""
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault("Content-Security-Policy", _build_csp())
    resp.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    resp.headers.setdefault("X-Robots-Tag", "noindex, nofollow, noarchive")
    if request.headers.get("x-forwarded-proto") == "https":
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return resp


@app.get("/robots.txt")
async def robots_txt():
    return PlainTextResponse("User-agent: *\nDisallow: /\n", media_type="text/plain")


@app.get("/api/me")
async def api_me(request: Request):
    username = valid_session(request.cookies.get(SESSION_COOKIE))
    base_fields = {
        "turnstile_site_key": DL_TURNSTILE_SITE_KEY,
        "guest_question": DL_GUEST_QUESTION,
        "guest_question_en": DL_GUEST_QUESTION_EN,
        "guest_question_zh": DL_GUEST_QUESTION_ZH,
    }
    if username:
        user = USERS["users"].get(username) or {}
        role = user.get("role") or "admin"
        return {
            "authenticated": True,
            "role": role,
            "username": username,
            "name": user.get("name"),
            "live_access": bool(live_service.enabled and live_service.can_manage(username)),
            "guest_verified": True,
            **base_fields,
        }
    guest_id = valid_guest_session(request.cookies.get(GUEST_COOKIE))
    if guest_id:
        return {
            "authenticated": False,
            "role": "guest",
            "username": guest_id,
            "name": None,
            "live_access": False,
            "guest_verified": True,
            **base_fields,
        }
    return {
        "authenticated": False,
        "role": "anonymous",
        "username": None,
        "name": None,
        "live_access": False,
        "guest_verified": False,
        **base_fields,
    }


def _verify_turnstile(token: str, ip: str) -> bool:
    try:
        r = requests.post(
            "https://challenges.cloudflare.com/turnstile/v0/siteverify",
            data={"secret": DL_TURNSTILE_SECRET, "response": token, "remoteip": ip},
            timeout=10,
        )
        return bool(r.json().get("success"))
    except Exception:
        return False


@app.post("/api/guest/verify")
async def api_guest_verify(payload: dict, request: Request):
    ip = _client_ip(request)
    now = time.time()
    fails = [t for t in _guest_fails.get(ip, []) if now - t < LOCK_WINDOW]
    _guest_fails[ip] = fails
    if len(fails) >= LOCK_MAX:
        _auth_log(f"GUEST-LOCK ip={ip}")
        await asyncio.sleep(0.4)
        raise AppError(429, "too_many_attempts", "Too many attempts — try again in 10 minutes")
    if DL_TURNSTILE_SECRET:
        ts_token = str(payload.get("turnstile_token") or "").strip()
        if not ts_token or not await asyncio.to_thread(_verify_turnstile, ts_token, ip):
            raise AppError(403, "turnstile_failed", "Human check failed — please try again")
    answer = str(payload.get("answer") or "").strip().lower()
    expected = str(DL_GUEST_ANSWER or "").strip().lower()
    if not hmac.compare_digest(answer.encode("utf-8"), expected.encode("utf-8")):
        _guest_fails.setdefault(ip, []).append(now)
        _auth_log(f"GUEST-FAIL ip={ip}")
        await asyncio.sleep(0.6)
        raise AppError(401, "wrong_answer", "Wrong answer")
    _guest_fails.pop(ip, None)
    guest_id = valid_guest_session(request.cookies.get(GUEST_COOKIE)) or f"guest:{secrets.token_hex(6)}"
    secure = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    resp = JSONResponse({"ok": True, "role": "guest", "username": guest_id, "guest_verified": True})
    resp.set_cookie(GUEST_COOKIE, make_guest_session(guest_id),
                    max_age=SESSION_DAYS * 86400, httponly=True, secure=secure, samesite="lax", path="/")
    return resp


@app.get("/login")
async def login_page():
    return HTMLResponse(LOGIN_FILE.read_text(encoding="utf-8"))


def _password_ok(user: dict, pw: str) -> bool:
    if not user.get("hash") or not user.get("salt"):
        return False
    got = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(user["salt"]), n=2 ** 14, r=8, p=1, dklen=32)
    return hmac.compare_digest(got, bytes.fromhex(user["hash"]))


def _match_user_by_password(pw: str):
    for username, user in USERS["users"].items():
        if user.get("role") == "admin" and _password_ok(user, pw):
            return username
    return None


@app.post("/api/login")
async def api_login(payload: dict, request: Request):
    ip = _client_ip(request)
    now = time.time()
    fails = [t for t in _login_fails.get(ip, []) if now - t < LOCK_WINDOW]
    _login_fails[ip] = fails
    if len(fails) >= LOCK_MAX:
        _auth_log(f"AUTH-LOCK ip={ip}")
        await asyncio.sleep(0.4)
        raise AppError(429, "too_many_attempts", "Too many attempts — try again in 10 minutes")
    pw = str(payload.get("password") or "")
    target = str(payload.get("username") or "")
    username = None
    if target:
        cand = USERS["users"].get(target)
        if cand and cand.get("role") == "admin" and await asyncio.to_thread(_password_ok, cand, pw):
            username = target
    else:
        username = await asyncio.to_thread(_match_user_by_password, pw)
    if not username:
        _login_fails.setdefault(ip, []).append(now)
        _auth_log(f"AUTH-FAIL ip={ip}")
        await asyncio.sleep(0.6)
        raise AppError(401, "wrong_password", "Wrong password")
    user = USERS["users"][username]
    if user.get("disabled"):
        _auth_log(f"AUTH-DISABLED ip={ip} user={username}")
        raise AppError(403, "account_disabled", "Account disabled — contact the administrator")
    _login_fails.pop(ip, None)
    user["last_login"] = int(time.time())
    _save_users()
    _auth_log(f"AUTH-OK ip={ip} user={username}")
    resp = JSONResponse({"ok": True, "name": user.get("name"), "role": user.get("role")})
    secure = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    resp.set_cookie(SESSION_COOKIE, make_session(username, user.get("epoch", 1)),
                    max_age=SESSION_DAYS * 86400, httponly=True, secure=secure, samesite="lax", path="/")
    return resp


@app.post("/api/logout")
async def api_logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


def _require_admin(request: Request):
    if request.state.user.get("role") != "admin":
        raise AppError(403, "admin_required", "Administrator permission required")
    return request.state.user


@app.post("/api/password/change")
async def api_password_change(payload: dict, request: Request):
    _require_admin(request)
    username = request.state.username
    user = request.state.user
    old = str(payload.get("old") or "")
    new = str(payload.get("new") or "")
    if not await asyncio.to_thread(_password_ok, user, old):
        _auth_log(f"PASSWORD-CHANGE-FAIL ip={_client_ip(request)} user={username}")
        await asyncio.sleep(0.6)
        raise AppError(401, "wrong_current_password", "Current password is incorrect")
    if len(new) < 8:
        raise AppError(422, "password_too_short", "New password must be at least 8 characters")
    await asyncio.to_thread(_set_password, user, new)   # epoch+1：只踢自己
    _save_users()
    if username == "kelvin":                           # 保持旧恢复文件同步
        _sync_recovery_file(new)
    _auth_log(f"PASSWORD-CHANGED ip={_client_ip(request)} user={username}")
    resp = JSONResponse({"ok": True, "relogin": True})
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


# ------------------------------------------------------------- passkey (WebAuthn)
_wa_challenges: dict = {}
WA_CHALLENGE_TTL = 300
WA_CHALLENGE_MAX = 64


def _store_wa_challenge(challenge: bytes, kind: str, username: str | None = None) -> None:
    now = time.time()
    for k, v in list(_wa_challenges.items()):
        if now - v[1] > WA_CHALLENGE_TTL:
            _wa_challenges.pop(k, None)
    while len(_wa_challenges) >= WA_CHALLENGE_MAX:
        _wa_challenges.pop(next(iter(_wa_challenges)))
    _wa_challenges[bytes_to_base64url(challenge)] = (challenge, now, kind, username)


def _pop_wa_challenge(payload: dict, kind: str, username: str | None = None):
    try:
        raw_cd = (payload.get("response") or {}).get("clientDataJSON") or ""
        cd = json.loads(base64url_to_bytes(raw_cd).decode("utf-8"))
        ch_b64 = str(cd.get("challenge") or "")
    except Exception:
        return None
    entry = _wa_challenges.pop(ch_b64, None)
    if not entry:
        return None
    challenge, created_ts, entry_kind, entry_user = entry
    if time.time() - created_ts > WA_CHALLENGE_TTL or entry_kind != kind:
        return None
    if kind == "reg" and entry_user != username:
        return None
    return challenge


def _sync_recovery_file(pw: str):
    """kelvin 的旧恢复备忘 .auth_password 与当前密码保持一致。"""
    (BASE / ".auth_password").write_text(pw)
    (BASE / ".auth_password").chmod(0o600)


def _session_response(request: Request, username: str, user: dict) -> JSONResponse:
    resp = JSONResponse({"ok": True})
    secure = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    resp.set_cookie(SESSION_COOKIE, make_session(username, user.get("epoch", 1)),
                    max_age=SESSION_DAYS * 86400, httponly=True, secure=secure, samesite="lax", path="/")
    return resp


def _ua_name(ua: str) -> str:
    ua = ua or ""
    if "iPhone" in ua:
        return "iPhone"
    if "iPad" in ua:
        return "iPad"
    if "Macintosh" in ua or "Mac OS" in ua:
        return "Mac"
    if "Android" in ua:
        return "Android"
    if "Windows" in ua:
        return "Windows"
    if "Linux" in ua:
        return "Linux"
    return "浏览器"


@app.get("/api/webauthn/status")
async def wa_status():
    n = sum(len(u.get("passkeys", [])) for u in USERS["users"].values()
            if u.get("role") == "admin" and not u.get("disabled"))
    return {"has_passkeys": n > 0, "count": n}


@app.post("/api/webauthn/register/begin")
async def wa_reg_begin(request: Request):
    username = request.state.username
    user = request.state.user
    opts = generate_registration_options(
        rp_id=RP_ID, rp_name="下载站",
        user_id=f"dl-{username}".encode(), user_name=username,
        user_display_name=user.get("name") or username,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.PREFERRED),
        exclude_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(k["id"]))
                             for k in user.get("passkeys", [])],
    )
    _store_wa_challenge(opts.challenge, "reg", username)
    return json.loads(options_to_json(opts))


@app.post("/api/webauthn/register/complete")
async def wa_reg_complete(payload: dict, request: Request):
    ch = _pop_wa_challenge(payload, "reg", request.state.username)
    if not ch:
        raise AppError(400, "webauthn_bind_expired", "Session expired — start binding again")
    try:
        ver = verify_registration_response(
            credential=json.dumps(payload), expected_challenge=ch,
            expected_rp_id=RP_ID, expected_origin=RP_ORIGIN,
            require_user_verification=False)
    except Exception as e:
        _auth_log(f"WEBAUTHN-REG-FAIL ip={_client_ip(request)}")
        detail = str(e)[:160]
        raise AppError(400, "webauthn_verify_failed", f"Verification failed: {detail}", {"detail": detail})
    request.state.user.setdefault("passkeys", []).append({
        "id": bytes_to_base64url(ver.credential_id),
        "pk": bytes_to_base64url(ver.credential_public_key),
        "sign_count": ver.sign_count,
        "name": _ua_name(request.headers.get("user-agent", "")),
        "created": int(time.time()),
    })
    _save_users()
    _auth_log(f"WEBAUTHN-REG-OK ip={_client_ip(request)} user={request.state.username}")
    return {"ok": True}


@app.post("/api/webauthn/login/begin")
async def wa_login_begin():
    opts = generate_authentication_options(rp_id=RP_ID, user_verification=UserVerificationRequirement.PREFERRED)
    _store_wa_challenge(opts.challenge, "auth", None)
    return json.loads(options_to_json(opts))


@app.post("/api/webauthn/login/complete")
async def wa_login_complete(payload: dict, request: Request):
    ch = _pop_wa_challenge(payload, "auth", None)
    if not ch:
        raise AppError(400, "webauthn_expired", "Session expired — please try again")
    raw_id = str(payload.get("rawId") or payload.get("id") or "")
    found = None
    for username, user in USERS["users"].items():
        if user.get("role") != "admin":
            continue
        rec = next((k for k in user.get("passkeys", []) if k["id"] == raw_id), None)
        if rec:
            found = (username, user, rec)
            break
    if not found:
        _auth_log(f"WEBAUTHN-UNKNOWN ip={_client_ip(request)}")
        raise AppError(404, "webauthn_unknown_key", "Unrecognized passkey")
    username, user, rec = found
    if user.get("disabled"):
        raise AppError(403, "account_disabled", "Account disabled — contact the administrator")
    try:
        ver = verify_authentication_response(
            credential=json.dumps(payload), expected_challenge=ch,
            expected_rp_id=RP_ID, expected_origin=RP_ORIGIN,
            credential_public_key=base64url_to_bytes(rec["pk"]),
            credential_current_sign_count=rec["sign_count"],
            require_user_verification=False)
    except Exception as e:
        _auth_log(f"WEBAUTHN-FAIL ip={_client_ip(request)}")
        detail = str(e)[:160]
        raise AppError(401, "webauthn_verify_failed", f"Verification failed: {detail}", {"detail": detail})
    rec["sign_count"] = ver.new_sign_count
    user["last_login"] = int(time.time())
    _save_users()
    _auth_log(f"WEBAUTHN-OK ip={_client_ip(request)} user={username}")
    return _session_response(request, username, user)


@app.get("/api/webauthn/keys")
async def wa_keys(request: Request):
    out = []
    for k in request.state.user.get("passkeys", []):
        out.append({"id": k["id"], "id_prefix": k["id"][:10], "name": k["name"], "created": k["created"]})
    return {"rpId": RP_ID, "userId": bytes_to_base64url(f"dl-{request.state.username}".encode()), "keys": out}


@app.delete("/api/webauthn/keys/{key_id}")
async def wa_key_delete(key_id: str, request: Request):
    user = request.state.user
    before = len(user.get("passkeys", []))
    user["passkeys"] = [k for k in user.get("passkeys", []) if k["id"] != key_id]
    if len(user["passkeys"]) == before:
        raise AppError(404, "webauthn_key_not_found", "Passkey not found")
    _save_users()
    _auth_log(f"WEBAUTHN-KEY-DELETED ip={_client_ip(request)} user={request.state.username}")
    return {"ok": True}


# --------------------------------------------------------------------------- utils
def human_size(n) -> str:
    if not n:
        return "Unknown size"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024


def clean_filename(name: str, cap: int = 80) -> str:
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", name or "video")
    name = re.sub(r"\s+", " ", name).strip()
    return name[:cap].strip() or "video"


YT_HOSTS = ("youtube.com", "youtu.be")
IG_HOSTS = ("instagram.com",)
BILI_HOSTS = ("bilibili.com",)
IG_CDN_HOSTS = ("cdninstagram.com", "fbcdn.net")


def _host_of(u: str) -> str:
    try:
        return (urlparse(u or "").hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def _host_in(u: str, domains) -> bool:
    """按 hostname 精确匹配域名或其子域（不是子串匹配）。"""
    host = _host_of(u)
    return any(host == d or host.endswith("." + d) for d in domains)


def sanitize_url(u: str) -> str:
    """只放行白名单站点。B站 只取 BV 号、请求固定域名，因此带 BV 号的链接不看域名。"""
    u = (u or "").strip()
    try:
        p = urlparse(u)
        scheme, host = p.scheme, p.hostname
    except ValueError:
        scheme, host = "", None
    if scheme not in ("http", "https") or not host:
        raise AppError(422, "invalid_url", "Invalid URL (must start with http/https)")
    if not (is_bili(u) or is_youtube(u) or is_instagram(u)):
        raise AppError(422, "unsupported_url", "Only Bilibili, YouTube, and Instagram links are supported")
    return u


def is_bili(u: str) -> bool:
    return _host_in(u, BILI_HOSTS) or re.search(r"\bBV[0-9A-Za-z]{10}\b", u or "") is not None


def is_youtube(u: str) -> bool:
    return _host_in(u, YT_HOSTS)


def is_instagram(u: str) -> bool:
    return _host_in(u, IG_HOSTS)


def extract_ig_code(u: str):
    m = re.search(r"instagram\.com/(?:reel|reels|p|tv)/([A-Za-z0-9_-]+)", u)
    return m.group(1) if m else None


def extract_bvid(u: str):
    m = re.search(r"(BV[0-9A-Za-z]{10})", u)
    return m.group(1) if m else None


# --------------------------------------------------------------------------- progress
# 任务阶段（前端步骤条按 job["stages"] 渲染）。status 仍保留旧取值供队列计数与旧逻辑使用。
STAGE_ORDER = ("prepare", "download", "video", "audio", "merging", "translating", "transcoding", "publishing")
DL_STAGES = ("download", "video", "audio")
POST_STAGES = ("merging", "translating", "transcoding", "publishing")


def _stage_weights(stages: list) -> dict:
    """总进度权重：有下载时「准备 5 · 下载 80（无后处理时 95）· 后处理平分 15」；无下载时「准备 5 · 后处理占 95」。"""
    dl = [s for s in stages if s in DL_STAGES]
    post = [s for s in stages if s in POST_STAGES]
    w = {"prepare": 5.0}
    if not dl:
        if "publishing" in post and len(post) > 1:
            others = [s for s in post if s != "publishing"]
            for s in others:
                w[s] = 90.0 / len(others)
            w["publishing"] = 5.0
        elif post:
            for s in post:
                w[s] = 95.0 / len(post)
        return w
    dl_total = 80.0 if post else 95.0
    for s in dl:
        w[s] = dl_total * ((0.9 if s == "video" else 0.1) if len(dl) == 2 else 1.0 / len(dl))
    for s in post:
        w[s] = 15.0 / len(post)
    return w


def _close_stage(job: dict, now: float):
    """把当前阶段已用时间累加进 timings（整体替换 dict，避免与 /api/jobs 序列化并发冲突）。"""
    prev, since = job.get("stage"), job.get("stage_started")
    if prev in STAGE_ORDER and since:
        timings = dict(job.get("timings") or {})
        timings[prev] = round(timings.get(prev, 0.0) + now - since, 2)
        job["timings"] = timings


def set_stage(job: dict, stage: str, frac=None, **extra):
    """切换/更新当前阶段。frac=None 表示进度未知（前端显示动画）。总进度只增不减，完成前封顶 99。"""
    if job.get("stage") != stage:
        now = time.time()
        _close_stage(job, now)
        job["stage_started"] = now
    stages = list(job.get("stages") or [])
    if stage not in stages:
        stages.append(stage)
        stages.sort(key=lambda s: STAGE_ORDER.index(s) if s in STAGE_ORDER else len(STAGE_ORDER))
    job["stages"] = stages
    f = min(max(float(frac), 0.0), 1.0) if frac is not None else 0.0
    w = _stage_weights(stages)
    overall = sum(w.get(s, 0.0) for s in stages[:stages.index(stage)]) + w.get(stage, 0.0) * f
    job["stage"] = stage
    job["stage_progress"] = round(f * 100, 1) if frac is not None else None
    job["progress"] = round(max(job.get("progress") or 0.0, min(overall, 99.0)), 1)
    job["status"] = "merging" if stage in POST_STAGES else "downloading"
    if stage not in DL_STAGES:
        job.update(bytes_done=None, bytes_total=None, speed_bps=None, eta_s=None)
    job.update(extra)


def finish_job(job: dict, f: Path, set_filename: bool = True):
    now = time.time()
    _close_stage(job, now)
    size = f.stat().st_size
    job.update(status="done", stage="done", stage_progress=100.0, progress=100.0,
               filename=f.name if set_filename else None,
               size=size, size_h=human_size(size), speed_bps=None, eta_s=None, finished=now)


def fail_job(job: dict, message: str, code: str | None = None, params: dict | None = None):
    now = time.time()
    _close_stage(job, now)
    job.update(status="error", stage="error", error=message[:300], error_code=code, error_params=params or None,
               speed_bps=None, eta_s=None, finished=now)


TIMING_LOG = LOG_DIR / "timing.log"


def _timing_log(line: str):
    """耗时记录（解析 / 各阶段 / 送达手机），用来找真正的瓶颈。"""
    try:
        with open(TIMING_LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + line + "\n")
    except Exception:
        pass


def log_job_timing(job: dict):
    created, started, finished = job.get("created") or 0, job.get("started") or 0, job.get("finished") or 0
    stages = " ".join(f"{k}={v:.1f}" for k, v in (job.get("timings") or {}).items())
    _timing_log(f"JOB id={job.get('id')} user={job.get('owner')} platform={job.get('platform')} "
                f"opt={(job.get('opt') or {}).get('id')} result={job.get('status')} "
                f"wait={max(0.0, started - created):.1f} total={max(0.0, finished - (started or created)):.1f} "
                f"{stages} bytes={job.get('size') or 0} info_cache={job.get('info_cache') or '-'} "
                f"transcode={job.get('transcode') or '-'} est={job.get('est_s') or 0} "
                f"err={job.get('error_code') or '-'}")


class _ClientDisconnected(Exception):
    """客户端已断开连接：立即中断 FileResponse 的后台读盘循环。"""


def _is_initial_vrc_request(scope: dict) -> bool:
    """无 Range 头或从 0 字节开始的 Range 请求视为一次新的播放（hits+1），后续分段拉流只累计字节。"""
    for k, v in scope.get("headers") or ():
        if k.lower() == b"range":
            val = v.decode("latin-1", errors="ignore").strip().lower()
            return val.startswith("bytes=0-")
    return True


async def _stream_file_until_disconnect(super_call, scope, receive, send):
    """包装 FileResponse.__call__：监听 http.disconnect，客户端断开时立即终止读盘并只统计真实发出字节。"""
    sent, status, disconnected = 0, 0, False

    async def _watch_disconnect():
        nonlocal disconnected
        try:
            while True:
                msg = await receive()
                if msg.get("type") == "http.disconnect":
                    disconnected = True
                    return
        except BaseException:
            disconnected = True

    async def counting_send(message):
        nonlocal sent, status
        if disconnected:
            raise _ClientDisconnected()
        mtype = message.get("type")
        if mtype == "http.response.start":
            status = message.get("status", 0)
            await send(message)
        elif mtype == "http.response.body":
            body = message.get("body") or b""
            await send(message)
            if disconnected:
                raise _ClientDisconnected()
            sent += len(body)
        else:
            await send(message)

    watcher = asyncio.create_task(_watch_disconnect())
    try:
        await super_call(scope, receive, counting_send)
    except _ClientDisconnected:
        pass
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
    return status, sent


class TimedFileResponse(FileResponse):
    """记录「服务器 → 用户手机」这一段的实际字节数与耗时（连接中途断开立即停止读盘并记下已发送部分）。"""

    def __init__(self, *args, log_ctx: str = "", **kwargs):
        super().__init__(*args, **kwargs)
        self._log_ctx = log_ctx

    async def __call__(self, scope, receive, send):
        t0 = time.time()
        status, sent = 0, 0
        try:
            status, sent = await _stream_file_until_disconnect(super().__call__, scope, receive, send)
        finally:
            secs = time.time() - t0
            _timing_log(f"DELIVER {self._log_ctx} status={status} bytes={sent} secs={secs:.1f} "
                        f"mbps={sent / 1048576 / max(secs, 0.001):.2f}")


class VrcTrafficFileResponse(FileResponse):
    """记录 VRChat 公共直链的实际发送字节数与播放次数（仅统计 GET，客户端断开即停）。"""

    def __init__(self, *args, token: str = "", **kwargs):
        super().__init__(*args, **kwargs)
        self._token = token

    async def __call__(self, scope, receive, send):
        is_get = scope.get("method", "GET") == "GET"
        count_hit = _is_initial_vrc_request(scope) if is_get else False
        status, sent = 0, 0
        try:
            status, sent = await _stream_file_until_disconnect(super().__call__, scope, receive, send)
        finally:
            if is_get and self._token and 200 <= status < 400 and sent > 0:
                VRC_TRAFFIC.record(self._token, sent, count_hit=count_hit)


def run_ffmpeg(cmd: list, duration: float, on_progress=None, timeout: int = 600):
    """运行 ffmpeg 并解析 -progress 输出，按 out_time/duration 回调 0..1。返回 (returncode, stderr)。"""
    idx = 4 if len(cmd) >= 4 and cmd[0] == "nice" and cmd[1] == "-n" else 1
    cmd = list(cmd[:idx]) + ["-progress", "pipe:1", "-nostats"] + list(cmd[idx:])
    with tempfile.TemporaryFile() as errf:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errf)
        killer = threading.Timer(timeout, proc.kill)
        killer.start()
        try:
            for raw in proc.stdout:
                line = raw.decode(errors="replace").strip()
                if on_progress and duration and line.startswith("out_time_us="):
                    val = line.split("=", 1)[1]
                    if val.isdigit():
                        on_progress(min(int(val) / 1e6 / duration, 1.0))
            rc = proc.wait()
        finally:
            killer.cancel()
        errf.seek(0)
        return rc, errf.read().decode(errors="replace")


# --------------------------------------------------------------------------- bilibili
def _json_unescape(raw: str):
    try:
        return json.loads(f'"{raw}"')
    except Exception:
        return raw


BILI_HEADERS = {"User-Agent": UA_CHROME, "Referer": "https://www.bilibili.com/"}
_bili_cookie_lock = threading.Lock()
_bili_cookie_cache: tuple[float, dict[str, str]] | None = None
_BILI_COOKIE_TTL = 3600


def _load_bili_user_cookies() -> dict[str, str]:
    """Parse bilibili.com cookies from Netscape cookies.txt if uploaded."""
    if not BILI_COOKIES.exists():
        return {}
    cookies: dict[str, str] = {}
    try:
        text = BILI_COOKIES.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, name, val = parts[0].lower(), parts[5].strip(), parts[6].strip()
        if "bilibili" in domain and name and val:
            cookies[name] = val
    return cookies


def _bili_cookies(force_refresh: bool = False, include_user: bool = True) -> dict[str, str]:
    """Fetch and cache anonymous buvid3/buvid4 cookies, merged with uploaded Bilibili cookies."""
    global _bili_cookie_cache
    now = time.monotonic()
    with _bili_cookie_lock:
        if not force_refresh and _bili_cookie_cache and now - _bili_cookie_cache[0] < _BILI_COOKIE_TTL:
            cookies = dict(_bili_cookie_cache[1])
        else:
            cookies = {}
            try:
                r = requests.get(
                    "https://api.bilibili.com/x/frontend/finger/spi",
                    headers=BILI_HEADERS,
                    timeout=10,
                )
                d = r.json()
                if d.get("code") == 0:
                    data = d.get("data") or {}
                    if data.get("b_3"):
                        cookies["buvid3"] = str(data["b_3"])
                    if data.get("b_4"):
                        cookies["buvid4"] = str(data["b_4"])
            except Exception:
                pass
            if cookies:
                _bili_cookie_cache = (time.monotonic(), cookies)
    if include_user:
        user_ck = _load_bili_user_cookies()
        if user_ck:
            cookies.update(user_ck)
    return cookies


def _bili_get(url: str, *, headers: dict = BILI_HEADERS, timeout: int = 10,
              include_user: bool = True) -> requests.Response:
    cookies = _bili_cookies(include_user=include_user)
    r = requests.get(url, headers=headers, cookies=cookies, timeout=timeout)
    if getattr(r, "status_code", 200) == 412:
        cookies = _bili_cookies(force_refresh=True, include_user=include_user)
        r = requests.get(url, headers=headers, cookies=cookies, timeout=timeout)
        if getattr(r, "status_code", 200) == 412 and include_user:
            mark_cookies_expired("bilibili", "HTTP 412")
    elif include_user and getattr(r, "status_code", 200) < 400 and BILI_COOKIES.exists():
        mark_cookies_ok("bilibili")
    return r


def _bili_fetch_meta_html(bvid: str) -> dict:
    url = f"https://m.bilibili.com/video/{bvid}"
    r = _bili_get(url, headers={"User-Agent": UA_IPHONE}, timeout=20)
    html = r.text

    meta = {"bvid": bvid, "title": None, "cover": None, "duration": 0, "aid": None, "cid": None, "owner": ""}

    m = re.search(r'"title":"((?:[^"\\]|\\.)*)"', html)
    if m:
        meta["title"] = _json_unescape(m.group(1))
    m = re.search(r'"pic":"((?:[^"\\]|\\.)*)"', html)
    if m:
        meta["cover"] = _json_unescape(m.group(1))
    m = re.search(r'"duration":(\d+)', html)
    if m:
        meta["duration"] = int(m.group(1))
    m = re.search(r'"aid":(\d+)', html)
    if m:
        meta["aid"] = int(m.group(1))
    m = re.search(r'"cid":(\d+)', html)
    if m:
        meta["cid"] = int(m.group(1))
    m = re.search(r'"owner":\{"mid":\d+,"name":"((?:[^"\\]|\\.)*)"', html)
    if m:
        meta["owner"] = _json_unescape(m.group(1))

    if not (meta["title"] and meta["cid"]):
        raise JobError("bili_page_failed", "Failed to parse Bilibili page — please retry")
    return meta


def bili_fetch_meta(bvid: str) -> dict:
    try:
        r = _bili_get(
            f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}",
            timeout=10,
        )
        d = r.json()
        if d.get("code") == 0:
            data = d.get("data") or {}
            title = data.get("title")
            cid = data.get("cid")
            if title and cid:
                pic = data.get("pic") or None
                if isinstance(pic, str) and pic.startswith("http://"):
                    pic = "https://" + pic[len("http://"):]
                return {
                    "bvid": bvid,
                    "title": title,
                    "cover": pic,
                    "duration": int(data.get("duration") or 0),
                    "aid": data.get("aid"),
                    "cid": cid,
                    "owner": ((data.get("owner") or {}).get("name") or ""),
                }
    except Exception:
        pass
    return _bili_fetch_meta_html(bvid)


def bili_fetch_playurl(bvid: str, cid: int, qn: int = 80) -> dict:
    # try_look=1：未登录「试看」档，匿名可拿到 720P/1080P（不带只有 480P）；有 SESSDATA 时请求 4K/1080P+
    has_user = bool(_load_bili_user_cookies())
    req_qn = 120 if has_user and qn == 80 else qn

    def _call(use_user: bool, target_qn: int):
        url = (f"https://api.bilibili.com/x/player/playurl?bvid={bvid}&cid={cid}"
               f"&fnval=4048&qn={target_qn}&fourk=1&try_look=1")
        r = _bili_get(url, timeout=20, include_user=use_user)
        status = getattr(r, "status_code", 200)
        if status >= 400:
            return status, None
        return status, r.json()

    status, d = _call(has_user, req_qn)
    if has_user and (status >= 400 or (d and d.get("code") != 0)):
        status, d = _call(False, qn)
    if status >= 400:
        raise JobError("bili_playurl_failed", f"Bilibili stream HTTP {status}")
    if d.get("code") != 0:
        msg = str(d.get("message") or "")
        raise JobError("bili_playurl_failed", f"Bilibili stream error: {msg}", {"detail": msg})
    return d.get("data") or {}


def bili_build_options(meta: dict, data: dict) -> list:
    dash = data.get("dash") or {}
    vids = dash.get("video") or []
    auds = dash.get("audio") or []
    dur_ms = data.get("timelength") or 0
    dur_s = (dur_ms / 1000.0) or meta.get("duration") or 0

    heights = sorted({v.get("height") for v in vids if v.get("height")}, reverse=True)
    opts = []
    for h in heights[:4]:
        cand = [v for v in vids if v.get("height") == h]
        avc = [v for v in cand if str(v.get("codecs", "")).startswith("avc")]
        pool = avc or cand
        v = max(pool, key=lambda x: x.get("bandwidth") or 0)
        size = 0
        if v.get("bandwidth") and dur_s:
            size = int(v["bandwidth"] * dur_s / 8)
        # 竖屏取短边作为画质标签：1080x1920 → "1080P"
        label_h = min(h, v.get("width") or h)
        transcode = not avc          # 这一档只有 HEVC/AV1：合并后要转 H.264（VRChat 兼容）
        try:
            fps = float(v.get("frameRate") or v.get("frame_rate") or 30)
        except (TypeError, ValueError):
            fps = 30.0
        opts.append({
            "id": f"b{h}", "kind": "video", "label": f"{label_h}P",
            "sub": f"MP4{' · 约 ' + human_size(size) if size else ''}",
            "height": h, "size": size, "transcode": transcode, "upscaled": False,
            "est_s": estimate_transcode_s(v.get("width"), h, fps, dur_s) if transcode else 0,
        })
    if auds:
        a = max(auds, key=lambda x: x.get("bandwidth") or 0)
        size = int((a.get("bandwidth") or 0) * dur_s / 8) if dur_s else 0
        opts.append({
            "id": "bam4a", "kind": "audio", "audio_format": "m4a", "label": "仅音频",
            "sub": f"M4A · 约 {human_size(size)}" if size else "M4A",
            "size": size, "transcode": False, "audio_recommended": True,
        })
        opts.append({
            "id": "ba", "kind": "audio", "audio_format": "mp3", "label": "仅音频",
            "sub": f"MP3 · 约 {human_size(size)}" if size else "MP3",
            "size": size, "transcode": True,
        })
    mark_recommended(opts)
    return opts


def bili_pick_streams(data: dict, height: int | None, want_audio: bool):
    dash = data.get("dash") or {}
    vids = dash.get("video") or []
    auds = dash.get("audio") or []
    aud = max(auds, key=lambda x: x.get("bandwidth") or 0) if auds else None
    if want_audio:
        if not aud:
            raise JobError("no_audio_stream", "No audio stream available")
        return None, aud
    cand = [v for v in vids if v.get("height") == height]
    if not cand:
        below = [v for v in vids if (v.get("height") or 0) <= height]
        if not below:
            raise JobError("no_video_stream", "No video quality available")
        best_h = max(v.get("height") for v in below)
        cand = [v for v in below if v.get("height") == best_h]
    avc = [v for v in cand if str(v.get("codecs", "")).startswith("avc")]
    v = max(avc or cand, key=lambda x: x.get("bandwidth") or 0)
    return v, aud


class ByteCounter:
    """单条流的已下载字节数（分段线程共享）。"""

    def __init__(self):
        self.done = 0
        self._lock = threading.Lock()

    def add(self, n: int):
        with self._lock:
            self.done += n

    def reset(self):
        with self._lock:
            self.done = 0


def bili_stream_size(url: str) -> int:
    """Range 0-0 探测流的真实大小；不支持分段或失败返回 0。"""
    try:
        with requests.get(url, headers={**BILI_HEADERS, "Range": "bytes=0-0"}, stream=True, timeout=(4, 5)) as r:
            cr = r.headers.get("Content-Range") or ""
            if r.status_code == 206 and "/" in cr and cr.rsplit("/", 1)[-1].isdigit():
                return int(cr.rsplit("/", 1)[-1])
    except Exception:
        pass
    return 0


BILI_FETCH_RETRIES = 2     # 临时断线仍可续传；永久错误和持续低速直接换 CDN
BILI_FETCH_TIMEOUT = (5, 8)
BILI_SLOW_WINDOW = 8.0
BILI_MIN_SPEED = 128 * 1024  # 单连接连续 8 秒低于 128 KiB/s，换备用节点


class BiliCDNError(RuntimeError):
    """只包含可安全显示的 CDN 错误，不包含带签名的媒体 URL。"""


class BiliRangeUnsupported(BiliCDNError):
    pass


def _bili_fetch(url: str, dest: Path, counter: ByteCounter, start: int = 0, end=None,
                *, expected_size=0, stop=None):
    """下载 [start, end]（end=None 到结尾）；连接中途断开就用 Range 从断点续传，不从头再来。"""
    pos = start
    for attempt in range(BILI_FETCH_RETRIES + 1):
        if stop is not None and stop.is_set():
            raise BiliCDNError("分段下载已停止")
        # B站 CDN（2026-12 起）拒绝不带 Range 的整文件请求：cosov 回 567、Akamai 回 403，所以整文件也带 bytes=0-
        partial = end is not None or pos > 0
        headers = {**BILI_HEADERS, "Range": f"bytes={pos}-{'' if end is None else end}"}
        t0, received = time.monotonic(), 0
        try:
            with requests.get(url, headers=headers, stream=True, timeout=BILI_FETCH_TIMEOUT) as r:
                if 400 <= r.status_code < 500:
                    raise BiliCDNError(f"CDN HTTP {r.status_code}")
                r.raise_for_status()
                if partial and r.status_code != 206:
                    if pos == start:
                        raise BiliRangeUnsupported("CDN 不支持分段")
                    raise BiliCDNError("CDN 不支持断点续传")
                response_headers = getattr(r, "headers", {})
                expected_end = end if end is not None else expected_size - 1 if expected_size else None
                if r.status_code == 206:
                    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response_headers.get("Content-Range", ""))
                    if not match:
                        raise BiliCDNError("CDN 分段响应缺少正确 Content-Range")
                    first, last, total = map(int, match.groups())
                    if (first != pos or last < first or last >= total or (end is not None and last != end)
                            or (expected_size and total != expected_size)):
                        raise BiliCDNError("CDN 返回了错误的字节范围")
                    if expected_end is None:
                        expected_end = total - 1
                elif expected_end is None and str(response_headers.get("Content-Length", "")).isdigit():
                    expected_end = pos + int(response_headers["Content-Length"]) - 1
                with open(dest, "r+b" if partial and dest.exists() else "wb") as f:
                    f.seek(pos)
                    for chunk in r.iter_content(chunk_size=65536):
                        if stop is not None and stop.is_set():
                            raise BiliCDNError("分段下载已停止")
                        if chunk:
                            received += len(chunk)
                            elapsed = time.monotonic() - t0
                            if elapsed >= BILI_SLOW_WINDOW and received / elapsed < BILI_MIN_SPEED:
                                raise BiliCDNError("CDN 持续低速，切换备用节点")
                            if elapsed >= BILI_SLOW_WINDOW:
                                t0, received = time.monotonic(), 0
                            if expected_end is not None and pos + len(chunk) > expected_end + 1:
                                raise BiliCDNError("CDN 返回内容超过请求范围")
                            f.write(chunk)
                            pos += len(chunk)
                            counter.add(len(chunk))
            if expected_end is None or pos == expected_end + 1:
                return
            raise requests.exceptions.ChunkedEncodingError("CDN 内容提前结束")
        except requests.exceptions.RequestException:
            if attempt == BILI_FETCH_RETRIES or (stop is not None and stop.is_set()):
                raise
            time.sleep(1 + attempt)


BILI_BAD_HOST_TTL = 600.0
BILI_HEDGE_WAIT_S = 0.3
_bili_bad_hosts_lock = threading.Lock()
_bili_bad_hosts: dict[str, float] = {}


def _bili_mark_bad_host(host: str) -> None:
    if not host or host == "unknown":
        return
    with _bili_bad_hosts_lock:
        _bili_bad_hosts[host] = time.monotonic()


def _bili_is_bad_host(host: str) -> bool:
    if not host:
        return False
    now = time.monotonic()
    with _bili_bad_hosts_lock:
        ts = _bili_bad_hosts.get(host)
        if ts is None:
            return False
        if now - ts >= BILI_BAD_HOST_TTL:
            _bili_bad_hosts.pop(host, None)
            return False
        return True


def bili_stream_urls(s: dict) -> list:
    """主地址 + 备用地址，B站自家 CDN（bilivideo）优先、近 10 分钟失败过的节点靠后、Akamai 最后。"""
    urls = [s.get("baseUrl") or s.get("base_url")] + list(s.get("backupUrl") or s.get("backup_url") or [])
    urls = list(dict.fromkeys(u for u in urls if u))
    return sorted(
        urls,
        key=lambda u: (
            1 if "akamaized" in (urlparse(u).hostname or "") else 0,
            1 if _bili_is_bad_host(urlparse(u).hostname or "") else 0,
        ),
    )


def _bili_probe_hedged(urls: list[str], hedge_wait_s: float = BILI_HEDGE_WAIT_S) -> list[tuple[str, int]]:
    """对所有候选 CDN 并行发 Range 0-0 探测：首选在 hedge_wait_s 内返回 206 就优先用它，否则选用最先响应的节点。"""
    if not urls:
        return []
    if len(urls) == 1:
        return [(urls[0], bili_stream_size(urls[0]))]
    ex = ThreadPoolExecutor(max_workers=min(len(urls), 6))
    futs = [ex.submit(bili_stream_size, u) for u in urls]
    probed: dict[int, int] = {}
    chosen: int | None = None
    try:
        # 先等首选节点最多 hedge_wait_s；若它很快返回有效大小就直接选用
        try:
            sz0 = futs[0].result(timeout=hedge_wait_s)
            probed[0] = sz0
            if sz0 > 0:
                chosen = 0
        except FutureTimeout:
            pass
        except Exception:
            probed[0] = 0

        if chosen is None:
            # 首选超时或失败：优先选已完成的最高优先级有效节点，否则等最先返回有效大小的节点
            for i, f in enumerate(futs):
                if i not in probed and f.done():
                    try:
                        probed[i] = f.result()
                    except Exception:
                        probed[i] = 0
                if probed.get(i, 0) > 0:
                    chosen = i
                    break
        if chosen is None:
            pending = {f: i for i, f in enumerate(futs) if i not in probed}
            for f in as_completed(pending):
                i = pending[f]
                try:
                    probed[i] = f.result()
                except Exception:
                    probed[i] = 0
                if probed[i] > 0:
                    chosen = i
                    break
    finally:
        ex.shutdown(wait=False, cancel_futures=True)

    order = ([chosen] if chosen is not None else []) + [i for i in range(len(urls)) if i != chosen]
    return [(urls[i], probed.get(i, -1)) for i in order]


def bili_download_any(s: dict, dest: Path, size: int, counter: ByteCounter, job_id="-") -> None:
    """并行探测 + 依次尝试各个 CDN 地址，每个节点都按自身探测到的真实大小决定是否分段下载。"""
    urls = bili_stream_urls(s)
    if not urls:
        raise BiliCDNError("B站所有 CDN 均下载失败：无下载地址")
    candidates = _bili_probe_hedged(urls)
    last = None
    for u, probed_sz in candidates:
        t0 = time.monotonic()
        host = urlparse(u).hostname or "unknown"
        use_size = probed_sz if probed_sz > 0 else (bili_stream_size(u) if probed_sz < 0 else size)
        try:
            bili_stream_download(u, dest, use_size, counter)
            _timing_log(f"BILI_CDN id={job_id} host={host} result=ok secs={time.monotonic()-t0:.2f} bytes={counter.done}")
            return
        except Exception as e:
            last = e
            _bili_mark_bad_host(host)
            reason = str(e) if isinstance(e, BiliCDNError) else type(e).__name__
            _timing_log(f"BILI_CDN id={job_id} host={host} result=error secs={time.monotonic()-t0:.2f} bytes={counter.done} reason={reason}")
            counter.reset()
    reason = str(last) if isinstance(last, BiliCDNError) else type(last).__name__ if last else "无下载地址"
    raise BiliCDNError(f"B站所有 CDN 均下载失败：{reason}") from None


def bili_stream_download(url: str, dest: Path, size: int, counter: ByteCounter, parts: int = BILI_PARTS):
    """大小已知且 ≥4 MB → 分 parts 段并行 Range 下载（B站 CDN 按连接限速）；分段失败回退单连接。"""
    if parts > 1 and size >= 4 * 1048576:
        with open(dest, "wb") as f:
            f.truncate(size)
        step = -(-size // parts)
        ranges = [(s, min(s + step, size) - 1) for s in range(0, size, step)]
        stop = threading.Event()
        try:
            with ThreadPoolExecutor(max_workers=len(ranges)) as ex:
                futures = [ex.submit(_bili_fetch, url, dest, counter, a, b, expected_size=size, stop=stop)
                           for a, b in ranges]
                try:
                    for future in as_completed(futures):
                        future.result()
                except Exception:
                    stop.set()
                    for future in futures:
                        future.cancel()
                    raise
            return
        except BiliRangeUnsupported:
            counter.reset()
    _bili_fetch(url, dest, counter, expected_size=size)


_parse_sem = asyncio.Semaphore(3)
_sync_target_locks_mu = threading.Lock()
_sync_target_locks: dict[str, threading.Lock] = {}
_async_target_locks_mu = threading.Lock()
_async_target_locks: dict[tuple[int, str], asyncio.Lock] = {}


def _job_target_key(job: dict) -> str:
    platform = job.get("platform") or "youtube"
    url = job.get("url") or ""
    opt = job.get("opt") or {}
    tag = re.sub(r"[^A-Za-z0-9_-]", "", str(opt.get("id") or "x"))[:16] or "x"
    if platform == "bilibili":
        vid = job.get("bvid") or extract_bvid(url) or url
    elif platform == "instagram":
        vid = extract_ig_code(url) or url
    else:
        m = re.search(r"(?:v=|youtu\.be/|/shorts/|/embed/)([\w-]{11})", url)
        vid = m.group(1) if m else url
    return f"{platform}:{vid}:{tag}"


def _sync_target_lock(key: str) -> threading.Lock:
    with _sync_target_locks_mu:
        lk = _sync_target_locks.get(key)
        if lk is None:
            if len(_sync_target_locks) > 512:
                for k in [k for k, v in _sync_target_locks.items() if not v.locked()]:
                    _sync_target_locks.pop(k, None)
            lk = _sync_target_locks[key] = threading.Lock()
        return lk


def _async_target_lock(key: str) -> asyncio.Lock:
    loop_id = id(asyncio.get_running_loop())
    ck = (loop_id, key)
    with _async_target_locks_mu:
        lk = _async_target_locks.get(ck)
        if lk is None:
            if len(_async_target_locks) > 512:
                for k in [k for k, v in _async_target_locks.items() if not v.locked()]:
                    _async_target_locks.pop(k, None)
            lk = _async_target_locks[ck] = asyncio.Lock()
        return lk


def bili_run_job(job: dict) -> Path:
    bvid = job["bvid"]
    opt = job["opt"]
    want_audio = opt.get("kind") == "audio"
    audio_m4a = want_audio and (opt.get("audio_format") == "m4a" or opt.get("id") == "bam4a")
    post = "merging" if (not want_audio or audio_m4a) else "transcoding"
    job["stages"] = ["prepare", "download", post] + (["publishing"] if job.get("vrc") else [])
    set_stage(job, "prepare")
    with _sync_target_lock(_job_target_key(job)):
        cached = _bili_parse_cache.get(bvid)
        if cached and time.time() - cached[0] < BILI_INFO_TTL:
            _, meta, data = cached
            job["info_cache"] = "hit"
        else:
            meta = bili_fetch_meta(bvid)
            data = bili_fetch_playurl(bvid, meta["cid"])
            job["info_cache"] = "miss"

        downloaded = False

        def _run_with(m: dict, d: dict) -> Path:
            nonlocal downloaded
            job["title"] = m["title"]
            v_stream, a_stream = bili_pick_streams(d, opt.get("height"), want_audio)
            dur_s = (d.get("timelength") or 0) / 1000.0 or m.get("duration") or 0
            if not is_admin_user(job.get("owner") or "") and dur_s > DL_GUEST_MAX_DURATION_S:
                mins = DL_GUEST_MAX_DURATION_S // 60
                raise JobError("guest_duration_limit", f"Guest videos cannot exceed {mins} minutes", {"minutes": mins})

            title_clean = clean_filename(m["title"])
            tag = opt.get("id") or ("bam4a" if audio_m4a else ("ba" if want_audio else "b"))
            ext = "m4a" if audio_m4a else ("mp3" if want_audio else "mp4")
            out = DL_DIR / f"{title_clean} [{bvid}] [{tag}].{ext}"
            if out.is_file() and out.stat().st_size > 0:
                return out

            streams = [(n, s) for n, s in (("v", v_stream), ("a", a_stream)) if s]
            # 估算总大小用于进度条；真实分段大小由 bili_download_any 对每个 CDN 节点独立探测
            sizes = [int((s.get("bandwidth") or 0) * dur_s / 8) for _, s in streams]
            total = sum(sizes)

            work = WORK_DIR / job["id"]
            work.mkdir(exist_ok=True)
            files = {n: work / f"{n}.m4s" for n, _ in streams}
            counters = [ByteCounter() for _ in streams]
            set_stage(job, "download", 0.0, bytes_done=0, bytes_total=total or None)
            try:
                # 视频流与音频流同时下载（基线：71 MB 串行 77s → 并行 42s）
                with ThreadPoolExecutor(max_workers=len(streams)) as ex:
                    futs = [ex.submit(bili_download_any, s, files[n], 0, c, job["id"])
                            for (n, s), c in zip(streams, counters)]
                    t0 = time.time()
                    while not all(f.done() for f in futs):
                        time.sleep(0.5)
                        done = sum(c.done for c in counters)
                        speed = done / max(time.time() - t0, 0.1)
                        set_stage(job, "download", done / total if total else None,
                                  bytes_done=done, bytes_total=total or None, speed_bps=int(speed),
                                  eta_s=int((total - done) / speed) if speed > 0 and total > done else None)
                    for f in futs:
                        f.result()

                downloaded = True
                vf, af = files.get("v"), files.get("a")
                if want_audio:
                    if audio_m4a:
                        cmd = [FFMPEG, "-y", "-v", "error", "-i", str(af), "-vn", "-c:a", "copy", "-movflags", "+faststart", str(out)]
                    else:
                        cmd = [FFMPEG, "-y", "-v", "error", "-i", str(af), "-vn", "-c:a", "libmp3lame", "-q:a", "2", "-compression_level", "7", str(out)]
                else:
                    # 文件名带上选项：同一视频不同画质同时下载不会互相覆盖；非 VRC 跳过 faststart 整文件重写
                    inputs = ["-i", str(vf)] + (["-i", str(af)] if af else [])
                    fs_args = ["-movflags", "+faststart"] if job.get("vrc") else []
                    cmd = [FFMPEG, "-y", "-v", "error", *inputs, "-c", "copy", *fs_args, str(out)]
                set_stage(job, post, 0.0)
                rc, err = run_ffmpeg(cmd, dur_s, lambda f: set_stage(job, post, f))
            finally:
                shutil.rmtree(work, ignore_errors=True)
            if rc != 0:
                _unlink_quiet(out)
                detail = err[:200]
                raise JobError("ffmpeg_merge_failed", f"ffmpeg merge failed: {detail}", {"detail": detail})
            if not want_audio:
                try:
                    maybe_transcode_h264(out, job)   # 选中的流不是 H.264（只有 HEVC/AV1 的档位）才会真正转码
                except Exception:
                    _unlink_quiet(out)
                    raise
            return out

        try:
            return _run_with(meta, data)
        except JobError as e:
            if e.code == "guest_duration_limit" or downloaded or job.get("info_cache") != "hit":
                raise
        except Exception:
            if downloaded or job.get("info_cache") != "hit":
                raise
        _bili_parse_cache.pop(bvid, None)
        meta = bili_fetch_meta(bvid)
        data = bili_fetch_playurl(bvid, meta["cid"])
        job["info_cache"] = "retry"
        set_stage(job, "prepare")
        return _run_with(meta, data)


# --------------------------------------------------------------------------- youtube
_forkserver_lock = threading.Lock()
_forkserver_ctx = None


def _can_use_ytdlp_forkserver(args: list) -> bool:
    if not DL_YTDLP_FORKSERVER or not args or args[0] != YTDLP:
        return False
    return "forkserver" in multiprocessing.get_all_start_methods()


def _get_ytdlp_forkserver_ctx():
    global _forkserver_ctx
    with _forkserver_lock:
        if _forkserver_ctx is None:
            ctx = multiprocessing.get_context("forkserver")
            ctx.set_forkserver_preload(["yt_dlp"])
            _forkserver_ctx = ctx
        return _forkserver_ctx


def _ytdlp_forkserver_entry(argv: list[str], out_conn, err_conn) -> None:
    """在预加载了 yt_dlp 的 forkserver 子进程里运行 yt_dlp.main(argv)，省去约 0.7s Python/import 启动开销。"""
    import sys
    os.dup2(out_conn.fileno(), 1)
    if err_conn is not None:
        os.dup2(err_conn.fileno(), 2)
    else:
        os.dup2(out_conn.fileno(), 2)
    out_conn.close()
    if err_conn is not None:
        err_conn.close()
    import yt_dlp
    code = 0
    try:
        yt_dlp.main(argv)
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else (1 if e.code else 0)
    except Exception as e:
        try:
            sys.stderr.write(f"ERROR: {e}\n")
        except Exception:
            pass
        code = 1
    finally:
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass
    os._exit(code)


def _read_fd_all(fd: int) -> bytes:
    chunks = []
    try:
        while True:
            data = os.read(fd, 65536)
            if not data:
                break
            chunks.append(data)
    except OSError:
        pass
    return b"".join(chunks)


async def _ytdlp_run_forkserver_split(argv: list[str], timeout: int):
    ctx = _get_ytdlp_forkserver_ctx()
    p_out, c_out = ctx.Pipe(duplex=False)
    p_err, c_err = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=_ytdlp_forkserver_entry, args=(argv, c_out, c_err))
    proc.start()
    c_out.close()
    c_err.close()

    async def _collect():
        out_f = asyncio.to_thread(_read_fd_all, p_out.fileno())
        err_f = asyncio.to_thread(_read_fd_all, p_err.fileno())
        out_b, err_b = await asyncio.gather(out_f, err_f)
        await asyncio.to_thread(proc.join)
        return proc.exitcode, out_b, err_b

    try:
        rc, out_b, err_b = await asyncio.wait_for(_collect(), timeout=timeout)
    except asyncio.CancelledError:
        proc.kill()
        await asyncio.to_thread(proc.join, 5)
        raise
    except asyncio.TimeoutError:
        proc.kill()
        await asyncio.to_thread(proc.join, 5)
        raise JobError("download_timeout", "Request timed out")
    finally:
        p_out.close()
        p_err.close()
    return rc, out_b, err_b


async def _ytdlp_download_forkserver(argv: list[str], progress: "YtProgress", timeout: int):
    ctx = _get_ytdlp_forkserver_ctx()
    p_out, c_out = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=_ytdlp_forkserver_entry, args=(argv, c_out, None))
    proc.start()
    c_out.close()
    log_tail: list[str] = []

    def _read_lines():
        buf = b""
        fd = p_out.fileno()
        while True:
            try:
                chunk = os.read(fd, 8192)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                line = raw.decode(errors="replace").strip()
                log_tail.append(line)
                if len(log_tail) > 200:
                    log_tail.pop(0)
                progress.feed(line)
        if buf:
            line = buf.decode(errors="replace").strip()
            log_tail.append(line)
            if len(log_tail) > 200:
                log_tail.pop(0)
            progress.feed(line)
        proc.join()
        return proc.exitcode

    try:
        rc = await asyncio.wait_for(asyncio.to_thread(_read_lines), timeout=timeout)
    except asyncio.CancelledError:
        proc.kill()
        await asyncio.to_thread(proc.join, 5)
        raise
    except asyncio.TimeoutError:
        proc.kill()
        await asyncio.to_thread(proc.join, 5)
        raise JobError("download_timeout", "Download timed out")
    finally:
        p_out.close()
    return rc, log_tail


async def yt_run_subprocess(args: list, timeout: int = 300):
    if _can_use_ytdlp_forkserver(args):
        rc, out_b, err_b = await _ytdlp_run_forkserver_split(args[1:], timeout=timeout)
    else:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.CancelledError:
            proc.kill()
            await proc.wait()
            raise
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise JobError("download_timeout", "Request timed out")
        rc = proc.returncode
    out_s = (out_b or b"").decode(errors="replace")
    err_s = (err_b or b"").decode(errors="replace")
    if err_s and "cookies are no longer valid" in err_s.lower():
        mark_cookies_expired("youtube", err_s.strip()[-200:])
    if rc == 0:
        return 0, out_s
    combined = (err_s + "\n" + out_s).strip() if err_s else out_s
    return rc, combined


def _info_cache_path(url: str) -> Path:
    return WORK_DIR / f"info-{hashlib.sha1(url.encode()).hexdigest()}.json"


def save_info(url: str, info: dict):
    """保存解析结果，下载时 --load-info-json 复用（基线：下载 10.0s → 1.8s）。路径只由服务端按 URL 生成。"""
    try:
        _info_cache_path(url).write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def fresh_info(url: str):
    p = _info_cache_path(url)
    try:
        if time.time() - p.stat().st_mtime < INFO_TTL:
            return p
    except OSError:
        pass
    return None


def _load_fresh_info_json(*urls: str | None) -> dict | None:
    for u in urls:
        if not u:
            continue
        p = fresh_info(u)
        if not p:
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            _unlink_quiet(p)
    return None


def ig_canonical_url(url: str) -> str:
    m = re.search(r"instagram\.com/(reel|reels|p|tv)/([A-Za-z0-9_-]+)", url or "")
    if m:
        kind = "reel" if m.group(1) == "reels" else m.group(1)
        return f"https://www.instagram.com/{kind}/{m.group(2)}/"
    return url


def youtube_video_url(url: str):
    """移除 list/index 参数，确保单视频下载不会隐式展开播放列表。"""
    if not is_youtube(url):
        return None
    p = urlparse(url)
    vid = (parse_qs(p.query).get("v") or [None])[0]
    if not vid:
        parts = p.path.strip("/").split("/")
        vid = parts[-1] if p.hostname == "youtu.be" or (len(parts) == 2 and parts[0] in ("shorts", "embed", "live")) else None
    return f"https://www.youtube.com/watch?v={vid}" if vid and re.fullmatch(r"[\w-]{11}", vid) else None


def youtube_playlist_url(url: str) -> bool:
    return is_youtube(url) and bool(parse_qs(urlparse(url).query).get("list"))


async def yt_playlist(url: str, first_only: bool = False) -> dict:
    if not youtube_playlist_url(url):
        raise AppError(422, "playlist_youtube_only", "Playlists only support YouTube links with a list parameter")
    is_mix = parse_qs(urlparse(url).query)["list"][0].startswith("RD")
    # Mix 会继续生成推荐，不能用第 MAX_PLAYLIST+1 个条目判断列表超长。
    limit = 1 if first_only else (MAX_PLAYLIST if is_mix else MAX_PLAYLIST + 1)
    args = [YTDLP, *YTDLP_SAFE, *YT_EXTRACTOR_ARGS, "-J", "--flat-playlist", "--yes-playlist",
            "--playlist-end", str(limit)]
    with cookies_temp_copy(YT_COOKIES) as ck:
        if ck:
            args += ["--cookies", str(ck)]
        async with _parse_sem:
            rc, out = await yt_run_subprocess(args + [url], timeout=180)
    if rc:
        if _detect_yt_cookies_expired(out):
            mark_cookies_expired("youtube", out.strip()[-200:])
        raise AppError(422, "playlist_parse_failed", "Failed to parse playlist — check visibility or update YouTube cookies")
    mark_cookies_ok("youtube")
    try:
        info = json.loads(out)
    except (ValueError, TypeError):
        raise AppError(422, "playlist_parse_failed", "Failed to parse playlist")
    raw = info.get("entries") or []
    if not first_only and not is_mix and (len(raw) > MAX_PLAYLIST or (info.get("playlist_count") or 0) > MAX_PLAYLIST):
        raise AppError(422, "playlist_too_large", f"Playlists support at most {MAX_PLAYLIST} videos — use a smaller playlist",
                       {"max": MAX_PLAYLIST})
    raw = raw[:limit]
    entries, seen = [], set()
    for entry in raw:
        if not isinstance(entry, dict) or entry.get("availability") in ("private", "premium_only", "subscriber_only", "needs_auth"):
            continue
        vid = entry.get("id") or ""
        # 仅根据视频 ID 重建 URL，不跟随提取器返回的任意外部地址。
        if not re.fullmatch(r"[\w-]{11}", vid) or vid in seen:
            continue
        seen.add(vid)
        entries.append({"url": f"https://www.youtube.com/watch?v={vid}", "title": str(entry.get("title") or vid)[:120]})
    if not entries:
        raise AppError(422, "playlist_empty", "No downloadable videos found in this playlist")
    return {"title": str(info.get("title") or "YouTube playlist")[:120], "entries": entries,
            "skipped": len(raw) - len(entries), "is_mix": is_mix}


async def yt_parse(url: str) -> dict:
    if youtube_playlist_url(url):
        url = youtube_video_url(url) or (await yt_playlist(url, first_only=True))["entries"][0]["url"]
    canonical = youtube_video_url(url) or url
    cached_info = _load_fresh_info_json(canonical, url)
    if cached_info is not None:
        out = yt_build(cached_info, source="youtube")
        out["cached"] = True
        return out
    args = [YTDLP, *YTDLP_SAFE, *YT_EXTRACTOR_ARGS, "-J", "--no-playlist"]
    with cookies_temp_copy(YT_COOKIES) as ck:
        if ck:
            args += ["--cookies", str(ck)]
        args.append(url)
        async with _parse_sem:
            rc, out = await yt_run_subprocess(args, timeout=180)
    if rc != 0:
        if _detect_yt_cookies_expired(out):
            mark_cookies_expired("youtube", out.strip()[-200:])
        if "Sign in to confirm" in out:
            raise AppError(422, "yt_cookies_required", "YouTube requires browser cookies — upload YouTube cookies in Settings")
        detail = out.strip()[-220:]
        raise AppError(422, "parse_failed", f"Parse failed: {detail}", {"detail": detail})
    info = json.loads(out)
    mark_cookies_ok("youtube")
    for u in {url, canonical, info.get("webpage_url")}:
        if u:
            save_info(u, info)
    return yt_build(info)


IG_HINT_KEYS = ("login", "rate-limit", "rate limit", "empty media", "not available")


def ig_error_hint(out: str) -> str:
    low = (out or "").lower()
    if any(k in low for k in IG_HINT_KEYS):
        return "Instagram requires login or hit a rate limit — upload Instagram cookies in Settings"
    return ""


def ig_display_title(info: dict) -> str:
    """IG 无标题字段：用「作者 - 描述首行」组装可读标题（兼作文件名）。"""
    channel = (info.get("channel") or info.get("uploader") or "").strip()
    desc = (info.get("description") or "").strip()
    first_line = ""
    if desc:
        first_line = " ".join(desc.splitlines()[0].split())[:60].strip()
    if channel and first_line:
        return f"{channel} - {first_line}"
    return channel or first_line or (info.get("title") or "Instagram")


def _ig_probe_size(url: str):
    try:
        r = requests.head(url, headers={"User-Agent": UA_CHROME}, timeout=3, allow_redirects=True)
        cl = r.headers.get("Content-Length")
        if not cl and r.status_code < 400:
            rg = requests.get(url, headers={"User-Agent": UA_CHROME, "Range": "bytes=0-0"}, timeout=3, stream=True)
            cr = rg.headers.get("Content-Range") or ""
            rg.close()
            cl = cr.split("/")[-1] if "/" in cr else None
        if cl and str(cl).strip().isdigit():
            return int(cl)
    except Exception:
        pass
    return None


def ig_fill_sizes(info: dict) -> None:
    """给 Instagram 直链格式补精确文件大小（并行 HEAD 探测，只探测 IG CDN，最多 12 个；失败静默跳过）。"""
    formats = info.get("formats") or []
    todo = []
    for f in formats:
        if f.get("filesize") or not f.get("url") or not (f.get("vcodec") or f.get("acodec")):
            continue
        if _host_in(f["url"], IG_CDN_HOSTS) and f["url"] not in todo:
            todo.append(f["url"])
    todo = todo[:12]
    if not todo:
        return
    with ThreadPoolExecutor(max_workers=6) as ex:
        sizes = dict(zip(todo, ex.map(_ig_probe_size, todo)))
    for f in formats:
        size = sizes.get(f.get("url"))
        if size and not f.get("filesize"):
            f["filesize"] = size


async def ig_parse(url: str) -> dict:
    canonical = ig_canonical_url(url)
    cached_info = _load_fresh_info_json(canonical, url)
    if cached_info is not None:
        out = yt_build(cached_info, source="instagram")
        out["cached"] = True
        return out
    args = [YTDLP, *YTDLP_SAFE, *YT_EXTRACTOR_ARGS, "-J", "--no-playlist"]
    with cookies_temp_copy(IG_COOKIES) as ck:
        if ck:
            args += ["--cookies", str(ck)]
        args.append(url)
        async with _parse_sem:
            rc, out = await yt_run_subprocess(args, timeout=180)
            if rc != 0:
                hint = ig_error_hint(out)
                if hint:
                    mark_cookies_expired("instagram", out.strip()[-200:])
                    raise AppError(422, "ig_cookies_required", hint)
                detail = out.strip()[-220:]
                raise AppError(422, "ig_parse_failed", f"Instagram parse failed: {detail}", {"detail": detail})
            info = json.loads(out)
            mark_cookies_ok("instagram")
            info["title"] = ig_display_title(info)
            await asyncio.to_thread(ig_fill_sizes, info)
    for u in {url, canonical, info.get("webpage_url")}:
        if u:
            save_info(u, info)
    return yt_build(info, source="instagram")


def is_upscaled(f: dict) -> bool:
    """YouTube 的 AI 放大格式（format_id 以 -sr 结尾 / note 含 upscaled）：标的分辨率比原片高，画质不会更好。"""
    return str(f.get("format_id", "")).endswith("-sr") or "upscal" in str(f.get("format_note") or "").lower()


def codec_rank(vcodec) -> int:
    """源格式优先级：H.264（不用转码）> VP9 > AV1 > 其他。"""
    v = str(vcodec or "")
    if v.startswith("avc"):
        return 0
    if v.startswith(("vp09", "vp9")):
        return 1
    if v.startswith("av01"):
        return 2
    return 3


def _has_audio(f: dict) -> bool:
    return f.get("acodec") not in (None, "none")


def _audio_orig_rank(f: dict, orig_lang: str = "") -> int:
    """音轨原声优先级：0 = 明确原声，1 = 未标语言/单音轨，2 = 明确外语配音。"""
    note = str(f.get("format_note") or "").lower()
    if "original" in note:
        return 0
    pref = f.get("language_preference")
    if isinstance(pref, (int, float)):
        if pref > 0:
            return 0
        if pref < 0:
            return 2
    lang = str(f.get("language") or "").strip().lower()
    orig = orig_lang.strip().lower()
    if lang and orig:
        if lang == orig or lang.split("-")[0] == orig.split("-")[0]:
            return 0
        return 2
    return 1


def _video_pick_key(f: dict, orig_lang: str = "") -> tuple:
    """同画质选流排序：非配音 > 编码优先级 > 纯视频流优先于合流 > 原声明确度 > 高码率。"""
    has_aud = _has_audio(f)
    orig_rank = _audio_orig_rank(f, orig_lang) if has_aud else 0
    is_dub = 1 if (has_aud and orig_rank == 2) else 0
    return (is_dub, codec_rank(f.get("vcodec")), 1 if has_aud else 0, orig_rank, -(f.get("tbr") or 0))


def plan_segments(duration: float, fps: float, frame_px: float = 1920 * 1080) -> list:
    """分段并行转码的切分：[(起始帧, 帧数)]，按整帧切；最后一段帧数为 0 = 一直到结尾。

    段数按工作量定（帧数 × 每帧输出像素 ÷ SEG_TARGET_PX）：4K60 / 长视频切得多，小视频切得少；
    每段至少 SEG_MIN_S 秒，最多 SEG_MAX 段；只够一段的就单次调用。
    """
    fps = fps or 30.0
    total = int(round((duration or 0) * fps))
    n = min(SEG_MAX, math.ceil(total * (frame_px or 1920 * 1080) / SEG_TARGET_PX),
            int((duration or 0) // SEG_MIN_S)) if total > 0 else 1
    if n < 2:
        return [(0, 0)]
    per = math.ceil(total / n)
    starts = list(range(0, total, per))
    return [(s, per) for s in starts[:-1]] + [(starts[-1], 0)]


RATES_FILE = LOG_DIR / "transcode_rates.json"     # 自我校准：各后端实测的编码吞吐量（像素/秒，EWMA）
RATE_ALPHA = 0.3
_rates_lock = threading.Lock()
_rates_cache: dict | None = None
_RATE_DEFAULTS = {"local": PX_RATE_LOCAL, "lambda": PX_RATE_LAMBDA}


def px_rate(backend: str) -> float:
    """当前该用的吞吐量：学到的值优先，没有（或文件坏了）就用默认常数。"""
    global _rates_cache
    with _rates_lock:
        if _rates_cache is None:
            try:
                _rates_cache = {k: float(v) for k, v in json.loads(RATES_FILE.read_text()).items()}
            except Exception:
                _rates_cache = {}
        return _rates_cache.get(backend) or _RATE_DEFAULTS[backend]


def learn_rate(backend: str, px: float, secs: float) -> None:
    """用一次实测（px 个像素花了 secs 秒纯编码）更新吞吐量：EWMA，限制在默认值的 0.3–3 倍，防止异常值带偏。"""
    global _rates_cache
    if backend not in _RATE_DEFAULTS or px <= 0 or secs < 0.5:
        return
    d = _RATE_DEFAULTS[backend]
    obs = min(max(px / secs, 0.3 * d), 3 * d)
    cur = px_rate(backend)
    with _rates_lock:
        _rates_cache[backend] = round(cur + RATE_ALPHA * (obs - cur))
        try:
            tmp = RATES_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(_rates_cache))
            tmp.replace(RATES_FILE)
        except Exception:
            pass


def capped_size(width, height, cap: bool) -> tuple:
    """转码输出尺寸：cap 时短边不超过 MAX_TRANSCODE_SIDE（等比缩放，宽高取偶数）。"""
    w, h = width or 1280, height or 720
    short = min(w, h)
    if not cap or short <= MAX_TRANSCODE_SIDE:
        return w, h
    k = MAX_TRANSCODE_SIDE / short
    return int(w * k) // 2 * 2, int(h * k) // 2 * 2


def estimate_transcode_s(width, height, fps, duration, backend: str | None = None) -> int:
    """预估转码秒数：输出像素×帧数 ÷ 吞吐量；Lambda 按分段并行算，加上传/冷启动/拼接的固定开销。"""
    fps = fps or 30.0
    frame_px = (width or 1280) * (height or 720)
    px = frame_px * max(duration or 0, 1) * fps
    if (backend or transcode_backend()) == "lambda":
        n = len(plan_segments(duration, fps, frame_px))
        return int(round((4 if n > 1 else 2) + px / n / px_rate("lambda")))
    return int(round(1 + px / px_rate("local")))


def apply_user_caps(opts: list, is_admin: bool) -> list:
    """非 admin：去掉「要转码且短边 > 1080」的选项（4K/1440 转码太慢，服务器也会强制缩到 1080）；
    一个不剩时保留最低的那个。admin 原样。去掉后重新挑推荐项。"""
    if is_admin:
        return opts

    def too_big(o):
        return (o.get("kind") == "video" and o.get("transcode")
                and min(o.get("width") or o.get("height") or 0, o.get("height") or 0) > MAX_TRANSCODE_SIDE)
    keep = [o for o in opts if not too_big(o)]
    if not any(o.get("kind") == "video" for o in keep):
        vids = [o for o in opts if o.get("kind") == "video"]
        keep = vids[-1:] + [o for o in opts if o.get("kind") != "video"]
    for o in keep:
        o.pop("recommended", None)
    mark_recommended(keep)
    return keep


def is_admin_user(username: str) -> bool:
    return ((USERS.get("users") or {}).get(username) or {}).get("role") == "admin"


def mark_recommended(opts: list) -> None:
    """给一个视频选项打 recommended：最高的非 AI 放大画质；它要转码且预估太久、下面又有直接可下的 H.264 → 推荐后者。"""
    vids = [o for o in opts if o.get("kind") == "video"]
    if not vids:
        if opts:
            opts[0]["recommended"] = True
        return
    pick = next((o for o in vids if not o.get("upscaled")), vids[0])
    if pick.get("transcode") and (pick.get("est_s") or 0) > RECOMMEND_MAX_EST_S:
        below = vids[vids.index(pick) + 1:]
        pick = next((o for o in below if not o.get("transcode") and not o.get("upscaled")), pick)
    pick["recommended"] = True


def yt_build(info: dict, source: str = "youtube") -> dict:
    duration = info.get("duration") or 0
    if not duration:
        # IG 不返回时长：用某个有确切大小和码率的格式反推（大小 = 码率 × 时长），只用于预估
        for f in info.get("formats") or []:
            if f.get("filesize") and f.get("tbr"):
                duration = f["filesize"] * 8 / (f["tbr"] * 1000)
                break
    formats = info.get("formats") or []
    vids = [f for f in formats if f.get("height") and f.get("vcodec") not in (None, "none")]
    # 某高度只有 AI 放大格式（-sr / upscaled）时整档不列；仅当全部分辨率都是放大格式时才退回旧行为
    native_vids = [f for f in vids if not is_upscaled(f)]
    vids = native_vids or vids
    orig_lang = str(info.get("language") or "").strip()
    auds = [f for f in formats if f.get("vcodec") in (None, "none") and f.get("acodec") not in (None, "none")]
    auds = [a for a in auds if a.get("ext") in ("m4a", "mp4", "webm")]
    best_a = min(auds, key=lambda f: (_audio_orig_rank(f, orig_lang), -(f.get("abr") or 0))) if auds else None

    def fsize(f):
        for k in ("filesize", "filesize_approx"):
            if f.get(k):
                return f[k]
        if f.get("tbr") and duration:
            return int(f["tbr"] * 1000 / 8 * duration)
        return 0

    def disp_h(f):
        # 竖屏（Reels/Shorts）取短边作为画质标签：1080x1920 → "1080P"
        h, w = f.get("height") or 0, f.get("width") or 0
        return min(h, w) if w else h

    heights = sorted({f["height"] for f in vids}, reverse=True)
    wanted = [h for h in heights if h in (2160, 1440, 1080, 720, 480, 360)] or heights[:4]
    opts = []
    for h in wanted[:5]:
        cand = [f for f in vids if f["height"] == h]
        native = [f for f in cand if not is_upscaled(f)]
        upscaled = not native
        # 非配音 > 编码优先级（H.264 免转码）> 纯视频流优先于合流 > 原声明确度 > 高码率
        v = min(native or cand, key=lambda f: _video_pick_key(f, orig_lang))
        has_aud = _has_audio(v)
        size = fsize(v) if has_aud else (fsize(v) + (fsize(best_a) if best_a else 0))
        transcode = codec_rank(v.get("vcodec")) != 0
        opt_item = {
            "id": f"v{h}", "kind": "video", "label": f"{disp_h(v)}P",
            "sub": f"MP4{' · 约 ' + human_size(size) if size else ''}",
            "height": h, "size": size, "format_id": v.get("format_id"),
            "width": v.get("width") or 0, "transcode": transcode, "upscaled": upscaled,
            "est_s": estimate_transcode_s(v.get("width"), h, v.get("fps"), duration) if transcode else 0,
        }
        if has_aud:
            opt_item["has_audio"] = True
        opts.append(opt_item)
    if best_a:
        m4a_auds = [a for a in auds if str(a.get("acodec") or "").startswith("mp4a")]
        best_m4a = min(m4a_auds, key=lambda f: (_audio_orig_rank(f, orig_lang), -(f.get("abr") or 0))) if m4a_auds else best_a
        m4a_size = fsize(best_m4a)
        opts.append({
            "id": "am4a", "kind": "audio", "audio_format": "m4a", "label": "仅音频",
            "sub": f"M4A · 约 {human_size(m4a_size)}" if m4a_size else "M4A",
            "size": m4a_size, "transcode": False, "audio_recommended": True,
        })
        size = fsize(best_a)
        opts.append({
            "id": "a", "kind": "audio", "audio_format": "mp3", "label": "仅音频",
            "sub": f"MP3 · 约 {human_size(size)}" if size else "MP3",
            "size": size, "transcode": True,
        })
    mark_recommended(opts)
    res = {
        "title": info.get("title"), "cover": info.get("thumbnail"),
        "duration": info.get("duration") or 0, "owner": info.get("uploader") or "",
        "source": source, "url": info.get("webpage_url"),
        "options": opts,
    }
    if source == "youtube":
        res["subtitles"] = extract_yt_subtitle_tracks(info)
    return res


def probe_video(path: Path) -> dict:
    """ffprobe 第一条视频流：codec / duration / fps / 宽高。失败返回空 dict。"""
    try:
        probe = subprocess.run(
            [FFPROBE, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_name,width,height,r_frame_rate:format=duration",
             "-of", "json", str(path)],
            capture_output=True, timeout=60)
        meta = json.loads(probe.stdout.decode(errors="replace") or "{}")
    except Exception:
        return {}
    s = (meta.get("streams") or [{}])[0]
    try:
        num, _, den = str(s.get("r_frame_rate") or "30/1").partition("/")
        fps = float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        fps = 30.0
    return {"codec": s.get("codec_name") or "", "width": s.get("width") or 0, "height": s.get("height") or 0,
            "fps": fps if 1 <= fps <= 240 else 30.0,
            "duration": float((meta.get("format") or {}).get("duration") or 0)}


_guest_lambda_lock = threading.Lock()
_guest_lambda_day = ""
_guest_lambda_count = 0


def _consume_guest_lambda_slot() -> bool:
    global _guest_lambda_day, _guest_lambda_count
    today = time.strftime("%Y-%m-%d", time.gmtime())
    with _guest_lambda_lock:
        if _guest_lambda_day != today:
            _guest_lambda_day = today
            _guest_lambda_count = 0
        if _guest_lambda_count >= DL_GUEST_LAMBDA_DAILY:
            return False
        _guest_lambda_count += 1
        return True


def _check_guest_duration(meta_or_path, job: dict) -> dict:
    meta = meta_or_path if isinstance(meta_or_path, dict) else probe_video(meta_or_path)
    duration = meta.get("duration") or 0
    if not is_admin_user(job.get("owner") or "") and duration > DL_GUEST_MAX_DURATION_S:
        mins = DL_GUEST_MAX_DURATION_S // 60
        raise JobError("guest_duration_limit", f"Guest videos cannot exceed {mins} minutes", {"minutes": mins})
    return meta


def maybe_transcode_h264(path: Path, job: dict) -> None:
    """非 H.264 视频流（IG 的 VP9、YouTube 高清的 VP9/AV1、B站个别 HEVC 档）转码为 H.264（VRChat / Apple 兼容）。"""
    meta = _check_guest_duration(path, job)
    codec, duration, fps = meta.get("codec"), meta.get("duration") or 0, meta.get("fps") or 30.0
    is_admin = is_admin_user(job.get("owner") or "")
    if not codec or codec == "h264":
        return
    w, h = meta.get("width") or 0, meta.get("height") or 0
    # 非 admin 短边 > 1080 → 缩到 1080（服务器端强制，选项被绕过也一样）；admin 不限
    cap = not is_admin and min(w, h) > MAX_TRANSCODE_SIDE
    scale = ("-2:%d" % MAX_TRANSCODE_SIDE if w >= h else "%d:-2" % MAX_TRANSCODE_SIDE) if cap else None
    ow, oh = capped_size(w, h, cap)
    px = ow * oh * duration * fps          # 输出像素 × 帧数：预估、切段、自我校准都按这个
    set_stage(job, "transcoding", 0.0)
    tmp = path.with_name(path.stem + ".h264.mp4")
    backend = transcode_backend()
    ok = False
    if backend == "lambda" and not is_admin and not _consume_guest_lambda_slot():
        ok = _transcode_local(path, tmp, duration, job, px, scale)
        job["transcode"] = "guest-cap→local" if ok else "guest-cap→local-failed"
    elif backend == "lambda":
        try:
            ok = _transcode_lambda(path, tmp, duration, job, fps=fps, px=px, scale=scale)
        except Exception as e:
            job["transcode"] = f"lambda-failed({type(e).__name__})"
            _timing_log(f"TRANSCODE id={job.get('id')} lambda failed: {str(e)[:200]}")
        if not ok:
            _unlink_quiet(tmp)
        # auto：Lambda 失败退回本地；lambda：不退回（保留原文件，和本地失败时一样）
        if not ok and TRANSCODE_MODE == "auto":
            ok = _transcode_local(path, tmp, duration, job, px, scale)
            job["transcode"] = "lambda→local" if ok else "lambda→local-failed"
    else:
        ok = _transcode_local(path, tmp, duration, job, px, scale)
        job["transcode"] = "local" if ok else "local-failed"
    if ok:
        path.unlink()
        tmp.rename(path)
    else:
        _unlink_quiet(tmp)
        if job.get("vrc"):
            raise JobError("transcode_failed", "Video transcoding to H.264 failed — VRChat cannot play this codec")
        job["warning"] = "transcode_failed"
        _send_telegram_alert(f"⚠️ 转码失败（保留原编码）：id={job.get('id')} {job.get('transcode')}")


def _unlink_quiet(p: Path) -> None:
    try:
        p.unlink(missing_ok=True)
    except Exception:
        pass


def transcode_backend() -> str:
    """当前该用哪个后端：local / lambda。auto 时 URL 和密钥都在才用 Lambda。"""
    if TRANSCODE_MODE == "local":
        return "local"
    if TRANSCODE_MODE == "lambda":
        return "lambda"
    return "lambda" if TRANSCODE_URL and TRANSCODE_SECRET_FILE.exists() else "local"


def _transcode_local(path: Path, tmp: Path, duration: float, job: dict, px: float = 0, scale: str | None = None) -> bool:
    """本机 libx264（原有路径，必须一直可用）。成功后用实测耗时校准本地吞吐量。"""
    try:
        with _transcode_lock:
            t0 = time.time()
            rc, _ = run_ffmpeg(
                [FFMPEG, "-y", "-v", "error", "-i", str(path), *(["-vf", f"scale={scale}"] if scale else []),
                 *X264_ARGS, "-c:a", "copy", "-movflags", "+faststart", str(tmp)],
                duration, lambda f: set_stage(job, "transcoding", f))
            secs = time.time() - t0
        ok = rc == 0 and tmp.exists() and tmp.stat().st_size > 0
        if ok:
            learn_rate("local", px, secs)
        return ok
    except Exception:
        return False


def transcode_sign(secret: bytes, ts: str, body: bytes) -> str:
    """与 infra/transcode/src/handler.py 的 sign() 一致：HMAC-SHA256(secret, ts + "." + body)。"""
    return hmac.new(secret, ts.encode() + b"." + body, hashlib.sha256).hexdigest()


def _lambda_call(secret: bytes, payload: dict, timeout: int) -> dict:
    body = json.dumps(payload).encode()
    ts = str(int(time.time()))
    r = requests.post(TRANSCODE_URL, data=body, timeout=timeout,
                      headers={"Content-Type": "application/json", "X-Ts": ts,
                               "X-Sig": transcode_sign(secret, ts, body)})
    r.raise_for_status()
    return r.json()


class _ProgressReader:
    """上传用的文件包装：带长度（S3 预签名 PUT 不接受 chunked），按字节回调进度。"""

    def __init__(self, fh, size: int, on_progress):
        self.fh, self.size, self.done, self.on_progress = fh, size, 0, on_progress

    def __len__(self):
        return self.size

    def read(self, n=-1):
        chunk = self.fh.read(n if n and n > 0 else 1 << 20)
        self.done += len(chunk)
        self.on_progress(self.done / max(self.size, 1))
        return chunk


def _download(url: str, dest: Path, on_progress=None) -> None:
    with requests.get(url, stream=True, timeout=600) as r:
        r.raise_for_status()
        total, got = int(r.headers.get("Content-Length") or 0), 0
        with open(dest, "wb") as out:
            for chunk in r.iter_content(1 << 20):
                out.write(chunk)
                got += len(chunk)
                if on_progress and total:
                    on_progress(got / total)


class LambdaSlots:
    """全站 Lambda 名额池：所有任务的转码调用（分段 / 单次）先拿名额，同时在跑的永远不超过 n 个（LAMBDA_CONCURRENCY）。

    名额空出来时，从排队的任务里挑：只剩 ≤ SHORT_SEGS 段的任务优先（短视频 / 快完成的不被长视频卡住），
    其余挑最久没被派发的（轮流，长任务之间公平；单纯按剩余段数排会让领先的长任务一直赢）。
    """

    def __init__(self, n: int):
        self.n, self.busy = n, 0
        self.cv = threading.Condition()
        self.waiting = {}       # job_id → 正在排队的调用数
        self.remaining = {}     # job_id → 还没转完的段数（排队 + 正在跑）
        self.served = {}        # job_id → 上次被派发的时间（单调时钟）

    def register(self, job_id: str, total: int) -> None:
        with self.cv:
            self.remaining[job_id] = self.remaining.get(job_id, 0) + total

    def finish(self, job_id: str) -> None:
        """一段转完（成功或放弃）。"""
        with self.cv:
            left = self.remaining.get(job_id, 1) - 1
            if left > 0:
                self.remaining[job_id] = left
            else:
                self.remaining.pop(job_id, None)
                self.served.pop(job_id, None)
            self.cv.notify_all()

    SHORT_SEGS = 2

    def _next(self):
        return min(self.waiting, key=lambda j: (self.remaining.get(j, 0) > self.SHORT_SEGS, self.served.get(j, 0.0)))

    def acquire(self, job_id: str, cancel: threading.Event | None = None) -> None:
        """排队拿名额；cancel 被设置（同任务另一段已经彻底失败）时放弃排队并抛出。"""
        with self.cv:
            self.waiting[job_id] = self.waiting.get(job_id, 0) + 1
            try:
                while not (self.busy < self.n and self._next() == job_id):
                    if cancel is not None and cancel.is_set():
                        raise RuntimeError("cancelled")
                    self.cv.wait(timeout=1)
            finally:
                self.waiting[job_id] -= 1
                if not self.waiting[job_id]:
                    del self.waiting[job_id]
            self.busy += 1
            self.served[job_id] = time.monotonic()
            self.cv.notify_all()

    def release(self) -> None:
        with self.cv:
            self.busy -= 1
            self.cv.notify_all()

    def queued(self, job_id: str) -> int:
        with self.cv:
            return self.waiting.get(job_id, 0)


LAMBDA_SLOTS = LambdaSlots(LAMBDA_CONCURRENCY)


def _segment_call(secret: bytes, key: str, idx: int, start: int, frames: int, fps: float, job_id: str = "",
                  cancel: threading.Event | None = None, scale: str | None = None, ass_text: str | None = None) -> dict:
    """转一段（先拿全站名额）；失败重试一次（429/503 先退避）。400 = Lambda 还不认识 segment → 不重试，交给调用方退回单次。"""
    payload = {"action": "segment", "key": key, "idx": idx, "start_frame": start, "frames": frames, "fps": fps}
    if scale:
        payload["scale"] = scale
    if ass_text:
        payload["ass"] = ass_text
    try:
        return _segment_call_inner(secret, payload, job_id, cancel)
    except Exception:
        if cancel is not None:
            cancel.set()                    # 这段彻底失败：同任务还在排队的段不必再跑
        raise
    finally:
        LAMBDA_SLOTS.finish(job_id)


def _slot_call(secret: bytes, payload: dict, job_id: str, timeout: int = 900,
               cancel: threading.Event | None = None) -> dict:
    LAMBDA_SLOTS.acquire(job_id, cancel)
    try:
        return _lambda_call(secret, payload, timeout)
    finally:
        LAMBDA_SLOTS.release()


def _segment_call_inner(secret: bytes, payload: dict, job_id: str, cancel=None) -> dict:
    for attempt in (0, 1):
        if cancel is not None and cancel.is_set():
            raise RuntimeError("cancelled")
        try:
            return _slot_call(secret, payload, job_id, cancel=cancel)
        except requests.HTTPError as e:
            code = e.response.status_code if e.response is not None else 0
            if code == 400 or attempt:
                raise
            time.sleep(3 if code in (429, 503) else 1)
        except Exception:
            if attempt:
                raise
            time.sleep(1)


def concat_segments(seg_files: list, source: Path, dest: Path, audio_codec: str = "aac") -> bool:
    """各段 H.264（.ts，同参数编码）按顺序无损拼接，音轨取自源文件（不兼容则转 AAC）→ faststart MP4。"""
    lst = dest.with_suffix(".txt")
    lst.write_text("".join(f"file '{p.as_posix()}'\n" for p in seg_files), encoding="utf-8")
    try:
        a_args = ["-c:a", "copy"] if (audio_codec or "").lower() in ("", "aac", "mp3") else ["-c:a", "aac", "-b:a", "192k"]
        cmd = [FFMPEG, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
               "-i", str(source), "-map", "0:v:0", "-map", "1:a:0?", "-c:v", "copy", *a_args,
               "-movflags", "+faststart", str(dest)]
        r = subprocess.run(cmd, capture_output=True, timeout=600)
        if r.returncode != 0 and a_args == ["-c:a", "copy"]:
            cmd = [FFMPEG, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
                   "-i", str(source), "-map", "0:v:0", "-map", "1:a:0?", "-c:v", "copy",
                   "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(dest)]
            r = subprocess.run(cmd, capture_output=True, timeout=600)
        return r.returncode == 0 and dest.exists() and dest.stat().st_size > 0
    finally:
        _unlink_quiet(lst)


def _lambda_segments(secret: bytes, key: str, segs: list, fps: float, path: Path, tmp: Path, job: dict,
                     px: float = 0, scale: str | None = None, ass_text: str | None = None,
                     audio_codec: str = "aac") -> str:
    """N 个 Lambda 并行各转一段，完成即下载，最后按顺序拼接。"""
    t1 = time.time()
    jid = job.get("id") or secrets.token_hex(4)
    results = [None] * len(segs)
    cancel = threading.Event()
    work = WORK_DIR / f"seg-{job.get('id') or secrets.token_hex(4)}"
    work.mkdir(exist_ok=True)
    try:
        files = [work / f"{i:02d}.ts" for i in range(len(segs))]
        LAMBDA_SLOTS.register(jid, len(segs))
        with ThreadPoolExecutor(len(segs)) as encoders, ThreadPoolExecutor(min(4, len(segs))) as downloads:
            futs = {encoders.submit(_segment_call, secret, key, i, s, n, fps, jid, cancel, scale, ass_text): i
                    for i, (s, n) in enumerate(segs)}
            pending = set(futs)
            transfers = []
            while pending:
                for f in [f for f in pending if f.done()]:
                    i = futs[f]
                    results[i] = f.result()          # 编码失败时沿用单次 Lambda 回退
                    transfers.append(downloads.submit(_download, results[i]["get_url"], files[i]))
                    pending.discard(f)
                done = len(segs) - len(pending)
                set_stage(job, "transcoding", 0.15 + 0.75 * done / len(segs),
                          seg_done=done, seg_total=len(segs), seg_queued=LAMBDA_SLOTS.queued(jid))
                if pending:
                    time.sleep(0.5)
            t2 = time.time()
            for transfer in transfers:
                transfer.result()
        t3 = time.time()
        set_stage(job, "transcoding", 0.95)
        if (audio_codec or "").lower() in ("", "aac", "mp3"):
            concat_ok = concat_segments(files, path, tmp)
        else:
            concat_ok = concat_segments(files, path, tmp, audio_codec=audio_codec)
        if not concat_ok:
            raise JobError("concat_failed", "Segment concatenation failed")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    enc = max(float(r.get("secs") or 0) for r in results)
    learn_rate("lambda", px / len(segs), enc)       # 每段约 px/N 像素，最慢一段的纯编码时间
    return f"enc={t2 - t1:.1f},ffmpeg_max={enc:.1f},down_tail={t3 - t2:.1f},concat={time.time() - t3:.1f}"


def _transcode_lambda(path: Path, tmp: Path, duration: float, job: dict, fps: float = 30.0, px: float = 0,
                      scale: str | None = None, ass_path: Path | None = None, audio_codec: str = "aac") -> bool:
    """传到 S3 → Lambda 转码 → 取回 tmp。长视频分段并行（plan_segments），失败退回单次调用。"""
    ass_text = ass_path.read_text(encoding="utf-8") if ass_path else None
    if ass_text and len(ass_text.encode("utf-8")) > 2_000_000:
        raise RuntimeError("ass exceeds Lambda limit")
    secret = TRANSCODE_SECRET_FILE.read_bytes().strip()
    t0 = time.time()
    up = _lambda_call(secret, {"action": "upload"}, 30)
    caps = set(up.get("caps") or ())
    if ass_text and "ass" not in caps:
        raise RuntimeError("Lambda layer lacks ass capability")
    size = path.stat().st_size
    with open(path, "rb") as fh:
        r = requests.put(up["put_url"], timeout=600,
                         data=_ProgressReader(fh, size, lambda f: set_stage(job, "transcoding", 0.15 * f)))
    r.raise_for_status()
    t1 = time.time()
    segs = plan_segments(duration, fps, px / max(duration * fps, 1) if px else 1920 * 1080)
    if len(segs) > 1:
        try:
            detail = _lambda_segments(secret, up["key"], segs, fps, path, tmp, job, px, scale,
                                      ass_text=ass_text, audio_codec=audio_codec)
            job["transcode"] = f"lambda×{len(segs)}(up={t1 - t0:.1f},{detail})"
            _segments_cleanup(secret, up["key"], len(segs))
            return True
        except Exception as e:
            _unlink_quiet(tmp)
            _timing_log(f"TRANSCODE id={job.get('id')} segments failed, single fallback: {str(e)[:200]}")
        t1 = time.time()
    # 单次调用（短视频，或分段失败的后备；transcode 动作结束时会删掉 in/ 的源文件）
    est = max(5.0, duration / 3)
    jid = job.get("id") or secrets.token_hex(4)
    need_audio_tx = (audio_codec or "").lower() not in ("", "aac", "mp3")
    has_audio_cap = "audio_transcode" in caps
    LAMBDA_SLOTS.register(jid, 1)
    try:
        with ThreadPoolExecutor(1) as ex:
            single = {"action": "transcode", "key": up["key"], "duration": duration}
            if scale:
                single["scale"] = scale
            if ass_text:
                single["ass"] = ass_text
            if need_audio_tx and has_audio_cap:
                single["audio_transcode"] = True
            fut = ex.submit(_slot_call, secret, single, jid)
            while True:
                try:
                    res = fut.result(timeout=1)
                    break
                except FutureTimeout:
                    queued = LAMBDA_SLOTS.queued(jid)
                    if queued:
                        t1 = time.time()              # 还在排队：不推进进度
                    set_stage(job, "transcoding", 0.15 + 0.7 * min((time.time() - t1) / est, 0.95),
                              seg_done=0, seg_total=1, seg_queued=queued)
    finally:
        LAMBDA_SLOTS.finish(jid)
    t2 = time.time()
    learn_rate("lambda", px, float(res.get("secs") or 0))
    _download(res["get_url"], tmp, lambda f: set_stage(job, "transcoding", 0.85 + 0.15 * f))
    if need_audio_tx and not has_audio_cap and tmp.exists():
        fixed = tmp.with_name(tmp.stem + ".aac.mp4")
        ar = subprocess.run([FFMPEG, "-y", "-v", "error", "-i", str(tmp), "-map", "0:v:0", "-map", "0:a:0?",
                             "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(fixed)],
                            capture_output=True, timeout=600)
        if ar.returncode == 0 and fixed.is_file() and fixed.stat().st_size > 0:
            fixed.replace(tmp)
        else:
            _unlink_quiet(fixed)
    if len(segs) > 1:
        _segments_cleanup(secret, up["key"], len(segs))
    job["transcode"] = (f"lambda(up={t1 - t0:.1f},remote={t2 - t1:.1f},ffmpeg={res.get('secs')},"
                        f"down={time.time() - t2:.1f})" + ("·seg-fallback" if len(segs) > 1 else ""))
    return tmp.exists() and tmp.stat().st_size > 0


def _segments_cleanup(secret: bytes, key: str, n: int) -> None:
    """尽力删除 S3 上的源文件和分段（桶本身还有 1 天过期兜底）。"""
    try:
        _lambda_call(secret, {"action": "cleanup", "key": key, "n": n}, 30)
    except Exception:
        pass


YTDLP_PROGRESS = ("download:DLP %(progress.downloaded_bytes)s %(progress.total_bytes)s "
                  "%(progress.total_bytes_estimate)s %(progress.speed)s %(progress.eta)s")
_FORMATS_RE = re.compile(r"Downloading \d+ format\(s\): (\S+)")


def _num(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


class YtProgress:
    """把 yt-dlp 输出行翻译成 job 的阶段与字节进度。"""

    def __init__(self, job: dict, audio_only: bool):
        self.job = job
        self.audio_only = audio_only
        self.files = 0          # 已开始下载的文件数：第 1 个 = 视频，第 2 个 = 音频

    def _current(self) -> str:
        return "audio" if self.audio_only or self.files >= 2 else "video"

    def feed(self, line: str):
        job = self.job
        m = _FORMATS_RE.search(line)
        if m and not self.audio_only and "+" not in m.group(1):
            # 单文件格式（音视频合一）：没有单独的音频下载与合并
            job["stages"] = [s for s in job.get("stages") or [] if s not in ("audio", "merging")]
            return
        if line.startswith("[download] Destination:") or line.endswith("has already been downloaded"):
            self.files += 1
            set_stage(job, self._current(), 0.0)
        elif line.startswith("DLP "):
            parts = (line.split() + [None] * 6)[1:6]
            done, total, est, speed, eta = (_num(p) for p in parts)
            total = total or est
            set_stage(job, self._current(), done / total if done is not None and total else None,
                      bytes_done=int(done) if done is not None else None,
                      bytes_total=int(total) if total else None,
                      speed_bps=int(speed) if speed else None,
                      eta_s=int(eta) if eta is not None else None)
        elif line.startswith("[Merger]"):
            set_stage(job, "merging")
        elif line.startswith(("[ExtractAudio]", "[VideoConvertor]")):
            set_stage(job, "transcoding")


async def _ytdlp_download(args: list, progress: YtProgress, timeout: int = 600):
    if _can_use_ytdlp_forkserver(args):
        return await _ytdlp_download_forkserver(args[1:], progress, timeout=timeout)
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    log_tail = []

    async def _read():
        async for raw in proc.stdout:
            line = raw.decode(errors="replace").strip()
            log_tail.append(line)
            if len(log_tail) > 200:
                log_tail.pop(0)
            progress.feed(line)
        return await proc.wait()

    try:
        rc = await asyncio.wait_for(_read(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise JobError("download_timeout", "Download timed out")
    return rc, log_tail


async def yt_run_job(job: dict) -> Path:
    opt = job["opt"]
    platform = job.get("platform") or "youtube"
    cookies = IG_COOKIES if platform == "instagram" else YT_COOKIES
    audio_only = opt["kind"] == "audio"
    audio_m4a = audio_only and (opt.get("audio_format") == "m4a" or opt.get("id") == "am4a")
    yt_sub = job.get("yt_sub")
    job["stages"] = ((["prepare", "audio"] if audio_m4a else ["prepare", "audio", "transcoding"] if audio_only else ["prepare", "video", "audio", "merging"])
                     + (["translating"] if yt_sub and yt_sub.get("translate") else [])
                     + (["transcoding"] if yt_sub and not audio_only else [])
                     + (["publishing"] if job.get("vrc") else []))
    set_stage(job, "prepare")
    # 重复下载防护：同视频成品已存在时 yt-dlp 会直接跳过下载，导致「完成但未找到输出文件」误报 → 直接复用既有文件
    if platform == "instagram":
        vid_m = re.search(r"instagram\.com/(?:reel|reels|p|tv)/([A-Za-z0-9_-]+)", job.get("url") or "")
    else:
        vid_m = re.search(r"(?:v=|youtu\.be/|/shorts/|/embed/)([\w-]{11})", job.get("url") or "")

    # 文件名带上选项（[ID] [v1080]）：同一视频不同画质同时下载时，临时文件和成品都不会同名互相覆盖；
    # 复用旧文件也只复用同一画质的
    tag = re.sub(r"[^A-Za-z0-9_-]", "", str(opt.get("id") or "x"))[:16] or "x"

    def existing_for(vid: str):
        hits = [p for p in DL_DIR.iterdir()
                if f"[{vid}] [{tag}]" in p.name and p.suffix.lower() in VIDEO_EXTS and not p.name.startswith(".")]
        hits.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return hits[0] if hits else None

    is_admin = is_admin_user(job.get("owner") or "")
    async with _async_target_lock(_job_target_key(job)):
        if vid_m:
            hit = existing_for(vid_m.group(1))
            if hit:
                if job.get("yt_sub") and not audio_only:
                    await asyncio.to_thread(_check_guest_duration, hit, job)
                    job["transcode"] = "skip(yt-sub)"
                else:
                    await _run_blocking(maybe_transcode_h264, hit, job)
                return hit
        if audio_only:
            if audio_m4a:
                fmt = "ba[acodec^=mp4a][format_note*=original]/ba[acodec^=mp4a]/ba/b"
                extra = ["-x", "--audio-format", "m4a"]
            else:
                fmt = "ba[format_note*=original]/ba[language_preference>=0]/ba/b"
                extra = ["-x", "--audio-format", "mp3", "--audio-quality", "2", "--ppa", "ExtractAudio+ffmpeg:-compression_level 7"]
        else:
            height_op = "<=" if job.get("playlist_id") or opt.get("quality_ceiling") else "="
            ba_m4a_orig = "ba[acodec^=mp4a][format_note*=original]"
            ba_m4a = "ba[acodec^=mp4a]"
            ba_orig = "ba[format_note*=original]"
            h_sel = f"[height{height_op}{opt['height']}][format_id!$=-sr]"
            fmt = (f"bv{h_sel}[vcodec^=avc1]+{ba_m4a_orig}/"
                   f"bv{h_sel}[vcodec^=avc1]+{ba_m4a}/"
                   f"bv*{h_sel}[vcodec^=avc1]+{ba_m4a}/"
                   f"bv{h_sel}+{ba_orig}/"
                   f"bv{h_sel}+ba/"
                   f"bv*{h_sel}+ba/"
                   f"b[height<={opt['height']}][format_note*=original]/"
                   f"b[height<={opt['height']}]")
            fid = str(opt.get("format_id") or "")
            if re.fullmatch(r"[A-Za-z0-9_-]{1,40}", fid):
                # 解析时已按「原声 / 免转码 / AI 放大」选好的源格式：照它下，选项上的预估才准；失败退回按高度选
                if opt.get("has_audio"):
                    fmt = f"{fid}/{fmt}"
                else:
                    fmt = f"{fid}+{ba_m4a_orig}/{fid}+{ba_m4a}/{fid}+{ba_orig}/{fid}+ba/{fmt}"
            extra = ["--merge-output-format", "mp4"]
            if not job.get("vrc"):
                # 非 VRC 下载跳过合并阶段的 faststart 整文件重写（发 VRC 时 ensure_faststart 会补上）
                extra += ["--ppa", "Merger+ffmpeg:-movflags -faststart"]
            if platform == "youtube" and DL_YT_FRAGMENTS > 1:
                extra += ["-N", str(DL_YT_FRAGMENTS)]
        if platform == "instagram":
            raw_title = (job.get("title") or "").strip()
            if raw_title:
                base = clean_filename(raw_title).replace("%", "%%")
                out_tmpl = base + f" [%(id)s] [{tag}].%(ext)s"
            else:
                out_tmpl = f"%(title).80B [%(id)s] [{tag}].%(ext)s"
        else:
            out_tmpl = f"%(title).80B [%(id)s] [{tag}].%(ext)s"
        # 输出路径由 yt-dlp 写到本任务专属文件（并发任务不再靠目录前后对比猜文件）
        path_file = WORK_DIR / f"{job['id']}.path"
        yt_args = list(YT_EXTRACTOR_ARGS) if platform != "instagram" else []
        if platform == "youtube" and DL_YT_DASHY:
            yt_args += ["--extractor-args", "youtube:formats=dashy"]
        args = [YTDLP, *YTDLP_SAFE, *yt_args, "--newline", "--no-playlist", "--no-mtime",
                "--progress-template", YTDLP_PROGRESS,
                "--print-to-file", "after_move:filepath", str(path_file),
                "-o", str(DL_DIR / out_tmpl),
                "-f", fmt] + extra
        if not is_admin:
            args += ["--match-filter", f"!is_live & duration<=?{DL_GUEST_MAX_DURATION_S}"]

        canonical = ig_canonical_url(job["url"]) if platform == "instagram" else (youtube_video_url(job["url"]) or job["url"])
        info_json = fresh_info(job["url"]) or (fresh_info(canonical) if canonical != job["url"] else None)
        if info_json and not is_admin:
            try:
                cached_dur = json.loads(info_json.read_text(encoding="utf-8")).get("duration") or 0
                if cached_dur > DL_GUEST_MAX_DURATION_S:
                    mins = DL_GUEST_MAX_DURATION_S // 60
                    raise JobError("guest_duration_limit", f"Guest videos cannot exceed {mins} minutes", {"minutes": mins})
            except JobError:
                raise
            except Exception:
                pass
        job["info_cache"] = "hit" if info_json else "miss"

        def _check_match_filter(lines: list[str]) -> None:
            if not is_admin and any("does not pass filter" in ln for ln in lines):
                path_file.unlink(missing_ok=True)
                mins = DL_GUEST_MAX_DURATION_S // 60
                raise JobError("guest_live_or_duration",
                               f"Guests cannot download livestreams or videos longer than {mins} minutes",
                               {"minutes": mins})

        if info_json:
            # 缓存命中下载不传 --cookies，减少 cookies 读写与风控暴露；直链失效再带临时副本重试
            rc, log_tail = await _ytdlp_download(args + ["--load-info-json", str(info_json)], YtProgress(job, audio_only))
            _check_match_filter(log_tail)
            if rc != 0:
                job["info_cache"] = "retry"
                info_json.unlink(missing_ok=True)
                path_file.unlink(missing_ok=True)
                with cookies_temp_copy(cookies) as ck:
                    retry_args = args + (["--cookies", str(ck)] if ck else []) + [job["url"]]
                    rc, log_tail = await _ytdlp_download(retry_args, YtProgress(job, audio_only))
                _check_match_filter(log_tail)
        else:
            with cookies_temp_copy(cookies) as ck:
                run_args = args + (["--cookies", str(ck)] if ck else []) + [job["url"]]
                rc, log_tail = await _ytdlp_download(run_args, YtProgress(job, audio_only))
            _check_match_filter(log_tail)
        tail_text = "\n".join(log_tail)
        if rc != 0:
            path_file.unlink(missing_ok=True)
            if platform == "instagram":
                hint = ig_error_hint(tail_text)
                if hint:
                    mark_cookies_expired("instagram", tail_text[-200:])
                    raise JobError("ig_cookies_required", hint)
                raise JobError("ig_download_failed", "Instagram download failed — please try again later")
            if _detect_yt_cookies_expired(tail_text):
                mark_cookies_expired("youtube", tail_text[-200:])
            raise JobError("yt_download_failed", "Download failed (YouTube cookies may need an update)")
        if platform == "youtube" and "cookies are no longer valid" in tail_text.lower():
            mark_cookies_expired("youtube", tail_text[-200:])
        else:
            mark_cookies_ok(platform)
        f = None
        try:
            lines = [ln.strip() for ln in path_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            f = Path(lines[-1]) if lines else None
        except OSError:
            pass
        finally:
            path_file.unlink(missing_ok=True)
        if not f or not f.is_file() or f.parent.resolve() != DL_DIR.resolve():
            f = existing_for(vid_m.group(1)) if vid_m else None
        if not f:
            raise JobError("output_not_found", "Finished but output file was not found")
        try:
            if job.get("yt_sub") and not audio_only:
                # 字幕烧录本就要用 libx264 重编码：跳过下载后这次转码，直接从 VP9/AV1 一次编出
                await asyncio.to_thread(_check_guest_duration, f, job)
                job["transcode"] = "skip(yt-sub)"
            else:
                await asyncio.to_thread(maybe_transcode_h264, f, job)
        except Exception:
            if not _owners().get(f.name):
                _unlink_quiet(f)
            raise
        return f


def _upload_meta_path(upload_id: str) -> Path:
    return UPLOAD_DIR / upload_id / "meta.json"


def _load_upload_meta(upload_id: str) -> dict:
    if not UPLOAD_ID_RE.match(upload_id):
        raise HTTPException(404)
    p = _upload_meta_path(upload_id)
    if not p.is_file():
        raise AppError(404, "upload_not_found", "Upload session not found or expired")
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        raise AppError(404, "upload_not_found", "Upload session not found or expired")


def _save_upload_meta(upload_id: str, meta: dict) -> None:
    _atomic_write_json(_upload_meta_path(upload_id), meta, mode=0o600)


def _upload_plan(meta: dict, mode: str, quality: str = "1080p") -> dict:
    probe = meta.get("probe") or {}
    duration = float(probe.get("duration") or 0)
    width = int(probe.get("width") or 1920)
    height = int(probe.get("height") or 1080)
    fps = float(probe.get("fps") or 30.0)
    video_codec = (probe.get("video_codec") or "").lower()
    pix_fmt = (probe.get("pix_fmt") or "").lower()
    audio_codec = (probe.get("audio_codec") or "").lower()
    bitrate_bps = int(probe.get("bitrate_bps") or (int(meta.get("size") or 0) * 8 / duration if duration > 0 else 0))

    video_ok = video_codec == "h264" and (not pix_fmt or pix_fmt in ("yuv420p", "yuvj420p", "nv12"))
    audio_ok = audio_codec in ("", "aac", "mp3")
    cap = (quality == "1080p") and min(width, height) > MAX_TRANSCODE_SIDE
    scale = ("-2:%d" % MAX_TRANSCODE_SIDE if width >= height else "%d:-2" % MAX_TRANSCODE_SIDE) if cap else None
    high_bitrate = (quality == "1080p") and bitrate_bps > UPLOAD_MAX_DIRECT_BPS
    need_video_encode = (mode in ("embedded", "external")) or (not video_ok) or cap or high_bitrate
    ow, oh = capped_size(width, height, cap)
    px = ow * oh * duration * fps
    return {
        "duration": duration, "width": width, "height": height, "ow": ow, "oh": oh,
        "fps": fps, "px": px, "scale": scale,
        "video_codec": video_codec, "audio_codec": audio_codec,
        "video_ok": video_ok, "audio_ok": audio_ok,
        "need_video_encode": need_video_encode,
    }


def upload_run_job(job: dict) -> Path:
    """管理员本地上传任务：跳过重编码直出 / 容器重封装 / Lambda 并行转码与字幕烧录。"""
    upload_id = job.get("upload_id") or ""
    meta = _load_upload_meta(upload_id)
    d = UPLOAD_DIR / upload_id
    src = d / f"video{meta['ext']}"
    if not src.is_file():
        raise JobError("output_not_found", "Uploaded video file is missing")
    probe = meta.get("probe") or {}
    mode = job.get("upload_mode") or "none"
    quality = job.get("upload_quality") or "1080p"
    plan = _upload_plan(meta, mode, quality)
    duration, ow, oh = plan["duration"], plan["ow"], plan["oh"]
    fps, px, scale = plan["fps"], plan["px"], plan["scale"]
    audio_codec = plan["audio_codec"]
    audio_ok = plan["audio_ok"]
    need_video_encode = plan["need_video_encode"]
    out = d / "out.mp4"

    set_stage(job, "prepare", 0.5)
    if mode == "none":
        if not need_video_encode and audio_ok:
            if meta["ext"] == ".mp4":
                return src
            set_stage(job, "merging", 0.2)
            r = subprocess.run(
                [FFMPEG, "-y", "-v", "error", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?",
                 "-c", "copy", "-movflags", "+faststart", str(out)],
                capture_output=True, timeout=600,
            )
            if r.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
                detail = r.stderr.decode(errors="replace")[-200:]
                raise JobError("ffmpeg_merge_failed", f"ffmpeg merge failed: {detail}", {"detail": detail})
            return out

        set_stage(job, "transcoding", 0.0)
        prefix = ["nice", "-n", "10", FFMPEG] if os.name == "posix" else [FFMPEG]
        if not need_video_encode:
            rc, err = run_ffmpeg(
                [*prefix, "-y", "-v", "error", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?",
                 "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out)],
                duration, lambda f: set_stage(job, "transcoding", f), timeout=1800,
            )
            ok = rc == 0 and out.is_file() and out.stat().st_size > 0
            job["transcode"] = "audio-only" if ok else "audio-only-failed"
            if not ok:
                detail = (err or "")[-200:]
                raise JobError("ffmpeg_merge_failed", f"ffmpeg merge failed: {detail}", {"detail": detail})
            return out

        backend = transcode_backend()
        ok = False
        if backend == "lambda":
            try:
                ok = _transcode_lambda(src, out, duration, job, fps=fps, px=px, scale=scale, audio_codec=audio_codec)
            except Exception as e:
                job["transcode"] = f"lambda-failed({type(e).__name__})"
                _timing_log(f"TRANSCODE id={job.get('id')} upload lambda failed: {str(e)[:200]}")
            if not ok:
                _unlink_quiet(out)
        if not ok and (backend != "lambda" or TRANSCODE_MODE == "auto"):
            a_args = ["-c:a", "copy"] if audio_ok else ["-c:a", "aac", "-b:a", "192k"]
            with _transcode_lock:
                t0 = time.time()
                rc, err = run_ffmpeg(
                    [*prefix, "-y", "-v", "error", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?",
                     *(["-vf", f"scale={scale}"] if scale else []),
                     *X264_ARGS, *a_args, "-movflags", "+faststart", str(out)],
                    duration, lambda f: set_stage(job, "transcoding", f), timeout=1800,
                )
                secs = time.time() - t0
            ok = rc == 0 and out.is_file() and out.stat().st_size > 0
            if ok:
                learn_rate("local", px, secs)
            job["transcode"] = ("lambda→local" if backend == "lambda" else "local") if ok else "local-failed"
            if not ok:
                detail = (err or "")[-200:]
                raise JobError("ffmpeg_merge_failed", f"ffmpeg merge failed: {detail}", {"detail": detail})
        elif not ok:
            raise JobError("ffmpeg_merge_failed", "Lambda transcode failed", {"detail": "lambda"})
        return out

    ass_path = d / "burn.ass"
    if mode == "embedded":
        sub_idx = int(job.get("upload_sub_index") or 0)
        subs = probe.get("subtitles") or []
        track = next((s for s in subs if s.get("sub_index") == sub_idx), None)
        if not track or not track.get("text_based"):
            raise JobError("upload_bad_subtitle_track", "Selected subtitle track is unavailable")
        if track.get("codec") in ("ass", "ssa"):
            extract_subtitle_to_ass(src, sub_idx, ass_path, ffmpeg=FFMPEG)
        else:
            raw_srt = d / "raw.srt"
            extract_subtitle_to_srt(src, sub_idx, raw_srt, ffmpeg=FFMPEG)
            normalize_subtitle_to_ass(raw_srt, ass_path, play_res=(ow, oh), ffmpeg=FFMPEG)
    elif mode == "external":
        ext_rel = meta.get("external_sub") or ""
        ext_path = d / Path(ext_rel).name
        if not ext_rel or not ext_path.is_file():
            raise JobError("upload_missing_subtitle", "External subtitle file is missing")
        normalize_subtitle_to_ass(ext_path, ass_path, play_res=(ow, oh), ffmpeg=FFMPEG)
    else:
        raise JobError("upload_bad_mode", "Unsupported subtitle mode")

    set_stage(job, "transcoding", 0.0)
    backend = transcode_backend()
    ok = False
    if backend == "lambda":
        try:
            ok = _transcode_lambda(
                src, out, duration, job, fps=fps, px=px, scale=scale, ass_path=ass_path, audio_codec=audio_codec,
            )
        except Exception as e:
            job["transcode"] = f"lambda-failed({type(e).__name__})"
            _timing_log(f"TRANSCODE id={job.get('id')} upload-sub lambda failed: {str(e)[:200]}")
        if not ok:
            _unlink_quiet(out)
    if not ok and (backend != "lambda" or TRANSCODE_MODE == "auto"):
        with _transcode_lock:
            t0 = time.time()
            ok = burn_subtitles_local(
                src, out, ass_path, duration, run_ffmpeg, X264_ARGS,
                on_progress=lambda f: set_stage(job, "transcoding", f),
                ffmpeg=FFMPEG, nice=True, timeout=1800, audio_codec=audio_codec, scale=scale,
            )
            secs = time.time() - t0
        if ok:
            learn_rate("local", px, secs)
        job["transcode"] = ("lambda→local-sub" if backend == "lambda" else "local-sub") if ok else "local-sub-failed"
    if not ok:
        raise JobError("ffmpeg_merge_failed", "Subtitle burn-in failed", {"detail": "burn"})
    return out


async def download_yt_subtitle(url: str, lang: str, auto: bool, work_dir: Path) -> Path:
    """用 yt-dlp 下载指定 YouTube 字幕轨，优先保留原始 VTT 逐词时间戳（优先复用 info_json 缓存）。"""
    work_dir.mkdir(parents=True, exist_ok=True)
    sub_flag = "--write-auto-subs" if auto else "--write-subs"
    base_args = [
        YTDLP, *YTDLP_SAFE, *YT_EXTRACTOR_ARGS, "--no-playlist", "--skip-download",
        sub_flag, "--sub-langs", lang, "--sub-format", "vtt/srt/best",
        "-o", str(work_dir / "sub.%(ext)s"),
    ]

    def _pick_sub_file() -> Path | None:
        for pat in ("*.vtt", "*.srt"):
            hits = [p for p in sorted(work_dir.glob(pat)) if p.is_file() and p.stat().st_size > 0]
            if hits:
                return hits[0]
        return None

    canonical = youtube_video_url(url) or url
    info_json = fresh_info(url) or (fresh_info(canonical) if canonical != url else None)
    if info_json:
        rc, _ = await yt_run_subprocess(base_args + ["--load-info-json", str(info_json)], timeout=120)
        hit = _pick_sub_file()
        if rc == 0 and hit:
            return hit
    with cookies_temp_copy(YT_COOKIES) as ck:
        sub_args = base_args + (["--cookies", str(ck)] if ck else []) + [url]
        rc, out = await yt_run_subprocess(sub_args, timeout=120)
    if rc != 0 and _detect_yt_cookies_expired(out):
        mark_cookies_expired("youtube", out.strip()[-200:])
    hit = _pick_sub_file()
    if hit:
        return hit
    others = [p for p in sorted(work_dir.iterdir()) if p.is_file() and p.stat().st_size > 0]
    if others:
        srt_fallback = work_dir / "sub.srt"
        r = await asyncio.to_thread(
            subprocess.run,
            [FFMPEG, "-y", "-v", "error", "-i", str(others[0]), str(srt_fallback)],
            capture_output=True, timeout=60,
        )
        if r.returncode == 0 and srt_fallback.is_file() and srt_fallback.stat().st_size > 0:
            return srt_fallback
    detail = (out or "").strip()[-160:]
    raise JobError("yt_sub_failed", f"Failed to download YouTube subtitle ({lang}): {detail}", {"detail": lang})


def _burn_yt_locked(src: Path, out: Path, ass_path: Path, duration: float, audio_codec: str, job: dict) -> bool:
    with _transcode_lock:
        return burn_subtitles_local(
            src, out, ass_path, duration, run_ffmpeg, X264_ARGS,
            on_progress=lambda f: set_stage(job, "transcoding", f),
            ffmpeg=FFMPEG, nice=True, timeout=1800, audio_codec=audio_codec,
        )


async def prepare_yt_sub_cues(job: dict, cancel: threading.Event) -> list[dict]:
    """与视频下载并行：抓取 YouTube 字幕、按逐词时间轴/排版方向切句并可选 DeepSeek 翻译。"""
    sub_cfg = job["yt_sub"]
    sub_dir = WORK_DIR / f"ytsub-{job['id']}"
    sub_dir.mkdir(parents=True, exist_ok=True)
    sub_path = await download_yt_subtitle(job["url"], sub_cfg["lang"], bool(sub_cfg.get("auto")), sub_dir)
    info_data = _load_fresh_info_json(youtube_video_url(job["url"]) or job["url"], job["url"]) or {}
    opt = job.get("opt") or {}
    opt_w = int(opt.get("width") or info_data.get("width") or 0)
    opt_h = int(opt.get("height") or info_data.get("height") or 0)
    is_portrait = (opt_w > 0 and opt_h > 0 and opt_w < opt_h) or ("/shorts/" in (job.get("url") or ""))
    line_width = 12 if is_portrait else 18

    cues = parse_subtitle_cues(
        decode_subtitle_bytes(sub_path.read_bytes()),
        auto=bool(sub_cfg.get("auto")),
        portrait=is_portrait,
    )
    if not cues:
        raise JobError("yt_sub_failed", "Downloaded subtitle track has no dialogue", {"detail": sub_cfg["lang"]})

    if sub_cfg.get("translate"):
        api_key = get_deepseek_api_key()
        if not api_key:
            raise JobError("deepseek_not_configured", "DeepSeek API key is not configured")
        video_title = str(info_data.get("title") or job.get("title") or "")
        video_desc = str(info_data.get("description") or "")
        job["sub_progress"] = 0.0
        try:
            cues = await asyncio.to_thread(
                translate_subtitles,
                cues,
                api_key,
                title=video_title,
                description=video_desc,
                model=DEEPSEEK_MODEL,
                allow_merge=False,
                line_width=line_width,
                on_progress=lambda f: job.__setitem__("sub_progress", f),
                cancel=cancel,
            )
        except Exception as e:
            detail = str(e)[:160]
            raise JobError("deepseek_failed", f"DeepSeek translation failed: {detail}", {"detail": detail})
    return cues


async def burn_yt_vrc_subtitles(src: Path, job: dict, cues: list[dict]) -> Path:
    """YouTube VRC 临时硬字幕烧录（不覆盖 DL_DIR 原文件）。"""
    sub_cfg = job["yt_sub"]
    sub_dir = WORK_DIR / f"ytsub-{job['id']}"
    sub_dir.mkdir(parents=True, exist_ok=True)
    try:
        vinfo = await asyncio.to_thread(probe_video_and_subs, src, ffprobe=FFPROBE, ffmpeg=FFMPEG)
    except Exception:
        vinfo = probe_video(src)
    w = int(vinfo.get("width") or 1920)
    h = int(vinfo.get("height") or 1080)
    dur = float(vinfo.get("duration") or 0)
    fps = float(vinfo.get("fps") or 30.0)
    px = w * h * dur * fps
    audio_codec = str(vinfo.get("audio_codec") or "aac")
    ass_path = sub_dir / "burn.ass"
    await asyncio.to_thread(build_ass_from_cues, cues, ass_path, style=sub_cfg.get("style") or "zh", play_res=(w, h))

    out_mp4 = sub_dir / "burned.mp4"
    set_stage(job, "transcoding", 0.0)
    backend = transcode_backend()
    ok = False
    if backend == "lambda":
        try:
            ok = await asyncio.to_thread(
                _transcode_lambda, src, out_mp4, dur, job,
                fps=fps, px=px, ass_path=ass_path, audio_codec=audio_codec,
            )
        except Exception as e:
            job["transcode"] = f"lambda-failed({type(e).__name__})"
            _timing_log(f"TRANSCODE id={job.get('id')} yt-sub lambda failed: {str(e)[:200]}")
        if not ok:
            _unlink_quiet(out_mp4)
    if not ok and (backend != "lambda" or TRANSCODE_MODE == "auto"):
        ok = await asyncio.to_thread(_burn_yt_locked, src, out_mp4, ass_path, dur, audio_codec, job)
        job["transcode"] = ("lambda→local-yt-sub" if backend == "lambda" else "local-yt-sub") if ok else "local-yt-sub-failed"
    if not ok:
        raise JobError("ffmpeg_merge_failed", "Subtitle burn-in failed", {"detail": "burn"})
    return out_mp4


# --------------------------------------------------------------------------- worker
_RETRYABLE_JOB_CODES = {"download_timeout", "ffmpeg_merge_failed"}


def _is_retryable_job_error(exc: Exception) -> bool:
    """只重试临时性错误（B站全 CDN 失败、网络超时、ffmpeg 合并失败）；登录/风控/限流/配额绝不重试。"""
    if isinstance(exc, BiliCDNError):
        return True
    if isinstance(exc, JobError):
        return exc.code in _RETRYABLE_JOB_CODES
    return isinstance(exc, (requests.exceptions.Timeout, requests.exceptions.ConnectionError, TimeoutError, ConnectionError))


async def worker():
    while True:
        job_id = await queue.get()
        job = jobs.get(job_id)
        if not job:
            queue.task_done()
            continue
        job["started"] = time.time()
        _write_active_jobs_count(+1)
        is_upload = job.get("platform") == "upload"
        # 封面在后台抓，不拖慢下载（本地上传跳过 URL 抓封面）
        thumb_task = None if is_upload else asyncio.create_task(
            asyncio.to_thread(job_thumb, job, _cover_urls.get(job.get("url") or ""))
        )
        out = None
        cancel_ev = None
        sub_task = None
        try:
            for attempt in range(2):
                cancel_ev = None
                sub_task = None
                try:
                    if is_upload:
                        out = await _run_blocking(upload_run_job, job)
                        owner = job.get("owner") or "kelvin"
                        set_stage(job, "publishing")
                        ttl_s = int(job.get("vrc_ttl_s") or VRC_UPLOAD_TTL_S)
                        token = await _run_blocking(
                            publish_vrc_file, out, job.get("title") or "", "", owner,
                            ttl_s=ttl_s, source="upload", move=True,
                        )
                        job["vrc_url"] = f"/vrc/{token}.mp4"
                        finish_job(job, VRC_DIR / f"{token}.mp4", set_filename=False)
                    else:
                        if job["platform"] == "bilibili":
                            out = await _run_blocking(bili_run_job, job)
                        else:
                            if job.get("vrc") and job.get("yt_sub"):
                                cancel_ev = threading.Event()
                                sub_task = asyncio.create_task(prepare_yt_sub_cues(job, cancel_ev))
                            out = await yt_run_job(job)
                        owner = job.get("owner") or "kelvin"
                        # 先记归属再标完成：前端一看到 done 就会自动保存，归属没写好会 403
                        await asyncio.to_thread(_record_owner, out.name, owner)
                        if job.get("vrc"):
                            if job.get("yt_sub"):
                                assert sub_task is not None
                                while not sub_task.done():
                                    if "translating" in (job.get("stages") or []):
                                        set_stage(job, "translating", job.get("sub_progress"))
                                    await asyncio.sleep(0.5)
                                cues = await sub_task
                                burned = await burn_yt_vrc_subtitles(out, job, cues)
                                set_stage(job, "publishing")
                                token = await _run_blocking(
                                    publish_vrc_file, burned, job.get("title") or "", job.get("url") or "", owner,
                                    ttl_s=VRC_DEFAULT_TTL_S, source="youtube-sub", move=True,
                                )
                            else:
                                set_stage(job, "publishing")
                                token = await _run_blocking(
                                    publish_vrc_file, out, job.get("title") or "", job.get("url") or "", owner)
                            job["vrc_url"] = f"/vrc/{token}.mp4"
                        finish_job(job, out)
                    break
                except Exception as e:
                    if cancel_ev is not None:
                        cancel_ev.set()
                    if sub_task is not None:
                        if not sub_task.done():
                            sub_task.cancel()
                        await asyncio.gather(sub_task, return_exceptions=True)
                    if attempt == 0 and not is_upload and _is_retryable_job_error(e):
                        job["retries"] = int(job.get("retries") or 0) + 1
                        _timing_log(f"JOB_RETRY id={job.get('id')} platform={job.get('platform')} reason={type(e).__name__}:{getattr(e, 'code', '')}")
                        await asyncio.sleep(2.0)
                        continue
                    raise
                except BaseException:
                    if cancel_ev is not None:
                        cancel_ev.set()
                    if sub_task is not None:
                        if not sub_task.done():
                            sub_task.cancel()
                        await asyncio.gather(sub_task, return_exceptions=True)
                    raise
        except JobError as e:
            fail_job(job, str(e), code=e.code, params=e.params)
        except Exception as e:
            fail_job(job, str(e))
        finally:
            _write_active_jobs_count(-1)
            # 仅成功才删上传目录；失败保留，供前端重试发布（过期由 prune_stale_uploads 清理）
            if is_upload and job.get("upload_id") and job.get("status") == "done":
                await asyncio.to_thread(shutil.rmtree, UPLOAD_DIR / str(job["upload_id"]), True)
            if job.get("yt_sub"):
                await asyncio.to_thread(shutil.rmtree, WORK_DIR / f"ytsub-{job['id']}", True)
            log_job_timing(job)
            try:
                if thumb_task is not None:
                    await thumb_task
                    if out is not None and job["status"] == "done":
                        await asyncio.to_thread(file_thumb, job["id"], out.name)
                await asyncio.to_thread(prune_thumbs)
            except Exception:
                pass
            queue.task_done()


# --------------------------------------------------------------------------- vrc
VRC_TOKEN_RE = re.compile(r"^[0-9a-f]{16}\.mp4$")


def _moov_offset(path: Path, window: int = 2_000_000) -> int:
    """moov 原子在文件前 window 字节内的偏移；-1 = 不在（非 faststart）。"""
    try:
        with open(path, "rb") as f:
            return f.read(window).find(b"moov")
    except Exception:
        return -1


def ensure_faststart(path: Path) -> None:
    """moov 不在文件头部时原样重封装（-c copy + faststart）；失败保留原文件。"""
    if _moov_offset(path) >= 0:
        return
    tmp = path.with_name(path.stem + ".fs.mp4")
    try:
        r = subprocess.run([FFMPEG, "-y", "-v", "error", "-i", str(path),
                            "-c", "copy", "-movflags", "+faststart", str(tmp)],
                           capture_output=True, timeout=600)
        if r.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
            path.unlink()
            tmp.rename(path)
        elif tmp.exists():
            tmp.unlink()
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass


def publish_vrc_file(
    src: Path,
    title: str,
    source_url: str,
    owner: str = "kelvin",
    ttl_s: int = VRC_DEFAULT_TTL_S,
    source: str = "download",
    move: bool = False,
) -> str:
    """成品 → 公共 VRChat 直链（硬链接/移动 + 元数据 sidecar），返回 token。"""
    ensure_faststart(src)
    token = secrets.token_hex(8)
    dest = VRC_DIR / f"{token}.mp4"
    if move:
        try:
            shutil.move(str(src), str(dest))
        except OSError:
            shutil.copy2(src, dest)
            _unlink_quiet(src)
    else:
        try:
            os.link(src, dest)
        except OSError:
            shutil.copy2(src, dest)
    now = int(time.time())
    ttl_s = max(60, int(ttl_s))
    meta = {
        "token": token,
        "title": (title or "")[:120],
        "url": source_url or "",
        "size": dest.stat().st_size,
        "created": now,
        "ttl_s": ttl_s,
        "expires_at": now + ttl_s,
        "source": source,
        "owner": owner,
        "file": None if move else src.name,       # 来源文件名：同一文件再次请求时复用这个 token
    }
    (VRC_DIR / f"{token}.json").write_text(json.dumps(meta, ensure_ascii=False))
    return token


def find_vrc_token(filename: str, owner: str):
    """该用户已为这个下载文件生成过、且直链仍在的 token；没有则 None。"""
    for j in VRC_DIR.glob("*.json"):
        try:
            meta = json.loads(j.read_text())
        except Exception:
            continue
        token = meta.get("token", "")
        if (meta.get("file") == filename and meta.get("owner") == owner
                and (VRC_DIR / f"{token}.mp4").is_file()):
            return token
    return None


def list_vrc_links(owner: str | None = None) -> list:
    """列出 VRC 直链。owner 不为 None 时只返回该用户的（过滤先于截断，避免被他人链接挤出）。"""
    now = int(time.time())
    out = []
    for j in sorted(VRC_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            meta = json.loads(j.read_text())
        except Exception:
            continue
        if owner is not None and meta.get("owner") != owner:
            continue
        mp4 = VRC_DIR / f"{meta.get('token', '')}.mp4"
        if not mp4.is_file():
            continue
        created = int(meta.get("created") or mp4.stat().st_mtime)
        ttl_s = int(meta.get("ttl_s") or VRC_DEFAULT_TTL_S)
        expires_at = int(meta.get("expires_at") or (created + ttl_s))
        if expires_at <= now:
            continue
        meta["ttl_s"] = ttl_s
        meta["expires_at"] = expires_at
        meta["source"] = meta.get("source") or "download"
        meta["size_h"] = human_size(mp4.stat().st_size)
        meta["mtime"] = int(mp4.stat().st_mtime)
        meta["thumb"] = thumb_url(meta["file"]) if meta.get("file") else None
        out.append(meta)
    return out[:60]


def prune_expired_vrc(now: float | None = None) -> int:
    """清理已过期的 VRC 直链（普通 24 小时，管理员上传 72 小时）。"""
    now_ts = time.time() if now is None else float(now)
    removed = 0
    for j in list(VRC_DIR.glob("*.json")):
        try:
            meta = json.loads(j.read_text(encoding="utf-8"))
        except Exception:
            continue
        token = meta.get("token") or j.stem
        mp4 = VRC_DIR / f"{token}.mp4"
        created = float(meta.get("created") or (mp4.stat().st_mtime if mp4.is_file() else j.stat().st_mtime))
        ttl_s = float(meta.get("ttl_s") or VRC_DEFAULT_TTL_S)
        expires_at = float(meta.get("expires_at") or (created + ttl_s))
        if now_ts >= expires_at:
            _unlink_quiet(mp4)
            _unlink_quiet(j)
            removed += 1
    for mp4 in list(VRC_DIR.glob("*.mp4")):
        j = VRC_DIR / f"{mp4.stem}.json"
        if not j.exists():
            try:
                if now_ts - mp4.stat().st_mtime >= VRC_DEFAULT_TTL_S:
                    _unlink_quiet(mp4)
                    removed += 1
            except OSError:
                pass
    return removed


def prune_stale_uploads(now: float | None = None) -> int:
    """清理超过 6 小时仍未发布的分片上传暂存目录（跳过仍在队列/转码中的）。"""
    now_ts = time.time() if now is None else float(now)
    removed = 0
    active_ids = {
        j.get("upload_id") for j in jobs.values()
        if j.get("platform") == "upload" and j.get("status") in ("queued", "downloading", "merging")
    }
    for d in list(UPLOAD_DIR.iterdir()):
        if not d.is_dir() or d.name in active_ids:
            continue
        try:
            meta_p = d / "meta.json"
            mtime = meta_p.stat().st_mtime if meta_p.is_file() else d.stat().st_mtime
            if now_ts - mtime >= UPLOAD_STALE_S:
                shutil.rmtree(d, ignore_errors=True)
                removed += 1
        except OSError:
            pass
    return removed


# ------------------------------------------------------------ ownership
OWNERS_FILE = BASE / ".owners.json"
_owners_lock = threading.Lock()     # 多个 worker 线程会同时写


def _owners() -> dict[str, list[str]]:
    try:
        raw = json.loads(OWNERS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, list[str]] = {}
    for k, v in raw.items():
        if isinstance(v, str) and v:
            out[k] = [v]
        elif isinstance(v, list):
            cleaned = [x for x in dict.fromkeys(v) if isinstance(x, str) and x]
            if cleaned:
                out[k] = cleaned
    return out


def _owner_has(owners: dict, name: str, username: str) -> bool:
    val = owners.get(name)
    if isinstance(val, str):
        return val == username
    if isinstance(val, list):
        return username in val
    return False


def _record_owner(filename: str, owner: str):
    if not owner:
        return
    with _owners_lock:
        data = _owners()
        lst = data.get(filename) or []
        if owner not in lst:
            lst.append(owner)
        data[filename] = lst
        data = {n: o for n, o in data.items() if (DL_DIR / n).exists()}
        _atomic_write_json(OWNERS_FILE, data, mode=0o600)


# ------------------------------------------------------------------- 封面缩略图
# CDN 封面地址会过期（IG 带签名）→ 任务开始时缩成小图存本地；j-<任务 id>.jpg 给任务卡片，
# 完成后复制成 f-<文件名哈希>.jpg 给文件列表 / VRC 链接。抓不到就不显示，不影响下载。
THUMB_DIR = DL_DIR / ".thumbs"
THUMB_WIDTH = 320
THUMB_MAX_BYTES = 5_000_000
THUMB_TTL = 86400              # 与文件 24 小时清理一致（不依赖服务器 cron）
COVER_HOSTS = ("ytimg.com", "ggpht.com", "hdslb.com", "cdninstagram.com", "fbcdn.net")
JOB_ID_RE = re.compile(r"^[0-9a-f]{8}$")
_cover_urls: dict = {}         # 解析时服务端自己拿到的封面（url → cover）；不信前端传的地址（防 SSRF）


def remember_cover(url: str, cover) -> None:
    if not url or not cover:
        return
    _cover_urls.pop(url, None)
    _cover_urls[url] = str(cover)
    while len(_cover_urls) > 200:
        _cover_urls.pop(next(iter(_cover_urls)))


def thumb_path(key: str) -> Path:
    """key = 任务 id 或下载文件名（文件名可能很长 / 含中文 → 用哈希做文件名）。"""
    if JOB_ID_RE.match(key):
        return THUMB_DIR / f"j-{key}.jpg"
    return THUMB_DIR / f"f-{hashlib.sha1(key.encode()).hexdigest()[:16]}.jpg"


def thumb_url(key: str):
    return f"/api/thumb/{quote(key)}" if thumb_path(key).is_file() else None


def make_thumb(cover: str, dest: Path) -> bool:
    """封面 → THUMB_WIDTH 宽 JPEG（流式下载、限大小，ffmpeg 缩放）；任何失败返回 False。"""
    cover = re.sub(r"^http://", "https://", cover or "")
    if not cover.startswith("https://") or not _host_in(cover, COVER_HOSTS):
        return False
    raw = dest.with_name(dest.name + ".src")
    tmp = dest.with_name(dest.stem + ".tmp.jpg")
    try:
        THUMB_DIR.mkdir(parents=True, exist_ok=True)
        with requests.get(cover, headers={"User-Agent": UA_CHROME}, timeout=10,
                          stream=True, allow_redirects=False) as r:
            r.raise_for_status()
            n = 0
            with open(raw, "wb") as f:
                for chunk in r.iter_content(65536):
                    n += len(chunk)
                    if n > THUMB_MAX_BYTES:
                        return False
                    f.write(chunk)
        p = subprocess.run([FFMPEG, "-y", "-v", "error", "-i", str(raw), "-frames:v", "1",
                            "-vf", f"scale='min({THUMB_WIDTH},iw)':-2", "-q:v", "5", str(tmp)],
                           capture_output=True, timeout=30)
        if p.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0:
            tmp.replace(dest)
            return True
        return False
    except Exception:
        return False
    finally:
        _unlink_quiet(raw)
        _unlink_quiet(tmp)


def job_thumb(job: dict, cover) -> None:
    """worker 后台线程：抓任务封面，成功后只改预建的 thumb 键。"""
    if cover and make_thumb(cover, thumb_path(job["id"])):
        job["thumb"] = thumb_url(job["id"])


def file_thumb(job_id: str, filename: str) -> None:
    """任务完成：任务缩略图复制一份给文件名用。"""
    src = thumb_path(job_id)
    if src.is_file():
        try:
            shutil.copyfile(src, thumb_path(filename))
        except OSError:
            pass


def _vrc_uses(filename: str) -> bool:
    for j in VRC_DIR.glob("*.json"):
        try:
            meta = json.loads(j.read_text())
        except Exception:
            continue
        if meta.get("file") == filename and (VRC_DIR / f"{meta.get('token', '')}.mp4").is_file():
            return True
    return False


def drop_file_thumb(filename: str) -> None:
    """删除下载文件时一起删缩略图（VRC 链接还在用就留着，等 24 小时清理）。"""
    if not _vrc_uses(filename):
        _unlink_quiet(thumb_path(filename))


def prune_thumbs(now: float | None = None) -> None:
    now = now or time.time()
    for p in THUMB_DIR.glob("*"):
        try:
            if now - p.stat().st_mtime > THUMB_TTL:
                p.unlink()
        except OSError:
            continue


class SlidingWindowLimiter:
    """线程安全的内存滑动窗口限流器（多维度原子校验：全部通过才计入）。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}

    def clear(self) -> None:
        with self._lock:
            self._hits.clear()

    def check_and_add(self, checks: list[tuple[str, int, int]]) -> bool:
        now = time.time()
        with self._lock:
            if len(self._hits) > 4096:
                self._hits = {k: dq for k, dq in self._hits.items() if dq and now - dq[-1] < 86400}
            for key, limit, win in checks:
                dq = self._hits.get(key)
                if dq:
                    cutoff = now - win
                    while dq and dq[0] <= cutoff:
                        dq.popleft()
                    if not dq:
                        del self._hits[key]
                    elif len(dq) >= limit:
                        return False
            for key, _limit, _win in checks:
                self._hits.setdefault(key, deque()).append(now)
            return True


class CookiesBreaker:
    """访客对 YouTube / Instagram 的非缓存外网请求熔断器，保护服务端 cookies。"""

    WINDOW_S = 3600
    COOLDOWN_S = 1800

    def __init__(self):
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}
        self._tripped_until: dict[str, float] = {}

    def clear(self) -> None:
        with self._lock:
            self._hits.clear()
            self._tripped_until.clear()

    def _threshold(self, platform: str) -> int:
        return DL_BREAKER_IG_HOURLY if platform == "instagram" else DL_BREAKER_YT_HOURLY

    def is_tripped(self, platform: str, now: float | None = None) -> bool:
        if platform not in ("youtube", "instagram"):
            return False
        now = time.time() if now is None else now
        with self._lock:
            until = self._tripped_until.get(platform, 0.0)
            if until > now:
                return True
            if until:
                self._tripped_until.pop(platform, None)
            return False

    def record(self, platform: str, now: float | None = None) -> bool:
        if platform not in ("youtube", "instagram"):
            return False
        now = time.time() if now is None else now
        with self._lock:
            dq = self._hits.setdefault(platform, deque())
            cutoff = now - self.WINDOW_S
            while dq and dq[0] <= cutoff:
                dq.popleft()
            dq.append(now)
            if len(dq) >= self._threshold(platform):
                self._tripped_until[platform] = now + self.COOLDOWN_S
                dq.clear()
                _auth_log(f"COOKIES-BREAKER platform={platform}")
                return True
            return False


_rate_limiter = SlidingWindowLimiter()
_cookies_breaker = CookiesBreaker()
_bili_parse_cache: dict[str, tuple[float, dict, dict]] = {}


def _has_fresh_parse_cache(url: str, platform: str) -> bool:
    if platform == "youtube":
        return _load_fresh_info_json(youtube_video_url(url), url) is not None
    if platform == "instagram":
        return _load_fresh_info_json(ig_canonical_url(url), url) is not None
    if platform == "bilibili":
        bvid = extract_bvid(url)
        entry = _bili_parse_cache.get(bvid) if bvid else None
        return bool(entry and time.time() - entry[0] < BILI_INFO_TTL)
    return False


def prune_jobs(now: float | None = None) -> None:
    now = time.time() if now is None else now
    for jid, j in list(jobs.items()):
        if j.get("status") in ("done", "error"):
            fin = j.get("finished")
            if fin and now - fin > JOB_RETENTION_S:
                jobs.pop(jid, None)
    finished = sorted(
        ((jid, j) for jid, j in jobs.items() if j.get("status") in ("done", "error")),
        key=lambda kv: kv[1].get("finished") or kv[1].get("created") or 0,
        reverse=True,
    )
    for jid, _ in finished[MAX_FINISHED_JOBS:]:
        jobs.pop(jid, None)


# --------------------------------------------------------------------------- api
@app.post("/api/parse")
async def api_parse(payload: dict, request: Request):
    url = sanitize_url(payload.get("url"))
    platform = "bilibili" if is_bili(url) else ("instagram" if is_instagram(url) else "youtube")
    is_admin = request.state.user.get("role") == "admin"
    if payload.get("playlist") is True and not is_admin:
        raise AppError(403, "playlist_admin_only", "Playlists are restricted to administrators")
    if not is_admin:
        ip = _client_ip(request)
        gid = request.state.username
        if not _rate_limiter.check_and_add([
            (f"parse:ip:m:{ip}", 6, 60),
            (f"parse:ip:h:{ip}", 25, 3600),
            (f"parse:g:m:{gid}", 6, 60),
            (f"parse:g:h:{gid}", 25, 3600),
        ]):
            raise AppError(429, "parse_rate_limit", "Too many parse requests — please try again later")
    is_guest_ext = (not is_admin) and platform in ("youtube", "instagram") and payload.get("playlist") is not True
    pre_cached = _has_fresh_parse_cache(url, platform) if is_guest_ext else False
    if is_guest_ext and not pre_cached and _cookies_breaker.is_tripped(platform):
        raise AppError(503, "platform_busy", "This platform is currently busy — please try again later")
    t0 = time.time()
    result = "error"
    err_code = "-"
    try:
        playlist = await yt_playlist(url) if payload.get("playlist") is True else None
        try:
            out = await _parse(playlist["entries"][0]["url"] if playlist else url)
        except Exception:
            if is_guest_ext and not pre_cached:
                _cookies_breaker.record(platform)
            raise
        if is_guest_ext and not out.get("cached"):
            _cookies_breaker.record(platform)
        if not is_admin and (out.get("duration") or 0) > DL_GUEST_MAX_DURATION_S:
            mins = DL_GUEST_MAX_DURATION_S // 60
            raise AppError(422, "guest_duration_limit", f"Guest videos cannot exceed {mins} minutes", {"minutes": mins})
        out["options"] = apply_user_caps(out.get("options") or [], is_admin)
        if is_admin and out.get("source") == "youtube" and not playlist:
            out["deepseek_configured"] = bool(get_deepseek_api_key())
        else:
            out.pop("subtitles", None)
            out.pop("deepseek_configured", None)
        if playlist:
            # 单个视频的大小和转码预估不能代表整个列表。
            out["options"] = [{k: v for k, v in opt.items()
                               if k not in ("size", "sub", "transcode", "est_s", "upscaled")}
                              for opt in out["options"]]
            now = time.time()
            for token, snapshot in list(_playlists.items()):
                if now - snapshot["created"] >= INFO_TTL:
                    _playlists.pop(token, None)
            if len(_playlists) >= 128:
                _playlists.pop(next(iter(_playlists)))
            token = secrets.token_hex(16)
            _playlists[token] = {**playlist, "created": now, "owner": request.state.username, "options": out["options"]}
            out["playlist"] = {"token": token, "count": len(playlist["entries"]), "skipped": playlist["skipped"],
                               "title": playlist["title"], "is_mix": playlist.get("is_mix", False)}
        for u in {url, out.get("url") or url}:
            remember_cover(u, out.get("cover"))
        result = "ok"
        return out
    except AppError as e:
        err_code = e.code
        raise
    except HTTPException as e:
        err_code = f"http_{e.status_code}"
        raise
    except Exception as e:
        err_code = type(e).__name__
        raise
    finally:
        _timing_log(f"PARSE user={request.state.username} platform={platform} "
                    f"secs={time.time() - t0:.1f} result={result} err={err_code}")


async def _parse(url: str) -> dict:
    if is_bili(url):
        bvid = extract_bvid(url)
        if not bvid:
            raise AppError(422, "bili_no_bvid", "Bilibili BV ID not found")
        now = time.time()
        cached_entry = _bili_parse_cache.get(bvid)
        if cached_entry and now - cached_entry[0] < BILI_INFO_TTL:
            _, meta, data = cached_entry
            return {
                "title": meta["title"], "cover": meta["cover"], "duration": meta["duration"],
                "owner": meta["owner"], "source": "bilibili", "url": url, "bvid": bvid,
                "options": bili_build_options(meta, data), "cached": True,
            }
        try:
            async with _parse_sem:
                meta = await asyncio.to_thread(bili_fetch_meta, bvid)
                data = await asyncio.to_thread(bili_fetch_playurl, bvid, meta["cid"])
        except HTTPException:
            raise
        except JobError as e:
            raise AppError(422, e.code, str(e), e.params)
        except Exception as e:
            detail = str(e)[:200]
            raise AppError(422, "bili_parse_failed", f"Bilibili parse failed: {detail}", {"detail": detail})
        for k, (ts, _, _) in list(_bili_parse_cache.items()):
            if now - ts >= BILI_INFO_TTL:
                _bili_parse_cache.pop(k, None)
        if len(_bili_parse_cache) >= 128:
            _bili_parse_cache.pop(next(iter(_bili_parse_cache)))
        _bili_parse_cache[bvid] = (now, meta, data)
        return {
            "title": meta["title"], "cover": meta["cover"], "duration": meta["duration"],
            "owner": meta["owner"], "source": "bilibili", "url": url, "bvid": bvid,
            "options": bili_build_options(meta, data),
        }
    if is_youtube(url):
        return await yt_parse(url)
    if is_instagram(url):
        return await ig_parse(url)
    raise AppError(422, "unsupported_url", "Only Bilibili, YouTube, and Instagram links are supported")


def _enqueue_job(url: str, payload: dict, username: str, vrc: bool = False, playlist_id: str | None = None,
                 playlist_title: str = "", yt_sub: dict | None = None) -> str:
    prune_jobs()
    if shutil.disk_usage(DL_DIR).free < MIN_FREE_BYTES:
        raise AppError(507, "disk_full", "Server disk space is low — please try again later")
    opt = payload.get("option") or {}
    if not opt.get("id"):
        raise AppError(422, "missing_option", "Missing format option")
    if not is_admin_user(username):
        dur = payload.get("duration")
        if isinstance(dur, (int, float)) and dur > DL_GUEST_MAX_DURATION_S:
            mins = DL_GUEST_MAX_DURATION_S // 60
            raise AppError(422, "guest_duration_limit", f"Guest videos cannot exceed {mins} minutes", {"minutes": mins})
    active_groups = {j.get("playlist_id") or j["id"] for j in jobs.values()
                     if j["status"] in ("queued", "downloading", "merging") and j.get("owner") == username}
    if len(active_groups) >= MAX_QUEUE and playlist_id not in active_groups:
        raise AppError(429, "queue_full", f"Your queue is full (max {MAX_QUEUE} tasks) — try again later",
                       {"max": MAX_QUEUE})
    jid = secrets.token_hex(4)
    job = {
        "id": jid, "url": url, "platform": "bilibili" if is_bili(url) else ("instagram" if is_instagram(url) else "youtube"),
        "bvid": extract_bvid(url) if is_bili(url) else None,
        "title": (payload.get("title") or "")[:120], "opt": opt,
        "status": "queued", "progress": 0.0, "stage": "queued", "stages": [], "stage_progress": None,
        "bytes_done": None, "bytes_total": None, "speed_bps": None, "eta_s": None,
        "filename": None, "size": None, "size_h": None, "error": None, "error_code": None, "error_params": None,
        "created": time.time(),
        "started": None, "stage_started": None, "finished": None, "timings": {}, "info_cache": None,
        "transcode": None, "seg_done": None, "seg_total": None, "seg_queued": None, "est_s": opt.get("est_s") if isinstance(opt.get("est_s"), int) else 0, "vrc": vrc, "owner": username,
        "thumb": None,
        "playlist_id": playlist_id, "playlist_title": playlist_title,
        "upload_id": None, "upload_mode": None, "upload_sub_index": None, "upload_quality": None, "vrc_ttl_s": None,
        "yt_sub": yt_sub, "sub_progress": None,
        "warning": None, "retries": 0,
    }
    jobs[jid] = job
    return jid


def _enqueue_upload_job(meta: dict, mode: str, sub_index: int | None, title: str, username: str,
                        quality: str = "1080p") -> str:
    prune_jobs()
    if shutil.disk_usage(DL_DIR).free < MIN_FREE_BYTES:
        raise AppError(507, "disk_full", "Server disk space is low — please try again later")
    active_groups = {j.get("playlist_id") or j["id"] for j in jobs.values()
                     if j["status"] in ("queued", "downloading", "merging") and j.get("owner") == username}
    if len(active_groups) >= MAX_QUEUE:
        raise AppError(429, "queue_full", f"Your queue is full (max {MAX_QUEUE} tasks) — try again later",
                       {"max": MAX_QUEUE})
    plan = _upload_plan(meta, mode, quality)
    ow, oh, dur, fps = plan["ow"], plan["oh"], plan["duration"], plan["fps"]
    need_tx = plan["need_video_encode"] or not plan["audio_ok"]
    est_s = (estimate_transcode_s(ow, oh, fps, dur) if plan["need_video_encode"] else 5) if need_tx else 3
    if need_tx:
        stages = ["prepare", "transcoding", "publishing"]
    elif meta.get("ext") == ".mp4":
        stages = ["prepare", "publishing"]
    else:
        stages = ["prepare", "merging", "publishing"]
    jid = secrets.token_hex(4)
    opt = {"id": f"upload-{mode}-{quality}", "kind": "video", "label": f"{oh}P" if oh else "Upload", "height": oh}
    job = {
        "id": jid, "url": "", "platform": "upload",
        "bvid": None,
        "title": (title or meta.get("title") or "upload")[:120], "opt": opt,
        "status": "queued", "progress": 0.0, "stage": "queued", "stages": stages, "stage_progress": None,
        "bytes_done": None, "bytes_total": None, "speed_bps": None, "eta_s": None,
        "filename": None, "size": None, "size_h": None, "error": None, "error_code": None, "error_params": None,
        "created": time.time(),
        "started": None, "stage_started": None, "finished": None, "timings": {}, "info_cache": None,
        "transcode": None, "seg_done": None, "seg_total": None, "seg_queued": None, "est_s": est_s, "vrc": True, "owner": username,
        "thumb": None,
        "playlist_id": None, "playlist_title": "",
        "upload_id": meta["upload_id"], "upload_mode": mode, "upload_sub_index": sub_index,
        "upload_quality": quality,
        "vrc_ttl_s": VRC_UPLOAD_TTL_S,
        "yt_sub": None, "sub_progress": None,
        "warning": None, "retries": 0,
    }
    jobs[jid] = job
    return jid


def _check_guest_download_limits(url: str, request: Request) -> None:
    if request.state.user.get("role") == "admin":
        return
    ip = _client_ip(request)
    gid = request.state.username
    if not _rate_limiter.check_and_add([
        (f"dl:ip:h:{ip}", 15, 3600),
        (f"dl:ip:d:{ip}", 50, 86400),
        (f"dl:g:h:{gid}", 15, 3600),
        (f"dl:g:d:{gid}", 50, 86400),
    ]):
        raise AppError(429, "download_rate_limit", "Too many download requests — please try again later")
    platform = "bilibili" if is_bili(url) else ("instagram" if is_instagram(url) else "youtube")
    if platform in ("youtube", "instagram") and not _has_fresh_parse_cache(url, platform):
        if _cookies_breaker.is_tripped(platform):
            raise AppError(503, "platform_busy", "This platform is currently busy — please try again later")
        _cookies_breaker.record(platform)


def _retry_group(payload: dict, username: str) -> dict:
    """失败重试时回到原播放列表（zip 才能包含它）；只认自己已有的列表。"""
    pid = payload.get("playlist_id")
    j = next((j for j in jobs.values() if pid and j.get("playlist_id") == pid and j.get("owner") == username), None)
    return {"playlist_id": pid, "playlist_title": j.get("playlist_title") or ""} if j else {}


@app.post("/api/download")
async def api_download(payload: dict, request: Request):
    url = sanitize_url(payload.get("url"))
    _check_guest_download_limits(url, request)
    jid = _enqueue_job(url, payload, request.state.username, **_retry_group(payload, request.state.username))
    await queue.put(jid)
    return {"id": jid}


@app.post("/api/playlist/download")
async def api_playlist_download(payload: dict, request: Request):
    if request.state.user.get("role") != "admin":
        raise AppError(403, "playlist_admin_only", "Playlists are restricted to administrators")
    token = payload.get("token")
    snapshot = _playlists.get(token) if isinstance(token, str) else None
    if not snapshot or snapshot["owner"] != request.state.username or time.time() - snapshot["created"] >= INFO_TTL:
        raise AppError(422, "playlist_expired", "Playlist expired — please parse again")
    option = next((o for o in snapshot["options"] if o["id"] == payload.get("option_id")), None)
    if not option:
        raise AppError(422, "playlist_choose_option", "Choose a video quality or audio format")
    vrc = payload.get("vrc") is True
    if vrc and option["kind"] == "audio":
        raise AppError(422, "vrc_video_only", "Pick a video quality for VRChat links (audio-only is not supported)")
    active_lists = {j["playlist_id"] for j in jobs.values() if j.get("playlist_id") and j.get("owner") == request.state.username
                    and j["status"] in ("queued", "downloading", "merging")}
    if len(active_lists) >= MAX_USER_PLAYLISTS:
        raise AppError(429, "playlist_limit",
                       f"At most {MAX_USER_PLAYLISTS} playlists per user at a time — wait for current ones to finish",
                       {"max": MAX_USER_PLAYLISTS})
    # format_id 只属于第一个视频；其他视频按相同高度选择，不足时退回较低画质。
    option = {k: v for k, v in option.items() if k not in ("format_id", "has_audio", "size", "est_s")}
    option["quality_ceiling"] = True   # 失败后按单个任务重试，仍保留画质上限语义
    ids = []
    for entry in snapshot["entries"]:
        ids.append(_enqueue_job(entry["url"], {"title": entry["title"], "option": option},
                                request.state.username, vrc=vrc, playlist_id=token, playlist_title=snapshot["title"]))
    _playlists.pop(token)
    for jid in ids:
        queue.put_nowait(jid)
    return {"id": ids[0], "ids": ids}


class _ZipSink:
    """zipfile 的只写输出（不可 seek）：写进内存缓冲，由生成器分块交给 StreamingResponse，不落盘。"""

    def __init__(self):
        self._buf = bytearray()

    def write(self, b) -> int:
        self._buf += b
        return len(b)

    def flush(self) -> None:
        pass

    def take(self) -> bytes:
        out = bytes(self._buf)
        self._buf.clear()
        return out


def _playlist_files(pid: str, username: str, is_admin: bool):
    group = [j for j in jobs.values() if j.get("playlist_id") == pid and (is_admin or j.get("owner") == username)]
    if not group:
        raise AppError(404, "playlist_not_found", "Playlist not found")
    if any(j["status"] in ("queued", "downloading", "merging") for j in group):
        raise AppError(409, "playlist_not_ready", "Playlist download is not finished yet")
    owners, files = _owners(), {}
    for j in sorted(group, key=lambda j: j["created"]):
        name = j.get("filename")
        if j["status"] == "done" and name and Path(name).name == name and _owner_has(owners, name, j.get("owner") or ""):
            p = DL_DIR / name
            if p.is_file():
                files[name] = p
    if not files:
        raise AppError(404, "file_not_found", "File not found — files are kept for up to 24 hours")
    return group[0].get("playlist_title") or "playlist", list(files.values())


@app.get("/api/playlist/{pid}/zip")
async def api_playlist_zip(pid: str, request: Request):
    title, files = _playlist_files(pid, request.state.username, request.state.user.get("role") == "admin")
    log_ctx = f"user={request.state.username} ip={_client_ip(request)} zip={len(files)}"

    def stream():
        # 视频本身已压缩：ZIP_STORED 不再压缩，CPU 几乎为零；边读边发，不生成临时 zip
        sink, sent, t0 = _ZipSink(), 0, time.time()
        try:
            with zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED) as zf:
                for p in files:
                    info = zipfile.ZipInfo(p.name, time.localtime(p.stat().st_mtime)[:6])
                    info.file_size = p.stat().st_size      # 预告大小：超过 4GB 时自动用 zip64
                    with open(p, "rb") as src, zf.open(info, "w") as dst:
                        while chunk := src.read(1 << 20):
                            dst.write(chunk)
                            out = sink.take()
                            sent += len(out)
                            yield out
            out = sink.take()
            sent += len(out)
            yield out
        finally:
            secs = time.time() - t0
            _timing_log(f"DELIVER {log_ctx} bytes={sent} secs={secs:.1f} mbps={sent / 1048576 / max(secs, 0.001):.2f}")

    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", title).strip() or "playlist"
    return StreamingResponse(stream(), media_type="application/zip", headers={
        "Content-Disposition": f"attachment; filename=\"playlist.zip\"; filename*=UTF-8''{quote(name[:80])}.zip"})


def _write_upload_chunk(path: Path, offset: int, data: bytes) -> None:
    mode = "r+b" if path.exists() else "w+b"
    with open(path, mode) as f:
        f.seek(offset)
        f.write(data)


@app.post("/api/upload/init")
async def api_upload_init(payload: dict, request: Request):
    _require_admin(request)
    raw_name = Path(str(payload.get("filename") or "")).name
    ext = Path(raw_name).suffix.lower()
    if ext not in UPLOAD_ALLOWED_EXTS:
        raise AppError(422, "upload_bad_ext", "Only MP4, MKV, and MOV files are supported")
    size = payload.get("size")
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        raise AppError(422, "upload_bad_size", "Invalid file size")
    if size > UPLOAD_MAX_BYTES:
        raise AppError(413, "upload_too_large", "Uploaded video cannot exceed 4 GB")
    free = shutil.disk_usage(DL_DIR).free
    if free < MIN_FREE_BYTES + size:
        raise AppError(507, "disk_full", "Server disk space is low — please try again later")
    req_cs = payload.get("chunk_size")
    if isinstance(req_cs, int) and not isinstance(req_cs, bool) and req_cs > 0:
        chunk_size = min(max(req_cs, 256 * 1024), UPLOAD_CHUNK_MAX)
    else:
        chunk_size = UPLOAD_CHUNK_DEFAULT
    total_chunks = math.ceil(size / chunk_size)
    upload_id = secrets.token_hex(8)
    d = UPLOAD_DIR / upload_id
    d.mkdir(parents=True, exist_ok=True)
    (d / f"video{ext}").write_bytes(b"")
    stem = Path(raw_name).stem or "upload"
    meta = {
        "upload_id": upload_id,
        "owner": request.state.username,
        "filename": clean_filename(stem, cap=100) + ext,
        "title": clean_filename(stem, cap=120),
        "ext": ext,
        "size": size,
        "chunk_size": chunk_size,
        "total_chunks": total_chunks,
        "received": [],
        "completed": False,
        "probe": None,
        "external_sub": None,
        "external_sub_name": None,
        "published_job_id": None,
        "created": time.time(),
    }
    with _upload_lock:
        _save_upload_meta(upload_id, meta)
    return {"upload_id": upload_id, "chunk_size": chunk_size, "total_chunks": total_chunks, "disk_free": free}


@app.put("/api/upload/{upload_id}/chunk/{index}")
async def api_upload_chunk(upload_id: str, index: int, request: Request):
    _require_admin(request)
    with _upload_lock:
        meta = _load_upload_meta(upload_id)
    if index < 0 or index >= int(meta["total_chunks"]):
        raise AppError(422, "upload_bad_chunk", "Invalid chunk index")
    data = await request.body()
    if len(data) > UPLOAD_CHUNK_MAX:
        raise AppError(413, "upload_bad_chunk", "Chunk exceeds maximum size")
    chunk_size = int(meta["chunk_size"])
    expected_len = min(chunk_size, int(meta["size"]) - index * chunk_size)
    if len(data) != expected_len:
        raise AppError(422, "upload_bad_chunk", "Chunk size mismatch")
    video_path = UPLOAD_DIR / upload_id / f"video{meta['ext']}"
    await asyncio.to_thread(_write_upload_chunk, video_path, index * chunk_size, data)
    with _upload_lock:
        meta = _load_upload_meta(upload_id)
        rec = set(meta.get("received") or [])
        rec.add(index)
        meta["received"] = sorted(rec)
        _save_upload_meta(upload_id, meta)
    return {"received": len(meta["received"]), "total_chunks": meta["total_chunks"]}


@app.post("/api/upload/{upload_id}/complete")
async def api_upload_complete(upload_id: str, request: Request):
    _require_admin(request)
    with _upload_lock:
        meta = _load_upload_meta(upload_id)
    total = int(meta["total_chunks"])
    rec = set(meta.get("received") or [])
    if len(rec) != total or rec != set(range(total)):
        raise AppError(400, "upload_incomplete", "Missing upload chunks")
    video_path = UPLOAD_DIR / upload_id / f"video{meta['ext']}"
    if not video_path.is_file() or video_path.stat().st_size != int(meta["size"]):
        raise AppError(400, "upload_incomplete", "Uploaded file size mismatch")
    try:
        probe = await asyncio.to_thread(probe_video_and_subs, video_path, ffprobe=FFPROBE, ffmpeg=FFMPEG)
    except Exception:
        raise AppError(422, "upload_invalid_video", "Could not read video streams from uploaded file")
    with _upload_lock:
        meta = _load_upload_meta(upload_id)
        meta["completed"] = True
        meta["probe"] = probe
        _save_upload_meta(upload_id, meta)
    return {
        "upload_id": upload_id,
        "filename": meta["filename"],
        "title": meta["title"],
        "size": meta["size"],
        **probe,
    }


@app.post("/api/upload/{upload_id}/subtitle")
async def api_upload_subtitle(upload_id: str, request: Request, file: UploadFile = File(...)):
    _require_admin(request)
    with _upload_lock:
        meta = _load_upload_meta(upload_id)
    orig_name = Path(file.filename or "subtitle.srt").name
    ext = Path(orig_name).suffix.lower()
    if ext not in UPLOAD_SUB_EXTS:
        raise AppError(422, "upload_bad_subtitle", "Only SRT, ASS, SSA, and VTT subtitle files are supported")
    raw = await file.read()
    if not raw:
        raise AppError(422, "upload_bad_subtitle", "Subtitle file is empty")
    if len(raw) > UPLOAD_SUB_MAX_BYTES:
        raise AppError(413, "file_too_large", "File is too large")
    text = decode_subtitle_bytes(raw).replace("\r\n", "\n")
    if not text.strip():
        raise AppError(422, "upload_bad_subtitle", "Subtitle file is empty")
    d = UPLOAD_DIR / upload_id
    for old in d.glob("external.*"):
        _unlink_quiet(old)
    dest_name = f"external{ext}"
    (d / dest_name).write_text(text, encoding="utf-8")
    with _upload_lock:
        meta = _load_upload_meta(upload_id)
        meta["external_sub"] = dest_name
        meta["external_sub_name"] = orig_name[:120]
        _save_upload_meta(upload_id, meta)
    return {"filename": meta["external_sub_name"], "size": len(raw)}


@app.post("/api/upload/{upload_id}/publish")
async def api_upload_publish(upload_id: str, payload: dict, request: Request):
    _require_admin(request)
    with _upload_lock:
        meta = _load_upload_meta(upload_id)
    if not meta.get("completed") or not meta.get("probe"):
        raise AppError(400, "upload_incomplete", "Upload is not completed yet")
    prev_jid = meta.get("published_job_id")
    if prev_jid and prev_jid in jobs and jobs[prev_jid].get("status") in ("queued", "downloading", "merging"):
        raise AppError(409, "upload_already_queued", "This upload is already queued")
    mode = str(payload.get("mode") or "")
    if mode not in ("embedded", "external", "none"):
        raise AppError(422, "upload_bad_mode", "Unsupported subtitle mode")
    sub_index = payload.get("sub_index")
    if mode == "embedded":
        if not isinstance(sub_index, int) or isinstance(sub_index, bool):
            raise AppError(422, "upload_bad_subtitle_track", "Select an embedded text subtitle track")
        subs = (meta.get("probe") or {}).get("subtitles") or []
        track = next((s for s in subs if s.get("sub_index") == sub_index), None)
        if not track or not track.get("text_based"):
            raise AppError(422, "upload_bad_subtitle_track", "Selected subtitle track is unavailable")
    else:
        sub_index = None
    if mode == "external":
        ext_rel = meta.get("external_sub") or ""
        if not ext_rel or not (UPLOAD_DIR / upload_id / Path(ext_rel).name).is_file():
            raise AppError(422, "upload_missing_subtitle", "Upload an external subtitle file first")
    quality = str(payload.get("quality") or "1080p")
    if quality not in ("1080p", "original"):
        raise AppError(422, "upload_bad_quality", "Unsupported output quality")
    title = str(payload.get("title") or meta.get("title") or "upload").strip()
    jid = _enqueue_upload_job(meta, mode, sub_index, title, request.state.username, quality=quality)
    with _upload_lock:
        meta = _load_upload_meta(upload_id)
        meta["published_job_id"] = jid
        _save_upload_meta(upload_id, meta)
    await queue.put(jid)
    _auth_log(f"UPLOAD-VRC-QUEUED ip={_client_ip(request)} user={request.state.username} mode={mode} quality={quality} job={jid}")
    return {"id": jid}


@app.delete("/api/upload/{upload_id}")
async def api_upload_delete(upload_id: str, request: Request):
    _require_admin(request)
    if not UPLOAD_ID_RE.match(upload_id):
        raise HTTPException(404)
    if any(j.get("upload_id") == upload_id and j.get("status") in ("queued", "downloading", "merging")
           for j in jobs.values()):
        raise AppError(409, "upload_in_progress", "Cannot cancel an upload that is currently processing")
    d = UPLOAD_DIR / upload_id
    if not d.exists():
        raise HTTPException(404)
    await asyncio.to_thread(shutil.rmtree, d, True)
    return {"ok": True}


@app.post("/api/vrc")
async def api_vrc(payload: dict, request: Request):
    url = sanitize_url(payload.get("url"))
    opt = payload.get("option") or {}
    if opt.get("kind") == "audio":
        raise AppError(422, "vrc_video_only", "Pick a video quality for VRChat links (audio-only is not supported)")
    yt_sub = None
    raw_sub = payload.get("subtitle")
    if raw_sub is not None:
        _require_admin(request)
        if not is_youtube(url):
            raise AppError(422, "yt_sub_invalid", "Subtitles are currently supported for YouTube videos only")
        if not isinstance(raw_sub, dict):
            raise AppError(422, "yt_sub_invalid", "Invalid subtitle options")
        lang = str(raw_sub.get("lang") or "").strip()
        if not YT_SUB_LANG_RE.match(lang):
            raise AppError(422, "yt_sub_invalid", "Invalid subtitle language code")
        auto = bool(raw_sub.get("auto"))
        translate = bool(raw_sub.get("translate"))
        style = str(raw_sub.get("style") or "zh")
        if style not in ("zh", "bilingual"):
            raise AppError(422, "yt_sub_invalid", "Invalid subtitle style")
        if translate and not get_deepseek_api_key():
            raise AppError(422, "deepseek_not_configured", "DeepSeek API key is not configured")
        yt_sub = {"lang": lang, "auto": auto, "translate": translate, "style": style}
    _check_guest_download_limits(url, request)
    jid = _enqueue_job(url, payload, request.state.username, vrc=True, yt_sub=yt_sub,
                       **_retry_group(payload, request.state.username))
    await queue.put(jid)
    return {"id": jid}


@app.api_route("/vrc/{name}", methods=["GET", "HEAD"])
async def vrc_serve(name: str):
    if not VRC_TOKEN_RE.match(name):
        raise HTTPException(404)
    p = VRC_DIR / name
    if not p.is_file():
        raise HTTPException(404)
    return VrcTrafficFileResponse(p, media_type="video/mp4", token=name[:-4])


@app.get("/api/vrc")
async def api_vrc_list(request: Request):
    owner = None if request.state.user.get("role") == "admin" else request.state.username
    return {"links": list_vrc_links(owner=owner)}


@app.delete("/api/vrc/{token}")
async def api_vrc_delete(token: str, request: Request):
    if not re.match(r"^[0-9a-f]{16}$", token):
        raise HTTPException(404)
    if request.state.user.get("role") != "admin":
        try:
            meta = json.loads((VRC_DIR / f"{token}.json").read_text())
        except Exception:
            meta = {}
        if meta.get("owner") != request.state.username:
            raise AppError(403, "vrc_owner_only", "You can only delete your own links")
    removed = False
    for suf in (".mp4", ".json"):
        p = VRC_DIR / f"{token}{suf}"
        if p.is_file():
            p.unlink()
            removed = True
    if not removed:
        raise HTTPException(404)
    _auth_log(f"VRC-DELETED ip={_client_ip(request)} token={token}")
    return {"ok": True}


@app.get("/api/jobs")
async def api_jobs(request: Request):
    prune_jobs()
    # 排队位置按全局队列计算（前面还有几个，含他人任务，但不暴露任务内容）
    queued = sorted((j for j in jobs.values() if j["status"] == "queued"), key=lambda j: j["created"])
    pos = {j["id"]: i for i, j in enumerate(queued)}
    items = sorted(jobs.values(), key=lambda j: j["created"], reverse=True)
    items = [dict(j, queue_pos=pos[j["id"]]) if j.get("id") in pos else j for j in items]
    if request.state.user.get("role") != "admin":
        items = [j for j in items if j.get("owner") == request.state.username]
    # 播放列表进度按全部任务统计（下面只返回最近 30 个任务，大列表会被截断）
    groups: dict = {}
    for j in reversed(items):
        if j.get("playlist_id"):
            g = groups.setdefault(j["playlist_id"], {"id": j["playlist_id"], "title": j.get("playlist_title") or "",
                                                     "total": 0, "done": 0, "error": 0, "created": j["created"]})
            g["total"] += 1
            g["done"] += j["status"] == "done"
            g["error"] += j["status"] == "error"
    playlists = sorted(groups.values(), key=lambda g: g["created"], reverse=True)[:5]
    items = items[:30]
    active = [j for j in items if j["status"] in ("queued", "downloading", "merging")]
    done = [j for j in items if j["status"] in ("done", "error")]
    return {"active": active, "recent": done[:10], "playlists": playlists, "now": time.time()}   # now：前端据此算已用时间，不依赖手机时钟


@app.get("/api/files")
async def api_files(request: Request):
    owners = _owners()
    is_admin = request.state.user.get("role") == "admin"
    out = []
    for p in sorted(DL_DIR.glob("*"), key=lambda x: x.stat().st_mtime, reverse=True):
        if p.suffix.lower() in VIDEO_EXTS and p.is_file():
            if not is_admin and not _owner_has(owners, p.name, request.state.username):
                continue
            owner_list = owners.get(p.name) or []
            owner = (request.state.username if not is_admin
                     else (", ".join(owner_list) if owner_list else None))
            st = p.stat()
            out.append({"name": p.name, "size_h": human_size(st.st_size),
                        "mtime": int(st.st_mtime), "owner": owner, "thumb": thumb_url(p.name)})
    return {"files": out[:60]}


@app.get("/api/thumb/{key}")
async def api_thumb(key: str, request: Request):
    """缩略图：key = 任务 id 或文件名。权限同文件：admin / 任务或文件归属 / 自己的 VRC 链接。"""
    user = request.state.username
    is_admin = request.state.user.get("role") == "admin"
    if JOB_ID_RE.match(key):
        job = jobs.get(key)
        ok = is_admin or bool(job and job.get("owner") == user)
    elif Path(key).name == key and key.lower().endswith(VIDEO_EXTS):
        ok = is_admin or _owner_has(_owners(), key, user) or find_vrc_token(key, user) is not None
    else:
        ok = False
    p = thumb_path(key)
    if not ok or not p.is_file():
        raise HTTPException(404)
    return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


# ----------------------------------------------------------------- 文件报错页
ERR_PAGE_TMPL = """<!doctype html>
<html lang="{lang}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{heading} · {brand}</title>
<style>
  :root {{ color-scheme: light; --bg:#f4f4f6; --card:#ffffff; --text:#1d1d1f; --muted:#5f6068; --accent:#d96f4d; }}
  @media (prefers-color-scheme: dark) {{
    :root {{ color-scheme: dark; --bg:#171719; --card:#242427; --text:#f5f5f7; --muted:#b7b7bf; --accent:#e18161; }}
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin:0; min-height:100dvh; display:grid; place-items:center; background:var(--bg); padding:24px;
         color:var(--text); font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif; }}
  main {{ width:100%; max-width:400px; background:var(--card); border-radius:20px; padding:34px 28px;
          text-align:center; box-shadow:0 18px 50px rgba(0,0,0,.08); }}
  h1 {{ font-size:20px; margin:0 0 10px; }}
  p {{ color:var(--muted); font-size:14px; line-height:1.65; margin:0 0 24px; }}
  a.button {{ display:inline-block; background:var(--accent); color:#fff; text-decoration:none;
              padding:11px 22px; border-radius:12px; font-size:14px; font-weight:600; }}
  .foot {{ font-size:12px; color:var(--muted); opacity:.55; margin-top:18px; }}
</style>
</head>
<body>
<main>
  <h1>{heading}</h1>
  <p>{message}</p>
  <a class="button" href="/">{back}</a>
  <div class="foot">{status} · {host}</div>
</main>
</body>
</html>"""

_FILE_ERR_TEXT = {
    "zh": {"heading": "打不开这个文件", "back": "返回首页", "brand": "下载站"},
    "en": {"heading": "Can't open this file", "back": "Back to home", "brand": "Downloads"},
}


def _file_err_response(request: Request, status: int, code: str, zh_msg: str, en_msg: str):
    """浏览器导航（Accept 含 text/html）→ 样式化错误页；API 客户端 → 常规 JSON。"""
    if "text/html" in (request.headers.get("accept") or ""):
        lang = _accept_lang(request.headers.get("accept-language") or "")
        text = _FILE_ERR_TEXT[lang]
        html = ERR_PAGE_TMPL.format(lang=lang, status=status, host=request.url.hostname or "",
                                    heading=text["heading"], back=text["back"], brand=text["brand"],
                                    message=zh_msg if lang == "zh" else en_msg)
        return HTMLResponse(html, status_code=status)
    raise AppError(status, code, en_msg)


@app.get("/api/file/{name}")
async def api_file(name: str, request: Request):
    if Path(name).name != name or not name.lower().endswith(VIDEO_EXTS):
        return _file_err_response(request, 404, "file_not_found",
                                  "文件不存在或已被清理（文件最多保留 24 小时）",
                                  "File not found — files are kept for up to 24 hours")
    if request.state.user.get("role") != "admin" and not _owner_has(_owners(), name, request.state.username):
        return _file_err_response(request, 403, "file_owner_download",
                                  "只能下载自己的文件",
                                  "You can only download your own files")
    p = DL_DIR / name
    if not p.is_file():
        return _file_err_response(request, 404, "file_not_found",
                                  "文件不存在或已被清理（文件最多保留 24 小时）",
                                  "File not found — files are kept for up to 24 hours")
    return TimedFileResponse(p, filename=name,
                             log_ctx=f"user={request.state.username} ip={_client_ip(request)}")


@app.delete("/api/file/{name:path}")
async def api_file_delete(name: str, request: Request):
    if Path(name).name != name or not name.lower().endswith(VIDEO_EXTS):
        raise HTTPException(404)
    p = DL_DIR / name
    if not p.is_file():
        raise HTTPException(404)
    is_admin = request.state.user.get("role") == "admin"
    username = request.state.username
    unlinked = False
    with _owners_lock:
        data = _owners()
        owners_list = data.get(name, [])
        if not is_admin:
            if username not in owners_list:
                raise AppError(403, "file_owner_delete", "You can only delete your own files")
            remaining = [o for o in owners_list if o != username]
            if remaining:
                data[name] = remaining
                _atomic_write_json(OWNERS_FILE, data, mode=0o600)
            else:
                data.pop(name, None)
                _atomic_write_json(OWNERS_FILE, data, mode=0o600)
                try:
                    p.unlink()
                except FileNotFoundError:
                    raise HTTPException(404)
                unlinked = True
        else:
            if name in data:
                data.pop(name, None)
                _atomic_write_json(OWNERS_FILE, data, mode=0o600)
            try:
                p.unlink()
            except FileNotFoundError:
                raise HTTPException(404)
            unlinked = True
    if unlinked:
        drop_file_thumb(name)
    _auth_log(f"FILE-DELETED ip={_client_ip(request)} user={username}")
    return {"ok": True}


@app.post("/api/file/{name}/vrc")
async def api_file_vrc(name: str, request: Request):
    """已下载的 MP4 → VRChat 直链（同一文件重复请求复用同一个链接）。"""
    if Path(name).name != name or not name.lower().endswith(VIDEO_EXTS):
        raise HTTPException(404)
    owners = _owners()
    is_admin = request.state.user.get("role") == "admin"
    if not is_admin and not _owner_has(owners, name, request.state.username):
        raise AppError(403, "file_owner_vrc", "You can only create links for your own files")
    if not name.lower().endswith(".mp4"):
        raise AppError(422, "vrc_mp4_only", "VRChat requires an MP4 video (audio or other formats are not supported)")
    p = DL_DIR / name
    if not p.is_file():
        raise AppError(404, "file_not_found", "File not found — files are kept for up to 24 hours")
    file_owners = owners.get(name) or []
    owner = (request.state.username if not is_admin or request.state.username in file_owners
             else (file_owners[0] if file_owners else request.state.username))
    token = find_vrc_token(name, owner)
    if not token:
        title = re.sub(r"(\s*\[[^\]]+\])+$", "", p.stem)      # 去掉末尾的 [ID] [画质]
        token = await asyncio.to_thread(publish_vrc_file, p, title, "", owner)
        _auth_log(f"VRC-FROM-FILE ip={_client_ip(request)} user={request.state.username} token={token}")
    return {"ok": True, "token": token, "vrc_url": f"/vrc/{token}.mp4"}


@app.post("/api/files/clear")
async def api_files_clear(request: Request):
    is_admin = request.state.user.get("role") == "admin"
    username = request.state.username
    n = 0
    unlinked_names = []
    with _owners_lock:
        data = _owners()
        changed = False
        for p in DL_DIR.glob("*"):
            if p.suffix.lower() in VIDEO_EXTS and p.is_file():
                owners_list = data.get(p.name, [])
                if is_admin:
                    try:
                        p.unlink()
                        n += 1
                        unlinked_names.append(p.name)
                    except FileNotFoundError:
                        continue
                    if p.name in data:
                        data.pop(p.name, None)
                        changed = True
                else:
                    if username not in owners_list:
                        continue
                    remaining = [o for o in owners_list if o != username]
                    changed = True
                    n += 1
                    if remaining:
                        data[p.name] = remaining
                    else:
                        data.pop(p.name, None)
                        try:
                            p.unlink()
                            unlinked_names.append(p.name)
                        except FileNotFoundError:
                            pass
        if changed:
            _atomic_write_json(OWNERS_FILE, data, mode=0o600)
    for name in unlinked_names:
        drop_file_thumb(name)
    _auth_log(f"FILES-CLEARED ip={_client_ip(request)} count={n}")
    return {"ok": True, "deleted": n}


@app.post("/api/cookies/youtube")
async def api_cookies_yt(file: UploadFile = File(...)):
    data = await file.read()
    if len(data) > 2_000_000:
        raise AppError(422, "file_too_large", "File is too large")
    text = data.decode(errors="replace")
    if "youtube" not in text and "google" not in text:
        raise AppError(422, "invalid_yt_cookies", "This does not look like a YouTube cookies.txt file")
    _atomic_write_text(YT_COOKIES, text, mode=0o600)       # Google 账号会话，原子写 + 600
    mark_cookies_ok("youtube")
    return {"ok": True}


@app.delete("/api/cookies/youtube")
async def api_cookies_yt_delete(request: Request):
    if YT_COOKIES.exists():
        try:
            YT_COOKIES.unlink()
        except FileNotFoundError:
            pass
        _auth_log(f"YT-COOKIES-DELETED ip={_client_ip(request)}")
    mark_cookies_ok("youtube")
    return {"ok": True}


@app.post("/api/cookies/instagram")
async def api_cookies_ig(file: UploadFile = File(...)):
    data = await file.read()
    if len(data) > 2_000_000:
        raise AppError(422, "file_too_large", "File is too large")
    text = data.decode(errors="replace")
    if "instagram" not in text:
        raise AppError(422, "invalid_ig_cookies", "This does not look like an Instagram cookies.txt file")
    _atomic_write_text(IG_COOKIES, text, mode=0o600)
    mark_cookies_ok("instagram")
    return {"ok": True}


@app.delete("/api/cookies/instagram")
async def api_cookies_ig_delete(request: Request):
    if IG_COOKIES.exists():
        try:
            IG_COOKIES.unlink()
        except FileNotFoundError:
            pass
        _auth_log(f"IG-COOKIES-DELETED ip={_client_ip(request)}")
    mark_cookies_ok("instagram")
    return {"ok": True}


@app.post("/api/cookies/bilibili")
async def api_cookies_bili(file: UploadFile = File(...)):
    data = await file.read()
    if len(data) > 2_000_000:
        raise AppError(422, "file_too_large", "File is too large")
    text = data.decode(errors="replace")
    if "bilibili" not in text.lower():
        raise AppError(422, "invalid_bili_cookies", "This does not look like a Bilibili cookies.txt file")
    _atomic_write_text(BILI_COOKIES, text, mode=0o600)
    mark_cookies_ok("bilibili")
    return {"ok": True}


@app.delete("/api/cookies/bilibili")
async def api_cookies_bili_delete(request: Request):
    if BILI_COOKIES.exists():
        try:
            BILI_COOKIES.unlink()
        except FileNotFoundError:
            pass
        _auth_log(f"BILI-COOKIES-DELETED ip={_client_ip(request)}")
    mark_cookies_ok("bilibili")
    return {"ok": True}


@app.post("/api/deepseek/key")
async def api_deepseek_key_set(payload: dict, request: Request):
    _require_admin(request)
    key = str(payload.get("key") or "").strip()
    if len(key) < 10 or len(key) > 256 or any(ch.isspace() for ch in key):
        raise AppError(422, "invalid_deepseek_key", "DeepSeek API key format is invalid")
    DEEPSEEK_KEY_FILE.write_text(key, encoding="utf-8")
    DEEPSEEK_KEY_FILE.chmod(0o600)
    _auth_log(f"DEEPSEEK-KEY-SET ip={_client_ip(request)} user={request.state.username}")
    return {"ok": True}


@app.delete("/api/deepseek/key")
async def api_deepseek_key_delete(request: Request):
    _require_admin(request)
    if DEEPSEEK_KEY_FILE.exists():
        DEEPSEEK_KEY_FILE.unlink(missing_ok=True)
        _auth_log(f"DEEPSEEK-KEY-DELETED ip={_client_ip(request)} user={request.state.username}")
    return {"ok": True}


@app.get("/api/version")
async def api_version():
    return {"version": APP_VERSION}


@app.get("/api/status")
async def api_status():
    env_ds = bool(os.environ.get("DEEPSEEK_API_KEY", "").strip())
    file_ds = False
    try:
        file_ds = DEEPSEEK_KEY_FILE.is_file() and bool(DEEPSEEK_KEY_FILE.read_text(encoding="utf-8", errors="replace").strip())
    except OSError:
        file_ds = False
    return {"youtube_cookies": cookies_status("youtube"),
            "instagram_cookies": cookies_status("instagram"),
            "bilibili_cookies": cookies_status("bilibili"),
            "deepseek_configured": file_ds or env_ds,
            "deepseek_source": "file" if file_ds else ("env" if env_ds else "none"),
            "yt_dlp": Path(YTDLP).exists(),
            "version": APP_VERSION, "started": APP_STARTED}


@app.get("/admin")
async def admin_page(request: Request):
    _require_admin(request)
    p = STATIC_DIR / "admin.html"
    if not p.is_file():
        raise HTTPException(404)
    return FileResponse(p, media_type="text/html")


@app.get("/api/admin/overview")
async def api_admin_overview(request: Request):
    _require_admin(request)
    now = time.time()
    auth_stats = await asyncio.to_thread(parse_auth_log, AUTH_LOG, now, 30)
    f2b = await asyncio.to_thread(get_fail2ban_status)
    breaker_active = {plat: _cookies_breaker.is_tripped(plat) for plat in ("youtube", "instagram")}
    egress = await asyncio.to_thread(parse_egress_log, LOG_DIR / "egress.log", LOG_DIR / "egress_alert.txt")
    nic = await asyncio.to_thread(read_nic_bytes)
    traffic_map = VRC_TRAFFIC.snapshot()
    vrc_links = await asyncio.to_thread(list_vrc_links, None)
    vrc_by_tok = {item["token"]: item for item in vrc_links}
    total_vrc_hits = sum(int(v.get("hits") or 0) for v in traffic_map.values())
    total_vrc_bytes = sum(int(v.get("bytes") or 0) for v in traffic_map.values())
    top_vrc = sorted(
        [
            {
                "token": tok,
                "title": (vrc_by_tok.get(tok) or {}).get("title") or tok,
                "hits": int(st.get("hits") or 0),
                "bytes": int(st.get("bytes") or 0),
                "last_at": int(st.get("last_at") or 0),
                "alive": tok in vrc_by_tok,
            }
            for tok, st in traffic_map.items()
        ],
        key=lambda x: (-x["bytes"], -x["hits"]),
    )[:10]
    storage = await asyncio.to_thread(
        collect_storage, DL_DIR, VRC_DIR, WORK_DIR, LOG_DIR, MIN_FREE_BYTES, vrc_links, traffic_map
    )
    with _guest_lambda_lock:
        today = time.strftime("%Y-%m-%d", time.gmtime())
        guest_lambda_used = _guest_lambda_count if _guest_lambda_day == today else 0
    system = await asyncio.to_thread(
        collect_system,
        APP_STARTED,
        APP_VERSION,
        jobs,
        WORKERS,
        transcode_backend(),
        LAMBDA_CONCURRENCY,
        guest_lambda_used,
        DL_GUEST_LAMBDA_DAILY,
        {
            "youtube_cookies": cookies_status("youtube"),
            "instagram_cookies": cookies_status("instagram"),
            "bilibili_cookies": cookies_status("bilibili"),
            "deepseek": bool(get_deepseek_api_key()),
            "live_enabled": bool(live_service.enabled),
        },
    )
    return {
        "now": now,
        "security": {
            **auth_stats,
            "fail2ban": f2b,
            "breaker_tripped": breaker_active,
            "guest_answer_default": DL_GUEST_ANSWER_DEFAULT,
        },
        "traffic": {
            **egress,
            "nic": nic,
            "vrc_total_hits": total_vrc_hits,
            "vrc_total_bytes": total_vrc_bytes,
            "top_vrc": top_vrc,
        },
        "storage": storage,
        "system": system,
    }


@app.post("/api/admin/fail2ban/unban")
async def api_admin_fail2ban_unban(payload: dict, request: Request):
    _require_admin(request)
    raw_ip = str(payload.get("ip") or "").strip()
    try:
        norm_ip = await asyncio.to_thread(unban_fail2ban_ip, raw_ip)
    except ValueError:
        raise AppError(422, "invalid_ip", "Invalid IP address")
    except RuntimeError as e:
        raise AppError(503, "fail2ban_unavailable", str(e)[:160], {"detail": str(e)[:160]})
    _auth_log(f"FAIL2BAN-UNBAN ip={_client_ip(request)} target={norm_ip}")
    f2b = await asyncio.to_thread(get_fail2ban_status)
    return {"ok": True, "ip": norm_ip, "fail2ban": f2b}


@app.post("/api/admin/cleanup")
async def api_admin_cleanup(payload: dict, request: Request):
    _require_admin(request)
    target = str(payload.get("target") or "all")
    if target not in ("expired_vrc", "stale_uploads", "all"):
        raise AppError(422, "invalid_cleanup_target", "Invalid cleanup target")
    removed_vrc = await asyncio.to_thread(prune_expired_vrc) if target in ("expired_vrc", "all") else 0
    removed_uploads = await asyncio.to_thread(prune_stale_uploads) if target in ("stale_uploads", "all") else 0
    _auth_log(f"ADMIN-CLEANUP ip={_client_ip(request)} target={target} vrc={removed_vrc} uploads={removed_uploads}")
    return {"ok": True, "removed_vrc": removed_vrc, "removed_uploads": removed_uploads}


app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")
