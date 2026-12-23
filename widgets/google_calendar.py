"""Google Calendar API v3 read-only agenda provider (pure stdlib).

Stores its own OAuth2 token in data/google_calendar_secrets.json (chmod 600, gitignored)
and caches upcoming events in data/google_calendar_cache.json. Automatically reuses
client_id/client_secret from data/google_tasks_secrets.json when not set separately.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .location import LocationService

TOKEN_URL = "https://oauth2.googleapis.com/token"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
CALENDAR_API_BASE = "https://www.googleapis.com/calendar/v3"
SCOPE = "https://www.googleapis.com/auth/calendar.readonly"
DEFAULT_REDIRECT_URI = "http://localhost"


def _parse_code_from_input(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    if s.startswith("http://") or s.startswith("https://") or "code=" in s:
        q = urllib.parse.urlparse(s).query if "://" in s else s.lstrip("?")
        codes = urllib.parse.parse_qs(q).get("code") or []
        if codes:
            return codes[0].strip()
    return s


class GoogleCalendarService:
    def __init__(
        self,
        secrets_file: Path,
        cache_file: Path,
        location: LocationService,
        tasks_secrets_file: Path | None = None,
    ) -> None:
        self.secrets_file = secrets_file
        self.cache_file = cache_file
        self.location = location
        self.tasks_secrets_file = tasks_secrets_file
        self._lock = threading.Lock()
        self._access_token: str | None = None
        self._access_exp_ts: float = 0.0
        self._calendars_cache: list[dict[str, Any]] | None = None
        self._calendars_ts: float = 0.0
        self._events_cache: list[dict[str, Any]] | None = None
        self._events_ts: float = 0.0
        self._events_key: tuple[Any, ...] | None = None
        self._last_error: str | None = None
        self._load_disk_cache()

    def _load_json(self, path: Path | None) -> dict[str, Any]:
        if path is None or not path.is_file():
            return {}
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _load_disk_cache(self) -> None:
        d = self._load_json(self.cache_file)
        if isinstance(d.get("events"), list):
            self._events_cache = d["events"]
            self._events_ts = float(d.get("ts") or 0.0)
            key = d.get("key")
            if isinstance(key, list):
                self._events_key = tuple(tuple(x) if isinstance(x, list) else x for x in key)

    def _save_disk_cache(self, events: list[dict[str, Any]], key: tuple[Any, ...], ts: float) -> None:
        try:
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_file.with_name(f"{self.cache_file.name}.{threading.get_ident()}.tmp")
            tmp.write_text(
                json.dumps({"ts": ts, "key": list(key), "events": events}, ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(tmp, self.cache_file)
        except Exception:
            pass

    # ---------------- SECRETS ----------------
    def _load_secrets(self) -> dict[str, str]:
        raw = self._load_json(self.secrets_file)
        cid = str(raw.get("client_id") or "").strip()
        csec = str(raw.get("client_secret") or "").strip()
        own = bool(raw.get("client_id") and raw.get("client_secret"))
        if (not cid or not csec) and self.tasks_secrets_file is not None:
            t_raw = self._load_json(self.tasks_secrets_file)
            if not cid:
                cid = str(t_raw.get("client_id") or "").strip()
            if not csec:
                csec = str(t_raw.get("client_secret") or "").strip()
        return {
            "client_id": cid,
            "client_secret": csec,
            "refresh_token": str(raw.get("refresh_token") or "").strip(),
            "redirect_uri": str(raw.get("redirect_uri") or DEFAULT_REDIRECT_URI).strip() or DEFAULT_REDIRECT_URI,
            "own_client": "1" if own else "",
        }

    def _save_secrets(self, sec: dict[str, str]) -> None:
        self.secrets_file.parent.mkdir(parents=True, exist_ok=True)
        out = {
            "client_id": sec.get("client_id", ""),
            "client_secret": sec.get("client_secret", ""),
            "refresh_token": sec.get("refresh_token", ""),
            "redirect_uri": sec.get("redirect_uri", DEFAULT_REDIRECT_URI) or DEFAULT_REDIRECT_URI,
        }
        tmp = self.secrets_file.with_name(f"{self.secrets_file.name}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.secrets_file)
        try:
            os.chmod(self.secrets_file, 0o600)
        except OSError:
            pass

    def is_configured(self) -> bool:
        sec = self._load_secrets()
        return bool(sec["client_id"] and sec["client_secret"] and sec["refresh_token"])

    def get_public_status(self) -> dict[str, Any]:
        sec = self._load_secrets()
        cid = sec["client_id"]
        hint = f"{cid[:12]}…{cid[-12:]}" if len(cid) > 28 else cid
        with self._lock:
            err = self._last_error
        return {
            "has_client": bool(sec["client_id"] and sec["client_secret"]),
            "reused_client": bool(sec["client_id"] and not sec["own_client"]),
            "has_token": bool(sec["refresh_token"]),
            "configured": bool(sec["client_id"] and sec["client_secret"] and sec["refresh_token"]),
            "client_id_hint": hint,
            "auth_url": self.build_auth_url(sec) if (sec["client_id"] and sec["client_secret"]) else "",
            "error": err,
        }

    # ---------------- OAUTH2 ----------------
    def build_auth_url(self, sec: dict[str, str] | None = None) -> str:
        s = sec or self._load_secrets()
        if not s["client_id"]:
            return ""
        params = {
            "client_id": s["client_id"],
            "redirect_uri": s["redirect_uri"] or DEFAULT_REDIRECT_URI,
            "response_type": "code",
            "scope": SCOPE,
            "access_type": "offline",
            "prompt": "consent",
        }
        return f"{AUTH_URL}?{urllib.parse.urlencode(params)}"

    def save_credentials(self, client_id: str, client_secret: str) -> dict[str, Any]:
        cur = self._load_secrets()
        cid = (client_id or "").strip() or cur["client_id"]
        csec = (client_secret or "").strip() or cur["client_secret"]
        if not cid or not csec:
            raise ValueError("Укажите Client ID и Client Secret из Google Cloud Console")
        refresh = cur["refresh_token"] if cid == cur["client_id"] else ""
        self._save_secrets({
            "client_id": cid,
            "client_secret": csec,
            "refresh_token": refresh,
            "redirect_uri": cur["redirect_uri"] or DEFAULT_REDIRECT_URI,
        })
        with self._lock:
            self._access_token = None
            self._access_exp_ts = 0.0
            self._calendars_cache = None
            self._events_ts = 0.0
            self._last_error = None
        return self.get_public_status()

    def _token_request(self, params: dict[str, str]) -> dict[str, Any]:
        data = urllib.parse.urlencode(params).encode("utf-8")
        req = urllib.request.Request(
            TOKEN_URL,
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="ignore")
            try:
                parsed = json.loads(raw)
                msg = parsed.get("error_description") or parsed.get("error") or raw[:160]
            except Exception:
                msg = raw[:160]
            raise ValueError(f"OAuth ошибка ({exc.code}): {msg}") from exc

    def exchange_code(self, code_or_url: str) -> dict[str, Any]:
        code = _parse_code_from_input(code_or_url)
        if not code:
            raise ValueError("Вставьте код авторизации или URL редиректа из браузера")
        sec = self._load_secrets()
        if not sec["client_id"] or not sec["client_secret"]:
            raise ValueError("Сначала сохраните Client ID и Client Secret")
        tok = self._token_request({
            "client_id": sec["client_id"],
            "client_secret": sec["client_secret"],
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": sec["redirect_uri"] or DEFAULT_REDIRECT_URI,
        })
        refresh = str(tok.get("refresh_token") or "").strip()
        access = str(tok.get("access_token") or "").strip()
        if not refresh and not sec["refresh_token"]:
            raise ValueError("Google не вернул refresh_token — попробуйте снова")
        if refresh:
            sec["refresh_token"] = refresh
        self._save_secrets(sec)
        with self._lock:
            self._access_token = access or None
            self._access_exp_ts = time.time() + float(tok.get("expires_in") or 3500) - 60.0
            self._last_error = None
            self._calendars_ts = 0.0
            self._events_ts = 0.0
        cals = self.list_calendars(force=True)
        return {"ok": True, "status": self.get_public_status(), "calendars": cals}

    def disconnect(self) -> dict[str, Any]:
        sec = self._load_secrets()
        sec["refresh_token"] = ""
        self._save_secrets(sec)
        with self._lock:
            self._access_token = None
            self._access_exp_ts = 0.0
            self._calendars_cache = None
            self._events_cache = None
            self._events_ts = 0.0
            self._events_key = None
            self._last_error = None
        try:
            if self.cache_file.is_file():
                self.cache_file.unlink()
        except OSError:
            pass
        return self.get_public_status()

    def _get_access_token(self) -> str:
        now = time.time()
        with self._lock:
            if self._access_token and now < self._access_exp_ts:
                return self._access_token
        sec = self._load_secrets()
        if not (sec["client_id"] and sec["client_secret"] and sec["refresh_token"]):
            raise ValueError("Google Calendar не подключён (проверьте Настройки → Календарь)")
        tok = self._token_request({
            "client_id": sec["client_id"],
            "client_secret": sec["client_secret"],
            "refresh_token": sec["refresh_token"],
            "grant_type": "refresh_token",
        })
        access = str(tok.get("access_token") or "").strip()
        if not access:
            raise ValueError("Не удалось обновить access_token Google Calendar")
        with self._lock:
            self._access_token = access
            self._access_exp_ts = time.time() + float(tok.get("expires_in") or 3500) - 60.0
        return access

    def _api_get(self, path: str, timeout: float = 10.0) -> dict[str, Any]:
        token = self._get_access_token()
        req = urllib.request.Request(
            f"{CALENDAR_API_BASE}{path}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                with self._lock:
                    self._access_token = None
                    self._access_exp_ts = 0.0
            raw = exc.read().decode("utf-8", errors="ignore")
            try:
                msg = (json.loads(raw).get("error") or {}).get("message") or raw[:180]
            except Exception:
                msg = raw[:180]
            raise RuntimeError(f"Google Calendar API ({exc.code}): {msg}") from exc

    # ---------------- CALENDARS & EVENTS ----------------
    def list_calendars(self, *, force: bool = False) -> list[dict[str, Any]]:
        now = time.time()
        with self._lock:
            if not force and self._calendars_cache is not None and (now - self._calendars_ts) < 300.0:
                return list(self._calendars_cache)
        d = self._api_get("/users/me/calendarList?minAccessRole=reader&maxResults=100")
        out: list[dict[str, Any]] = []
        for it in (d.get("items") or []):
            cid = str(it.get("id") or "").strip()
            if not cid:
                continue
            out.append({
                "id": cid,
                "summary": str(it.get("summaryOverride") or it.get("summary") or cid).strip(),
                "primary": bool(it.get("primary", False)),
                "color": str(it.get("backgroundColor") or "#6cb4ff").strip(),
                "selected": bool(it.get("selected", False)),
            })
        out.sort(key=lambda c: (not c["primary"], c["summary"].lower()))
        with self._lock:
            self._calendars_cache = out
            self._calendars_ts = now
        return list(out)

    def list_events(
        self,
        calendar_ids: list[str] | None = None,
        *,
        days_ahead: int = 14,
        refresh_sec: float = 300.0,
        force: bool = False,
    ) -> dict[str, Any]:
        days = max(1, min(31, int(days_ahead or 14)))
        if not self.is_configured():
            return {"configured": False, "events": [], "days_ahead": days, "error": None}

        req_ids = [str(c).strip() for c in (calendar_ids or []) if str(c).strip()]
        cache_key = (tuple(sorted(req_ids)), days)
        now_ts = time.time()

        with self._lock:
            if (
                not force
                and self._events_cache is not None
                and self._events_key == cache_key
                and (now_ts - self._events_ts) < refresh_sec
            ):
                return {
                    "configured": True,
                    "events": list(self._events_cache),
                    "days_ahead": days,
                    "updated_ts": int(self._events_ts),
                    "error": self._last_error,
                }

        try:
            all_cals = self.list_calendars(force=False)
            cal_map = {c["id"]: c for c in all_cals}
            if req_ids:
                target_ids = [cid for cid in req_ids if cid in cal_map] or req_ids
            else:
                prim = [c["id"] for c in all_cals if c.get("primary")]
                target_ids = prim or ["primary"]

            tz = self.location.get_timezone()
            now_local = datetime.now(tz)
            start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
            end_local = start_local + timedelta(days=days)
            time_min = start_local.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            time_max = end_local.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            today_iso = start_local.date().isoformat()

            events: list[dict[str, Any]] = []
            for cid in target_ids[:10]:
                c_meta = cal_map.get(cid) or {"summary": "Календарь", "color": "#6cb4ff"}
                cid_q = urllib.parse.quote(cid, safe="")
                qs = urllib.parse.urlencode({
                    "singleEvents": "true",
                    "orderBy": "startTime",
                    "timeMin": time_min,
                    "timeMax": time_max,
                    "maxResults": "100",
                })
                try:
                    d = self._api_get(f"/calendars/{cid_q}/events?{qs}")
                except Exception:
                    continue
                for ev in (d.get("items") or []):
                    if ev.get("status") == "cancelled":
                        continue
                    title = str(ev.get("summary") or "").strip() or "(без названия)"
                    st = ev.get("start") or {}
                    en = ev.get("end") or {}
                    st_dt_raw = str(st.get("dateTime") or "").strip()
                    st_d_raw = str(st.get("date") or "").strip()
                    all_day = bool(st_d_raw and not st_dt_raw)
                    if all_day:
                        ev_date = st_d_raw[:10]
                        en_d_raw = str(en.get("date") or "").strip()
                        # Multi-day all-day events ending after today still appear under today
                        if ev_date < today_iso:
                            if en_d_raw and en_d_raw[:10] > today_iso:
                                ev_date = today_iso
                            else:
                                continue
                        sort_key = f"{ev_date}T00:00"
                        time_label = "весь день"
                    elif st_dt_raw:
                        try:
                            dt_s = datetime.fromisoformat(st_dt_raw.replace("Z", "+00:00")).astimezone(tz)
                            ev_date = dt_s.date().isoformat()
                            sort_key = dt_s.strftime("%Y-%m-%dT%H:%M")
                            t_s = dt_s.strftime("%H:%M")
                            en_dt_raw = str(en.get("dateTime") or "").strip()
                            if en_dt_raw:
                                dt_e = datetime.fromisoformat(en_dt_raw.replace("Z", "+00:00")).astimezone(tz)
                                time_label = f"{t_s}–{dt_e.strftime('%H:%M')}"
                            else:
                                time_label = t_s
                        except ValueError:
                            continue
                    else:
                        continue

                    events.append({
                        "id": str(ev.get("id") or ""),
                        "title": title,
                        "calendar_id": cid,
                        "calendar_name": c_meta["summary"],
                        "color": c_meta["color"],
                        "all_day": all_day,
                        "date": ev_date,
                        "sort_key": sort_key,
                        "time_label": time_label,
                        "location": str(ev.get("location") or "").strip(),
                        "description": str(ev.get("description") or "").strip()[:800],
                    })

            events.sort(key=lambda e: (e["date"], 0 if e["all_day"] else 1, e["sort_key"], e["title"].lower()))
            events = events[:150]
            ts_done = time.time()
            with self._lock:
                self._events_cache = events
                self._events_ts = ts_done
                self._events_key = cache_key
                self._last_error = None
            self._save_disk_cache(events, cache_key, ts_done)
            return {
                "configured": True,
                "events": events,
                "days_ahead": days,
                "updated_ts": int(ts_done),
                "error": None,
            }
        except Exception as exc:
            err = str(exc)
            with self._lock:
                self._last_error = err
                cached = list(self._events_cache) if self._events_cache is not None else []
            return {
                "configured": True,
                "events": cached,
                "days_ahead": days,
                "stale": bool(cached),
                "error": err,
            }
