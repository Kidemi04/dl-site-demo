#!/usr/bin/env python3
"""MediaMTX runOnReady：H.264 原样转发，只把 AAC 音频转成 WMF 可播放的 PCM。"""
import base64
import json
import os
import re
import signal
import subprocess
import sys
import urllib.request


def main():
    path = os.environ.get("MTX_PATH", "")
    if not re.fullmatch(r"in/[a-f0-9]{48}", path):
        return 1
    secret = os.environ.get("DL_LIVE_AUTH_SECRET", "")
    if not re.fullmatch(r"[a-f0-9]{64}", secret):
        return 1
    address = os.environ.get("DL_LIVE_AUTH_URL", "http://127.0.0.1:8081/api/live")
    # 地址由部署配置提供，不接受媒体客户端传来的任意 URL。
    from urllib.parse import urlsplit
    if urlsplit(address).hostname not in {"127.0.0.1", "::1"}:
        return 1
    auth = base64.b64encode(("live-auth:" + secret).encode()).decode()
    req = urllib.request.Request(address + "/_bridge", json.dumps({"path": path}).encode(),
                                 {"Content-Type": "application/json", "Authorization": "Basic " + auth})
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=5) as response:
            targets = json.load(response)
        args = [os.environ.get("DL_LIVE_FFMPEG", "ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "quiet",
                "-rtsp_transport", "tcp", "-i", targets["input"],
                "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "copy",
                "-c:a", "pcm_s16be", "-ar", "48000", "-ac", "2",
                "-f", "rtsp", "-rtsp_transport", "tcp", targets["output"]]
        child = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        def stop(_signum, _frame):
            child.terminate()
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        try:
            return child.wait()
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
    except Exception:
        # 异常文本和 ffmpeg stderr 可能含内部 URL / 密钥，不写入日志。
        print("Live audio bridge failed; check service configuration and input codecs.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
