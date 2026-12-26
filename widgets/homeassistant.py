"""Home Assistant REST API bridge for Appartme and other smart-home entities.

Uses only the Python 3 standard library.
Credentials (URL and Long-Lived Access Token) are stored separately in
`data/ha_secrets.json` (gitignored) and never exposed through `/api/config`.
"""

from __future__ import annotations

import calendar
import datetime
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

DEFAULT_HA_URL = "http://127.0.0.1:8123"
ENTITY_ID_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")

CONTROL_DOMAINS = ("light", "switch", "valve", "climate", "cover", "fan", "input_boolean")
SENSOR_DOMAINS = ("sensor", "binary_sensor", "scene")
SUPPORTED_DOMAINS = CONTROL_DOMAINS + SENSOR_DOMAINS

ALLOWED_SERVICES: dict[str, tuple[str, ...]] = {
    "light": ("turn_on", "turn_off", "toggle"),
    "switch": ("turn_on", "turn_off", "toggle"),
    "input_boolean": ("turn_on", "turn_off", "toggle"),
    "fan": ("turn_on", "turn_off", "toggle"),
    "valve": ("open_valve", "close_valve", "stop_valve", "toggle"),
    "cover": ("open_cover", "close_cover", "stop_cover"),
    "climate": ("set_temperature", "set_hvac_mode", "set_preset_mode", "set_fan_mode", "set_swing_mode"),
    "script": ("turn_on",),
}

SCENARIO_ENTITY_IDS = ("script.away_mode", "script.home_mode")

# Entities/classes worth prioritizing when user hasn't picked a custom list yet
DOMAIN_ORDER = {
    "valve": 0,
    "climate": 1,
    "light": 2,
    "switch": 3,
    "cover": 4,
    "fan": 5,
    "input_boolean": 6,
    "binary_sensor": 7,
    "sensor": 8,
    "scene": 9,
}

EXCLUDED_ENTITY_SUBSTRINGS = (
    "_firmware",
    "_update",
    "_signal_strength",
    "_rssi",
    "_last_seen",
    "external_ip",
    "backup_backup_manager",
    "backup_last_",
    "backup_next_",
    "sun_next_",
    "_download_speed",
    "_upload_speed",
    "deskjet",
    "energy_daily",
    "energy_weekly",
    "energy_monthly",
    "total_energy_kwh",
    "weather_forecast_temperature",
)


def _normalize_url(url: str | None) -> str:
    raw = str(url or "").strip().rstrip("/")
    if not raw:
        return DEFAULT_HA_URL
    if not raw.startswith(("http://", "https://")):
        raw = f"http://{raw}"
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Invalid Home Assistant URL")
    return raw


def _compact_attributes(domain: str, attrs: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if domain == "climate":
        for key in (
            "current_temperature",
            "temperature",
            "min_temp",
            "max_temp",
            "target_temp_step",
            "hvac_modes",
            "hvac_action",
            "preset_mode",
            "preset_modes",
            "fan_mode",
            "fan_modes",
            "swing_mode",
            "swing_modes",
        ):
            if key in attrs and attrs[key] is not None:
                out[key] = attrs[key]
    elif domain == "light":
        if attrs.get("brightness") is not None:
            try:
                out["brightness_pct"] = round(float(attrs["brightness"]) / 255.0 * 100)
            except (TypeError, ValueError):
                pass
        if attrs.get("supported_color_modes") is not None:
            out["supported_color_modes"] = attrs["supported_color_modes"]
    elif domain == "cover":
        if attrs.get("current_position") is not None:
            out["current_position"] = attrs["current_position"]
    elif domain == "valve":
        if attrs.get("current_position") is not None:
            out["current_position"] = attrs["current_position"]
        if attrs.get("reports_position") is not None:
            out["reports_position"] = bool(attrs["reports_position"])
    return out


class HomeAssistantService:
    def __init__(self, secrets_file: Path) -> None:
        self._secrets_file = secrets_file
        self._lock = threading.Lock()
        self._cache_ts: float = 0.0
        self._cache_states: list[dict[str, Any]] | None = None
        self._cache_version: str | None = None
        self._cache_error: str | None = None
        self._cache_ttl = 4.0
        self._hist_ts: float = 0.0
        self._hist_entity: str | None = None
        self._hist_data: dict[str, Any] | None = None
        self._hist_ttl = 60.0

    # ---------------- SECRETS ----------------
    def _load_secrets(self) -> dict[str, str]:
        env_url = os.environ.get("FRAME_HUB_HA_URL")
        env_token = os.environ.get("FRAME_HUB_HA_TOKEN")
        file_data: dict[str, Any] = {}
        if self._secrets_file.is_file():
            try:
                raw = json.loads(self._secrets_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    file_data = raw
            except Exception:
                file_data = {}
        url_raw = env_url if env_url is not None else file_data.get("url")
        try:
            url = _normalize_url(url_raw)
        except ValueError:
            url = DEFAULT_HA_URL
        token = str(env_token if env_token is not None else (file_data.get("token") or "")).strip()
        return {"url": url, "token": token}

    def get_public_settings(self) -> dict[str, Any]:
        sec = self._load_secrets()
        return {
            "url": sec["url"],
            "has_token": bool(sec["token"]),
            "env_managed": bool(os.environ.get("FRAME_HUB_HA_TOKEN")),
        }

    def save_settings(
        self,
        *,
        url: str | None = None,
        token: str | None = None,
        clear_token: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            current = self._load_secrets()
            new_url = _normalize_url(url) if url is not None else current["url"]
            if clear_token:
                new_token = ""
            elif token is not None and str(token).strip() != "":
                new_token = str(token).strip()
            else:
                new_token = current["token"]

            self._secrets_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._secrets_file.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({"url": new_url, "token": new_token}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp, self._secrets_file)
            try:
                os.chmod(self._secrets_file, 0o600)
            except OSError:
                pass
            self._invalidate_locked()
        return self.test_connection()

    def _invalidate_locked(self) -> None:
        self._cache_ts = 0.0
        self._cache_states = None
        self._cache_error = None

    def invalidate_cache(self) -> None:
        with self._lock:
            self._invalidate_locked()

    # ---------------- HTTP ----------------
    def _request_json(
        self,
        method: str,
        path: str,
        *,
        url: str,
        token: str,
        payload: dict[str, Any] | None = None,
        timeout: float = 5.0,
    ) -> Any:
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(f"{url}{path}", data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            return json.loads(raw) if raw.strip() else {}

    def _translate_error(self, exc: Exception) -> str:
        if isinstance(exc, urllib.error.HTTPError):
            if exc.code == 401:
                return "Неверный токен Home Assistant (401)"
            if exc.code == 403:
                return "Доступ запрещён токеном (403)"
            if exc.code == 404:
                return "Эндпоинт или объект не найден (404)"
            return f"Ошибка Home Assistant (HTTP {exc.code})"
        if isinstance(exc, urllib.error.URLError):
            return f"Home Assistant недоступен ({exc.reason})"
        return str(exc)

    def test_connection(self) -> dict[str, Any]:
        sec = self._load_secrets()
        if not sec["token"]:
            return {
                "ok": False,
                "url": sec["url"],
                "has_token": False,
                "reachable": False,
                "ha_version": None,
                "error": "Не задан Long-Lived Access Token",
            }
        try:
            cfg = self._request_json("GET", "/api/config", url=sec["url"], token=sec["token"], timeout=5.0)
            ver = str(cfg.get("version") or "") or None
            with self._lock:
                self._cache_version = ver
            return {
                "ok": True,
                "url": sec["url"],
                "has_token": True,
                "reachable": True,
                "ha_version": ver,
                "error": None,
            }
        except Exception as exc:
            return {
                "ok": False,
                "url": sec["url"],
                "has_token": True,
                "reachable": False,
                "ha_version": None,
                "error": self._translate_error(exc),
            }

    def _fetch_raw_states(self, *, force: bool = False) -> tuple[list[dict[str, Any]] | None, str | None, str | None]:
        sec = self._load_secrets()
        if not sec["token"]:
            return None, None, "Не задан токен Home Assistant"
        now = time.time()
        with self._lock:
            if not force and self._cache_states is not None and (now - self._cache_ts) < self._cache_ttl:
                return self._cache_states, self._cache_version, None

        try:
            states = self._request_json("GET", "/api/states", url=sec["url"], token=sec["token"], timeout=6.0)
            if not isinstance(states, list):
                raise ValueError("Unexpected /api/states response")
            ver = self._cache_version
            if not ver:
                try:
                    cfg = self._request_json("GET", "/api/config", url=sec["url"], token=sec["token"], timeout=3.0)
                    ver = str(cfg.get("version") or "") or None
                except Exception:
                    ver = None
            with self._lock:
                self._cache_states = states
                self._cache_ts = time.time()
                self._cache_version = ver
                self._cache_error = None
            return states, ver, None
        except Exception as exc:
            err = self._translate_error(exc)
            with self._lock:
                self._cache_error = err
                cached = self._cache_states
                ver = self._cache_version
            return cached, ver, err

    # ---------------- FORMATTING ----------------
    def _format_entity(self, raw: dict[str, Any], labels: dict[str, str] | None = None) -> dict[str, Any] | None:
        entity_id = str(raw.get("entity_id") or "").strip()
        if "." not in entity_id:
            return None
        domain = entity_id.split(".", 1)[0]
        if domain not in SUPPORTED_DOMAINS:
            return None
        attrs = raw.get("attributes") if isinstance(raw.get("attributes"), dict) else {}
        friendly = str(attrs.get("friendly_name") or entity_id).strip()
        label = str((labels or {}).get(entity_id) or friendly).strip()
        state_val = str(raw.get("state") or "unknown")
        unit = attrs.get("unit_of_measurement")
        return {
            "entity_id": entity_id,
            "domain": domain,
            "name": label,
            "friendly_name": friendly,
            "state": state_val,
            "available": state_val not in ("unavailable", "unknown"),
            "controllable": domain in CONTROL_DOMAINS,
            "unit": str(unit) if unit is not None else "",
            "device_class": str(attrs.get("device_class") or ""),
            "icon": str(attrs.get("icon") or ""),
            "last_changed": str(raw.get("last_changed") or ""),
            "attributes": _compact_attributes(domain, attrs),
        }

    def _auto_select(self, formatted: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Pick the most useful entities automatically if none are selected yet."""
        def score(e: dict[str, Any]) -> tuple[int, int, str]:
            eid = e["entity_id"].lower()
            is_appartme = 0 if "appartme" in eid else 1
            return (is_appartme, DOMAIN_ORDER.get(e["domain"], 99), e["name"].lower())

        filtered = [
            e for e in formatted
            if not any(sub in e["entity_id"].lower() for sub in EXCLUDED_ENTITY_SUBSTRINGS)
            and e["entity_id"] not in ("sensor.sun_next_dawn", "sensor.sun_next_dusk", "sensor.sun_next_midnight", "sensor.sun_next_noon", "sensor.sun_next_rising", "sensor.sun_next_setting")
            and not (e["domain"] == "sensor" and e["device_class"] == "enum" and "printer" in e["entity_id"].lower())
        ]
        # Prefer all known smart-home controls & power/climate sensors before raising cap
        filtered.sort(key=score)
        return filtered[:32]

    def _build_summary(self, entities: list[dict[str, Any]]) -> dict[str, Any]:
        lights_on = sum(1 for e in entities if e["domain"] == "light" and e["state"] == "on")
        switches_on = sum(1 for e in entities if e["domain"] in ("switch", "input_boolean") and e["state"] == "on")
        valves_closed = sum(1 for e in entities if e["domain"] == "valve" and e["state"] == "closed")
        alerts = sum(
            1 for e in entities
            if e["domain"] == "binary_sensor"
            and e["state"] == "on"
            and e["device_class"] in ("smoke", "moisture", "gas", "carbon_monoxide", "problem", "safety")
        )
        temp_vals: list[float] = []
        total_power_vals: list[float] = []
        phase_power_vals: list[float] = []
        for e in entities:
            if e["domain"] == "climate" and e["available"]:
                ct = (e.get("attributes") or {}).get("current_temperature")
                if ct is not None:
                    try:
                        temp_vals.append(float(ct))
                    except (TypeError, ValueError):
                        pass
            if e["domain"] == "sensor" and e["available"]:
                try:
                    num = float(e["state"])
                except ValueError:
                    continue
                if e["device_class"] == "temperature" or e["unit"] in ("°C", "C"):
                    temp_vals.append(num)
                elif e["device_class"] == "power" or e["unit"] == "W":
                    ident = f"{e['entity_id']} {e['name']}".lower()
                    if "total" in ident or "всего" in ident or "общ" in ident:
                        total_power_vals.append(num)
                    else:
                        phase_power_vals.append(num)
        power_source = total_power_vals if total_power_vals else phase_power_vals
        return {
            "total": len(entities),
            "lights_on": lights_on,
            "switches_on": switches_on,
            "valves_closed": valves_closed,
            "alerts": alerts,
            "avg_temp": round(sum(temp_vals) / len(temp_vals), 1) if temp_vals else None,
            "total_power_w": round(sum(power_source), 0) if power_source else None,
        }

    def _parse_num(self, raw_state: str | None) -> float | None:
        if raw_state is None:
            return None
        try:
            v = float(raw_state)
            return v if v == v else None
        except (TypeError, ValueError):
            return None

    def _fetch_power_history(self, power_eid: str, *, force: bool = False) -> dict[str, Any] | None:
        sec = self._load_secrets()
        if not sec["token"] or not power_eid:
            return None
        now_ts = time.time()
        with self._lock:
            if (
                not force
                and self._hist_data is not None
                and self._hist_entity == power_eid
                and (now_ts - self._hist_ts) < self._hist_ttl
            ):
                return self._hist_data

        start_dt = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=24)
        start_iso = start_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        q = urllib.parse.quote(power_eid)
        path = f"/api/history/period/{urllib.parse.quote(start_iso)}?filter_entity_id={q}&minimal_response=1&no_attributes=1"
        try:
            resp = self._request_json("GET", path, url=sec["url"], token=sec["token"], timeout=6.0)
            series = resp[0] if isinstance(resp, list) and resp and isinstance(resp[0], list) else []
            raw_pts: list[tuple[float, float]] = []
            for item in series:
                if not isinstance(item, dict):
                    continue
                val = self._parse_num(item.get("state"))
                ts_str = str(item.get("last_changed") or item.get("last_updated") or "")
                if val is None or not ts_str:
                    continue
                try:
                    dt = datetime.datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                    raw_pts.append((dt.timestamp(), val))
                except ValueError:
                    continue

            if not raw_pts:
                result: dict[str, Any] = {"entity_id": power_eid, "points": [], "min_w": None, "max_w": None, "avg_w": None}
            else:
                # Bucket down to max 60 points for lightweight SVG rendering on RK3126
                if len(raw_pts) > 60:
                    step = len(raw_pts) / 60.0
                    sampled: list[list[float]] = []
                    for i in range(60):
                        chunk = raw_pts[int(i * step):max(int(i * step) + 1, int((i + 1) * step))]
                        avg_t = sum(p[0] for p in chunk) / len(chunk)
                        avg_v = sum(p[1] for p in chunk) / len(chunk)
                        sampled.append([round(avg_t, 0), round(avg_v, 1)])
                else:
                    sampled = [[round(t, 0), round(v, 1)] for t, v in raw_pts]

                vals = [p[1] for p in raw_pts]
                result = {
                    "entity_id": power_eid,
                    "points": sampled,
                    "min_w": round(min(vals), 1),
                    "max_w": round(max(vals), 1),
                    "avg_w": round(sum(vals) / len(vals), 1),
                }
            with self._lock:
                self._hist_ts = time.time()
                self._hist_entity = power_eid
                self._hist_data = result
            return result
        except Exception:
            with self._lock:
                return self._hist_data

    def _build_energy_stats(
        self,
        raw_states: list[dict[str, Any]],
        options: dict[str, Any],
        avg_power_w: float | None,
        cur_power_w: float | None,
    ) -> dict[str, Any]:
        by_id = {str(r.get("entity_id") or ""): r for r in raw_states}
        tariff = float(options.get("tariff_pln_kwh", 0.97) if options.get("tariff_pln_kwh") is not None else 0.97)
        fixed_mo = float(options.get("fixed_monthly_pln", 32.0) if options.get("fixed_monthly_pln") is not None else 32.0)

        def val(eid: str) -> float | None:
            r = by_id.get(eid)
            return self._parse_num(r.get("state")) if r else None

        total_kwh = val("sensor.total_energy_kwh")
        daily_kwh = val("sensor.energy_daily")
        weekly_kwh = val("sensor.energy_weekly")
        monthly_kwh = val("sensor.energy_monthly")

        # Honest month forecast: measure real elapsed collection time from utility_meter last_reset
        # so mid-month setup doesn't divide 1 day of data by 22 calendar days.
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        now_local = datetime.datetime.now()
        days_in_month = calendar.monthrange(now_local.year, now_local.month)[1]
        month_elapsed_days = (now_local.day - 1) + (now_local.hour + now_local.minute / 60.0) / 24.0
        meter_elapsed_days: float | None = None
        monthly_raw = by_id.get("sensor.energy_monthly") or {}
        last_reset_str = str((monthly_raw.get("attributes") or {}).get("last_reset") or "").strip()
        if last_reset_str:
            try:
                reset_dt = datetime.datetime.fromisoformat(last_reset_str.replace("Z", "+00:00"))
                if reset_dt.tzinfo is None:
                    reset_dt = reset_dt.replace(tzinfo=datetime.timezone.utc)
                diff_days = (now_utc - reset_dt).total_seconds() / 86400.0
                if diff_days >= 0:
                    meter_elapsed_days = diff_days
            except ValueError:
                meter_elapsed_days = None

        elapsed_days = meter_elapsed_days if meter_elapsed_days is not None else month_elapsed_days
        est_w = avg_power_w if (avg_power_w is not None and avg_power_w > 0) else cur_power_w
        if monthly_kwh is not None and monthly_kwh >= 1.5 and elapsed_days >= 1.0:
            forecast_kwh = (monthly_kwh / elapsed_days) * days_in_month
            forecast_basis = "month_history"
        elif est_w is not None and est_w > 0:
            forecast_kwh = (est_w * 24.0 * days_in_month) / 1000.0
            forecast_basis = "avg_power"
        else:
            forecast_kwh = None
            forecast_basis = "none"

        def cost_var(kwh: float | None) -> float | None:
            return round(kwh * tariff, 2) if kwh is not None else None

        return {
            "available": any(x is not None for x in (daily_kwh, weekly_kwh, monthly_kwh, total_kwh)),
            "tariff_pln_kwh": round(tariff, 3),
            "fixed_monthly_pln": round(fixed_mo, 2),
            "total_kwh": round(total_kwh, 3) if total_kwh is not None else None,
            "daily_kwh": round(daily_kwh, 3) if daily_kwh is not None else None,
            "daily_pln": cost_var(daily_kwh),
            "weekly_kwh": round(weekly_kwh, 3) if weekly_kwh is not None else None,
            "weekly_pln": cost_var(weekly_kwh),
            "monthly_kwh": round(monthly_kwh, 3) if monthly_kwh is not None else None,
            "monthly_pln_var": cost_var(monthly_kwh),
            "monthly_pln_total": round(monthly_kwh * tariff + fixed_mo, 2) if monthly_kwh is not None else None,
            "forecast_kwh": round(forecast_kwh, 1) if forecast_kwh is not None else None,
            "forecast_pln": round(forecast_kwh * tariff + fixed_mo, 0) if forecast_kwh is not None else None,
            "forecast_basis": forecast_basis,
        }

    # ---------------- PUBLIC API ----------------
    def get_dashboard(self, options: dict[str, Any] | None = None, *, force: bool = False) -> dict[str, Any]:
        sec = self._load_secrets()
        opts = options or {}
        selected_ids = [str(x).strip() for x in (opts.get("entities") or []) if str(x).strip()]
        labels = opts.get("labels") if isinstance(opts.get("labels"), dict) else {}

        base: dict[str, Any] = {
            "url": sec["url"],
            "has_token": bool(sec["token"]),
            "configured": bool(sec["token"]),
            "reachable": False,
            "stale": False,
            "ha_version": self._cache_version,
            "error": None,
            "updated_at": None,
            "auto_selected": not bool(selected_ids),
            "entities": [],
            "summary": self._build_summary([]),
            "energy": None,
            "power_history": None,
            "scenarios": [],
        }

        if not sec["token"]:
            return base

        raw_states, ver, err = self._fetch_raw_states(force=force)
        base["ha_version"] = ver
        base["error"] = err
        if raw_states is None:
            return base

        base["reachable"] = err is None
        base["stale"] = err is not None
        base["updated_at"] = self._cache_ts or time.time()

        by_id: dict[str, dict[str, Any]] = {}
        formatted_all: list[dict[str, Any]] = []
        for raw in raw_states:
            item = self._format_entity(raw, labels)
            if item is not None:
                by_id[item["entity_id"]] = item
                formatted_all.append(item)

        if selected_ids:
            chosen = [by_id[eid] for eid in selected_ids if eid in by_id]
        else:
            chosen = self._auto_select(formatted_all)

        summary = self._build_summary(chosen)
        base["entities"] = chosen
        base["summary"] = summary

        # Find total power entity for 24h history curve & energy forecast
        power_eid = None
        for candidate in ("sensor.main_module_total_power",):
            if candidate in by_id:
                power_eid = candidate
                break
        if not power_eid:
            for e in chosen:
                if e["domain"] == "sensor" and (e["device_class"] == "power" or e["unit"] == "W"):
                    if "total" in e["entity_id"].lower():
                        power_eid = e["entity_id"]
                        break
        power_hist = self._fetch_power_history(power_eid, force=force) if power_eid else None
        base["power_history"] = power_hist
        avg_w = (power_hist or {}).get("avg_w")
        base["energy"] = self._build_energy_stats(raw_states, opts, avg_w, summary.get("total_power_w"))
        raw_by_id = {str(r.get("entity_id") or ""): r for r in raw_states}
        scenarios: list[dict[str, str]] = []
        for seid in SCENARIO_ENTITY_IDS:
            r = raw_by_id.get(seid)
            if r:
                attrs = r.get("attributes") if isinstance(r.get("attributes"), dict) else {}
                scenarios.append({
                    "entity_id": seid,
                    "name": str(attrs.get("friendly_name") or seid),
                    "state": str(r.get("state") or "off"),
                })
        base["scenarios"] = scenarios
        return base

    def discover_entities(self) -> dict[str, Any]:
        sec = self._load_secrets()
        if not sec["token"]:
            return {"reachable": False, "error": "Не задан токен Home Assistant", "entities": []}
        raw_states, ver, err = self._fetch_raw_states(force=True)
        if raw_states is None:
            return {"reachable": False, "error": err, "entities": []}
        out: list[dict[str, Any]] = []
        for raw in raw_states:
            item = self._format_entity(raw)
            if item is not None:
                out.append(item)
        out.sort(key=lambda e: (DOMAIN_ORDER.get(e["domain"], 99), e["name"].lower()))
        return {
            "reachable": err is None,
            "ha_version": ver,
            "error": err,
            "entities": out,
        }

    def call_service(
        self,
        *,
        entity_id: str,
        service: str,
        data: dict[str, Any] | None = None,
        allowed_entities: list[str] | None = None,
    ) -> dict[str, Any]:
        sec = self._load_secrets()
        if not sec["token"]:
            raise ValueError("Не задан токен Home Assistant")

        eid = str(entity_id or "").strip()
        if not ENTITY_ID_RE.match(eid):
            raise ValueError("Некорректный entity_id")
        domain = eid.split(".", 1)[0]
        allowed_svcs = ALLOWED_SERVICES.get(domain)
        if not allowed_svcs:
            raise ValueError(f"Управление доменом '{domain}' не поддерживается")
        svc = str(service or "").strip()
        if svc not in allowed_svcs:
            raise ValueError(f"Команда '{svc}' не разрешена для '{domain}'")
        if allowed_entities and eid not in SCENARIO_ENTITY_IDS:
            allowed_set = {str(x).strip() for x in allowed_entities if str(x).strip()}
            if allowed_set and eid not in allowed_set:
                raise ValueError("Объект не входит в список разрешённых")

        payload: dict[str, Any] = {"entity_id": eid}
        if isinstance(data, dict):
            if domain == "climate" and svc == "set_temperature" and data.get("temperature") is not None:
                temp = float(data["temperature"])
                if not (5.0 <= temp <= 40.0):
                    raise ValueError("Температура вне допустимого диапазона (5–40°C)")
                payload["temperature"] = round(temp, 1)
            elif domain == "climate" and svc == "set_hvac_mode" and data.get("hvac_mode"):
                payload["hvac_mode"] = str(data["hvac_mode"]).strip()
            elif domain == "climate" and svc == "set_preset_mode" and data.get("preset_mode"):
                payload["preset_mode"] = str(data["preset_mode"]).strip()
            elif domain == "climate" and svc == "set_fan_mode" and data.get("fan_mode"):
                payload["fan_mode"] = str(data["fan_mode"]).strip()
            elif domain == "climate" and svc == "set_swing_mode" and data.get("swing_mode"):
                payload["swing_mode"] = str(data["swing_mode"]).strip()
            elif domain == "light" and svc == "turn_on" and data.get("brightness_pct") is not None:
                pct = max(1, min(100, int(data["brightness_pct"])))
                payload["brightness_pct"] = pct

        self._request_json(
            "POST",
            f"/api/services/{domain}/{svc}",
            url=sec["url"],
            token=sec["token"],
            payload=payload,
            timeout=6.0,
        )
        self.invalidate_cache()
        return {"ok": True, "entity_id": eid, "domain": domain, "service": svc}
