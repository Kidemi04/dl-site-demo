#!/usr/bin/env python3
"""仅生成直播配置，不安装软件、不改防火墙、不启动服务。"""
import argparse
import json
import os
from pathlib import Path
import re
import secrets
import sys

import yaml


VERSION = "1.21.2"


def config(app_dir, secret, host, *, app_port=8081, rtmp_port=1935, rtsp_port=8554, api_port=9997,
           readers=4, python=None, admin_only=False):
    # 生产主机路径不得带空白，避免 systemd/runOnReady 的多层 shell 解析。
    python = python or str(app_dir / "venv/bin/python")
    if re.search(r"[\s'\"$`;]", str(app_dir)) or re.search(r"[\s'\"$`;]", python):
        raise ValueError("Use an application directory and Python path without spaces or shell metacharacters")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", host):
        raise ValueError("Host must be a DNS name or IPv4 address, without scheme or port")
    if any(not 1024 <= p <= 65535 for p in (app_port, rtmp_port, rtsp_port, api_port)):
        raise ValueError("Ports must be between 1024 and 65535")
    if len({app_port, rtmp_port, rtsp_port, api_port}) != 4:
        raise ValueError("Ports must be distinct")
    if not 1 <= readers <= 20:
        raise ValueError("Readers must be between 1 and 20")
    address = f"http://127.0.0.1:{app_port}/api/live"
    env = {
        "DL_LIVE_ENABLED": "1", "DL_LIVE_PUBLISH_URL": f"rtmp://{host}:{rtmp_port}",
        "DL_LIVE_PLAYBACK_URL": f"rtspt://{host}:{rtsp_port}",
        "DL_LIVE_API": f"http://127.0.0.1:{api_port}",
        "DL_LIVE_LOCAL_RTSP": f"rtsp://127.0.0.1:{rtsp_port}",
        "DL_LIVE_AUTH_URL": address, "DL_LIVE_AUTH_SECRET": secret,
        "DL_LIVE_MAX_CHANNELS": "1", "DL_LIVE_MAX_READERS": str(readers), "DL_LIVE_SESSION_HOURS": "4",
    }
    if admin_only:
        env["DL_LIVE_ADMIN_ONLY"] = "1"
    media = {
        # 路径本身带访问令牌，禁止连接/路径信息进入常规日志。
        "logLevel": "error", "logDestinations": ["stdout"],
        "authMethod": "http", "authHTTPAddress": address.replace("http://", "http://live-auth:" + secret + "@") + "/_auth",
        "authHTTPExclude": [{"action": "api"}],
        "api": True, "apiAddress": f"127.0.0.1:{api_port}",
        "metrics": False, "pprof": False, "playback": False,
        "rtsp": True, "rtspAddress": f":{rtsp_port}", "rtspTransports": ["tcp"],
        "rtmp": True, "rtmpAddress": f":{rtmp_port}",
        "hls": False, "webrtc": False, "srt": False, "moq": False,
        "pathDefaults": {"record": False, "overridePublisher": False},
        "paths": {
            "~^in/[a-f0-9]{48}$": {"maxReaders": 1,
                "runOnReady": python.replace(chr(92), "/") + " " + (app_dir / "scripts/live_bridge.py").as_posix(), "runOnReadyRestart": True},
            "~^live/[a-f0-9]{48}$": {"maxReaders": readers},
        },
    }
    return env, media


def private_write(path, content):
    # O_EXCL 避免误覆盖现有密钥或环境；完整重新配置应备份后显式另选输出目录。
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--app-dir", type=Path, required=True)
    p.add_argument("--host", required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--app-port", type=int, default=8081)
    p.add_argument("--rtmp-port", type=int, default=1935)
    p.add_argument("--rtsp-port", type=int, default=8554)
    p.add_argument("--api-port", type=int, default=9997)
    p.add_argument("--readers", type=int, default=4)
    p.add_argument("--admin-only", action="store_true", help="Only admins may manage or publish channels")
    args = p.parse_args()
    try:
        env, media = config(args.app_dir, secrets.token_hex(32), args.host,
                            app_port=args.app_port, rtmp_port=args.rtmp_port, rtsp_port=args.rtsp_port,
                            api_port=args.api_port, readers=args.readers, admin_only=args.admin_only)
        args.output.mkdir(parents=True, exist_ok=True)
        outputs = [args.output / "live.env", args.output / "mediamtx.yml"]
        if any(path.exists() for path in outputs):
            raise ValueError("Output already exists; back it up and choose a new output directory")
        private_write(outputs[0], "".join(k + "=" + json.dumps(v) + "\n" for k, v in env.items()))
        private_write(outputs[1], yaml.safe_dump(media, sort_keys=False))
    except (ValueError, OSError) as e:
        print("Configuration not written: " + str(e), file=sys.stderr)
        return 1
    print(f"Prepared private live.env and mediamtx.yml for MediaMTX v{VERSION}. No services changed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
