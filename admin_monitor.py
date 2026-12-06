"""管理员监控数据采集与 fail2ban 受控操作（dl-site 里程碑 3）。"""
import datetime
import ipaddress
import json
import os
import platform
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

_AUTH_LINE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+([A-Z0-9_-]+)(.*)$")
_AUTH_IP_RE = re.compile(r"\bip=([^\s]+)")
_EGRESS_LINE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})\s+\d{2}:\d{2}:\d{2}\s+当日出站\s+([0-9]+(?:\.[0-9]+)?)\s+GiB.*?累计\s+([0-9]+(?:\.[0-9]+)?)\s+GiB"
)
_FAIL_EVENTS = frozenset({"AUTH-FAIL", "AUTH-LOCK", "WEBAUTHN-FAIL", "WEBAUTHN-UNKNOWN", "PASSWORD-CHANGE-FAIL"})
_OK_EVENTS = frozenset({"AUTH-OK", "WEBAUTHN-OK"})


def _read_tail_lines(path: Path, max_bytes: int = 131_072) -> list[str]:
    if not path.is_file():
        return []
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
                raw = f.read()
                nl = raw.find(b"\n")
                if nl >= 0:
                    raw = raw[nl + 1:]
            else:
                raw = f.read()
        return raw.decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []


def parse_auth_log(auth_log: Path, now: float | None = None, limit: int = 30) -> dict:
    """解析 logs/auth.log 最近 24 小时统计与最新事件流。"""
    now_ts = time.time() if now is None else float(now)
    cutoff = now_ts - 86400
    fail_24h = 0
    lock_24h = 0
    ok_24h = 0
    breaker_24h = 0
    fail_by_ip: dict[str, int] = {}
    events: list[dict] = []

    for line in _read_tail_lines(auth_log):
        m = _AUTH_LINE_RE.match(line.strip())
        if not m:
            continue
        ts_str, ev, rest = m.group(1), m.group(2), m.group(3).strip()
        try:
            ts = datetime.datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S").timestamp()
        except ValueError:
            continue
        ip_m = _AUTH_IP_RE.search(rest)
        ip = ip_m.group(1) if ip_m else ""
        if ts >= cutoff:
            if ev in _FAIL_EVENTS:
                fail_24h += 1
                if ip:
                    fail_by_ip[ip] = fail_by_ip.get(ip, 0) + 1
            if ev == "AUTH-LOCK":
                lock_24h += 1
            elif ev in _OK_EVENTS:
                ok_24h += 1
            elif ev == "COOKIES-BREAKER":
                breaker_24h += 1
        events.append({"ts": ts_str, "event": ev, "ip": ip, "detail": rest})

    top_ips = [
        {"ip": ip, "count": cnt}
        for ip, cnt in sorted(fail_by_ip.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
    ]
    return {
        "fail_24h": fail_24h,
        "lock_24h": lock_24h,
        "ok_24h": ok_24h,
        "breaker_24h": breaker_24h,
        "top_fail_ips": top_ips,
        "recent": list(reversed(events[-limit:])),
    }


def parse_fail2ban_status_output(text: str, jail: str = "dl-site") -> dict:
    """解析 fail2ban-client status <jail> 输出。"""
    def _int(pattern: str) -> int:
        m = re.search(pattern, text)
        return int(m.group(1)) if m else 0

    m_ips = re.search(r"Banned IP list:\s*(.*)", text)
    banned_ips = [tok.strip() for tok in (m_ips.group(1).split() if m_ips else []) if tok.strip()]
    return {
        "available": True,
        "jail": jail,
        "currently_failed": _int(r"Currently failed:\s*(\d+)"),
        "total_failed": _int(r"Total failed:\s*(\d+)"),
        "currently_banned": _int(r"Currently banned:\s*(\d+)"),
        "total_banned": _int(r"Total banned:\s*(\d+)"),
        "banned_ips": banned_ips,
        "reason": "",
    }


def _unavail_f2b(jail: str, reason: str) -> dict:
    return {
        "available": False,
        "jail": jail,
        "currently_failed": 0,
        "total_failed": 0,
        "currently_banned": 0,
        "total_banned": 0,
        "banned_ips": [],
        "reason": reason,
    }


def get_fail2ban_status(jail: str = "dl-site", ctl_cmd: list[str] | None = None) -> dict:
    """读取 fail2ban 实时封禁状态（非 Linux 或未配 sudoers 时优雅降级）。"""
    if ctl_cmd is None:
        if os.name != "posix":
            return _unavail_f2b(jail, "linux_only")
        ctl = Path("/usr/local/bin/dl-fail2ban-ctl")
        cmd = ["sudo", "-n", str(ctl), "status"] if ctl.exists() else ["fail2ban-client", "status", jail]
    else:
        cmd = ctl_cmd

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
    except FileNotFoundError:
        return _unavail_f2b(jail, "not_installed")
    except Exception as e:
        return _unavail_f2b(jail, str(e)[:120])

    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()
        low = err.lower()
        if "password is required" in low or "not allowed" in low or "sudo" in low:
            return _unavail_f2b(jail, "sudo_not_configured")
        if "no such file" in low or "not found" in low or "failed to access socket" in low:
            return _unavail_f2b(jail, "not_running")
        return _unavail_f2b(jail, err[-120:] or "unavailable")
    return parse_fail2ban_status_output(res.stdout or "", jail=jail)


def unban_fail2ban_ip(ip: str, jail: str = "dl-site", ctl_cmd: list[str] | None = None) -> str:
    """严格校验 IP 后解除 fail2ban 封禁。"""
    raw = str(ip or "").strip()
    if not raw or raw.startswith("-"):
        raise ValueError("invalid_ip")
    try:
        norm_ip = str(ipaddress.ip_address(raw))
    except ValueError as e:
        raise ValueError("invalid_ip") from e

    if ctl_cmd is None:
        if os.name != "posix":
            raise RuntimeError("fail2ban is only available on Linux")
        ctl = Path("/usr/local/bin/dl-fail2ban-ctl")
        cmd = ["sudo", "-n", str(ctl), "unban", norm_ip] if ctl.exists() else ["fail2ban-client", "set", jail, "unbanip", norm_ip]
    else:
        cmd = [*ctl_cmd, norm_ip]

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
    except FileNotFoundError as e:
        raise RuntimeError("fail2ban is not installed") from e
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()[-160:]
        raise RuntimeError(detail or "fail2ban unban failed")
    return norm_ip


class VrcTrafficStore:
    """按 VRC token 持久化累计播放次数与发送字节数（线程安全）。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._data: dict[str, dict] | None = None

    def _load(self) -> dict[str, dict]:
        if self._data is not None:
            return self._data
        data: dict[str, dict] = {}
        try:
            if self.path.is_file():
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        if isinstance(k, str) and isinstance(v, dict):
                            data[k] = {
                                "hits": int(v.get("hits") or 0),
                                "bytes": int(v.get("bytes") or 0),
                                "last_at": int(v.get("last_at") or 0),
                            }
        except Exception:
            data = {}
        self._data = data
        return self._data

    def _save(self, data: dict[str, dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        try:
            tmp.chmod(0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)

    def record(self, token: str, bytes_sent: int, *, count_hit: bool = True) -> None:
        if not token or bytes_sent < 0:
            return
        with self._lock:
            data = self._load()
            entry = data.setdefault(token, {"hits": 0, "bytes": 0, "last_at": 0})
            if count_hit or entry["hits"] == 0:
                entry["hits"] += 1
            entry["bytes"] += int(bytes_sent)
            entry["last_at"] = int(time.time())
            try:
                self._save(data)
            except OSError:
                pass

    def snapshot(self) -> dict[str, dict]:
        with self._lock:
            return {k: dict(v) for k, v in self._load().items()}

    def prune(self, active_tokens: set[str], max_age_s: int = 7 * 86400) -> int:
        now = int(time.time())
        with self._lock:
            data = self._load()
            before = len(data)
            kept = {
                k: v for k, v in data.items()
                if k in active_tokens or (now - int(v.get("last_at") or 0) < max_age_s)
            }
            if len(kept) != before:
                self._data = kept
                try:
                    self._save(kept)
                except OSError:
                    pass
            return before - len(kept)


def parse_egress_log(egress_log: Path, alert_log: Path, days: int = 14) -> dict:
    """解析 scripts/egress_daily.sh 生成的 egress.log 与告警文件。"""
    by_day: dict[str, dict] = {}
    for line in _read_tail_lines(egress_log):
        m = _EGRESS_LINE_RE.match(line.strip())
        if not m:
            continue
        day, gib_s, cum_s = m.group(1), m.group(2), m.group(3)
        try:
            gib = float(gib_s)
            cum = float(cum_s)
        except ValueError:
            continue
        by_day[day] = {"date": day, "gib": round(gib, 2), "cumulative_gib": round(cum, 1), "alert": gib > 10.0}

    ordered = [by_day[d] for d in sorted(by_day.keys())[-days:]]
    latest_gib = ordered[-1]["gib"] if ordered else 0.0
    cumulative_gib = ordered[-1]["cumulative_gib"] if ordered else 0.0
    alerts = [ln.strip() for ln in _read_tail_lines(alert_log) if ln.strip()][-10:]
    return {
        "daily": ordered,
        "latest_gib": latest_gib,
        "cumulative_gib": cumulative_gib,
        "alerts": list(reversed(alerts)),
    }


def read_nic_bytes(iface: str | None = None) -> dict:
    """读取 Linux /sys/class/net/<iface>/statistics 的累计收发字节数。"""
    net_dir = Path("/sys/class/net")
    if os.name != "posix" or not net_dir.is_dir():
        return {"available": False, "iface": "", "rx_bytes": 0, "tx_bytes": 0}
    target = iface
    if not target:
        if (net_dir / "ens5").is_dir():
            target = "ens5"
        else:
            cands = sorted(p.name for p in net_dir.iterdir() if p.is_dir() and p.name != "lo")
            target = cands[0] if cands else ""
    if not target:
        return {"available": False, "iface": "", "rx_bytes": 0, "tx_bytes": 0}
    stats = net_dir / target / "statistics"
    try:
        rx = int((stats / "rx_bytes").read_text().strip())
        tx = int((stats / "tx_bytes").read_text().strip())
        return {"available": True, "iface": target, "rx_bytes": rx, "tx_bytes": tx}
    except Exception:
        return {"available": False, "iface": target, "rx_bytes": 0, "tx_bytes": 0}


def dir_usage(path: Path) -> dict:
    total = 0
    files = 0
    if not path.is_dir():
        return {"bytes": 0, "files": 0}
    for root, _, filenames in os.walk(path):
        for fn in filenames:
            try:
                st = (Path(root) / fn).stat()
                total += st.st_size
                files += 1
            except OSError:
                continue
    return {"bytes": total, "files": files}


def collect_storage(
    dl_dir: Path,
    vrc_dir: Path,
    work_dir: Path,
    logs_dir: Path,
    min_free_bytes: int,
    vrc_links: list[dict],
    traffic_map: dict[str, dict],
) -> dict:
    usage = shutil.disk_usage(dl_dir)
    enriched = []
    for item in vrc_links:
        tok = item.get("token") or ""
        t = traffic_map.get(tok) or {}
        enriched.append({
            **item,
            "hits": int(t.get("hits") or 0),
            "bytes_served": int(t.get("bytes") or 0),
        })
    return {
        "disk": {
            "total": usage.total,
            "used": usage.used,
            "free": usage.free,
            "used_pct": round(usage.used / max(usage.total, 1) * 100, 1),
            "min_free_bytes": min_free_bytes,
            "low_space": usage.free < min_free_bytes,
        },
        "dirs": {
            "vrc": dir_usage(vrc_dir),
            "downloads": dir_usage(dl_dir),
            "work": dir_usage(work_dir),
            "logs": dir_usage(logs_dir),
        },
        "vrc_links": enriched,
    }


def collect_system(
    started_at: float,
    version: str,
    jobs: dict,
    workers: int,
    transcode_backend: str,
    lambda_concurrency: int,
    guest_lambda_used: int,
    guest_lambda_limit: int,
    integrations: dict,
) -> dict:
    load = {"available": False, "load1": 0.0, "load5": 0.0, "load15": 0.0, "cpus": os.cpu_count() or 1}
    load_p = Path("/proc/loadavg")
    if load_p.is_file():
        try:
            parts = load_p.read_text().split()
            load.update(available=True, load1=float(parts[0]), load5=float(parts[1]), load15=float(parts[2]))
        except Exception:
            pass

    mem = {"available": False, "total": 0, "used": 0, "available_bytes": 0, "swap_total": 0, "swap_used": 0}
    mem_p = Path("/proc/meminfo")
    if mem_p.is_file():
        try:
            kv = {}
            for ln in mem_p.read_text().splitlines():
                k, _, rest = ln.partition(":")
                num = rest.strip().split()[0] if rest.strip() else "0"
                kv[k] = int(num) * 1024
            total = kv.get("MemTotal", 0)
            avail = kv.get("MemAvailable", kv.get("MemFree", 0))
            sw_total = kv.get("SwapTotal", 0)
            sw_free = kv.get("SwapFree", 0)
            mem.update(
                available=total > 0,
                total=total,
                available_bytes=avail,
                used=max(0, total - avail),
                swap_total=sw_total,
                swap_used=max(0, sw_total - sw_free),
            )
        except Exception:
            pass

    active = sum(1 for j in jobs.values() if j.get("status") in ("downloading", "merging"))
    queued = sum(1 for j in jobs.values() if j.get("status") == "queued")
    return {
        "platform": platform.system(),
        "python": platform.python_version(),
        "uptime_s": max(0, int(time.time() - started_at)),
        "version": version,
        "load": load,
        "memory": mem,
        "queue": {"active": active, "queued": queued, "workers": workers},
        "transcode": {
            "backend": transcode_backend,
            "lambda_concurrency": lambda_concurrency,
            "guest_lambda_used": guest_lambda_used,
            "guest_lambda_limit": guest_lambda_limit,
        },
        "integrations": integrations,
    }
