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
AIRPORT_COORDS_FILES = (
    Path("/usr/local/share/tar1090/git-db/airport-coords.json"),
)
TAR1090_RUN_DIR = Path("/run/tar1090")
ADSBDB_CALLSIGN_URL = "https://api.adsbdb.com/v0/callsign/{callsign}"
ADSBDB_AIRCRAFT_URL = "https://api.adsbdb.com/v0/aircraft/{ident}"
HEXDB_ROUTE_URL = "https://hexdb.io/api/v1/route/icao/{callsign}"
HEXDB_AIRPORT_URL = "https://hexdb.io/api/v1/airport/icao/{icao}"
EMERGENCY_SQUAWKS = {
    "7700": "ЧС",
    "7600": "Связь",
    "7500": "Захват",
}
_RU_DIRS = ("С", "СВ", "В", "ЮВ", "Ю", "ЮЗ", "З", "СЗ")


def _bearing_to_ru(brg: float) -> str:
    return _RU_DIRS[int(((brg + 22.5) % 360.0) // 45.0)]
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

    def __init__(self, location: LocationService, default_range_km: float = 110.0, stats_file: Path | None = None) -> None:
        self.location = location
        self.default_range_km = default_range_km
        self.stats_file = stats_file
        self.lock = threading.Lock()
        self.stats_date = today_iso(self.location.get_timezone())
        self.seen_hex: set[str] = set()
        self.seen_airlines: set[str] = set()
        self.seen_types: set[str] = set()
        self.max_range_km = 0.0
        self.max_range_meta: dict[str, Any] | None = None
        self.recent_seen: list[dict[str, Any]] = []
        self._last_save_ts = 0.0
        self._dirty_stats = False
        self._load_daily_stats()
        self._fr24_cache_ts = 0.0
        self._fr24_status = "offline"
        self._boot_ts = time.time()
        self._ac_memory: dict[str, dict[str, Any]] = {}
        self._trails: dict[str, list[list[float]]] = {}
        self._tar_trails_ts = 0.0
        self._tar_trails: dict[str, list[list[float]]] = {}
        self._outline_ts = 0.0
        self._outline_pts: list[list[float]] = []
        self._stats_ts = 0.0
        self._msgs_per_sec: float | None = None
        self._db_dir: Path | None = next((p for p in TAR1090_DB_DIRS if p.is_dir()), None)
        self._db_cache: dict[str, dict[str, Any]] = {}
        self._ac_meta_cache: dict[str, dict[str, Any]] = {}
        self._route_lock = threading.Lock()
        self._route_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._route_inflight: set[str] = set()
        self._ac_detail_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._ap_info_cache: dict[str, dict[str, str]] = {}
        self._airport_key: tuple[float, float, int] | None = None
        self._airport_data: dict[str, Any] | None = None
        self._airports_raw: dict[str, Any] | None = None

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

    def _read_tar1090_trails(self, home_lat: float, home_lon: float) -> dict[str, list[list[float]]]:
        """Load recent aircraft trails from tar1090's tiny gzipped history files (survives restarts)."""
        now = time.time()
        if now - self._tar_trails_ts < 8.0:
            return self._tar_trails
        self._tar_trails_ts = now
        if not TAR1090_RUN_DIR.is_dir():
            return {}
        try:
            files: list[Path] = sorted(TAR1090_RUN_DIR.glob("chunk_*.gz"))[-3:]
            for name in ("current_large.gz", "current_small.gz"):
                p = TAR1090_RUN_DIR / name
                if p.is_file():
                    files.append(p)
            frames: list[tuple[float, list[Any]]] = []
            for p in files:
                try:
                    raw = p.read_bytes()
                    txt = gzip.decompress(raw).decode("utf-8", errors="ignore") if raw[:2] == b"\x1f\x8b" else raw.decode("utf-8", errors="ignore")
                    obj = json.loads(txt)
                    for fl in (obj.get("files") or []):
                        ts = float(fl.get("now") or 0.0)
                        ac_list = fl.get("aircraft") or []
                        if ts > 0 and isinstance(ac_list, list):
                            frames.append((ts, ac_list))
                except Exception:
                    continue
            frames.sort(key=lambda x: x[0])
            cutoff = now - 900.0
            trails: dict[str, list[list[float]]] = {}
            for ts, ac_list in frames:
                if ts < cutoff:
                    continue
                for row in ac_list:
                    if not isinstance(row, list) or len(row) < 6:
                        continue
                    hx = str(row[0] or "").strip().lower()
                    lat, lon = row[4], row[5]
                    if not hx or lat is None or lon is None:
                        continue
                    try:
                        dk, brg = haversine_km_and_bearing(home_lat, home_lon, float(lat), float(lon))
                    except (TypeError, ValueError):
                        continue
                    alt_raw = row[1]
                    alt_m = round(float(alt_raw) * 0.3048) if isinstance(alt_raw, (int, float)) else 0
                    pts = trails.setdefault(hx, [])
                    if not pts or abs(pts[-1][0] - dk) + abs(pts[-1][1] - brg) * 0.5 >= 0.8:
                        pts.append([round(dk, 1), round(brg, 1), alt_m])
                        if len(pts) > 48:
                            del pts[:-48]
            self._tar_trails = trails
        except Exception:
            pass
        return self._tar_trails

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

    def _get_nearest_airport(self, home_lat: float, home_lon: float, max_km: float) -> dict[str, Any] | None:
        key = (round(home_lat, 2), round(home_lon, 2), int(max_km))
        if self._airport_key == key:
            return self._airport_data
        self._airport_key = key
        if self._airports_raw is None:
            path = next((p for p in AIRPORT_COORDS_FILES if p.is_file()), None)
            if path is None:
                self._airports_raw = {}
            else:
                try:
                    raw = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
                    self._airports_raw = raw if isinstance(raw, dict) else {}
                except Exception:
                    self._airports_raw = {}
        best: tuple[float, float, str] | None = None
        for code, coords in (self._airports_raw or {}).items():
            # Prefer 4-letter ICAO codes (e.g. EPWR) over duplicate 3-letter IATA entries
            if len(code) != 4 or not code.isalpha() or not isinstance(coords, (list, tuple)) or len(coords) < 2:
                continue
            try:
                lat_a, lon_a = float(coords[0]), float(coords[1])
            except (TypeError, ValueError):
                continue
            if abs(lat_a - home_lat) > 1.5 or abs(lon_a - home_lon) > 2.5:
                continue
            dk, brg = haversine_km_and_bearing(home_lat, home_lon, lat_a, lon_a)
            if dk <= max_km and (best is None or dk < best[0]):
                best = (dk, brg, code)
        self._airport_data = (
            {"icao": best[2], "distance_km": round(best[0], 1), "bearing_deg": round(best[1], 1)}
            if best is not None else None
        )
        return self._airport_data

    def _short_airport_label(self, name: str) -> str:
        s = re.sub(r"\s*\([^)]*\)", "", name or "").strip()
        for tok in ("International Airport", "Copernicus Airport", "Chopin Airport", "Airport"):
            s = s.replace(tok, "")
        return re.sub(r"\s+", " ", s).strip()

    def _lookup_hexdb_airport(self, icao: str) -> dict[str, str]:
        code = (icao or "").strip().upper()
        if not code:
            return {"code": "", "city": ""}
        with self._route_lock:
            cached = self._ap_info_cache.get(code)
            if cached is not None:
                return cached
        res = {"code": code, "city": ""}
        try:
            url = HEXDB_AIRPORT_URL.format(icao=urllib.request.quote(code, safe=""))
            req = urllib.request.Request(url, headers={"User-Agent": "rk3126-frame-hub"})
            with urllib.request.urlopen(req, timeout=3.5) as resp:
                if resp.status == 200:
                    d = json.loads(resp.read().decode("utf-8", errors="ignore"))
                    iata = str(d.get("iata") or "").strip().upper()
                    ap_name = self._short_airport_label(str(d.get("airport") or ""))
                    res = {"code": iata or code, "city": ap_name}
        except Exception:
            pass
        with self._route_lock:
            if len(self._ap_info_cache) > 512:
                self._ap_info_cache.clear()
            self._ap_info_cache[code] = res
        return res

    def _fetch_route_worker(self, cs: str) -> None:
        info: dict[str, Any] = {}
        # 1. Primary: hexdb.io (significantly fresher for European alphanumeric callsigns)
        try:
            url = HEXDB_ROUTE_URL.format(callsign=urllib.request.quote(cs, safe=""))
            req = urllib.request.Request(url, headers={"User-Agent": "rk3126-frame-hub"})
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                if resp.status == 200:
                    payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
                    rt_str = str(payload.get("route") or "").strip().upper()
                    parts = [p.strip() for p in rt_str.split("-") if p.strip()]
                    if len(parts) >= 2:
                        orig = self._lookup_hexdb_airport(parts[0])
                        dest = self._lookup_hexdb_airport(parts[-1])
                        o_code = orig["code"] or parts[0]
                        d_code = dest["code"] or parts[-1]
                        info = {
                            "origin": o_code,
                            "origin_city": orig["city"],
                            "destination": d_code,
                            "destination_city": dest["city"],
                            "route": f"{o_code} → {d_code}",
                            "airline_api": "",
                            "callsign_iata": "",
                            "route_source": "hexdb",
                        }
        except Exception:
            info = {}

        # 2. Fallback: api.adsbdb.com when hexdb returns 404/empty
        if not info:
            try:
                url = ADSBDB_CALLSIGN_URL.format(callsign=urllib.request.quote(cs, safe=""))
                req = urllib.request.Request(url, headers={"User-Agent": "rk3126-frame-hub"})
                with urllib.request.urlopen(req, timeout=4.0) as resp:
                    if resp.status == 200:
                        payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
                        fr = (payload.get("response") or {}).get("flightroute") or {}
                        if isinstance(fr, dict) and fr:
                            orig = fr.get("origin") or {}
                            dest = fr.get("destination") or {}
                            air = fr.get("airline") or {}
                            o_code = str(orig.get("iata_code") or orig.get("icao_code") or "").strip()
                            d_code = str(dest.get("iata_code") or dest.get("icao_code") or "").strip()
                            if o_code and d_code:
                                info = {
                                    "origin": o_code,
                                    "origin_city": str(orig.get("municipality") or "").strip(),
                                    "destination": d_code,
                                    "destination_city": str(dest.get("municipality") or "").strip(),
                                    "route": f"{o_code} → {d_code}",
                                    "airline_api": str(air.get("name") or "").strip(),
                                    "callsign_iata": str(fr.get("callsign_iata") or "").strip(),
                                    "route_source": "adsbdb",
                                }
            except Exception:
                info = {}
        with self._route_lock:
            if len(self._route_cache) > 256:
                self._route_cache.clear()
            self._route_cache[cs] = (time.time(), info)
            self._route_inflight.discard(cs)

    def _lookup_route_async(self, callsign: str) -> dict[str, Any]:
        cs = (callsign or "").strip().upper()
        if not cs or len(cs) < 4:
            return {}
        now = time.time()
        with self._route_lock:
            cached = self._route_cache.get(cs)
            if cached is not None:
                ts, info = cached
                ttl = 21600.0 if info else 1800.0
                if now - ts < ttl:
                    return info
            if cs in self._route_inflight or len(self._route_inflight) >= 2:
                return cached[1] if cached is not None else {}
            self._route_inflight.add(cs)
        t = threading.Thread(target=self._fetch_route_worker, args=(cs,), daemon=True)
        t.start()
        return {}

    def get_aircraft_details(self, hex_code: str = "", reg: str = "", callsign: str = "") -> dict[str, Any]:
        """On-demand cached aircraft photo/owner/route lookup via free api.adsbdb.com."""
        ident = (reg or hex_code).strip().upper().lstrip("~")
        hx = (hex_code or "").strip().lower()
        cs = (callsign or "").strip().upper()
        now = time.time()

        ac_info: dict[str, Any] = {}
        if ident:
            with self._route_lock:
                cached = self._ac_detail_cache.get(ident)
                if cached is not None and (now - cached[0]) < (43200.0 if cached[1] else 1800.0):
                    ac_info = dict(cached[1])
            if not ac_info:
                try:
                    url = ADSBDB_AIRCRAFT_URL.format(ident=urllib.request.quote(ident, safe=""))
                    req = urllib.request.Request(url, headers={"User-Agent": "rk3126-frame-hub"})
                    with urllib.request.urlopen(req, timeout=4.5) as resp:
                        if resp.status == 200:
                            payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
                            raw_ac = (payload.get("response") or {}).get("aircraft") or {}
                            if isinstance(raw_ac, dict) and raw_ac:
                                ac_info = {
                                    "type": str(raw_ac.get("type") or "").strip(),
                                    "icao_type": str(raw_ac.get("icao_type") or "").strip(),
                                    "manufacturer": str(raw_ac.get("manufacturer") or "").strip(),
                                    "registration": str(raw_ac.get("registration") or "").strip(),
                                    "owner": str(raw_ac.get("registered_owner") or "").strip(),
                                    "country": str(raw_ac.get("registered_owner_country_name") or "").strip(),
                                    "country_iso": str(raw_ac.get("registered_owner_country_iso_name") or "").strip(),
                                    "photo_url": str(raw_ac.get("url_photo_thumbnail") or "").strip(),
                                }
                except Exception:
                    ac_info = {}
                with self._route_lock:
                    if len(self._ac_detail_cache) > 256:
                        self._ac_detail_cache.clear()
                    self._ac_detail_cache[ident] = (now, ac_info)

        route_info: dict[str, Any] = {}
        if cs and len(cs) >= 4:
            with self._route_lock:
                rc = self._route_cache.get(cs)
                if rc is not None and rc[1]:
                    route_info = dict(rc[1])
            if not route_info:
                # Synchronous single on-demand lookup when user explicitly tapped the plane
                self._fetch_route_worker(cs)
                with self._route_lock:
                    rc = self._route_cache.get(cs)
                    if rc is not None and rc[1]:
                        route_info = dict(rc[1])

        return {
            "hex": hx,
            "reg": reg or ac_info.get("registration", ""),
            "callsign": cs,
            "aircraft": ac_info,
            "route": route_info,
        }

    def _load_daily_stats(self) -> None:
        if self.stats_file is None or not self.stats_file.is_file():
            return
        try:
            d = json.loads(self.stats_file.read_text(encoding="utf-8", errors="ignore"))
            if not isinstance(d, dict) or str(d.get("date") or "") != self.stats_date:
                return
            self.seen_hex = {str(x).lower() for x in (d.get("seen_hex") or []) if x}
            self.seen_airlines = {str(x) for x in (d.get("seen_airlines") or []) if x}
            self.seen_types = {str(x) for x in (d.get("seen_types") or []) if x}
            self.max_range_km = float(d.get("max_range_km") or 0.0)
            mm = d.get("max_range_meta")
            self.max_range_meta = mm if isinstance(mm, dict) else None
            rs = d.get("recent_seen")
            self.recent_seen = rs[:15] if isinstance(rs, list) else []
        except Exception:
            pass

    def _save_daily_stats(self, *, force: bool = False) -> None:
        if self.stats_file is None:
            return
        now = time.time()
        if not force and (not self._dirty_stats or now - self._last_save_ts < 20.0):
            return
        self._last_save_ts = now
        self._dirty_stats = False
        try:
            self.stats_file.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "date": self.stats_date,
                "seen_hex": sorted(self.seen_hex),
                "seen_airlines": sorted(self.seen_airlines),
                "seen_types": sorted(self.seen_types),
                "max_range_km": round(self.max_range_km, 1),
                "max_range_meta": self.max_range_meta,
                "recent_seen": self.recent_seen[:15],
            }
            tmp = self.stats_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.stats_file)
        except Exception:
            pass

    def _reset_if_new_day(self) -> None:
        today = today_iso(self.location.get_timezone())
        if today != self.stats_date:
            self.stats_date = today
            self.seen_hex.clear()
            self.seen_airlines.clear()
            self.seen_types.clear()
            self.max_range_km = 0.0
            self.max_range_meta = None
            self.recent_seen.clear()
            self._save_daily_stats(force=True)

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
                tar_trails = self._read_tar1090_trails(home_lat, home_lon)
                for item in live_data.get("aircraft", []):
                    hex_code = str(item.get("hex", "")).strip().lower()
                    if hex_code and hex_code not in self.seen_hex:
                        self.seen_hex.add(hex_code)
                        self._dirty_stats = True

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

                    alt_raw = item.get("alt_baro", item.get("alt_geom", item.get("altitude")))
                    alt_ft = int(alt_raw) if isinstance(alt_raw, (int, float)) else None
                    nav_alt_raw = item.get("nav_altitude_mcp", item.get("nav_altitude_fms"))
                    nav_alt_ft = int(nav_alt_raw) if isinstance(nav_alt_raw, (int, float)) else None
                    gs_raw = item.get("gs", item.get("speed"))
                    gs_kt = float(gs_raw) if isinstance(gs_raw, (int, float)) else None
                    track_raw = item.get("track")
                    track = float(track_raw) if isinstance(track_raw, (int, float)) else None
                    vr_raw = item.get("baro_rate", item.get("geom_rate", item.get("vert_rate")))
                    vr_fpm = int(vr_raw) if isinstance(vr_raw, (int, float)) else None
                    squawk = item.get("squawk")
                    rssi_raw = item.get("rssi")
                    rssi = round(float(rssi_raw), 1) if isinstance(rssi_raw, (int, float)) else None
                    mach_raw = item.get("mach")
                    mach = round(float(mach_raw), 2) if isinstance(mach_raw, (int, float)) else None
                    wd_raw = item.get("wd")
                    ws_raw = item.get("ws")
                    oat_raw = item.get("oat")

                    # Hold last known telemetry for 90s so sporadic frames don't flicker to "-"
                    mem = self._ac_memory.get(hex_code) or {}
                    if now_ts - float(mem.get("ts", 0.0)) > 90.0:
                        mem = {}
                    if alt_ft is None:
                        alt_ft = mem.get("alt_ft")
                    if nav_alt_ft is None:
                        nav_alt_ft = mem.get("nav_alt_ft")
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
                        "nav_alt_ft": nav_alt_ft,
                        "gs_kt": gs_kt,
                        "track": track,
                        "vr_fpm": vr_fpm,
                        "squawk": squawk,
                        "flight": raw_flight,
                    }

                    has_callsign = bool(raw_flight)
                    callsign = raw_flight or hex_code.upper()
                    alt_m = round(alt_ft * 0.3048) if alt_ft is not None else None
                    nav_alt_m = round(nav_alt_ft * 0.3048) if nav_alt_ft is not None else None
                    meta = self._lookup_aircraft_meta(hex_code)
                    type_code = meta.get("type_code", "")
                    type_label = _prettify_type_desc(meta.get("type_desc", ""))
                    airline = _airline_from_callsign(raw_flight) if has_callsign else ""
                    route_info = self._lookup_route_async(raw_flight) if has_callsign else {}
                    if not airline and route_info.get("airline_api"):
                        airline = str(route_info["airline_api"])
                    sq_str = str(squawk).strip() if squawk is not None else ""
                    emergency_label = EMERGENCY_SQUAWKS.get(sq_str, "")

                    if airline:
                        self.seen_airlines.add(airline)
                    if type_code:
                        self.seen_types.add(type_code)
                    if dist_km > self.max_range_km:
                        self.max_range_km = dist_km
                        self.max_range_meta = {
                            "callsign": callsign if has_callsign else (meta.get("reg") or callsign),
                            "reg": meta.get("reg", ""),
                            "distance_km": round(dist_km, 1),
                            "bearing_deg": round(bearing, 1),
                            "dir": _bearing_to_ru(bearing),
                        }
                        self._save_daily_stats(force=True)
                    if hex_code:
                        existing = next((r for r in self.recent_seen if r["hex"] == hex_code), None)
                        rec = {
                            "hex": hex_code,
                            "callsign": callsign,
                            "airline": airline,
                            "type_desc": type_label or type_code,
                            "reg": meta.get("reg", ""),
                            "route": route_info.get("route", ""),
                            "max_km": round(max(dist_km, existing["max_km"]) if existing else dist_km, 1),
                            "last_ts": int(now_ts),
                        }
                        if existing is not None:
                            self.recent_seen.remove(existing)
                        self.recent_seen.insert(0, rec)
                        if len(self.recent_seen) > 15:
                            del self.recent_seen[15:]

                    # Merge tar1090 history trail (restart-proof) with live in-memory trail
                    tar_tr = tar_trails.get(hex_code) or []
                    mem_tr = self._trails.setdefault(hex_code, [])
                    if not mem_tr or (abs(mem_tr[-1][0] - dist_km) + abs(mem_tr[-1][1] - bearing) * 0.5) >= 0.7:
                        mem_tr.append([round(dist_km, 1), round(bearing, 1), alt_m or 0])
                        if len(mem_tr) > 36:
                            del mem_tr[:-36]
                    trail_pts = list(tar_tr if len(tar_tr) >= len(mem_tr) else mem_tr)
                    if not trail_pts or abs(trail_pts[-1][0] - dist_km) + abs(trail_pts[-1][1] - bearing) * 0.3 >= 0.2:
                        trail_pts.append([round(dist_km, 1), round(bearing, 1), alt_m or 0])

                    aircraft.append({
                        "hex": hex_code,
                        "callsign": callsign,
                        "has_callsign": has_callsign,
                        "airline": airline,
                        "reg": meta.get("reg", ""),
                        "type_code": type_code,
                        "type_desc": type_label,
                        "military": bool(meta.get("military", False)),
                        "route": route_info.get("route", ""),
                        "origin": route_info.get("origin", ""),
                        "origin_city": route_info.get("origin_city", ""),
                        "destination": route_info.get("destination", ""),
                        "destination_city": route_info.get("destination_city", ""),
                        "callsign_iata": route_info.get("callsign_iata", ""),
                        "emergency_label": emergency_label,
                        "lat": round(lat_f, 4),
                        "lon": round(lon_f, 4),
                        "distance_km": round(dist_km, 1),
                        "bearing_deg": round(bearing, 1),
                        "alt_ft": alt_ft,
                        "alt_m": alt_m,
                        "nav_alt_m": nav_alt_m,
                        "speed_kmh": round(gs_kt * 1.852) if gs_kt is not None else None,
                        "mach": mach,
                        "wind_deg": int(wd_raw) if isinstance(wd_raw, (int, float)) else None,
                        "wind_kt": int(ws_raw) if isinstance(ws_raw, (int, float)) else None,
                        "oat_c": round(float(oat_raw), 1) if isinstance(oat_raw, (int, float)) else None,
                        "track": round(track, 1) if track is not None else 0.0,
                        "vr_fpm": int(vr_fpm or 0),
                        "squawk": squawk,
                        "rssi": rssi,
                        "trail": trail_pts[-48:],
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
                    "unique_airlines": len(self.seen_airlines),
                    "unique_types": len(self.seen_types),
                    "max_range_km": round(self.max_range_km, 1),
                    "max_range_meta": self.max_range_meta,
                    "recent_seen": list(self.recent_seen),
                    "msgs_per_sec": self._read_msgs_per_sec(),
                    "fr24_status": self._check_fr24_status(),
                }
                outline = self._read_outline(home_lat, home_lon)
                # Seed max_range_km floor from readsb 24h outline if server restarted before seeing far flights
                if outline:
                    far = max(outline, key=lambda p: p[0])
                    if far[0] > self.max_range_km:
                        self.max_range_km = float(far[0])
                        self.max_range_meta = {
                            "callsign": "покрытие 24ч",
                            "reg": "",
                            "distance_km": round(float(far[0]), 1),
                            "bearing_deg": round(float(far[1]), 1),
                            "dir": _bearing_to_ru(float(far[1])),
                        }
                        self._dirty_stats = True
                stats["max_range_km"] = round(self.max_range_km, 1)
                stats["max_range_meta"] = self.max_range_meta
                self._save_daily_stats()
                airport = self._get_nearest_airport(home_lat, home_lon, max_km)

            return {
                "mode": "live",
                "source": source,
                "center": {"lat": home_lat, "lon": home_lon, "name": home_city},
                "range_km": max_km,
                "airport": airport,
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
