"""部署后冒烟测试：真实访问 B站 / YouTube / Instagram，确认外部依赖（cookies、JS 挑战组件、CDN）还能用。

不经过登录和 HTTP 层（那部分由 auto_deploy.sh 的 /login 健康检查负责），只验证「这台服务器现在能不能下」。
用法（在站点目录里）：venv/bin/python scripts/smoke.py
输出：一行摘要，例如「B站 ✅ 1.0MB · YouTube ✅ 0.6MB · IG ⏭ 未设置」；退出码 0 = 没有失败项。
链接可用环境变量覆盖：SMOKE_YT_URL / SMOKE_BILI_BV / SMOKE_IG_URL（IG 没有稳定的公开测试链接，默认跳过）。
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
os.chdir(BASE)

import requests  # noqa: E402

import app  # noqa: E402

YT_URL = os.environ.get("SMOKE_YT_URL", "https://www.youtube.com/watch?v=jNQXAC9IVRw")   # Me at the zoo，19 秒
BILI_BV = os.environ.get("SMOKE_BILI_BV", "BV1xx411c7mD")
IG_URL = os.environ.get("SMOKE_IG_URL", "")


def _mb(n: int) -> str:
    return f"{n / 1048576:.1f}MB"


def check_bili() -> str:
    meta = app.bili_fetch_meta(BILI_BV)
    v, _ = app.bili_pick_streams(app.bili_fetch_playurl(BILI_BV, meta["cid"]), 360, False)
    # 只拉前 1MB：验证 playurl + CDN 可用即可，不必整段下载
    r = requests.get(v["baseUrl"], headers={**app.BILI_HEADERS, "Range": "bytes=0-1048575"}, timeout=30)
    if r.status_code not in (200, 206) or len(r.content) < 10000:
        raise RuntimeError(f"CDN HTTP {r.status_code}，{len(r.content)} 字节")
    return _mb(len(r.content))


def check_ytdlp(url: str, cookies: Path) -> str:
    with tempfile.TemporaryDirectory(prefix="dl-smoke-") as d, app.cookies_temp_copy(cookies) as ck:
        args = [app.YTDLP, *app.YTDLP_SAFE, "-q", "--no-warnings", "--no-playlist", "--no-mtime",
                "-f", "18/b[height<=360]/wv*+wa/w", "-o", str(Path(d) / "%(id)s.%(ext)s")]
        if ck:
            args += ["--cookies", str(ck)]
        p = subprocess.run(args + [url], capture_output=True, timeout=180)
        size = sum(f.stat().st_size for f in Path(d).iterdir() if f.is_file())
        if p.returncode != 0 or size == 0:
            lines = p.stderr.decode(errors="replace").strip().splitlines()
            raise RuntimeError((lines[-1] if lines else f"yt-dlp 退出码 {p.returncode}")[:160])
        return _mb(size)


def main() -> int:
    checks = [("B站", check_bili),
              ("YouTube", lambda: check_ytdlp(YT_URL, app.YT_COOKIES)),
              ("IG", (lambda: check_ytdlp(IG_URL, app.IG_COOKIES)) if IG_URL else None)]
    parts, failed = [], 0
    for name, fn in checks:
        if fn is None:
            parts.append(f"{name} ⏭ 未设置")
            continue
        try:
            parts.append(f"{name} ✅ {fn()}")
        except Exception as e:
            failed += 1
            parts.append(f"{name} ❌ {str(e)[:160]}")
    print(" · ".join(parts))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
