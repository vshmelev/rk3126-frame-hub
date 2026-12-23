"""Static vector radar basemap builder (pure stdlib, location-agnostic).

Downloads public-domain Natural Earth GeoJSON layers once, clips and simplifies
features around the configured home coordinates, and caches a compact JSON file
in data/radar_basemap_cache.json (gitignored). Serves pre-projected SVG paths for
the 400x400 radar coordinate space so RK3126 renders the layer statically once.
"""

from __future__ import annotations

import json
import math
import os
import threading
import urllib.request
from pathlib import Path
from typing import Any

from .location import LocationService
from .radar import haversine_km_and_bearing

NE_BASE = "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson"
BORDERS_URL = f"{NE_BASE}/ne_10m_admin_0_boundary_lines_land.geojson"
RIVERS_URL = f"{NE_BASE}/ne_10m_rivers_lake_centerlines.geojson"
COASTLINE_URL = f"{NE_BASE}/ne_50m_coastline.geojson"
PLACES_URL = f"{NE_BASE}/ne_10m_populated_places_simple.geojson"
TILE_URLS = {
    "base": "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}",
    "ref": "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Reference/MapServer/tile/{z}/{y}/{x}",
}
MAX_TILE_BYTES = 512 * 1024

CACHE_RADIUS_KM = 260.0
SIMPLIFY_KM = 0.8
RADAR_CENTER = 200.0
RADAR_RADIUS = 176.0


def _bbox_for_radius(lat: float, lon: float, radius_km: float) -> tuple[float, float, float, float]:
    dlat = radius_km / 111.0
    cos_lat = max(0.15, math.cos(math.radians(lat)))
    dlon = radius_km / (111.0 * cos_lat)
    return (lat - dlat, lat + dlat, lon - dlon, lon + dlon)


def _in_bbox(lat: float, lon: float, bbox: tuple[float, float, float, float]) -> bool:
    return bbox[0] <= lat <= bbox[1] and bbox[2] <= lon <= bbox[3]


def _dist_approx_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    cos_lat = math.cos(math.radians((lat1 + lat2) * 0.5))
    return math.hypot((lat2 - lat1) * 111.0, (lon2 - lon1) * 111.0 * cos_lat)


def _extract_lines(geom: dict[str, Any]) -> list[list[list[float]]]:
    gtype = geom.get("type")
    coords = geom.get("coordinates") or []
    if gtype == "LineString":
        return [coords]
    if gtype == "MultiLineString":
        return [line for line in coords if isinstance(line, list)]
    return []


def _clip_and_simplify_lines(
    geojson: dict[str, Any],
    bbox: tuple[float, float, float, float],
    min_step_km: float = SIMPLIFY_KM,
) -> list[list[list[float]]]:
    """Keep line segments passing through bbox and thin vertices by distance."""
    result: list[list[list[float]]] = []
    for feat in geojson.get("features") or []:
        geom = feat.get("geometry") or {}
        for line in _extract_lines(geom):
            run: list[list[float]] = []
            prev_in = False
            for pt in line:
                if not isinstance(pt, (list, tuple)) or len(pt) < 2:
                    continue
                lon, lat = float(pt[0]), float(pt[1])
                inside = _in_bbox(lat, lon, bbox)
                if inside:
                    if not run or _dist_approx_km(run[-1][0], run[-1][1], lat, lon) >= min_step_km:
                        run.append([round(lat, 4), round(lon, 4)])
                elif prev_in:
                    # Keep 1 outside vertex so lines extend cleanly past the clip circle
                    run.append([round(lat, 4), round(lon, 4)])
                    if len(run) >= 2:
                        result.append(run)
                    run = []
                prev_in = inside
            if len(run) >= 2:
                result.append(run)
    return result


def _extract_cities(
    geojson: dict[str, Any],
    home_lat: float,
    home_lon: float,
    bbox: tuple[float, float, float, float],
) -> list[dict[str, Any]]:
    cities: list[dict[str, Any]] = []
    for feat in geojson.get("features") or []:
        geom = feat.get("geometry") or {}
        if geom.get("type") != "Point":
            continue
        coords = geom.get("coordinates") or []
        if len(coords) < 2:
            continue
        lon, lat = float(coords[0]), float(coords[1])
        if not _in_bbox(lat, lon, bbox):
            continue
        props = feat.get("properties") or {}
        name = str(props.get("name") or props.get("nameascii") or "").strip()
        if not name:
            continue
        pop = int(props.get("pop_max") or props.get("pop_min") or 0)
        dist_km, _ = haversine_km_and_bearing(home_lat, home_lon, lat, lon)
        # Skip home city itself (already marked at center)
        if dist_km < 9.0 or dist_km > CACHE_RADIUS_KM:
            continue
        cities.append({
            "name": name,
            "lat": round(lat, 4),
            "lon": round(lon, 4),
            "pop": pop,
            "cap": 1 if int(props.get("adm0cap") or 0) == 1 else 0,
            "adm1": 1 if int(props.get("featurecla", "").startswith("Admin-1")) else 0,
        })
    cities.sort(key=lambda c: (c["cap"], c["adm1"], c["pop"]), reverse=True)
    return cities[:120]


def _fetch_json(url: str, timeout: float = 25.0) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": "rk3126-frame-hub/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class RadarBasemapService:
    def __init__(self, location_service: LocationService, cache_file: Path, tiles_dir: Path | None = None) -> None:
        self.location_service = location_service
        self.cache_file = cache_file
        self.tiles_dir = tiles_dir or (cache_file.parent / "radar_tiles_cache")
        self.tiles_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._data: dict[str, Any] | None = None
        self._load_cache()

    def _load_cache(self) -> None:
        if not self.cache_file.is_file():
            return
        try:
            d = json.loads(self.cache_file.read_text(encoding="utf-8"))
            if isinstance(d, dict) and d.get("version") == 1:
                self._data = d
        except Exception:
            pass

    def _save_cache(self, data: dict[str, Any]) -> None:
        self.cache_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.cache_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, self.cache_file)

    def _ensure_data(self, lat: float, lon: float, *, force: bool = False) -> dict[str, Any]:
        with self._lock:
            cur = self._data
            if not force and cur is not None:
                c_lat = float(cur.get("lat") or 0.0)
                c_lon = float(cur.get("lon") or 0.0)
                if _dist_approx_km(c_lat, c_lon, lat, lon) < 5.0:
                    return cur

        bbox = _bbox_for_radius(lat, lon, CACHE_RADIUS_KM + 40.0)
        borders = _clip_and_simplify_lines(_fetch_json(BORDERS_URL), bbox, min_step_km=0.9)
        rivers = _clip_and_simplify_lines(_fetch_json(RIVERS_URL), bbox, min_step_km=1.1)
        try:
            coastline = _clip_and_simplify_lines(_fetch_json(COASTLINE_URL), bbox, min_step_km=1.1)
        except Exception:
            coastline = []
        cities = _extract_cities(_fetch_json(PLACES_URL), lat, lon, bbox)

        payload = {
            "version": 1,
            "lat": round(lat, 4),
            "lon": round(lon, 4),
            "borders": borders,
            "rivers": rivers,
            "coastline": coastline,
            "cities": cities,
        }
        with self._lock:
            self._data = payload
            try:
                self._save_cache(payload)
            except Exception:
                pass
        return payload

    def _project_lines(
        self,
        lines: list[list[list[float]]],
        home_lat: float,
        home_lon: float,
        range_km: float,
    ) -> list[str]:
        out: list[str] = []
        max_r = RADAR_RADIUS * 1.45  # allow lines to extend into corners of South view
        for line in lines:
            pts: list[str] = []
            for lat, lon in line:
                dk, brg = haversine_km_and_bearing(home_lat, home_lon, lat, lon)
                r = (dk / range_km) * RADAR_RADIUS
                if r > max_r * 1.35:
                    if len(pts) >= 2:
                        out.append(" ".join(pts))
                    pts = []
                    continue
                rad = math.radians(brg)
                x = RADAR_CENTER + r * math.sin(rad)
                y = RADAR_CENTER - r * math.cos(rad)
                pts.append(f"{x:.1f},{y:.1f}")
            if len(pts) >= 2:
                out.append(" ".join(pts))
        return out

    def get_svg_layer(self, range_km: float = 110.0, *, force: bool = False) -> dict[str, Any]:
        loc = self.location_service.get_config()
        lat = loc.get("lat")
        lon = loc.get("lon")
        if lat is None or lon is None:
            return {"ok": False, "error": "Location not configured", "borders": [], "rivers": [], "coastline": [], "cities": []}
        lat_f, lon_f = float(lat), float(lon)
        r_km = max(20.0, min(250.0, float(range_km or 110.0)))

        raw = self._ensure_data(lat_f, lon_f, force=force)
        borders = self._project_lines(raw.get("borders") or [], lat_f, lon_f, r_km)
        rivers = self._project_lines(raw.get("rivers") or [], lat_f, lon_f, r_km)
        coastline = self._project_lines(raw.get("coastline") or [], lat_f, lon_f, r_km)

        # Declutter cities in SVG coordinate space so labels stay readable
        placed: list[tuple[float, float]] = [(RADAR_CENTER, RADAR_CENTER)]
        cities_out: list[dict[str, Any]] = []
        max_city_km = r_km * 1.25  # keep slightly outside circle for rectangular South view
        min_gap = 34.0 if r_km <= 120 else 38.0
        for c in raw.get("cities") or []:
            dk, brg = haversine_km_and_bearing(lat_f, lon_f, float(c["lat"]), float(c["lon"]))
            if dk > max_city_km or dk < 9.0:
                continue
            r = (dk / r_km) * RADAR_RADIUS
            rad = math.radians(brg)
            x = RADAR_CENTER + r * math.sin(rad)
            y = RADAR_CENTER - r * math.cos(rad)
            if x < 14 or x > 386 or y < 16 or y > 384:
                continue
            if any(math.hypot(x - px, y - py) < min_gap for px, py in placed):
                continue
            placed.append((x, y))
            cities_out.append({
                "name": c["name"],
                "x": round(x, 1),
                "y": round(y, 1),
                "major": bool(c.get("cap") or int(c.get("pop") or 0) >= 180000),
            })
            if len(cities_out) >= 18:
                break

        return {
            "ok": True,
            "range_km": r_km,
            "borders": borders,
            "rivers": rivers,
            "coastline": coastline,
            "cities": cities_out,
        }

    # ---------------- RASTER TILES (Esri World Dark Gray, cached) ----------------
    def get_tile_layout(self, range_km: float = 110.0) -> dict[str, Any]:
        loc = self.location_service.get_config()
        lat = loc.get("lat")
        lon = loc.get("lon")
        if lat is None or lon is None:
            return {"ok": False, "error": "Location not configured", "tiles": []}
        lat_f = max(-80.0, min(80.0, float(lat)))
        lon_f = float(lon)
        r_km = max(20.0, min(250.0, float(range_km or 110.0)))

        if r_km <= 65.0:
            z = 9
        elif r_km <= 135.0:
            z = 8
        else:
            z = 7

        n = 1 << z
        fx = (lon_f + 180.0) / 360.0 * n
        lat_rad = math.radians(lat_f)
        fy = (1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n

        km_per_tile = 40075.016686 * math.cos(lat_rad) / n
        tile_svg = (km_per_tile / r_km) * RADAR_RADIUS
        if tile_svg <= 10.0:
            return {"ok": False, "error": "Invalid tile scale", "tiles": []}

        # Cover full 400x400 SVG canvas plus generous margin so full-bleed South view never shows hard edges
        half_tiles = min(3, int(math.ceil(280.0 / tile_svg)) + 1)
        ix0 = int(math.floor(fx))
        iy0 = int(math.floor(fy))
        tiles: list[dict[str, Any]] = []
        for ty in range(iy0 - half_tiles, iy0 + half_tiles + 1):
            if ty < 0 or ty >= n:
                continue
            y_pos = RADAR_CENTER + (ty - fy) * tile_svg
            if y_pos + tile_svg < -120.0 or y_pos > 520.0:
                continue
            for tx in range(ix0 - half_tiles, ix0 + half_tiles + 1):
                x_pos = RADAR_CENTER + (tx - fx) * tile_svg
                if x_pos + tile_svg < -120.0 or x_pos > 520.0:
                    continue
                tx_wrap = tx % n
                tiles.append({
                    "base": f"/api/radar/tile/base/{z}/{ty}/{tx_wrap}.png",
                    "ref": f"/api/radar/tile/ref/{z}/{ty}/{tx_wrap}.png",
                    "x": round(x_pos, 2),
                    "y": round(y_pos, 2),
                    # Tiny overlap prevents hairline seams on Mali-400/WebView scaling
                    "size": round(tile_svg + 0.8, 2),
                })

        return {
            "ok": True,
            "range_km": r_km,
            "z": z,
            "attribution": "Esri, HERE, Garmin, © OpenStreetMap",
            "tiles": tiles,
        }

    def get_tile_bytes(self, layer: str, z: int, y: int, x: int) -> tuple[bytes, str] | None:
        if layer not in TILE_URLS:
            return None
        if not (6 <= z <= 11):
            return None
        n = 1 << z
        if not (0 <= y < n and 0 <= x < n):
            return None

        cache_path = self.tiles_dir / f"{layer}_{z}_{y}_{x}.png"
        if cache_path.is_file():
            try:
                return cache_path.read_bytes(), "image/png"
            except OSError:
                pass

        url = TILE_URLS[layer].format(z=z, y=y, x=x)
        req = urllib.request.Request(url, headers={"User-Agent": "rk3126-frame-hub/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                ct = str(resp.headers.get("Content-Type") or "image/png").split(";", 1)[0].strip()
                if not ct.startswith("image/"):
                    return None
                data = resp.read(MAX_TILE_BYTES + 1)
                if not data or len(data) > MAX_TILE_BYTES:
                    return None
        except Exception:
            return None

        try:
            tmp = self.tiles_dir / f"{layer}_{z}_{y}_{x}.{threading.get_ident()}.tmp"
            tmp.write_bytes(data)
            os.replace(tmp, cache_path)
        except OSError:
            pass
        return data, ct
