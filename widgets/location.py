"""Auto-detect approximate location, city, and timezone from the Pi's Wi-Fi IP.

Individual fields can be overridden with FRAME_HUB_LAT, FRAME_HUB_LON,
FRAME_HUB_CITY, and FRAME_HUB_TZ environment variables. Results are cached
locally in data/location_cache.json for 12 hours. Never exposes public IP.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

LOCATION_TTL_SECONDS = 12 * 60 * 60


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


def today_iso(tz: ZoneInfo) -> str:
    return datetime.now(tz).date().isoformat()


class LocationService:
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
        return bool(
            os.environ.get("FRAME_HUB_LAT")
            and os.environ.get("FRAME_HUB_LON")
            and os.environ.get("FRAME_HUB_TZ")
        )

    def _fetch_ip_geo(self) -> dict[str, Any] | None:
        lang = os.environ.get("FRAME_HUB_LANG", "ru")

        # Provider 1: ipwho.is (HTTPS, no API key)
        try:
            url = f"https://ipwho.is/?lang={lang}"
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
            url = f"http://ip-api.com/json/?lang={lang}&fields=status,city,lat,lon,timezone"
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
        env_lat = os.environ.get("FRAME_HUB_LAT")
        env_lon = os.environ.get("FRAME_HUB_LON")
        env_city = os.environ.get("FRAME_HUB_CITY")
        env_tz = os.environ.get("FRAME_HUB_TZ")

        overridden = False
        if env_lat:
            try:
                cfg["lat"] = float(env_lat)
                overridden = True
            except ValueError:
                pass
        if env_lon:
            try:
                cfg["lon"] = float(env_lon)
                overridden = True
            except ValueError:
                pass
        if env_city:
            cfg["city"] = env_city.strip()
            overridden = True
        if env_tz:
            try:
                ZoneInfo(env_tz.strip())
                cfg["timezone"] = env_tz.strip()
                overridden = True
            except Exception:
                pass
        if overridden and self._env_fully_specified():
            cfg["source"] = "env"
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
