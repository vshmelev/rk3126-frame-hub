#!/usr/bin/env python3
"""Modular local hub server for Android / Frameo photo frame dashboards.

Serves:
  - /                    Frame dashboard (driven by data/config.json)
  - /tasks               Mobile-friendly task manager for phone
  - /manifest.webmanifest PWA manifest
  - /api/config          GET, PUT (location + layout + theme + pages + widgets)
  - /api/search/city     GET ?q=... (Open-Meteo Geocoding proxy)
  - /api/search/symbol   GET ?q=... (Yahoo Finance Search proxy)
  - /api/tasks           GET, POST
  - /api/tasks/<id>      PATCH, DELETE
  - /api/tasks/clear-done POST
  - /api/tasks/google/*  GET/PUT/POST (OAuth2 setup, tasklist picker, disconnect)
  - /api/radar           GET (live dump1090/readsb or animated demo fallback)
  - /api/radar/aircraft  GET (on-demand aircraft photo/owner/route via adsbdb)
  - /api/markets         GET (FX, ETFs, indices, crypto via Yahoo Finance)
  - /api/home            GET (Home Assistant smart-home entities & Appartme)
  - /api/home/discover   GET (list all HA entities for Settings picker)
  - /api/home/settings   GET, PUT (HA URL + write-only Long-Lived Access Token)
  - /api/home/call       POST (toggle light/switch, control valve/climate/cover)
  - /api/system          GET (Raspberry Pi temperature, resources, services & 24h chart)
  - /api/photos/*        GET/PUT/POST (read-only Google Drive slideshow & cached previews)
  - /api/widgets/<id>    GET (unified widget data endpoint)
  - /api/health          GET

Uses only the Python 3 standard library.
"""

from __future__ import annotations

import json
import os
import re
import threading
import urllib.parse
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from widgets.google_calendar import GoogleCalendarService
from widgets.google_tasks import GoogleTasksService
from widgets.homeassistant import ENTITY_ID_RE, HomeAssistantService
from widgets.location import LocationService
from widgets.markets import MarketsService
from widgets.photos import GoogleDrivePhotosService
from widgets.radar import RadarService
from widgets.radar_map import RadarBasemapService
from widgets.system import SystemService
from widgets.tasks import LocalTasksStore

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
CONFIG_FILE = DATA_DIR / "config.json"
DEFAULT_CONFIG_FILE = BASE_DIR / "config.example.json"
TASKS_FILE = DATA_DIR / "tasks.json"
LOCATION_CACHE_FILE = DATA_DIR / "location_cache.json"
MARKETS_CACHE_FILE = DATA_DIR / "markets_cache.json"
HA_SECRETS_FILE = DATA_DIR / "ha_secrets.json"
GOOGLE_TASKS_SECRETS_FILE = DATA_DIR / "google_tasks_secrets.json"
GOOGLE_TASKS_CACHE_FILE = DATA_DIR / "google_tasks_cache.json"
GOOGLE_CALENDAR_SECRETS_FILE = DATA_DIR / "google_calendar_secrets.json"
GOOGLE_CALENDAR_CACHE_FILE = DATA_DIR / "google_calendar_cache.json"
GOOGLE_DRIVE_SECRETS_FILE = DATA_DIR / "google_drive_secrets.json"
PHOTOS_CACHE_DIR = DATA_DIR / "photos_cache"
RADAR_STATS_FILE = DATA_DIR / "radar_stats.json"
RADAR_BASEMAP_FILE = DATA_DIR / "radar_basemap_cache.json"
RADAR_TILES_DIR = DATA_DIR / "radar_tiles_cache"

HOST = os.environ.get("FRAME_HUB_HOST", "0.0.0.0")
PORT = int(os.environ.get("FRAME_HUB_PORT", "8081"))
ENV_RADAR_KM = os.environ.get("FRAME_HUB_RADAR_KM")

CONFIG_LOCK = threading.Lock()
HM_RE = re.compile(r"^\d{2}:\d{2}$")
ALLOWED_PAGE_IDS = ("home", "radar", "weather", "tasks", "markets", "smarthome", "photos", "system", "settings")
ALLOWED_PAGE_ICONS = ("home", "radar", "weather", "tasks", "markets", "smarthome", "photos", "system", "settings")
ALLOWED_SCR_IDS = ("day_gainers", "day_losers", "most_actives")
UA = "Mozilla/5.0 (compatible; rk3126-frame-hub/1.0)"


def load_hub_config() -> dict[str, Any]:
    """Load data/config.json (falling back to config.example.json)."""
    with CONFIG_LOCK:
        for path in (CONFIG_FILE, DEFAULT_CONFIG_FILE):
            if path.is_file():
                try:
                    cfg = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(cfg, dict) and isinstance(cfg.get("widgets"), list):
                        return cfg
                except Exception:
                    pass
    return {
        "layout": {"default_page": "home", "idle_return_min": 120},
        "theme": {"night_start": "22:30", "night_end": "07:00"},
        "pages": [
            {"id": "home", "title": "Главная", "icon": "home", "enabled": True},
            {"id": "radar", "title": "Радар", "icon": "radar", "enabled": True},
            {"id": "weather", "title": "Погода", "icon": "weather", "enabled": True},
            {"id": "tasks", "title": "Задачи", "icon": "tasks", "enabled": True},
            {"id": "markets", "title": "Финансы", "icon": "markets", "enabled": True},
            {"id": "smarthome", "title": "Дом", "icon": "smarthome", "enabled": True},
            {"id": "photos", "title": "Фото", "icon": "photos", "enabled": True},
            {"id": "system", "title": "Система", "icon": "system", "enabled": True},
            {"id": "settings", "title": "Настройки", "icon": "settings", "enabled": True},
        ],
        "widgets": [
            {"id": "clock", "type": "clock", "enabled": True, "options": {"world_clocks": []}},
            {"id": "radar", "type": "radar", "enabled": True, "options": {"range_km": 110, "refresh_ms": 2000}},
            {"id": "weather", "type": "weather", "enabled": True, "options": {"days": 7, "refresh_min": 10, "world_weather": []}},
            {"id": "tasks", "type": "tasks", "enabled": True, "options": {"provider": "local", "refresh_ms": 4000, "home_limit": 4}},
        ],
    }


def _clamp_int(val: Any, lo: int, hi: int, default: int) -> int:
    try:
        return max(lo, min(hi, int(val)))
    except (TypeError, ValueError):
        return default


def _clamp_float(val: Any, lo: float, hi: float, default: float) -> float:
    try:
        return max(lo, min(hi, float(val)))
    except (TypeError, ValueError):
        return default


def _valid_tz(tz_name: Any) -> bool:
    if not tz_name or not isinstance(tz_name, str):
        return False
    try:
        ZoneInfo(tz_name.strip())
        return True
    except Exception:
        return False


def validate_and_normalize_config(raw: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Validate and safely normalize incoming config from Settings UI."""
    # Theme
    raw_theme = raw.get("theme") if isinstance(raw.get("theme"), dict) else current.get("theme", {})
    night_start = str(raw_theme.get("night_start", "22:30")).strip()
    night_end = str(raw_theme.get("night_end", "07:00")).strip()
    if not HM_RE.match(night_start):
        night_start = "22:30"
    if not HM_RE.match(night_end):
        night_end = "07:00"

    # Pages
    raw_pages = raw.get("pages") if isinstance(raw.get("pages"), list) else current.get("pages", [])
    seen_pids: set[str] = set()
    pages: list[dict[str, Any]] = []
    for p in raw_pages:
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id", "")).strip()
        if pid not in ALLOWED_PAGE_IDS or pid in seen_pids:
            continue
        seen_pids.add(pid)
        icon = str(p.get("icon") or pid).strip()
        if icon not in ALLOWED_PAGE_ICONS:
            icon = pid
        pages.append({
            "id": pid,
            "title": str(p.get("title") or pid).strip()[:24] or pid,
            "icon": icon,
            "enabled": True if pid == "settings" else bool(p.get("enabled", True)),
        })

    # Ensure settings page is always present & enabled
    if "settings" not in seen_pids:
        pages.append({"id": "settings", "title": "Настройки", "icon": "settings", "enabled": True})
    # Ensure at least one non-settings page remains enabled
    if not any(p["enabled"] and p["id"] != "settings" for p in pages):
        for p in pages:
            if p["id"] == "home":
                p["enabled"] = True
                break
        else:
            if pages:
                pages[0]["enabled"] = True

    enabled_non_settings = [p["id"] for p in pages if p["enabled"] and p["id"] != "settings"]

    # Layout
    raw_layout = raw.get("layout") if isinstance(raw.get("layout"), dict) else current.get("layout", {})
    default_page = str(raw_layout.get("default_page") or "home").strip()
    if default_page not in enabled_non_settings:
        default_page = enabled_non_settings[0] if enabled_non_settings else "home"
    idle_return_min = _clamp_int(raw_layout.get("idle_return_min", 120), 0, 1440, 120)
    raw_hc = raw_layout.get("home_cards") if isinstance(raw_layout.get("home_cards"), dict) else {}
    home_cards = {
        k: bool(raw_hc.get(k, True))
        for k in ("weather", "radar", "tasks", "smarthome", "markets")
    }

    # Widgets
    raw_widgets = raw.get("widgets") if isinstance(raw.get("widgets"), list) else current.get("widgets", [])
    widgets: list[dict[str, Any]] = []
    seen_wids: set[str] = set()

    for w in raw_widgets:
        if not isinstance(w, dict):
            continue
        wtype = str(w.get("type", "")).strip()
        wid = str(w.get("id") or wtype).strip()
        if not wid or wid in seen_wids:
            continue
        seen_wids.add(wid)
        opts = w.get("options") if isinstance(w.get("options"), dict) else {}
        enabled = bool(w.get("enabled", True))

        if wtype == "clock":
            wc_out: list[dict[str, str]] = []
            for item in (opts.get("world_clocks") or [])[:3]:
                if not isinstance(item, dict):
                    continue
                tz = str(item.get("timezone") or "").strip()
                label = str(item.get("label") or tz).strip()[:28]
                if _valid_tz(tz):
                    wc_out.append({"label": label or tz, "timezone": tz})
            widgets.append({"id": wid, "type": "clock", "enabled": enabled, "options": {"world_clocks": wc_out}})

        elif wtype == "radar":
            widgets.append({
                "id": wid,
                "type": "radar",
                "enabled": enabled,
                "options": {
                    "range_km": _clamp_int(opts.get("range_km", 110), 20, 400, 110),
                    "refresh_ms": _clamp_int(opts.get("refresh_ms", 2000), 1000, 15000, 2000),
                },
            })

        elif wtype == "weather":
            ww_out: list[dict[str, Any]] = []
            for item in (opts.get("world_weather") or [])[:3]:
                if not isinstance(item, dict):
                    continue
                try:
                    lat = round(float(item["lat"]), 4)
                    lon = round(float(item["lon"]), 4)
                except (KeyError, TypeError, ValueError):
                    continue
                if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                    continue
                tz = str(item.get("timezone") or "auto").strip()
                if tz != "auto" and not _valid_tz(tz):
                    tz = "auto"
                label = str(item.get("label") or f"{lat},{lon}").strip()[:28]
                ww_out.append({"label": label, "lat": lat, "lon": lon, "timezone": tz})
            widgets.append({
                "id": wid,
                "type": "weather",
                "enabled": enabled,
                "options": {
                    "days": _clamp_int(opts.get("days", 7), 3, 7, 7),
                    "refresh_min": _clamp_int(opts.get("refresh_min", 10), 5, 60, 10),
                    "world_weather": ww_out,
                },
            })

        elif wtype == "tasks":
            prov = str(opts.get("provider") or "local").strip().lower()
            if prov not in ("local", "google"):
                prov = "local"
            cal_ids_raw = opts.get("google_calendar_ids")
            cal_ids: list[str] = []
            if isinstance(cal_ids_raw, list):
                seen_c: set[str] = set()
                for c_item in cal_ids_raw[:10]:
                    cs = str(c_item or "").strip()
                    if cs and cs not in seen_c:
                        seen_c.add(cs)
                        cal_ids.append(cs)
            widgets.append({
                "id": wid,
                "type": "tasks",
                "enabled": enabled,
                "options": {
                    "provider": prov,
                    "google_tasklist_id": str(opts.get("google_tasklist_id") or "@default").strip() or "@default",
                    "refresh_sec": _clamp_int(opts.get("refresh_sec", 60), 15, 600, 60),
                    "refresh_ms": _clamp_int(opts.get("refresh_ms", 4000), 2000, 30000, 4000),
                    "home_limit": _clamp_int(opts.get("home_limit", 4), 1, 10, 4),
                    "calendar_enabled": bool(opts.get("calendar_enabled", True)),
                    "google_calendar_ids": cal_ids,
                    "calendar_days": _clamp_int(opts.get("calendar_days", 14), 3, 30, 14),
                    "calendar_refresh_sec": _clamp_int(opts.get("calendar_refresh_sec", 300), 60, 3600, 300),
                },
            })

        elif wtype == "markets":
            m_pages: list[dict[str, Any]] = []
            for idx, mp in enumerate((opts.get("pages") or [])[:4]):
                if not isinstance(mp, dict):
                    continue
                pid = str(mp.get("id") or f"group-{idx}").strip()[:24]
                title = str(mp.get("title") or pid).strip()[:24]
                ptype = str(mp.get("type") or "symbols").strip()
                if ptype == "screener":
                    scr_id = str(mp.get("scr_id") or "day_gainers").strip()
                    if scr_id not in ALLOWED_SCR_IDS:
                        scr_id = "day_gainers"
                    m_pages.append({
                        "id": pid,
                        "title": title,
                        "type": "screener",
                        "scr_id": scr_id,
                        "count": _clamp_int(mp.get("count", 5), 1, 8, 5),
                    })
                elif ptype == "trending":
                    region = re.sub(r"[^A-Za-z]", "", str(mp.get("region") or "US")).upper()[:2] or "US"
                    m_pages.append({
                        "id": pid,
                        "title": title,
                        "type": "trending",
                        "region": region,
                        "count": _clamp_int(mp.get("count", 5), 1, 8, 5),
                    })
                else:
                    syms: list[dict[str, Any]] = []
                    for s in (mp.get("symbols") or [])[:8]:
                        if isinstance(s, str):
                            code = s.strip()
                            if code:
                                syms.append({"symbol": code[:20], "label": code[:24]})
                        elif isinstance(s, dict):
                            code = str(s.get("symbol") or "").strip()[:20]
                            if not code:
                                continue
                            entry: dict[str, Any] = {
                                "symbol": code,
                                "label": str(s.get("label") or code).strip()[:24],
                            }
                            if s.get("decimals") is not None and s.get("decimals") != "":
                                entry["decimals"] = _clamp_int(s.get("decimals"), 0, 5, 2)
                            if "currency" in s and s["currency"] is not None:
                                entry["currency"] = str(s["currency"]).strip()[:6]
                            syms.append(entry)
                    m_pages.append({
                        "id": pid,
                        "title": title,
                        "type": "symbols",
                        "symbols": syms,
                    })

            page_ids = [mp["id"] for mp in m_pages]
            home_page_id = str(opts.get("home_page_id") or "").strip()
            if home_page_id not in page_ids and page_ids:
                home_page_id = page_ids[0]

            chart_range = str(opts.get("range") or "1d").strip()
            if chart_range not in ("1d", "5d", "1mo", "3mo", "1y"):
                chart_range = "1d"

            widgets.append({
                "id": wid,
                "type": "markets",
                "enabled": enabled,
                "options": {
                    "refresh_min": _clamp_int(opts.get("refresh_min", 10), 5, 60, 10),
                    "highlight_pct": round(_clamp_float(opts.get("highlight_pct", 2.5), 0.1, 50.0, 2.5), 2),
                    "range": chart_range,
                    "sparkline": bool(opts.get("sparkline", True)),
                    "home_page_id": home_page_id,
                    "pages": m_pages,
                },
            })

        elif wtype == "homeassistant":
            entities_out: list[str] = []
            seen_eids: set[str] = set()
            for eid_raw in (opts.get("entities") or [])[:48]:
                eid = str(eid_raw or "").strip()
                if ENTITY_ID_RE.match(eid) and eid not in seen_eids:
                    seen_eids.add(eid)
                    entities_out.append(eid)
            labels_out: dict[str, str] = {}
            raw_labels = opts.get("labels")
            if isinstance(raw_labels, dict):
                for k, v in list(raw_labels.items())[:48]:
                    ek = str(k or "").strip()
                    lv = str(v or "").strip()[:36]
                    if ENTITY_ID_RE.match(ek) and lv:
                        labels_out[ek] = lv
            widgets.append({
                "id": wid,
                "type": "homeassistant",
                "enabled": enabled,
                "options": {
                    "refresh_sec": _clamp_int(opts.get("refresh_sec", 15), 5, 120, 15),
                    "tariff_pln_kwh": round(_clamp_float(opts.get("tariff_pln_kwh", 0.97), 0.0, 20.0, 0.97), 3),
                    "fixed_monthly_pln": round(_clamp_float(opts.get("fixed_monthly_pln", 32.0), 0.0, 500.0, 32.0), 2),
                    "entities": entities_out,
                    "labels": labels_out,
                },
            })

        elif wtype == "photos":
            widgets.append({
                "id": wid,
                "type": "photos",
                "enabled": enabled,
                "options": {
                    "provider": "google_drive",
                    "folder_id": str(opts.get("folder_id") or "").strip(),
                    "interval_sec": _clamp_int(opts.get("interval_sec", 20), 5, 300, 20),
                    "shuffle": bool(opts.get("shuffle", True)),
                },
            })

    return {
        "layout": {
            "default_page": default_page,
            "idle_return_min": idle_return_min,
            "home_cards": home_cards,
        },
        "theme": {"night_start": night_start, "night_end": night_end},
        "pages": pages,
        "widgets": widgets,
    }


def save_hub_config(cfg: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with CONFIG_LOCK:
        tmp = CONFIG_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, CONFIG_FILE)


def search_cities(query: str) -> list[dict[str, Any]]:
    q = query.strip()
    if len(q) < 2:
        return []
    url = (
        "https://geocoding-api.open-meteo.com/v1/search"
        f"?name={urllib.parse.quote(q)}&count=7&language=ru&format=json"
    )
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=5.0) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="ignore"))
    out: list[dict[str, Any]] = []
    for item in (data.get("results") or []):
        if item.get("latitude") is None or item.get("longitude") is None:
            continue
        out.append({
            "name": str(item.get("name") or "").strip(),
            "country": str(item.get("country") or "").strip(),
            "admin1": str(item.get("admin1") or "").strip(),
            "lat": round(float(item["latitude"]), 4),
            "lon": round(float(item["longitude"]), 4),
            "timezone": str(item.get("timezone") or "UTC").strip(),
        })
    return out


def search_symbols(query: str) -> list[dict[str, Any]]:
    q = query.strip()
    if len(q) < 1:
        return []
    url = (
        "https://query1.finance.yahoo.com/v1/finance/search"
        f"?q={urllib.parse.quote(q)}&quotesCount=8&newsCount=0"
    )
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=5.0) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="ignore"))
    out: list[dict[str, Any]] = []
    for item in (data.get("quotes") or []):
        sym = str(item.get("symbol") or "").strip()
        if not sym:
            continue
        out.append({
            "symbol": sym,
            "name": str(item.get("shortname") or item.get("longname") or sym).strip(),
            "exchange": str(item.get("exchDisp") or item.get("exchange") or "").strip(),
            "type": str(item.get("typeDisp") or item.get("quoteType") or "").strip(),
        })
    return out


def find_widget(cfg: dict[str, Any], widget_id: str | None = None, widget_type: str | None = None) -> dict[str, Any] | None:
    for w in cfg.get("widgets", []):
        if widget_id and w.get("id") == widget_id:
            return w
        if widget_type and w.get("type") == widget_type:
            return w
    return None


def get_radar_range_km(cfg: dict[str, Any], widget: dict[str, Any] | None = None) -> float:
    if ENV_RADAR_KM:
        try:
            return float(ENV_RADAR_KM)
        except ValueError:
            pass
    w = widget or find_widget(cfg, widget_type="radar")
    opts = (w or {}).get("options") or {}
    try:
        return float(opts.get("range_km", 110.0))
    except (TypeError, ValueError):
        return 110.0


LOCATION_SERVICE = LocationService(LOCATION_CACHE_FILE)
TASKS_STORE = LocalTasksStore(TASKS_FILE, LOCATION_SERVICE)
GOOGLE_TASKS_SERVICE = GoogleTasksService(GOOGLE_TASKS_SECRETS_FILE, GOOGLE_TASKS_CACHE_FILE, LOCATION_SERVICE)
GOOGLE_CALENDAR_SERVICE = GoogleCalendarService(
    GOOGLE_CALENDAR_SECRETS_FILE,
    GOOGLE_CALENDAR_CACHE_FILE,
    LOCATION_SERVICE,
    tasks_secrets_file=GOOGLE_TASKS_SECRETS_FILE,
)
RADAR_SERVICE = RadarService(LOCATION_SERVICE, stats_file=RADAR_STATS_FILE)
RADAR_BASEMAP_SERVICE = RadarBasemapService(LOCATION_SERVICE, RADAR_BASEMAP_FILE, tiles_dir=RADAR_TILES_DIR)
MARKETS_SERVICE = MarketsService(MARKETS_CACHE_FILE)
HA_SERVICE = HomeAssistantService(HA_SECRETS_FILE)
PHOTOS_SERVICE = GoogleDrivePhotosService(
    GOOGLE_DRIVE_SECRETS_FILE,
    PHOTOS_CACHE_DIR,
    tasks_secrets_file=GOOGLE_TASKS_SECRETS_FILE,
)
SYSTEM_SERVICE = SystemService()


def get_tasks_opts(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    c = cfg or load_hub_config()
    w = find_widget(c, widget_type="tasks")
    opts = (w or {}).get("options") or {}
    prov = str(opts.get("provider") or "local").strip().lower()
    return {
        "provider": "google" if prov == "google" else "local",
        "tasklist_id": str(opts.get("google_tasklist_id") or "@default").strip() or "@default",
        "refresh_sec": float(opts.get("refresh_sec", 60) or 60),
    }


def list_active_tasks(cfg: dict[str, Any] | None = None, *, force: bool = False) -> dict[str, Any]:
    topt = get_tasks_opts(cfg)
    if topt["provider"] == "google":
        return GOOGLE_TASKS_SERVICE.list_tasks(
            tasklist_id=topt["tasklist_id"],
            refresh_sec=topt["refresh_sec"],
            force=force,
        )
    return TASKS_STORE.list_tasks()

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
        if args and any(p in str(args[0]) for p in ("/api/radar", "/api/tasks", "/api/calendar", "/api/markets", "/api/home", "/api/photos", "/api/system", "/api/widgets")):
            return
        super().log_message(format, *args)

    def _send_bytes(self, status: int, body: bytes, content_type: str, cache_control: str = "no-store") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0 or length > 262144:
            return {}
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Expected JSON object")
        return data

    def _config_response(self, cfg: dict[str, Any]) -> dict[str, Any]:
        loc = LOCATION_SERVICE.get_config()
        radar_range = get_radar_range_km(cfg)
        return {
            "lat": loc["lat"],
            "lon": loc["lon"],
            "city": loc["city"],
            "timezone": loc["timezone"],
            "source": loc["source"],
            "radar_range_km": radar_range,
            "location": loc,
            "layout": cfg.get("layout", {"default_page": "home", "idle_return_min": 120}),
            "theme": cfg.get("theme", {"night_start": "22:30", "night_end": "07:00"}),
            "pages": cfg.get("pages", []),
            "widgets": cfg.get("widgets", []),
        }

    def _build_markets_response(self, widget: dict[str, Any] | None) -> dict[str, Any]:
        opts = (widget or {}).get("options") or {}
        ttl_min = float(opts.get("refresh_min", 10))
        chart_range = str(opts.get("range", "1d"))
        return MARKETS_SERVICE.get_quotes(
            ttl_seconds=int(ttl_min * 60),
            chart_range=chart_range,
            options=opts,
        )

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == "/api/config":
            self._send_json(HTTPStatus.OK, self._config_response(load_hub_config()))
            return

        if path == "/api/search/city":
            q = (qs.get("q") or [""])[0]
            try:
                self._send_json(HTTPStatus.OK, {"results": search_cities(q)})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": str(exc), "results": []})
            return

        if path == "/api/search/symbol":
            q = (qs.get("q") or [""])[0]
            try:
                self._send_json(HTTPStatus.OK, {"results": search_symbols(q)})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": str(exc), "results": []})
            return

        if path == "/api/tasks/google/status":
            self._send_json(HTTPStatus.OK, GOOGLE_TASKS_SERVICE.get_public_status())
            return

        if path == "/api/calendar/google/status":
            self._send_json(HTTPStatus.OK, GOOGLE_CALENDAR_SERVICE.get_public_status())
            return

        if path == "/api/calendar/google/calendars":
            try:
                force = (qs.get("refresh") or [""])[0] in ("1", "true")
                cals = GOOGLE_CALENDAR_SERVICE.list_calendars(force=force)
                self._send_json(HTTPStatus.OK, {"calendars": cals})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": str(exc), "calendars": []})
            return

        if path == "/api/calendar":
            cfg = load_hub_config()
            w = find_widget(cfg, widget_type="tasks")
            opts = (w or {}).get("options") or {}
            if not bool(opts.get("calendar_enabled", True)):
                self._send_json(HTTPStatus.OK, {"configured": GOOGLE_CALENDAR_SERVICE.is_configured(), "enabled": False, "events": [], "days_ahead": int(opts.get("calendar_days", 14) or 14), "error": None})
                return
            force = (qs.get("refresh") or [""])[0] in ("1", "true")
            res = GOOGLE_CALENDAR_SERVICE.list_events(
                opts.get("google_calendar_ids") or [],
                days_ahead=int(opts.get("calendar_days", 14) or 14),
                refresh_sec=float(opts.get("calendar_refresh_sec", 300) or 300),
                force=force,
            )
            res["enabled"] = True
            self._send_json(HTTPStatus.OK, res)
            return

        if path == "/api/tasks/google/lists":
            try:
                force = (qs.get("refresh") or [""])[0] in ("1", "true")
                lists = GOOGLE_TASKS_SERVICE.list_tasklists(force=force)
                self._send_json(HTTPStatus.OK, {"lists": lists})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": str(exc), "lists": []})
            return

        if path == "/api/tasks":
            force = (qs.get("refresh") or [""])[0] in ("1", "true")
            self._send_json(HTTPStatus.OK, list_active_tasks(force=force))
            return

        if path == "/api/radar":
            cfg = load_hub_config()
            range_km = get_radar_range_km(cfg)
            raw_r = (qs.get("range") or [""])[0].strip()
            if raw_r:
                try:
                    range_km = max(20.0, min(400.0, float(raw_r)))
                except ValueError:
                    pass
            self._send_json(HTTPStatus.OK, RADAR_SERVICE.get_snapshot(range_km))
            return

        if path == "/api/radar/aircraft":
            hex_code = (qs.get("hex") or [""])[0].strip()
            reg = (qs.get("reg") or [""])[0].strip()
            callsign = (qs.get("callsign") or [""])[0].strip()
            self._send_json(HTTPStatus.OK, RADAR_SERVICE.get_aircraft_details(hex_code=hex_code, reg=reg, callsign=callsign))
            return

        if path == "/api/radar/basemap":
            cfg = load_hub_config()
            range_km = get_radar_range_km(cfg)
            raw_r = (qs.get("range") or [""])[0].strip()
            if raw_r:
                try:
                    range_km = max(20.0, min(250.0, float(raw_r)))
                except ValueError:
                    pass
            force = (qs.get("refresh") or [""])[0] in ("1", "true")
            try:
                self._send_json(HTTPStatus.OK, RADAR_BASEMAP_SERVICE.get_svg_layer(range_km, force=force))
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc), "borders": [], "rivers": [], "coastline": [], "cities": []})
            return

        if path == "/api/radar/tiles":
            cfg = load_hub_config()
            range_km = get_radar_range_km(cfg)
            raw_r = (qs.get("range") or [""])[0].strip()
            if raw_r:
                try:
                    range_km = max(20.0, min(250.0, float(raw_r)))
                except ValueError:
                    pass
            self._send_json(HTTPStatus.OK, RADAR_BASEMAP_SERVICE.get_tile_layout(range_km))
            return

        if path.startswith("/api/radar/tile/") and path.endswith(".png"):
            parts = path[len("/api/radar/tile/") : -4].split("/")
            if len(parts) == 4:
                layer = parts[0]
                try:
                    z, y, x = int(parts[1]), int(parts[2]), int(parts[3])
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid tile coordinates"})
                    return
                res_tile = RADAR_BASEMAP_SERVICE.get_tile_bytes(layer, z, y, x)
                if res_tile is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Tile not found"})
                    return
                data, ct = res_tile
                self._send_bytes(HTTPStatus.OK, data, ct, cache_control="public, max-age=604800")
                return
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid tile path"})
            return

        if path == "/api/markets":
            cfg = load_hub_config()
            w = find_widget(cfg, widget_type="markets")
            self._send_json(HTTPStatus.OK, self._build_markets_response(w))
            return

        if path == "/api/home":
            cfg = load_hub_config()
            w = find_widget(cfg, widget_type="homeassistant")
            force = (qs.get("refresh") or [""])[0] in ("1", "true")
            self._send_json(HTTPStatus.OK, HA_SERVICE.get_dashboard((w or {}).get("options"), force=force))
            return

        if path == "/api/home/discover":
            self._send_json(HTTPStatus.OK, HA_SERVICE.discover_entities())
            return

        if path == "/api/home/settings":
            self._send_json(HTTPStatus.OK, HA_SERVICE.get_public_settings())
            return

        if path == "/api/system":
            force = (qs.get("refresh") or [""])[0] in ("1", "true")
            self._send_json(HTTPStatus.OK, SYSTEM_SERVICE.get_snapshot(force=force))
            return

        if path == "/api/photos/google/status":
            self._send_json(HTTPStatus.OK, PHOTOS_SERVICE.get_public_status())
            return

        if path == "/api/photos/google/folders":
            try:
                force = (qs.get("refresh") or [""])[0] in ("1", "true")
                self._send_json(HTTPStatus.OK, {"folders": PHOTOS_SERVICE.list_folders(force=force)})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": str(exc), "folders": []})
            return

        if path.startswith("/api/photos/image/"):
            fid = path.split("/api/photos/image/", 1)[1].strip("/")
            img = PHOTOS_SERVICE.get_image_bytes(fid)
            if img is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Image not found"})
                return
            data, ct = img
            self._send_bytes(HTTPStatus.OK, data, ct, cache_control="public, max-age=86400")
            return

        if path == "/api/photos":
            cfg = load_hub_config()
            w = find_widget(cfg, widget_type="photos")
            opts = (w or {}).get("options") or {}
            base_folder = str(opts.get("folder_id") or "")
            req_folder = (qs.get("folder") or [""])[0].strip()
            rec_raw = (qs.get("recursive") or ["1"])[0].strip().lower()
            recursive = rec_raw not in ("0", "false", "no")
            force = (qs.get("refresh") or [""])[0] in ("1", "true")
            res = PHOTOS_SERVICE.list_photos(
                req_folder or base_folder,
                recursive=recursive,
                shuffle=bool(opts.get("shuffle", True)),
                force=force,
            )
            res["base_folder_id"] = base_folder
            res["interval_sec"] = int(opts.get("interval_sec", 20) or 20)
            res["shuffle"] = bool(opts.get("shuffle", True))
            self._send_json(HTTPStatus.OK, res)
            return

        if path.startswith("/api/widgets/"):
            widget_id = path.split("/api/widgets/", 1)[1].strip("/")
            cfg = load_hub_config()
            w = find_widget(cfg, widget_id=widget_id)
            if w is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown widget: {widget_id}"})
                return
            wtype = w.get("type")
            if wtype == "radar":
                self._send_json(HTTPStatus.OK, RADAR_SERVICE.get_snapshot(get_radar_range_km(cfg, w)))
                return
            if wtype == "tasks":
                self._send_json(HTTPStatus.OK, list_active_tasks(cfg))
                return
            if wtype == "markets":
                self._send_json(HTTPStatus.OK, self._build_markets_response(w))
                return
            if wtype == "homeassistant":
                self._send_json(HTTPStatus.OK, HA_SERVICE.get_dashboard(w.get("options")))
                return
            self._send_json(HTTPStatus.OK, {"widget": w})
            return

        if path == "/api/health":
            cfg = load_hub_config()
            radar = RADAR_SERVICE.get_snapshot(get_radar_range_km(cfg))
            tasks = list_active_tasks(cfg)["tasks"]
            loc = LOCATION_SERVICE.get_config()
            enabled_widgets = [w.get("id") for w in cfg.get("widgets", []) if w.get("enabled", True)]
            self._send_json(HTTPStatus.OK, {
                "ok": True,
                "radar_mode": radar["mode"],
                "location_source": loc["source"],
                "city": loc["city"],
                "timezone": loc["timezone"],
                "pages": [p.get("id") for p in cfg.get("pages", []) if p.get("enabled", True)],
                "widgets": enabled_widgets,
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

    def do_PUT(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/config":
            try:
                body = self._read_json_body()
                current = load_hub_config()
                normalized = validate_and_normalize_config(body, current)
                save_hub_config(normalized)
                MARKETS_SERVICE.invalidate_cache()
                HA_SERVICE.invalidate_cache()
                self._send_json(HTTPStatus.OK, self._config_response(normalized))
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/api/home/settings":
            try:
                body = self._read_json_body()
                result = HA_SERVICE.save_settings(
                    url=body.get("url") if "url" in body else None,
                    token=body.get("token") if "token" in body else None,
                    clear_token=bool(body.get("clear_token", False)),
                )
                self._send_json(HTTPStatus.OK, result)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid request: {exc}"})
            return

        if path == "/api/tasks/google/credentials":
            try:
                body = self._read_json_body()
                st = GOOGLE_TASKS_SERVICE.save_credentials(
                    client_id=str(body.get("client_id", "")),
                    client_secret=str(body.get("client_secret", "")),
                    redirect_uri=body.get("redirect_uri"),
                )
                self._send_json(HTTPStatus.OK, st)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid request: {exc}"})
            return

        if path == "/api/photos/google/credentials":
            try:
                body = self._read_json_body()
                st = PHOTOS_SERVICE.save_credentials(
                    client_id=str(body.get("client_id", "")),
                    client_secret=str(body.get("client_secret", "")),
                )
                self._send_json(HTTPStatus.OK, st)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid request: {exc}"})
            return

        if path == "/api/calendar/google/credentials":
            try:
                body = self._read_json_body()
                st = GOOGLE_CALENDAR_SERVICE.save_credentials(
                    client_id=str(body.get("client_id", "")),
                    client_secret=str(body.get("client_secret", "")),
                )
                self._send_json(HTTPStatus.OK, st)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid request: {exc}"})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path

        if path == "/api/tasks/google/exchange":
            try:
                body = self._read_json_body()
                res = GOOGLE_TASKS_SERVICE.exchange_code(str(body.get("code", "")))
                self._send_json(HTTPStatus.OK, res)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": str(exc)})
            return

        if path == "/api/tasks/google/disconnect":
            try:
                body = self._read_json_body()
                st = GOOGLE_TASKS_SERVICE.disconnect(remove_client=bool(body.get("remove_client", False)))
                self._send_json(HTTPStatus.OK, st)
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/api/photos/google/exchange":
            try:
                body = self._read_json_body()
                res = PHOTOS_SERVICE.exchange_code(str(body.get("code", "")))
                self._send_json(HTTPStatus.OK, res)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": str(exc)})
            return

        if path == "/api/photos/google/disconnect":
            try:
                self._send_json(HTTPStatus.OK, PHOTOS_SERVICE.disconnect())
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/api/calendar/google/exchange":
            try:
                body = self._read_json_body()
                res = GOOGLE_CALENDAR_SERVICE.exchange_code(str(body.get("code", "")))
                self._send_json(HTTPStatus.OK, res)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": str(exc)})
            return

        if path == "/api/calendar/google/disconnect":
            try:
                self._send_json(HTTPStatus.OK, GOOGLE_CALENDAR_SERVICE.disconnect())
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/api/tasks":
            try:
                body = self._read_json_body()
                topt = get_tasks_opts()
                if topt["provider"] == "google":
                    task = GOOGLE_TASKS_SERVICE.create_task(
                        str(body.get("text", "")),
                        priority=bool(body.get("priority", False)),
                        due_at=body.get("due_at"),
                        tasklist_id=topt["tasklist_id"],
                    )
                else:
                    task = TASKS_STORE.create_task(
                        str(body.get("text", "")),
                        priority=bool(body.get("priority", False)),
                        due_at=body.get("due_at"),
                    )
                self._send_json(HTTPStatus.CREATED, {"task": task})
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": f"Invalid request: {exc}"})
            return

        if path == "/api/tasks/clear-done":
            try:
                topt = get_tasks_opts()
                removed = (
                    GOOGLE_TASKS_SERVICE.clear_done(topt["tasklist_id"])
                    if topt["provider"] == "google"
                    else TASKS_STORE.clear_done()
                )
                self._send_json(HTTPStatus.OK, {"removed": removed})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": str(exc)})
            return

        if path == "/api/home/call":
            try:
                body = self._read_json_body()
                cfg = load_hub_config()
                w = find_widget(cfg, widget_type="homeassistant")
                opts = (w or {}).get("options") or {}
                allowed = opts.get("entities") or None
                HA_SERVICE.call_service(
                    entity_id=str(body.get("entity_id", "")),
                    service=str(body.get("service", "")),
                    data=body.get("data") if isinstance(body.get("data"), dict) else None,
                    allowed_entities=allowed,
                )
                dashboard = HA_SERVICE.get_dashboard(opts, force=True)
                self._send_json(HTTPStatus.OK, dashboard)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": f"Ошибка команды HA: {exc}"})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_PATCH(self) -> None:
        path = urlparse(self.path).path
        if path.startswith("/api/tasks/") and not path.startswith("/api/tasks/google/"):
            task_id = path.split("/api/tasks/", 1)[1].strip("/")
            try:
                body = self._read_json_body()
                topt = get_tasks_opts()
                updated = (
                    GOOGLE_TASKS_SERVICE.update_task(task_id, body, tasklist_id=topt["tasklist_id"])
                    if topt["provider"] == "google"
                    else TASKS_STORE.update_task(task_id, body)
                )
                if updated is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Task not found"})
                    return
                self._send_json(HTTPStatus.OK, {"task": updated})
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": f"Invalid request: {exc}"})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_DELETE(self) -> None:
        path = urlparse(self.path).path
        if path.startswith("/api/tasks/") and not path.startswith("/api/tasks/google/"):
            task_id = path.split("/api/tasks/", 1)[1].strip("/")
            try:
                topt = get_tasks_opts()
                deleted = (
                    GOOGLE_TASKS_SERVICE.delete_task(task_id, tasklist_id=topt["tasklist_id"])
                    if topt["provider"] == "google"
                    else TASKS_STORE.delete_task(task_id)
                )
                if not deleted:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Task not found"})
                    return
                self._send_json(HTTPStatus.OK, {"deleted": task_id})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": str(exc)})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), HubHandler)
    print(f"Frame Hub listening on http://{HOST}:{PORT} (config: {CONFIG_FILE if CONFIG_FILE.exists() else DEFAULT_CONFIG_FILE})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
