"""ADS-B radar widget backend (live dump1090/readsb/fr24feed with demo fallback)."""

from __future__ import annotations

import gzip
import json
import math
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .location import LocationService, today_iso

AIRCRAFT_FILES = (
    Path("/run/readsb/aircraft.json"),
    Path("/run/dump1090-fa/aircraft.json"),
    Path("/run/dump1090-mutability/aircraft.json"),
    Path("/var/run/dump1090-fa/aircraft.json"),
    Path("/usr/lib/fr24/public_html/data/aircraft.json"),
)
OUTLINE_FILE = Path("/run/readsb/outline.json")
STATS_FILE = Path("/run/readsb/stats.json")
TAR1090_DB_DIRS = (
    Path("/usr/local/share/tar1090/git-db/db"),
)
AIRCRAFT_URLS = (
    "http://127.0.0.1:8080/data/aircraft.json",
    "http://127.0.0.1/dump1090/data/aircraft.json",
)
FR24_MONITOR_URL = "http://127.0.0.1:8754/monitor.json"

AIRLINE_PREFIXES = {
    "RYR": "Ryanair", "RUK": "Ryanair UK", "WZZ": "Wizz Air", "WMT": "Wizz Air",
    "LOT": "LOT", "DLH": "Lufthansa", "CLH": "Lufthansa", "EWG": "Eurowings",
    "EZY": "easyJet", "EJU": "easyJet", "EZS": "easyJet", "EXS": "Jet2",
    "THY": "Turkish Airlines", "TKJ": "AJet", "PGT": "Pegasus", "SXS": "SunExpress",
    "UAE": "Emirates", "QTR": "Qatar Airways", "ETD": "Etihad", "SVA": "Saudia",
    "BAW": "British Airways", "AFR": "Air France", "KLM": "KLM", "BEL": "Brussels",
    "SAS": "SAS", "FIN": "Finnair", "AUA": "Austrian", "SWR": "SWISS",
    "IBE": "Iberia", "VLG": "Vueling", "TAP": "TAP Air", "ITY": "ITA Airways",
    "AEE": "Aegean", "ENT": "Enter Air", "TVS": "Smartwings", "TVP": "Smartwings PL",
    "LLX": "Small Planet", "BTI": "airBaltic", "CFG": "Condor", "TUI": "TUI",
    "TOM": "TUI", "TRA": "Transavia", "EIN": "Aer Lingus", "NAX": "Norwegian",
    "NSZ": "Norwegian", "NOZ": "Norwegian", "ELY": "El Al", "ROT": "TAROM",
    "UZB": "Uzbekistan", "KZR": "Air Astana", "AIC": "Air India", "CPA": "Cathay",
    "SIA": "Singapore", "KAL": "Korean Air", "AAR": "Asiana", "ANA": "ANA",
    "JAL": "JAL", "EVA": "EVA Air", "CAL": "China Airlines", "CCA": "Air China",
    "UAL": "United", "DAL": "Delta", "AAL": "American", "ACA": "Air Canada",
    "FDX": "FedEx", "UPS": "UPS", "CLX": "Cargolux", "BCS": "DHL", "DHK": "DHL",
    "GTI": "Atlas Air", "QFA": "Qantas", "VJH": "VistaJet", "NJE": "NetJets",
}

_BRAND_CASE = {
    "AIRBUS": "Airbus", "BOEING": "Boeing", "EMBRAER": "Embraer",
    "BOMBARDIER": "Bombardier", "ATR": "ATR", "CESSNA": "Cessna",
    "PIPER": "Piper", "BEECHCRAFT": "Beechcraft", "GULFSTREAM": "Gulfstream",
    "DASSAULT": "Dassault", "CIRRUS": "Cirrus", "DIAMOND": "Diamond",
    "LOCKHEED": "Lockheed", "DE HAVILLAND": "De Havilland", "PILATUS": "Pilatus",
}


def _prettify_type_desc(desc: str) -> str:
    s = (desc or "").strip()
    if not s:
        return ""
    # Normalize "AIRBUS A-321neo" -> "Airbus A321neo", keep "737-800" hyphens intact
    s = re.sub(r"\b([AB])-(\d{3})", r"\1\2", s)
    parts = s.split()
    if parts:
        first_up = parts[0].upper()
        if first_up in _BRAND_CASE:
            parts[0] = _BRAND_CASE[first_up]
        elif parts[0].isupper() and len(parts[0]) > 3:
            parts[0] = parts[0].title()
    return " ".join(parts)


def _airline_from_callsign(callsign: str) -> str:
    cs = (callsign or "").strip().upper()
    if len(cs) >= 4 and cs[:3].isalpha() and any(ch.isdigit() for ch in cs[3:]):
        return AIRLINE_PREFIXES.get(cs[:3], "")
    return ""


def haversine_km_and_bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> tuple[float, float]:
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


class RadarService:
    DEMO_FLIGHTS = (
        {"hex": "4d221a", "callsign": "RYR4821", "alt_ft": 35800, "gs_kt": 452},
        {"hex": "489226", "callsign": "LOT386",  "alt_ft": 14200, "gs_kt": 298},
        {"hex": "3c66a4", "callsign": "DLH7CA",  "alt_ft": 38000, "gs_kt": 478},
        {"hex": "471f8e", "callsign": "WZZ114",  "alt_ft": 24600, "gs_kt": 390},
        {"hex": "406b12", "callsign": "EZY29M",  "alt_ft": 31500, "gs_kt": 430},
    )

    DEMO_ORBITS = (
        {"radius_km": 22.0, "base_brg": 35.0,  "deg_per_sec": 0.9},
        {"radius_km": 42.0, "base_brg": 125.0, "deg_per_sec": -0.65},
        {"radius_km": 60.0, "base_brg": 210.0, "deg_per_sec": 0.5},
        {"radius_km": 78.0, "base_brg": 300.0, "deg_per_sec": -0.4},
        {"radius_km": 92.0, "base_brg": 65.0,  "deg_per_sec": 0.35},
    )

    def __init__(self, location: LocationService, default_range_km: float = 110.0) -> None:
        self.location = location
        self.default_range_km = default_range_km
        self.lock = threading.Lock()
        self.stats_date = today_iso(self.location.get_timezone())
        self.seen_hex: set[str] = set()
        self.max_range_km = 0.0
        self._fr24_cache_ts = 0.0
        self._fr24_status = "offline"
        self._boot_ts = time.time()
        self._ac_memory: dict[str, dict[str, Any]] = {}
        self._trails: dict[str, list[list[float]]] = {}
        self._outline_ts = 0.0
        self._outline_pts: list[list[float]] = []
        self._stats_ts = 0.0
        self._msgs_per_sec: float | None = None
        self._db_dir: Path | None = next((p for p in TAR1090_DB_DIRS if p.is_dir()), None)
        self._db_cache: dict[str, dict[str, Any]] = {}
        self._ac_meta_cache: dict[str, dict[str, Any]] = {}

    def _load_db_shard(self, prefix: str) -> dict[str, Any]:
        if prefix in self._db_cache:
            return self._db_cache[prefix]
        if self._db_dir is None:
            return {}
        path = self._db_dir / f"{prefix}.js"
        if not path.is_file():
            self._db_cache[prefix] = {}
            return {}
        try:
            raw = path.read_bytes()
            txt = gzip.decompress(raw).decode("utf-8", errors="ignore") if raw[:2] == b"\x1f\x8b" else raw.decode("utf-8", errors="ignore")
            data = json.loads(txt)
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
        if len(self._db_cache) > 40:
            self._db_cache.clear()
        self._db_cache[prefix] = data
        return data

    def _lookup_aircraft_meta(self, hex_code: str) -> dict[str, Any]:
        hx = hex_code.upper().lstrip("~")
        if not hx or self._db_dir is None:
            return {}
        if hx in self._ac_meta_cache:
            return self._ac_meta_cache[hx]
        result: dict[str, Any] = {}
        for plen in (1, 2, 3, 4):
            if len(hx) <= plen:
                break
            pref = hx[:plen]
            rem = hx[plen:]
            shard = self._load_db_shard(pref)
            if not shard:
                continue
            entry = shard.get(rem)
            if isinstance(entry, list) and entry:
                reg = str(entry[0] or "").strip() if len(entry) > 0 else ""
                type_code = str(entry[1] or "").strip() if len(entry) > 1 else ""
                flags = str(entry[2] or "") if len(entry) > 2 else ""
                desc = str(entry[3] or "").strip() if len(entry) > 3 and entry[3] else ""
                mil = False
                if flags:
                    try:
                        mil = bool(int(flags, 16) & 1)
                    except ValueError:
                        mil = False
                result = {"reg": reg, "type_code": type_code, "type_desc": desc, "military": mil}
                break
            children = shard.get("children")
            if isinstance(children, list) and hx[: plen + 1] not in children:
                break
        if len(self._ac_meta_cache) > 512:
            self._ac_meta_cache.clear()
        self._ac_meta_cache[hx] = result
        return result

    def _read_msgs_per_sec(self) -> float | None:
        now = time.time()
        if now - self._stats_ts < 10.0:
            return self._msgs_per_sec
        self._stats_ts = now
        if not STATS_FILE.is_file():
            self._msgs_per_sec = None
            return None
        try:
            d = json.loads(STATS_FILE.read_text(encoding="utf-8", errors="ignore"))
            msgs = (d.get("last1min") or {}).get("messages")
            if isinstance(msgs, (int, float)):
                self._msgs_per_sec = round(float(msgs) / 60.0, 1)
        except Exception:
            pass
        return self._msgs_per_sec

    def _read_outline(self, home_lat: float, home_lon: float) -> list[list[float]]:
        now = time.time()
        if now - self._outline_ts < 30.0:
            return self._outline_pts
        self._outline_ts = now
        if not OUTLINE_FILE.is_file():
            self._outline_pts = []
            return []
        try:
            d = json.loads(OUTLINE_FILE.read_text(encoding="utf-8", errors="ignore"))
            raw_pts = ((d.get("actualRange") or {}).get("last24h") or {}).get("points") or []
            polar: list[tuple[float, float]] = []
            for p in raw_pts:
                if not isinstance(p, (list, tuple)) or len(p) < 2:
                    continue
                dist_km, brg = haversine_km_and_bearing(home_lat, home_lon, float(p[0]), float(p[1]))
                polar.append((brg, dist_km))
            if not polar:
                self._outline_pts = []
                return []
            # Bucket into 36 angular sectors (10 deg each) taking max range per sector for a clean polygon
            buckets: list[float] = [0.0] * 36
            for brg, dk in polar:
                idx = int(brg // 10.0) % 36
                if dk > buckets[idx]:
                    buckets[idx] = dk
            out: list[list[float]] = []
            for idx, dk in enumerate(buckets):
                if dk > 0.5:
                    out.append([round(dk, 1), round(idx * 10.0 + 5.0, 1)])
            self._outline_pts = out
        except Exception:
            pass
        return self._outline_pts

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

    def get_snapshot(self, range_km: float | None = None) -> dict[str, Any]:
        max_km = float(range_km or self.default_range_km)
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

                    alt_raw = item.get("alt_baro", item.get("alt_geom", item.get("altitude")))
                    alt_ft = int(alt_raw) if isinstance(alt_raw, (int, float)) else None
                    gs_raw = item.get("gs", item.get("speed"))
                    gs_kt = float(gs_raw) if isinstance(gs_raw, (int, float)) else None
                    track_raw = item.get("track")
                    track = float(track_raw) if isinstance(track_raw, (int, float)) else None
                    vr_raw = item.get("baro_rate", item.get("geom_rate", item.get("vert_rate")))
                    vr_fpm = int(vr_raw) if isinstance(vr_raw, (int, float)) else None
                    squawk = item.get("squawk")
                    rssi_raw = item.get("rssi")
                    rssi = round(float(rssi_raw), 1) if isinstance(rssi_raw, (int, float)) else None

                    # Hold last known telemetry for 90s so sporadic frames don't flicker to "-"
                    mem = self._ac_memory.get(hex_code) or {}
                    if now_ts - float(mem.get("ts", 0.0)) > 90.0:
                        mem = {}
                    if alt_ft is None:
                        alt_ft = mem.get("alt_ft")
                    if gs_kt is None:
                        gs_kt = mem.get("gs_kt")
                    if track is None:
                        track = mem.get("track")
                    if vr_fpm is None:
                        vr_fpm = mem.get("vr_fpm", 0)
                    raw_flight = str(item.get("flight", "")).strip()
                    if squawk is None:
                        squawk = mem.get("squawk")
                    if not raw_flight:
                        raw_flight = str(mem.get("flight", "") or "")
                    self._ac_memory[hex_code] = {
                        "ts": now_ts,
                        "alt_ft": alt_ft,
                        "gs_kt": gs_kt,
                        "track": track,
                        "vr_fpm": vr_fpm,
                        "squawk": squawk,
                        "flight": raw_flight,
                    }

                    has_callsign = bool(raw_flight)
                    callsign = raw_flight or hex_code.upper()
                    alt_m = round(alt_ft * 0.3048) if alt_ft is not None else None
                    meta = self._lookup_aircraft_meta(hex_code)
                    type_label = _prettify_type_desc(meta.get("type_desc", ""))
                    airline = _airline_from_callsign(raw_flight) if has_callsign else ""

                    # Append to compact trail (max 14 pts, skip if moved < 0.7 km)
                    tr = self._trails.setdefault(hex_code, [])
                    if not tr or (abs(tr[-1][0] - dist_km) + abs(tr[-1][1] - bearing) * 0.5) >= 0.7:
                        tr.append([round(dist_km, 1), round(bearing, 1), alt_m or 0])
                        if len(tr) > 14:
                            del tr[:-14]

                    aircraft.append({
                        "hex": hex_code,
                        "callsign": callsign,
                        "has_callsign": has_callsign,
                        "airline": airline,
                        "reg": meta.get("reg", ""),
                        "type_code": meta.get("type_code", ""),
                        "type_desc": type_label,
                        "military": bool(meta.get("military", False)),
                        "lat": round(lat_f, 4),
                        "lon": round(lon_f, 4),
                        "distance_km": round(dist_km, 1),
                        "bearing_deg": round(bearing, 1),
                        "alt_ft": alt_ft,
                        "alt_m": alt_m,
                        "speed_kmh": round(gs_kt * 1.852) if gs_kt is not None else None,
                        "track": round(track, 1) if track is not None else 0.0,
                        "vr_fpm": int(vr_fpm or 0),
                        "squawk": squawk,
                        "rssi": rssi,
                        "trail": list(tr),
                    })

                if len(self._ac_memory) > 256:
                    cutoff = now_ts - 180.0
                    self._ac_memory = {k: v for k, v in self._ac_memory.items() if v.get("ts", 0.0) >= cutoff}
                active_hex = {a["hex"] for a in aircraft}
                if len(self._trails) > 128:
                    self._trails = {k: v for k, v in self._trails.items() if k in active_hex}

                aircraft.sort(key=lambda a: a["distance_km"])
                visible = [a for a in aircraft if a["distance_km"] <= max_km]
                stats = {
                    "in_range": len(visible),
                    "total_tracked": len(aircraft),
                    "seen_today": len(self.seen_hex),
                    "max_range_km": round(self.max_range_km, 1),
                    "msgs_per_sec": self._read_msgs_per_sec(),
                    "fr24_status": self._check_fr24_status(),
                }
                outline = self._read_outline(home_lat, home_lon)

            return {
                "mode": "live",
                "source": source,
                "center": {"lat": home_lat, "lon": home_lon, "name": home_city},
                "range_km": max_km,
                "aircraft": visible,
                "nearest": aircraft[0] if aircraft else None,
                "outline": outline,
                "stats": stats,
                "timestamp": int(now_ts),
            }

        elapsed = now_ts - self._boot_ts
        demo_aircraft: list[dict[str, Any]] = []
        scale = max_km / 110.0
        for idx, (fl, orb) in enumerate(zip(self.DEMO_FLIGHTS, self.DEMO_ORBITS)):
            bearing = (orb["base_brg"] + elapsed * orb["deg_per_sec"]) % 360.0
            dist_km = orb["radius_km"] * scale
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
            "range_km": max_km,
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
