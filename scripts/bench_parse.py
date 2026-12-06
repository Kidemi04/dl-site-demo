#!/usr/bin/env python3
"""实测不同 YouTube player_client 组合的解析耗时与可用格式（只用标准库）。

用法：
    PATH=~/.deno/bin:$PATH venv/bin/python scripts/bench_parse.py <url>
示例：
    PATH=~/.deno/bin:$PATH venv/bin/python scripts/bench_parse.py https://www.youtube.com/watch?v=jNQXAC9IVRw
"""
import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
DEFAULT_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
DEFAULT_CLIENTS = "default,tv,web_safari,tv;web_safari,mweb,android_vr"


def _is_upscaled(fmt: dict) -> bool:
    fid = str(fmt.get("format_id") or "")
    note = str(fmt.get("format_note") or "").lower()
    return fid.endswith("-sr") or "upscal" in note


def _summarize_formats(raw_stdout: str) -> tuple[int, int, str]:
    try:
        info = json.loads(raw_stdout)
    except (ValueError, TypeError):
        return 0, 0, "-"
    formats = info.get("formats") or []
    native_vids = [
        f for f in formats
        if f.get("height") and f.get("vcodec") not in (None, "none") and not _is_upscaled(f)
    ]
    max_h = max((int(f.get("height") or 0) for f in native_vids), default=0)
    if not max_h:
        return len(formats), 0, "no"
    has_avc1 = any(
        str(f.get("vcodec") or "").startswith("avc")
        for f in native_vids
        if int(f.get("height") or 0) == max_h
    )
    return len(formats), max_h, ("yes" if has_avc1 else "no")


def main() -> int:
    ap = argparse.ArgumentParser(description="Benchmark yt-dlp YouTube player_client parse latency")
    ap.add_argument("urls", nargs="*", default=[DEFAULT_URL], help="YouTube URL(s) to benchmark")
    ap.add_argument("--ytdlp", default=str(BASE / "venv" / "bin" / "yt-dlp"), help="Path to yt-dlp binary")
    ap.add_argument("--cookies", default=str(BASE / "youtube_cookies.txt"), help="Path to YouTube cookies file")
    ap.add_argument("--clients", default=DEFAULT_CLIENTS, help="Comma-separated client specs (use ';' inside multi-client)")
    ap.add_argument("--gap", type=float, default=3.0, help="Seconds to sleep between calls")
    ap.add_argument("--timeout", type=int, default=180, help="Per-call subprocess timeout in seconds")
    args = ap.parse_args()

    cookies_path = Path(args.cookies) if args.cookies else None
    use_cookies = bool(cookies_path and cookies_path.is_file())
    clients = [c.strip() for c in args.clients.split(",") if c.strip()]
    total_runs = len(args.urls) * len(clients)
    run_idx = 0

    for url in args.urls:
        print(f"\nURL: {url}")
        print(f"{'client':<18} {'secs':>7} {'rc':>4} {'formats':>8} {'max_h':>7} {'avc1@max':>9}")
        print("-" * 58)
        for spec in clients:
            run_idx += 1
            cmd = [args.ytdlp, "--use-extractors", "default,-generic", "-J", "--no-warnings", "--no-playlist"]
            if use_cookies:
                cmd += ["--cookies", str(cookies_path)]
            if spec != "default":
                cmd += ["--extractor-args", f"youtube:player_client={spec.replace(';', ',')}"]
            cmd.append(url)

            t0 = time.monotonic()
            try:
                p = subprocess.run(cmd, capture_output=True, text=True, timeout=args.timeout)
                elapsed = time.monotonic() - t0
                rc = p.returncode
                n_fmt, max_h, has_avc = _summarize_formats(p.stdout) if rc == 0 else (0, 0, "-")
            except subprocess.TimeoutExpired:
                elapsed = time.monotonic() - t0
                rc, n_fmt, max_h, has_avc = -1, 0, 0, "timeout"
            except OSError as e:
                print(f"Failed to invoke {args.ytdlp}: {e}", file=sys.stderr)
                return 2

            label = spec.replace(";", ",")
            h_str = f"{max_h}p" if max_h else "-"
            print(f"{label:<18} {elapsed:>6.2f}s {rc:>4} {n_fmt:>8} {h_str:>7} {has_avc:>9}", flush=True)

            if run_idx < total_runs and args.gap > 0:
                time.sleep(args.gap)
    return 0


if __name__ == "__main__":
    sys.exit(main())
