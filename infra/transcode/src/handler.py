"""dl-site 远端转码（Lambda Function URL）。

动作（POST JSON，必须带 HMAC 签名头 X-Ts / X-Sig）：
- {"action": "upload"}                       → {"key", "put_url"}：S3 预签名 PUT，服务器把原文件传上来
- {"action": "transcode", "key", "duration"} → {"get_url", "secs"}：整段转 H.264（短视频 / 分段失败的后备），结束删源
- {"action": "segment", "key", "idx", "start_frame", "frames", "fps"} → {"get_url", "secs"}：
      只转一段（frames=0 表示到结尾），无音轨的 MPEG-TS；多个并行，服务器负责拼接
- {"action": "cleanup", "key", "n"}         → 删掉源文件和 n 个分段（尽力；桶 1 天过期兜底）
签名 = HMAC-SHA256(密钥, ts + "." + body)，时间戳 ±300 秒；密钥在 SSM SecureString（SECRET_PARAM）。
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import time

BUCKET = os.environ.get("BUCKET", "")
SECRET_PARAM = os.environ.get("SECRET_PARAM", "")
FFMPEG = os.environ.get("FFMPEG", "/opt/bin/ffmpeg")
URL_TTL = 600
MAX_SKEW = 300
KEY_RE = re.compile(r"^in/[0-9a-f]{32}\.mp4$")
SCALE_RE = re.compile(r"^(-2:\d{3,4}|\d{3,4}:-2)$")     # 服务器要求缩放（非 admin 短边上限 1080），如 -2:1080
MAX_SEGMENTS = 32
MAX_ASS_BYTES = 2_000_000
FONTS_DIR = "/opt/fonts"
FONTS_CONF = "/opt/fonts/fonts.conf"
# 与 app.py 的 X264_ARGS 必须一致（tests/test_transcode.py 会对比）
X264_ARGS = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-maxrate", "4.5M", "-bufsize", "9M", "-pix_fmt", "yuv420p"]

_secret = None
_secret_at = 0.0
SECRET_TTL = 300          # 轮换密钥后最多 5 分钟生效


def sign(secret: bytes, ts: str, body: bytes) -> str:
    """和 app.py 的 transcode_sign 必须一致（tests/test_transcode.py 会对比）。"""
    return hmac.new(secret, ts.encode() + b"." + body, hashlib.sha256).hexdigest()


def verify(secret: bytes, ts: str, sig: str, body: bytes, now: float) -> bool:
    if not ts or not sig or not ts.isdigit() or abs(now - int(ts)) > MAX_SKEW:
        return False
    return hmac.compare_digest(sign(secret, ts, body), sig)


def _get_secret() -> bytes:
    global _secret, _secret_at
    if _secret is None or time.time() - _secret_at > SECRET_TTL:
        import boto3
        p = boto3.client("ssm").get_parameter(Name=SECRET_PARAM, WithDecryption=True)
        _secret, _secret_at = p["Parameter"]["Value"].strip().encode(), time.time()
    return _secret


def _resp(code: int, data: dict) -> dict:
    return {"statusCode": code, "headers": {"Content-Type": "application/json"}, "body": json.dumps(data)}


def _ffmpeg_env() -> dict | None:
    if os.path.isfile(FONTS_CONF):
        env = dict(os.environ)
        env.setdefault("FONTCONFIG_FILE", FONTS_CONF)
        return env
    return None


def escape_filter_path(path: str) -> str:
    s = str(path).replace("\\", "/")
    s = s.replace(":", "\\\\:")
    s = s.replace("'", "\\\\\\'")
    for ch in (",", ";", "[", "]"):
        s = s.replace(ch, "\\" + ch)
    return s


def _transcode(s3, key: str, duration: float, scale: str | None = None,
               ass_text: str | None = None, audio_transcode: bool = False) -> dict:
    src, dst, ass_file = "/tmp/in.mp4", "/tmp/out.mp4", "/tmp/sub.ass"
    out_key = "out/" + key[3:]
    try:
        s3.download_file(BUCKET, key, src)
        ass_path = None
        if ass_text:
            with open(ass_file, "w", encoding="utf-8") as fh:
                fh.write(ass_text)
            ass_path = ass_file
        a_args = ["-c:a", "aac", "-b:a", "192k"] if audio_transcode else ["-c:a", "copy"]
        t0 = time.time()
        # 参数与 app.py 本地转码一致（+ -threads 0 用满 Lambda 的 vCPU）
        p = subprocess.run(
            [FFMPEG, "-y", "-v", "error", "-i", src, *_vf(scale, ass_path), *X264_ARGS, "-threads", "0",
             *a_args, "-movflags", "+faststart", dst],
            capture_output=True, timeout=840, env=_ffmpeg_env())
        secs = round(time.time() - t0, 1)
        if p.returncode != 0 or not os.path.exists(dst) or os.path.getsize(dst) == 0:
            return _resp(500, {"error": "ffmpeg 失败: " + p.stderr.decode(errors="replace")[-300:]})
        s3.upload_file(dst, BUCKET, out_key)
        url = s3.generate_presigned_url("get_object", Params={"Bucket": BUCKET, "Key": out_key},
                                        ExpiresIn=URL_TTL)
        print(json.dumps({"key": key, "duration": duration, "ffmpeg_secs": secs}))
        return _resp(200, {"get_url": url, "secs": secs})
    finally:
        for f in (src, dst, ass_file):
            if os.path.exists(f):
                os.remove(f)
        s3.delete_object(Bucket=BUCKET, Key=key)


def seg_key(key: str, idx: int) -> str:
    return f"seg/{key[3:-4]}/{idx:02d}.ts"


def _vf(scale, ass_path: str | None = None, start_s: float = 0.0) -> list:
    filters = []
    if scale and SCALE_RE.match(scale):
        filters.append(f"scale={scale}")
    if ass_path:
        if start_s > 0:
            filters.append(f"setpts=PTS+{start_s:.6f}/TB")
        ass_arg = f"ass=filename={escape_filter_path(ass_path)}"
        if os.path.isdir(FONTS_DIR):
            ass_arg += f":fontsdir={FONTS_DIR}"
        filters.append(ass_arg)
        if start_s > 0:
            filters.append("setpts=PTS-STARTPTS")
    return ["-vf", ",".join(filters)] if filters else []


def build_segment_cmd(src: str, dst: str, start_frame: int, frames: int, fps: float,
                      scale: str | None = None, ass_path: str | None = None) -> list:
    """转一段：从 start_frame 开始（输入端精确 seek），frames=0 表示到结尾；HTTP 输入带 reconnect 走 Range 按需读；无音轨 MPEG-TS 便于无损拼接。"""
    cmd = [FFMPEG, "-y", "-v", "error"]
    if str(src).startswith(("http://", "https://")):
        cmd += ["-reconnect", "1", "-reconnect_streamed", "1"]
    start_s = start_frame / fps if start_frame > 0 else 0.0
    if start_frame > 0:
        cmd += ["-ss", f"{start_s:.6f}"]
    cmd += ["-i", src]
    if frames > 0:
        cmd += ["-frames:v", str(frames)]
    return cmd + ["-map", "0:v:0", "-an", *_vf(scale, ass_path, start_s), *X264_ARGS, "-threads", "0", "-f", "mpegts", dst]


def _segment(s3, key: str, idx: int, start_frame: int, frames: int, fps: float,
             scale: str | None = None, ass_text: str | None = None) -> dict:
    dst, ass_file = f"/tmp/seg-{idx}.ts", f"/tmp/seg-sub-{idx}.ass"
    out_key = seg_key(key, idx)
    try:
        # 不再整文件下载到 /tmp：用 S3 预签名 GET URL 作为 ffmpeg 输入，-ss 前置自动发 HTTP Range 只读本段所需字节
        src_url = s3.generate_presigned_url("get_object", Params={"Bucket": BUCKET, "Key": key},
                                            ExpiresIn=URL_TTL)
        ass_path = None
        if ass_text:
            with open(ass_file, "w", encoding="utf-8") as fh:
                fh.write(ass_text)
            ass_path = ass_file
        t0 = time.time()
        p = subprocess.run(
            build_segment_cmd(src_url, dst, start_frame, frames, fps, scale, ass_path),
            capture_output=True, timeout=840, env=_ffmpeg_env())
        secs = round(time.time() - t0, 1)
        if p.returncode != 0 or not os.path.exists(dst) or os.path.getsize(dst) == 0:
            return _resp(500, {"error": "ffmpeg 失败: " + p.stderr.decode(errors="replace")[-300:]})
        s3.upload_file(dst, BUCKET, out_key)
        url = s3.generate_presigned_url("get_object", Params={"Bucket": BUCKET, "Key": out_key},
                                        ExpiresIn=URL_TTL)
        print(json.dumps({"key": key, "idx": idx, "start": start_frame, "frames": frames, "ffmpeg_secs": secs}))
        return _resp(200, {"get_url": url, "secs": secs})
    finally:
        for f in (dst, ass_file):
            if os.path.exists(f):
                os.remove(f)


def _int(v, lo: int, hi: int):
    try:
        v = int(v)
    except (TypeError, ValueError):
        return None
    return v if lo <= v <= hi else None


def lambda_handler(event, context):
    import base64
    body = event.get("body") or ""
    body = base64.b64decode(body) if event.get("isBase64Encoded") else body.encode()
    h = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    if not verify(_get_secret(), h.get("x-ts", ""), h.get("x-sig", ""), body, time.time()):
        return _resp(403, {"error": "forbidden"})
    try:
        req = json.loads(body or b"{}")
    except ValueError:
        return _resp(400, {"error": "bad json"})
    import boto3
    from botocore.config import Config
    region = os.environ.get("AWS_REGION", "ap-southeast-1")
    # 预签名 URL 必须用区域端点 + SigV4，否则非 us-east-1 的桶会 307 重定向导致 PUT 失败
    s3 = boto3.client("s3", region_name=region, endpoint_url=f"https://s3.{region}.amazonaws.com",
                      config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}))
    if req.get("action") == "upload":
        key = f"in/{secrets.token_hex(16)}.mp4"
        url = s3.generate_presigned_url("put_object", Params={"Bucket": BUCKET, "Key": key},
                                        ExpiresIn=URL_TTL)
        return _resp(200, {"key": key, "put_url": url, "caps": ["ass", "audio_transcode"]})
    if req.get("action") == "transcode":
        key = str(req.get("key") or "")
        if not KEY_RE.match(key):
            return _resp(400, {"error": "bad key"})
        ass_text = req.get("ass")
        if ass_text is not None and (not isinstance(ass_text, str) or not 0 < len(ass_text.encode("utf-8")) <= MAX_ASS_BYTES):
            return _resp(400, {"error": "bad ass"})
        return _transcode(s3, key, float(req.get("duration") or 0), req.get("scale"),
                          ass_text=ass_text, audio_transcode=bool(req.get("audio_transcode")))
    if req.get("action") == "segment":
        key = str(req.get("key") or "")
        idx = _int(req.get("idx"), 0, MAX_SEGMENTS - 1)
        start, frames = _int(req.get("start_frame"), 0, 10**8), _int(req.get("frames"), 0, 10**8)
        try:
            fps = float(req.get("fps") or 0)
        except (TypeError, ValueError):
            fps = 0
        ass_text = req.get("ass")
        if ass_text is not None and (not isinstance(ass_text, str) or not 0 < len(ass_text.encode("utf-8")) <= MAX_ASS_BYTES):
            return _resp(400, {"error": "bad ass"})
        if not KEY_RE.match(key) or None in (idx, start, frames) or not 1 <= fps <= 240:
            return _resp(400, {"error": "bad segment"})
        return _segment(s3, key, idx, start, frames, fps, req.get("scale"), ass_text=ass_text)
    if req.get("action") == "cleanup":
        key = str(req.get("key") or "")
        n = _int(req.get("n"), 0, MAX_SEGMENTS)
        if not KEY_RE.match(key) or n is None:
            return _resp(400, {"error": "bad cleanup"})
        objs = [{"Key": key}] + [{"Key": seg_key(key, i)} for i in range(n)]
        s3.delete_objects(Bucket=BUCKET, Delete={"Objects": objs, "Quiet": True})
        return _resp(200, {"deleted": len(objs)})
    return _resp(400, {"error": "bad action"})
