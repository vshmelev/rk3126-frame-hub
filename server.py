#!/usr/bin/env python3
"""Modular local hub server for Android / Frameo photo frame dashboards.

Serves:
  - /                    Frame dashboard (driven by data/config.json)
  - /tasks               Mobile-friendly task manager for phone
  - /manifest.webmanifest PWA manifest
  - /api/config          GET (location + layout + theme + widgets config)
  - /api/tasks           GET, POST
  - /api/tasks/<id>      PATCH, DELETE
  - /api/tasks/clear-done POST
  - /api/radar           GET (live dump1090/readsb or animated demo fallback)
  - /api/markets         GET (FX, ETFs, indices, crypto via Yahoo Finance)
  - /api/widgets/<id>    GET (unified widget data endpoint)
  - /api/health          GET

Uses only the Python 3 standard library.
"""

from __future__ import annotations

import json
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from widgets.location import LocationService
from widgets.markets import MarketsService
from widgets.radar import RadarService
from widgets.tasks import LocalTasksStore

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
CONFIG_FILE = DATA_DIR / "config.json"
DEFAULT_CONFIG_FILE = BASE_DIR / "config.example.json"
TASKS_FILE = DATA_DIR / "tasks.json"
LOCATION_CACHE_FILE = DATA_DIR / "location_cache.json"
MARKETS_CACHE_FILE = DATA_DIR / "markets_cache.json"

HOST = os.environ.get("FRAME_HUB_HOST", "0.0.0.0")
PORT = int(os.environ.get("FRAME_HUB_PORT", "8081"))
ENV_RADAR_KM = os.environ.get("FRAME_HUB_RADAR_KM")


def load_hub_config() -> dict[str, Any]:
    """Load data/config.json (falling back to config.example.json)."""
    for path in (CONFIG_FILE, DEFAULT_CONFIG_FILE):
        if path.is_file():
            try:
                cfg = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(cfg, dict) and isinstance(cfg.get("widgets"), list):
                    return cfg
            except Exception:
                pass
    return {
        "layout": {"mode": "grid", "columns": ["left", "right"]},
        "theme": {"night_start": "22:30", "night_end": "07:00"},
        "widgets": [
            {"id": "radar", "type": "radar", "slot": "left", "enabled": True, "options": {"range_km": 110}},
            {"id": "weather", "type": "weather", "slot": "right", "enabled": True, "options": {"days": 5}},
            {"id": "tasks", "type": "tasks", "slot": "right", "enabled": True, "options": {"provider": "local"}},
        ],
    }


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
RADAR_SERVICE = RadarService(LOCATION_SERVICE)
MARKETS_SERVICE = MarketsService(MARKETS_CACHE_FILE)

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
        if args and any(p in str(args[0]) for p in ("/api/radar", "/api/tasks", "/api/markets", "/api/widgets")):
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

    def _build_markets_response(self, widget: dict[str, Any] | None) -> dict[str, Any]:
        opts = (widget or {}).get("options") or {}
        ttl_min = float(opts.get("refresh_min", 10))
        chart_range = str(opts.get("range", "5d"))
        return MARKETS_SERVICE.get_quotes(
            ttl_seconds=int(ttl_min * 60),
            chart_range=chart_range,
            options=opts,
        )

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        path = urlparse(self.path).path

        if path == "/api/config":
            cfg = load_hub_config()
            loc = LOCATION_SERVICE.get_config()
            radar_range = get_radar_range_km(cfg)
            payload = {
                # Top-level location keys preserved for compatibility
                "lat": loc["lat"],
                "lon": loc["lon"],
                "city": loc["city"],
                "timezone": loc["timezone"],
                "source": loc["source"],
                "radar_range_km": radar_range,
                # Structured config for modular multi-page dashboard
                "location": loc,
                "layout": cfg.get("layout", {"default_page": "home", "idle_return_min": 120}),
                "theme": cfg.get("theme", {"night_start": "22:30", "night_end": "07:00"}),
                "pages": cfg.get("pages", []),
                "widgets": cfg.get("widgets", []),
            }
            self._send_json(HTTPStatus.OK, payload)
            return

        if path == "/api/tasks":
            self._send_json(HTTPStatus.OK, TASKS_STORE.list_tasks())
            return

        if path == "/api/radar":
            cfg = load_hub_config()
            self._send_json(HTTPStatus.OK, RADAR_SERVICE.get_snapshot(get_radar_range_km(cfg)))
            return

        if path == "/api/markets":
            cfg = load_hub_config()
            w = find_widget(cfg, widget_type="markets")
            self._send_json(HTTPStatus.OK, self._build_markets_response(w))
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
                self._send_json(HTTPStatus.OK, TASKS_STORE.list_tasks())
                return
            if wtype == "markets":
                self._send_json(HTTPStatus.OK, self._build_markets_response(w))
                return
            self._send_json(HTTPStatus.OK, {"widget": w})
            return

        if path == "/api/health":
            cfg = load_hub_config()
            radar = RADAR_SERVICE.get_snapshot(get_radar_range_km(cfg))
            tasks = TASKS_STORE.list_tasks()["tasks"]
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

    def do_POST(self) -> None:
        path = urlparse(self.path).path

        if path == "/api/tasks":
            try:
                body = self._read_json_body()
                task = TASKS_STORE.create_task(
                    str(body.get("text", "")),
                    priority=bool(body.get("priority", False)),
                    due_at=body.get("due_at"),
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
    print(f"Frame Hub listening on http://{HOST}:{PORT} (config: {CONFIG_FILE if CONFIG_FILE.exists() else DEFAULT_CONFIG_FILE})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
