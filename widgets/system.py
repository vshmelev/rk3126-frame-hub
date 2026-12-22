"""Raspberry Pi system health, temperature history, and service status backend (pure stdlib)."""

from __future__ import annotations

import os
import platform
import shutil
import socket
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

THERMAL_FILE = Path("/sys/class/thermal/thermal_zone0/temp")
CPUFREQ_FILE = Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq")
UPTIME_FILE = Path("/proc/uptime")
MEMINFO_FILE = Path("/proc/meminfo")
WIRELESS_FILE = Path("/proc/net/wireless")
READSB_STATS_FILE = Path("/run/readsb/stats.json")

SYSTEM_SERVICES = ("readsb", "fr24feed")
USER_SERVICES = ("frame-hub.service", "homeassistant.service")

SERVICE_META = {
    "frame-hub.service": {"label": "Frame Hub", "port": 8081, "desc": "Дашборд и API"},
    "homeassistant.service": {"label": "Home Assistant", "port": 8123, "desc": "Умный дом"},
    "readsb": {"label": "readsb (ADS-B)", "port": 30005, "desc": "Приёмник 1090 МГц"},
    "fr24feed": {"label": "FR24 Feeder", "port": 8754, "desc": "Фидер Flightradar24"},
}


def _decode_throttled(raw_hex: str | None) -> dict[str, Any]:
    if not raw_hex:
        return {"raw": None, "ok": True, "label": "Недоступно", "issues": []}
    try:
        val = int(str(raw_hex).strip(), 16)
    except ValueError:
        return {"raw": str(raw_hex), "ok": True, "label": "Неизвестно", "issues": []}

    issues: list[str] = []
    if val & (1 << 0):
        issues.append("Просадка питания")
    if val & (1 << 1):
        issues.append("Снижена частота")
    if val & (1 << 2):
        issues.append("Троттлинг сейчас")
    if val & (1 << 3):
        issues.append("Предел температуры")

    hist: list[str] = []
    if not issues:
        if val & (1 << 16):
            hist.append("была просадка питания")
        if val & (1 << 17):
            hist.append("было снижение частоты")
        if val & (1 << 18):
            hist.append("был троттлинг")
        if val & (1 << 19):
            hist.append("был перегрев")

    ok = len(issues) == 0
    if issues:
        label = " · ".join(issues)
    elif hist:
        label = "Норма (" + ", ".join(hist) + ")"
    else:
        label = "Норма"
    return {
        "raw": hex(val),
        "ok": ok,
        "has_history": len(hist) > 0,
        "label": label,
        "issues": issues,
        "history": hist,
    }


def _run_cmd(args: list[str], timeout: float = 2.0) -> str:
    try:
        out = subprocess.check_output(args, stderr=subprocess.DEVNULL, timeout=timeout)
        return out.decode("utf-8", errors="ignore").strip()
    except Exception:
        return ""


def _read_temp_c() -> float | None:
    if THERMAL_FILE.is_file():
        try:
            raw = int(THERMAL_FILE.read_text(encoding="utf-8").strip())
            if raw > 1000:
                return round(raw / 1000.0, 1)
            return round(float(raw), 1)
        except Exception:
            pass
    out = _run_cmd(["vcgencmd", "measure_temp"], timeout=1.5)
    if "temp=" in out:
        try:
            val = out.split("temp=", 1)[1].split("'", 1)[0].strip()
            return round(float(val), 1)
        except Exception:
            pass
    return None


def _read_cpu_mhz() -> int | None:
    if CPUFREQ_FILE.is_file():
        try:
            khz = int(CPUFREQ_FILE.read_text(encoding="utf-8").strip())
            return round(khz / 1000.0)
        except Exception:
            pass
    out = _run_cmd(["vcgencmd", "measure_clock", "arm"], timeout=1.5)
    if "=" in out:
        try:
            hz = int(out.split("=", 1)[1].strip())
            return round(hz / 1_000_000.0)
        except Exception:
            pass
    return None


def _read_uptime_sec() -> int | None:
    if UPTIME_FILE.is_file():
        try:
            return int(float(UPTIME_FILE.read_text(encoding="utf-8").split()[0]))
        except Exception:
            pass
    return None


def _read_mem() -> dict[str, Any]:
    data: dict[str, int] = {}
    if MEMINFO_FILE.is_file():
        try:
            for line in MEMINFO_FILE.read_text(encoding="utf-8").splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[0].endswith(":"):
                    data[parts[0][:-1]] = int(parts[1])  # kB
        except Exception:
            pass
    total_kb = data.get("MemTotal", 0)
    avail_kb = data.get("MemAvailable", data.get("MemFree", 0))
    used_kb = max(0, total_kb - avail_kb)
    pct = round((used_kb / total_kb) * 100.0, 1) if total_kb > 0 else None
    swap_total = data.get("SwapTotal", 0)
    swap_free = data.get("SwapFree", 0)
    return {
        "total_mb": round(total_kb / 1024.0) if total_kb else None,
        "used_mb": round(used_kb / 1024.0) if total_kb else None,
        "avail_mb": round(avail_kb / 1024.0) if avail_kb else None,
        "pct": pct,
        "swap_used_mb": round(max(0, swap_total - swap_free) / 1024.0) if swap_total else 0,
        "swap_total_mb": round(swap_total / 1024.0) if swap_total else 0,
    }


def _read_disk() -> dict[str, Any]:
    try:
        du = shutil.disk_usage("/")
        pct = round((du.used / du.total) * 100.0, 1) if du.total else None
        return {
            "total_gb": round(du.total / (1024 ** 3), 1),
            "used_gb": round(du.used / (1024 ** 3), 1),
            "free_gb": round(du.free / (1024 ** 3), 1),
            "pct": pct,
        }
    except Exception:
        return {"total_gb": None, "used_gb": None, "free_gb": None, "pct": None}


def _read_wifi() -> dict[str, Any]:
    if not WIRELESS_FILE.is_file():
        return {"iface": None, "signal_dbm": None, "quality_pct": None}
    try:
        lines = WIRELESS_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()
        for line in lines[2:]:
            if ":" not in line:
                continue
            iface, rest = line.split(":", 1)
            cols = rest.split()
            if len(cols) >= 3:
                qual_raw = float(cols[1].rstrip("."))
                sig_raw = float(cols[2].rstrip("."))
                return {
                    "iface": iface.strip(),
                    "signal_dbm": round(sig_raw) if sig_raw < 0 else None,
                    "quality_pct": round(min(100.0, max(0.0, qual_raw / 70.0 * 100.0))),
                }
    except Exception:
        pass
    return {"iface": None, "signal_dbm": None, "quality_pct": None}


def _read_local_ip() -> str | None:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
        finally:
            s.close()
        return ip if ip and not ip.startswith("127.") else None
    except Exception:
        return None


def _read_readsb_mps() -> float | None:
    if not READSB_STATS_FILE.is_file():
        return None
    try:
        import json
        d = json.loads(READSB_STATS_FILE.read_text(encoding="utf-8", errors="ignore"))
        msgs = (d.get("last1min") or {}).get("messages")
        if isinstance(msgs, (int, float)):
            return round(float(msgs) / 60.0, 1)
    except Exception:
        pass
    return None


def _read_services() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    mps = _read_readsb_mps()

    for name in SYSTEM_SERVICES:
        st = _run_cmd(["systemctl", "is-active", name], timeout=1.5) or "unknown"
        meta = SERVICE_META.get(name, {})
        item: dict[str, Any] = {
            "id": name,
            "label": meta.get("label", name),
            "desc": meta.get("desc", ""),
            "port": meta.get("port"),
            "state": st,
            "active": st == "active",
            "extra": f"{mps} msg/s" if name == "readsb" and mps is not None and st == "active" else "",
        }
        out.append(item)

    for name in USER_SERVICES:
        st = _run_cmd(["systemctl", "--user", "is-active", name], timeout=1.5) or "unknown"
        meta = SERVICE_META.get(name, {})
        out.append({
            "id": name,
            "label": meta.get("label", name),
            "desc": meta.get("desc", ""),
            "port": meta.get("port"),
            "state": st,
            "active": st == "active",
            "extra": "",
        })
    return out


class SystemService:
    def __init__(self, sample_interval_sec: float = 60.0, max_points: int = 1440) -> None:
        self._sample_interval = sample_interval_sec
        self._lock = threading.Lock()
        self._temp_history: deque[tuple[float, float]] = deque(maxlen=max_points)
        self._cache_ts = 0.0
        self._cache_data: dict[str, Any] | None = None
        self._sampler_started = False
        self._record_sample()
        self._start_sampler()

    def _start_sampler(self) -> None:
        if self._sampler_started:
            return
        self._sampler_started = True
        t = threading.Thread(target=self._sampler_loop, daemon=True)
        t.start()

    def _record_sample(self) -> None:
        tc = _read_temp_c()
        if tc is not None:
            now = time.time()
            with self._lock:
                self._temp_history.append((now, tc))

    def _sampler_loop(self) -> None:
        while True:
            time.sleep(self._sample_interval)
            try:
                self._record_sample()
            except Exception:
                pass

    def _compact_history(self, max_pts: int = 72) -> dict[str, Any]:
        with self._lock:
            raw = list(self._temp_history)
        if not raw:
            return {"points": [], "min_c": None, "max_c": None, "avg_c": None}
        vals = [p[1] for p in raw]
        if len(raw) > max_pts:
            step = len(raw) / float(max_pts)
            pts: list[list[float]] = []
            for i in range(max_pts):
                chunk = raw[int(i * step):max(int(i * step) + 1, int((i + 1) * step))]
                avg_t = sum(p[0] for p in chunk) / len(chunk)
                avg_v = sum(p[1] for p in chunk) / len(chunk)
                pts.append([round(avg_t, 0), round(avg_v, 1)])
        else:
            pts = [[round(t, 0), round(v, 1)] for t, v in raw]
        return {
            "points": pts,
            "min_c": round(min(vals), 1),
            "max_c": round(max(vals), 1),
            "avg_c": round(sum(vals) / len(vals), 1),
        }

    def get_snapshot(self, *, force: bool = False) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            if not force and self._cache_data is not None and (now - self._cache_ts) < 10.0:
                return self._cache_data

        temp_c = _read_temp_c()
        if temp_c is not None:
            with self._lock:
                if not self._temp_history or (now - self._temp_history[-1][0]) >= 55.0:
                    self._temp_history.append((now, temp_c))

        thr_raw = _run_cmd(["vcgencmd", "get_throttled"], timeout=1.5)
        if "=" in thr_raw:
            thr_raw = thr_raw.split("=", 1)[1].strip()
        throttled = _decode_throttled(thr_raw or None)

        try:
            l1, l5, l15 = os.getloadavg()
            load = {"m1": round(l1, 2), "m5": round(l5, 2), "m15": round(l15, 2)}
        except Exception:
            load = {"m1": None, "m5": None, "m15": None}

        mem = _read_mem()
        disk = _read_disk()
        wifi = _read_wifi()
        services = _read_services()
        hist = self._compact_history()

        # Determine quiet health alert state
        issues: list[str] = []
        level = "ok"
        if temp_c is not None:
            if temp_c >= 75.0:
                level = "crit"
                issues.append(f"Перегрев CPU ({temp_c}°C)")
            elif temp_c >= 65.0:
                if level == "ok":
                    level = "warn"
                issues.append(f"Высокая температура ({temp_c}°C)")
        if not throttled["ok"]:
            level = "crit"
            issues.append(throttled["label"])
        if disk["pct"] is not None and disk["pct"] >= 85.0:
            if level == "ok":
                level = "warn"
            issues.append(f"Диск заполнен на {disk['pct']}%")
        down_svcs = [s["label"] for s in services if not s["active"]]
        if down_svcs:
            level = "crit"
            issues.append("Остановлены: " + ", ".join(down_svcs))

        snap: dict[str, Any] = {
            "timestamp": int(now),
            "hostname": socket.gethostname(),
            "ip": _read_local_ip(),
            "kernel": platform.release(),
            "python": platform.python_version(),
            "cpu_count": os.cpu_count() or 1,
            "temp_c": temp_c,
            "cpu_mhz": _read_cpu_mhz(),
            "throttled": throttled,
            "uptime_sec": _read_uptime_sec(),
            "load": load,
            "mem": mem,
            "disk": disk,
            "wifi": wifi,
            "services": services,
            "temp_history": hist,
            "alert": {
                "level": level,
                "issues": issues,
                "has_alert": level != "ok",
            },
        }
        with self._lock:
            self._cache_ts = now
            self._cache_data = snap
        return snap
