#!/usr/bin/env python3
"""Lightweight local hub server for the Wozinsky WRC-32 photo frame dashboard.

Serves:
  - /                    Dashboard UI (1280x800 frame)
  - /tasks               Mobile-friendly task manager for phone
  - /manifest.webmanifest PWA manifest
  - /api/tasks           GET, POST
  - /api/tasks/<id>      PATCH, DELETE
  - /api/tasks/clear-done POST
  - /api/radar           GET (auto-switches from demo to live dump1090/readsb)
  - /api/health          GET

Uses only Python 3 standard library.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
TASKS_FILE = DATA_DIR / "tasks.json"
LOCATION_CACHE_FILE = DATA_DIR / "location_cache.json"

LOCATION_TTL_SECONDS = 12 * 60 * 60  # refresh IP geolocation every 12h
MAX_RADAR_KM = float(os.environ.get("FRAME_HUB_RADAR_KM", "110.0"))

HOST = os.environ.get("FRAME_HUB_HOST", "0.0.0.0")
PORT = int(os.environ.get("FRAME_HUB_PORT", "8081"))

ENV_LAT = os.environ.get("FRAME_HUB_LAT")
ENV_LON = os.environ.get("FRAME_HUB_LON")
ENV_CITY = os.environ.get("FRAME_HUB_CITY")
ENV_TZ = os.environ.get("FRAME_HUB_TZ")

IP_GEO_LANG = os.environ.get("FRAME_HUB_LANG", "ru")

AIRCRAFT_FILES = (
    Path("/run/readsb/aircraft.json"),
    Path("/run/dump1090-fa/aircraft.json"),
    Path("/run/dump1090-mutability/aircraft.json"),
    Path("/var/run/dump1090-fa/aircraft.json"),
    Path("/usr/lib/fr24/public_html/data/aircraft.json"),
)
AIRCRAFT_URLS = (
    "http://127.0.0.1:8080/data/aircraft.json",
    "http://127.0.0.1/dump1090/data/aircraft.json",
)
FR24_MONITOR_URL = "http://127.0.0.1:8754/monitor.json"

MAX_TASK_LEN = 140
MAX_TASKS_STORED = 200


def detect_system_timezone() -> str:
    """Best-effort OS timezone name fallback."""
    etc_tz = Path("/etc/timezone")
    if etc_tz.is_file():
        name = etc_tz.read_text(encoding="utf-8", errors="ignore").strip()
        if name:
            try:
                ZoneInfo(name)
                return name
            except Exception:
                pass
    try:
        link = Path("/etc/localtime").resolve()
        parts = link.parts
        if "zoneinfo" in parts:
            idx = parts.index("zoneinfo")
            name = "/".join(parts[idx + 1 :])
            ZoneInfo(name)
            return name
    except Exception:
        pass
    return "UTC"


def safe_zoneinfo(tz_name: str | None) -> ZoneInfo:
    if tz_name:
        try:
            return ZoneInfo(tz_name)
        except Exception:
            pass
    try:
        return ZoneInfo(detect_system_timezone())
    except Exception:
        return ZoneInfo("UTC")


class LocationService:
    """Auto-detects approximate city, coordinates and timezone from the Pi's Wi-Fi IP.

    Individual fields can be overridden with FRAME_HUB_LAT, FRAME_HUB_LON,
    FRAME_HUB_CITY and FRAME_HUB_TZ environment variables. Results are cached
    locally in data/location_cache.json for 12 hours. Never exposes public IP.
    """

    def __init__(self, cache_path: Path) -> None:
        self.cache_path = cache_path
        self.lock = threading.Lock()
        self._config: dict[str, Any] | None = None
        self._fetched_ts = 0.0
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self._load_cache()

    def _load_cache(self) -> None:
        if not self.cache_path.is_file():
            return
        try:
            raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("config"), dict):
                self._config = raw["config"]
                self._fetched_ts = float(raw.get("fetched_ts", 0.0))
        except Exception:
            pass

    def _save_cache(self, cfg: dict[str, Any], ts: float) -> None:
        try:
            tmp = self.cache_path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({"config": cfg, "fetched_ts": ts}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp, self.cache_path)
        except Exception:
            pass

    def _env_fully_specified(self) -> bool:
        return bool(ENV_LAT and ENV_LON and ENV_TZ)

    def _fetch_ip_geo(self) -> dict[str, Any] | None:
        # Provider 1: ipwho.is (HTTPS, no API key)
        try:
            url = f"https://ipwho.is/?lang={IP_GEO_LANG}"
            req = urllib.request.Request(url, headers={"User-Agent": "rk3126-frame-hub/1.0"})
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                d = json.loads(resp.read().decode("utf-8", errors="ignore"))
                tz_obj = d.get("timezone") or {}
                tz_id = tz_obj.get("id") if isinstance(tz_obj, dict) else None
                if d.get("success") and d.get("latitude") is not None and d.get("longitude") is not None:
                    return {
                        "lat": round(float(d["latitude"]), 4),
                        "lon": round(float(d["longitude"]), 4),
                        "city": str(d.get("city") or "").strip() or "Локально",
                        "timezone": str(tz_id or detect_system_timezone()),
                        "source": "ipwho.is",
                    }
        except Exception:
            pass

        # Provider 2: ip-api.com (HTTP fallback, no API key)
        try:
            url = f"http://ip-api.com/json/?lang={IP_GEO_LANG}&fields=status,city,lat,lon,timezone"
            req = urllib.request.Request(url, headers={"User-Agent": "rk3126-frame-hub/1.0"})
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                d = json.loads(resp.read().decode("utf-8", errors="ignore"))
                if d.get("status") == "success" and d.get("lat") is not None and d.get("lon") is not None:
                    return {
                        "lat": round(float(d["lat"]), 4),
                        "lon": round(float(d["lon"]), 4),
                        "city": str(d.get("city") or "").strip() or "Локально",
                        "timezone": str(d.get("timezone") or detect_system_timezone()),
                        "source": "ip-api.com",
                    }
        except Exception:
            pass

        return None

    def _apply_env_overrides(self, base: dict[str, Any]) -> dict[str, Any]:
        cfg = dict(base)
        overridden = False
        if ENV_LAT:
            try:
                cfg["lat"] = float(ENV_LAT)
                overridden = True
            except ValueError:
                pass
        if ENV_LON:
            try:
                cfg["lon"] = float(ENV_LON)
                overridden = True
            except ValueError:
                pass
        if ENV_CITY:
            cfg["city"] = ENV_CITY.strip()
            overridden = True
        if ENV_TZ:
            try:
                ZoneInfo(ENV_TZ.strip())
                cfg["timezone"] = ENV_TZ.strip()
                overridden = True
            except Exception:
                pass
        if overridden and self._env_fully_specified():
            cfg["source"] = "env"
        cfg["radar_range_km"] = MAX_RADAR_KM
        return cfg

    def get_config(self) -> dict[str, Any]:
        with self.lock:
            now = time.time()
            needs_refresh = (
                not self._env_fully_specified()
                and (self._config is None or (now - self._fetched_ts) > LOCATION_TTL_SECONDS)
            )
            if needs_refresh:
                detected = self._fetch_ip_geo()
                if detected is not None:
                    self._config = detected
                    self._fetched_ts = now
                    self._save_cache(detected, now)
                elif self._config is None:
                    self._config = {
                        "lat": None,
                        "lon": None,
                        "city": "Локально",
                        "timezone": detect_system_timezone(),
                        "source": "fallback",
                    }
                    self._fetched_ts = now

            base = self._config or {
                "lat": None,
                "lon": None,
                "city": "Локально",
                "timezone": detect_system_timezone(),
                "source": "fallback",
            }
            return self._apply_env_overrides(base)

    def get_timezone(self) -> ZoneInfo:
        return safe_zoneinfo(self.get_config().get("timezone"))


def today_iso(tz: ZoneInfo) -> str:
    return datetime.now(tz).date().isoformat()


def haversine_km_and_bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> tuple[float, float]:
    """Return (distance_km, initial_bearing_deg) between two WGS84 coordinates."""
    r = 6371.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)

    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    dist_km = r * c

    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    bearing = (math.degrees(math.atan2(y, x)) + 360.0) % 360.0
    return dist_km, bearing


def offset_latlon(lat: float, lon: float, dist_km: float, bearing_deg: float) -> tuple[float, float]:
    """Project a coordinate by distance (km) and bearing (deg)."""
    r = 6371.0
    d = dist_km / r
    brng = math.radians(bearing_deg)
    lat1 = math.radians(lat)
    lon1 = math.radians(lon)

    lat2 = math.asin(
        math.sin(lat1) * math.cos(d) + math.cos(lat1) * math.sin(d) * math.cos(brng)
    )
    lon2 = lon1 + math.atan2(
        math.sin(brng) * math.sin(d) * math.cos(lat1),
        math.cos(d) - math.sin(lat1) * math.sin(lat2),
    )
    return math.degrees(lat2), math.degrees(lon2)


class LocalTasksStore:
    """Thread-safe JSON task store.

    Kept intentionally minimal so additional providers (e.g., Google Tasks,
    Todoist) can be plugged in behind the same interface later.
    """

    def __init__(self, path: Path, location: LocationService) -> None:
        self.path = path
        self.location = location
        self.lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._tasks: list[dict[str, Any]] = []
        self._load_or_seed()

    def _now(self) -> datetime:
        return datetime.now(self.location.get_timezone())

    def _today(self) -> str:
        return self._now().date().isoformat()

    def _load_or_seed(self) -> None:
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    self._tasks = raw
                    return
                if isinstance(raw, dict) and isinstance(raw.get("tasks"), list):
                    self._tasks = raw["tasks"]
                    return
            except Exception:
                pass

        now_iso = self._now().isoformat(timespec="seconds")
        today = self._today()
        self._tasks = [
            {
                "id": uuid.uuid4().hex[:10],
                "text": "Подключить антенну AirNav к Raspberry Pi",
                "done": False,
                "priority": True,
                "source": "local",
                "created_at": now_iso,
                "done_date": None,
                "due_date": today,
            },
            {
                "id": uuid.uuid4().hex[:10],
                "text": "Сохранить /tasks на экран телефона",
                "done": False,
                "priority": False,
                "source": "local",
                "created_at": now_iso,
                "done_date": None,
                "due_date": today,
            },
        ]
        self._save_locked()

    def _save_locked(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        payload = {"version": 1, "tasks": self._tasks}
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def _prune_old_done_locked(self) -> bool:
        today = self._today()
        kept = [
            t for t in self._tasks
            if not (t.get("done") and t.get("done_date") and t.get("done_date") < today)
        ]
        if len(kept) != len(self._tasks):
            self._tasks = kept
            return True
        return False

    def _sorted_copy(self) -> list[dict[str, Any]]:
        return sorted(
            (dict(t) for t in self._tasks),
            key=lambda t: (
                bool(t.get("done")),
                not bool(t.get("priority")),
                t.get("created_at") or "",
            ),
        )

    def list_tasks(self) -> dict[str, Any]:
        with self.lock:
            changed = self._prune_old_done_locked()
            if changed:
                self._save_locked()
            return {
                "tasks": self._sorted_copy(),
                "source": "local",
                "updated_at": self._now().isoformat(timespec="seconds"),
            }

    def create_task(self, text: str, priority: bool = False) -> dict[str, Any]:
        cleaned = " ".join(text.strip().split())
        if not cleaned:
            raise ValueError("Текст задачи не может быть пустым")
        if len(cleaned) > MAX_TASK_LEN:
            cleaned = cleaned[:MAX_TASK_LEN].rstrip()

        task = {
            "id": uuid.uuid4().hex[:10],
            "text": cleaned,
            "done": False,
            "priority": bool(priority),
            "source": "local",
            "created_at": self._now().isoformat(timespec="seconds"),
            "done_date": None,
            "due_date": self._today(),
        }
        with self.lock:
            self._prune_old_done_locked()
            self._tasks.append(task)
            if len(self._tasks) > MAX_TASKS_STORED:
                self._tasks = self._tasks[-MAX_TASKS_STORED:]
            self._save_locked()
        return task

    def update_task(self, task_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        with self.lock:
            for t in self._tasks:
                if t.get("id") == task_id:
                    if "text" in patch and patch["text"] is not None:
                        cleaned = " ".join(str(patch["text"]).strip().split())
                        if not cleaned:
                            raise ValueError("Текст задачи не может быть пустым")
                        t["text"] = cleaned[:MAX_TASK_LEN].rstrip()
                    if "priority" in patch and patch["priority"] is not None:
                        t["priority"] = bool(patch["priority"])
                    if "done" in patch and patch["done"] is not None:
                        is_done = bool(patch["done"])
                        t["done"] = is_done
                        t["done_date"] = self._today() if is_done else None
                    self._save_locked()
                    return dict(t)
        return None

    def delete_task(self, task_id: str) -> bool:
        with self.lock:
            before = len(self._tasks)
            self._tasks = [t for t in self._tasks if t.get("id") != task_id]
            if len(self._tasks) != before:
                self._save_locked()
                return True
        return False

    def clear_done(self) -> int:
        with self.lock:
            before = len(self._tasks)
            self._tasks = [t for t in self._tasks if not t.get("done")]
            removed = before - len(self._tasks)
            if removed > 0:
                self._save_locked()
            return removed


class RadarService:
    """Reads live dump1090/readsb aircraft.json if available, otherwise demo."""

    DEMO_FLIGHTS = (
        {"hex": "4d221a", "callsign": "RYR4821", "alt_ft": 35800, "gs_kt": 452, "track": 112, "start_km": 42, "start_brg": 288},
        {"hex": "489226", "callsign": "LOT386",  "alt_ft": 14200, "gs_kt": 298, "track": 248, "start_km": 22, "start_brg": 52},
        {"hex": "3c66a4", "callsign": "DLH7CA",  "alt_ft": 38000, "gs_kt": 478, "track": 310, "start_km": 68, "start_brg": 152},
        {"hex": "471f8e", "callsign": "WZZ114",  "alt_ft": 24600, "gs_kt": 390, "track": 192, "start_km": 54, "start_brg": 18},
        {"hex": "406b12", "callsign": "EZY29M",  "alt_ft": 31500, "gs_kt": 430, "track": 64,  "start_km": 74, "start_brg": 228},
    )

    def __init__(self, location: LocationService) -> None:
        self.location = location
        self.lock = threading.Lock()
        self.stats_date = today_iso(self.location.get_timezone())
        self.seen_hex: set[str] = set()
        self.max_range_km = 0.0
        self._fr24_cache_ts = 0.0
        self._fr24_status = "offline"
        self._boot_ts = time.time()

    def _reset_if_new_day(self) -> None:
        today = today_iso(self.location.get_timezone())
        if today != self.stats_date:
            self.stats_date = today
            self.seen_hex.clear()
            self.max_range_km = 0.0

    def _check_fr24_status(self) -> str:
        now = time.time()
        if now - self._fr24_cache_ts < 15.0:
            return self._fr24_status
        self._fr24_cache_ts = now
        try:
            with urllib.request.urlopen(FR24_MONITOR_URL, timeout=0.5) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                link = str(data.get("feed_status", "")).lower()
                self._fr24_status = "online" if link == "connected" else (link or "standby")
        except Exception:
            self._fr24_status = "offline"
        return self._fr24_status

    def _read_live_json(self) -> tuple[dict[str, Any] | None, str | None]:
        for path in AIRCRAFT_FILES:
            if not path.is_file():
                continue
            try:
                if time.time() - path.stat().st_mtime > 30:
                    continue
                data = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(data, dict) and isinstance(data.get("aircraft"), list):
                    return data, str(path)
            except Exception:
                continue

        for url in AIRCRAFT_URLS:
            try:
                with urllib.request.urlopen(url, timeout=0.5) as resp:
                    if resp.status != 200:
                        continue
                    data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                    if isinstance(data, dict) and isinstance(data.get("aircraft"), list):
                        return data, url
            except (urllib.error.URLError, TimeoutError, ValueError, OSError):
                continue

        return None, None

    def get_snapshot(self) -> dict[str, Any]:
        loc = self.location.get_config()
        home_lat = loc.get("lat") if loc.get("lat") is not None else 0.0
        home_lon = loc.get("lon") if loc.get("lon") is not None else 0.0
        home_city = loc.get("city") or "Локально"
        has_coords = loc.get("lat") is not None and loc.get("lon") is not None

        live_data, source = self._read_live_json()
        now_ts = time.time()

        if live_data is not None and source is not None and has_coords:
            aircraft: list[dict[str, Any]] = []
            with self.lock:
                self._reset_if_new_day()
                for item in live_data.get("aircraft", []):
                    hex_code = str(item.get("hex", "")).strip().lower()
                    if hex_code:
                        self.seen_hex.add(hex_code)

                    lat = item.get("lat")
                    lon = item.get("lon")
                    if lat is None or lon is None:
                        continue
                    try:
                        lat_f = float(lat)
                        lon_f = float(lon)
                    except (TypeError, ValueError):
                        continue

                    dist_km, bearing = haversine_km_and_bearing(home_lat, home_lon, lat_f, lon_f)
                    if dist_km > self.max_range_km:
                        self.max_range_km = dist_km

                    alt_raw = item.get("alt_baro", item.get("altitude"))
                    alt_ft = int(alt_raw) if isinstance(alt_raw, (int, float)) else None
                    gs_raw = item.get("gs", item.get("speed"))
                    gs_kt = float(gs_raw) if isinstance(gs_raw, (int, float)) else None
                    track_raw = item.get("track")
                    track = float(track_raw) if isinstance(track_raw, (int, float)) else None
                    vr_raw = item.get("baro_rate", item.get("vert_rate"))
                    vr_fpm = int(vr_raw) if isinstance(vr_raw, (int, float)) else 0

                    callsign = str(item.get("flight", "")).strip() or hex_code.upper()
                    aircraft.append({
                        "hex": hex_code,
                        "callsign": callsign,
                        "lat": round(lat_f, 4),
                        "lon": round(lon_f, 4),
                        "distance_km": round(dist_km, 1),
                        "bearing_deg": round(bearing, 1),
                        "alt_ft": alt_ft,
                        "alt_m": round(alt_ft * 0.3048) if alt_ft is not None else None,
                        "speed_kmh": round(gs_kt * 1.852) if gs_kt is not None else None,
                        "track": round(track, 1) if track is not None else 0.0,
                        "vr_fpm": vr_fpm,
                        "squawk": item.get("squawk"),
                    })

                aircraft.sort(key=lambda a: a["distance_km"])
                visible = [a for a in aircraft if a["distance_km"] <= MAX_RADAR_KM]
                stats = {
                    "in_range": len(visible),
                    "total_tracked": len(aircraft),
                    "seen_today": len(self.seen_hex),
                    "max_range_km": round(self.max_range_km, 1),
                    "fr24_status": self._check_fr24_status(),
                }

            return {
                "mode": "live",
                "source": source,
                "center": {"lat": home_lat, "lon": home_lon, "name": home_city},
                "range_km": MAX_RADAR_KM,
                "aircraft": visible,
                "nearest": aircraft[0] if aircraft else None,
                "stats": stats,
                "timestamp": int(now_ts),
            }

        # Smooth animated demo flights spread across distinct orbits until antenna arrives
        elapsed = now_ts - self._boot_ts
        demo_aircraft: list[dict[str, Any]] = []
        orbit_specs = (
            {"radius_km": 22.0, "base_brg": 35.0,  "deg_per_sec": 0.9},
            {"radius_km": 42.0, "base_brg": 125.0, "deg_per_sec": -0.65},
            {"radius_km": 60.0, "base_brg": 210.0, "deg_per_sec": 0.5},
            {"radius_km": 78.0, "base_brg": 300.0, "deg_per_sec": -0.4},
            {"radius_km": 92.0, "base_brg": 65.0,  "deg_per_sec": 0.35},
        )
        for idx, (fl, orb) in enumerate(zip(self.DEMO_FLIGHTS, orbit_specs)):
            bearing = (orb["base_brg"] + elapsed * orb["deg_per_sec"]) % 360.0
            dist_km = orb["radius_km"]
            lat, lon = offset_latlon(home_lat, home_lon, dist_km, bearing)
            track = (bearing + (90.0 if orb["deg_per_sec"] >= 0 else 270.0)) % 360.0
            speed_kmh = fl["gs_kt"] * 1.852

            demo_aircraft.append({
                "hex": fl["hex"],
                "callsign": fl["callsign"],
                "lat": round(lat, 4),
                "lon": round(lon, 4),
                "distance_km": round(dist_km, 1),
                "bearing_deg": round(bearing, 1),
                "alt_ft": fl["alt_ft"],
                "alt_m": round(fl["alt_ft"] * 0.3048),
                "speed_kmh": round(speed_kmh),
                "track": round(track, 1),
                "vr_fpm": 400 if idx == 1 else (-300 if idx == 3 else 0),
                "squawk": None,
            })

        demo_aircraft.sort(key=lambda a: a["distance_km"])
        return {
            "mode": "demo",
            "source": "demo",
            "center": {"lat": home_lat, "lon": home_lon, "name": home_city},
            "range_km": MAX_RADAR_KM,
            "aircraft": demo_aircraft,
            "nearest": demo_aircraft[0] if demo_aircraft else None,
            "stats": {
                "in_range": len(demo_aircraft),
                "total_tracked": len(demo_aircraft),
                "seen_today": 0,
                "max_range_km": 0.0,
                "fr24_status": "waiting_antenna",
            },
            "timestamp": int(now_ts),
        }


LOCATION_SERVICE = LocationService(LOCATION_CACHE_FILE)
TASKS_STORE = LocalTasksStore(TASKS_FILE, LOCATION_SERVICE)
RADAR_SERVICE = RadarService(LOCATION_SERVICE)

STATIC_FILES: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/tasks": ("tasks.html", "text/html; charset=utf-8"),
    "/tasks/": ("tasks.html", "text/html; charset=utf-8"),
    "/tasks.html": ("tasks.html", "text/html; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json; charset=utf-8"),
}


class HubHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # Keep logs quiet for frequent polling
        if args and any(p in str(args[0]) for p in ("/api/radar", "/api/tasks")):
            return
        super().log_message(format, *args)

    def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0 or length > 65536:
            return {}
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Expected JSON object")
        return data

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        path = urlparse(self.path).path

        if path == "/api/config":
            self._send_json(HTTPStatus.OK, LOCATION_SERVICE.get_config())
            return

        if path == "/api/tasks":
            self._send_json(HTTPStatus.OK, TASKS_STORE.list_tasks())
            return

        if path == "/api/radar":
            self._send_json(HTTPStatus.OK, RADAR_SERVICE.get_snapshot())
            return

        if path == "/api/health":
            radar = RADAR_SERVICE.get_snapshot()
            tasks = TASKS_STORE.list_tasks()["tasks"]
            loc = LOCATION_SERVICE.get_config()
            self._send_json(HTTPStatus.OK, {
                "ok": True,
                "radar_mode": radar["mode"],
                "location_source": loc["source"],
                "city": loc["city"],
                "timezone": loc["timezone"],
                "tasks_total": len(tasks),
                "tasks_open": sum(1 for t in tasks if not t.get("done")),
            })
            return

        if path in STATIC_FILES:
            filename, content_type = STATIC_FILES[path]
            file_path = BASE_DIR / filename
            if file_path.is_file():
                self._send_bytes(HTTPStatus.OK, file_path.read_bytes(), content_type)
                return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path

        if path == "/api/config":
            self._send_json(HTTPStatus.OK, LOCATION_SERVICE.get_config())
            return

        if path == "/api/tasks":
            try:
                body = self._read_json_body()
                task = TASKS_STORE.create_task(
                    str(body.get("text", "")),
                    priority=bool(body.get("priority", False)),
                )
                self._send_json(HTTPStatus.CREATED, {"task": task})
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid request: {exc}"})
            return

        if path == "/api/tasks/clear-done":
            removed = TASKS_STORE.clear_done()
            self._send_json(HTTPStatus.OK, {"removed": removed})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_PATCH(self) -> None:
        path = urlparse(self.path).path
        if path.startswith("/api/tasks/"):
            task_id = path.split("/api/tasks/", 1)[1].strip("/")
            try:
                body = self._read_json_body()
                updated = TASKS_STORE.update_task(task_id, body)
                if updated is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Task not found"})
                    return
                self._send_json(HTTPStatus.OK, {"task": updated})
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid request: {exc}"})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_DELETE(self) -> None:
        path = urlparse(self.path).path
        if path.startswith("/api/tasks/"):
            task_id = path.split("/api/tasks/", 1)[1].strip("/")
            deleted = TASKS_STORE.delete_task(task_id)
            if not deleted:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Task not found"})
                return
            self._send_json(HTTPStatus.OK, {"deleted": task_id})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), HubHandler)
    print(f"Frame Hub listening on http://{HOST}:{PORT} (tasks: {TASKS_FILE})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
