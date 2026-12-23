"""Google Tasks API v1 provider with OAuth2 token refresh & disk cache (pure stdlib).

Implements the same public interface as LocalTasksStore so /api/tasks can switch
cleanly between local JSON (data/tasks.json) and Google Tasks via config.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .location import LocationService
from .tasks import MAX_TASK_LEN, SOON_WINDOW_SECONDS, normalize_due_at, parse_due_datetime

TOKEN_URL = "https://oauth2.googleapis.com/token"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TASKS_API_BASE = "https://tasks.googleapis.com/tasks/v1"
SCOPE = "https://www.googleapis.com/auth/tasks"
DEFAULT_REDIRECT_URI = "http://localhost"

TIME_TAG_RE = re.compile(r"\[(?:time:)?([01]?\d|2[0-3])[:.]([0-5]\d)\]")
TITLE_TIME_STRIP_RE = re.compile(r"\s*[-–—]?\s*\[(?:time:)?([01]?\d|2[0-3])[:.]([0-5]\d)\]\s*")
PRIO_TAG = "[!]"


def _extract_time_tag(notes: str) -> str | None:
    m = TIME_TAG_RE.search(notes or "")
    if not m:
        return None
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def _has_prio_tag(notes: str) -> bool:
    return PRIO_TAG in (notes or "")


def _update_notes_tags(notes: str, *, time_hm: str | None | object = ..., priority: bool | None = None) -> str:
    txt = notes or ""
    if time_hm is not ...:
        txt = TIME_TAG_RE.sub("", txt).strip()
        if time_hm:
            txt = f"{txt}\n[time:{time_hm}]".strip() if txt else f"[time:{time_hm}]"
    if priority is not None:
        txt = txt.replace(PRIO_TAG, "").strip()
        if priority:
            txt = f"{txt}\n{PRIO_TAG}".strip() if txt else PRIO_TAG
    return re.sub(r"\n{3,}", "\n\n", txt).strip()


def _parse_code_from_input(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    if s.startswith("http://") or s.startswith("https://") or "code=" in s:
        q = urllib.parse.urlparse(s).query if "://" in s else s.lstrip("?")
        params = urllib.parse.parse_qs(q)
        codes = params.get("code") or []
        if codes:
            return codes[0].strip()
    return s


class GoogleTasksService:
    def __init__(self, secrets_file: Path, cache_file: Path, location: LocationService) -> None:
        self.secrets_file = secrets_file
        self.cache_file = cache_file
        self.location = location
        self._lock = threading.Lock()
        self._access_token: str | None = None
        self._access_exp_ts: float = 0.0
        self._cache_ts: float = 0.0
        self._cache_list_id: str = ""
        self._cache_tasks: list[dict[str, Any]] | None = None
        self._cache_error: str | None = None
        self._lists_ts: float = 0.0
        self._lists_cache: list[dict[str, str]] | None = None
        self._load_disk_cache()

    def _now(self) -> datetime:
        return datetime.now(self.location.get_timezone())

    def _today(self) -> str:
        return self._now().date().isoformat()

    # ---------------- SECRETS & CACHE ----------------
    def _load_secrets(self) -> dict[str, str]:
        if self.secrets_file.is_file():
            try:
                raw = json.loads(self.secrets_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return {
                        "client_id": str(raw.get("client_id") or "").strip(),
                        "client_secret": str(raw.get("client_secret") or "").strip(),
                        "refresh_token": str(raw.get("refresh_token") or "").strip(),
                        "redirect_uri": str(raw.get("redirect_uri") or DEFAULT_REDIRECT_URI).strip() or DEFAULT_REDIRECT_URI,
                    }
            except Exception:
                pass
        return {"client_id": "", "client_secret": "", "refresh_token": "", "redirect_uri": DEFAULT_REDIRECT_URI}

    def _save_secrets(self, sec: dict[str, str]) -> None:
        self.secrets_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.secrets_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(sec, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.secrets_file)
        try:
            os.chmod(self.secrets_file, 0o600)
        except OSError:
            pass

    def _load_disk_cache(self) -> None:
        if not self.cache_file.is_file():
            return
        try:
            d = json.loads(self.cache_file.read_text(encoding="utf-8"))
            if isinstance(d, dict) and isinstance(d.get("tasks"), list):
                self._cache_tasks = d["tasks"]
                self._cache_list_id = str(d.get("tasklist_id") or "@default")
                self._cache_ts = float(d.get("ts") or 0.0)
        except Exception:
            pass

    def _save_disk_cache(self, tasklist_id: str, tasks: list[dict[str, Any]]) -> None:
        try:
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_file.with_suffix(".tmp")
            payload = {"ts": time.time(), "tasklist_id": tasklist_id, "tasks": tasks}
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.cache_file)
        except Exception:
            pass

    def is_configured(self) -> bool:
        sec = self._load_secrets()
        return bool(sec["client_id"] and sec["client_secret"] and sec["refresh_token"])

    def get_public_status(self) -> dict[str, Any]:
        sec = self._load_secrets()
        cid = sec["client_id"]
        hint = f"{cid[:12]}…{cid[-12:]}" if len(cid) > 28 else cid
        with self._lock:
            err = self._cache_error
        return {
            "has_client": bool(sec["client_id"] and sec["client_secret"]),
            "has_token": bool(sec["refresh_token"]),
            "configured": bool(sec["client_id"] and sec["client_secret"] and sec["refresh_token"]),
            "client_id_hint": hint,
            "redirect_uri": sec["redirect_uri"],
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

    def save_credentials(self, client_id: str, client_secret: str, redirect_uri: str | None = None) -> dict[str, Any]:
        cid = (client_id or "").strip()
        csec = (client_secret or "").strip()
        cur = self._load_secrets()
        if not cid:
            cid = cur["client_id"]
        if not csec:
            csec = cur["client_secret"]
        if not cid or not csec:
            raise ValueError("Укажите Client ID и Client Secret из Google Cloud Console")
        redir = (redirect_uri or cur["redirect_uri"] or DEFAULT_REDIRECT_URI).strip()
        # Reset refresh token only if Client ID changed
        refresh = cur["refresh_token"] if cid == cur["client_id"] else ""
        new_sec = {"client_id": cid, "client_secret": csec, "refresh_token": refresh, "redirect_uri": redir}
        self._save_secrets(new_sec)
        with self._lock:
            self._access_token = None
            self._access_exp_ts = 0.0
            self._cache_error = None
            self._lists_cache = None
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
                msg = json.loads(raw).get("error_description") or json.loads(raw).get("error") or raw[:160]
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
            raise ValueError("Google не вернул refresh_token — попробуйте снова (prompt=consent)")
        if refresh:
            sec["refresh_token"] = refresh
        self._save_secrets(sec)
        with self._lock:
            self._access_token = access or None
            self._access_exp_ts = time.time() + float(tok.get("expires_in") or 3500) - 60.0
            self._cache_error = None
            self._cache_ts = 0.0
            self._lists_ts = 0.0
        # Smoke-test tasklists immediately
        lists = self.list_tasklists(force=True)
        return {"ok": True, "status": self.get_public_status(), "tasklists": lists}

    def disconnect(self, *, remove_client: bool = False) -> dict[str, Any]:
        sec = self._load_secrets()
        if remove_client:
            sec = {"client_id": "", "client_secret": "", "refresh_token": "", "redirect_uri": DEFAULT_REDIRECT_URI}
        else:
            sec["refresh_token"] = ""
        self._save_secrets(sec)
        with self._lock:
            self._access_token = None
            self._access_exp_ts = 0.0
            self._cache_tasks = None
            self._cache_ts = 0.0
            self._cache_error = None
            self._lists_cache = None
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
            raise ValueError("Google Tasks не подключён (проверьте Настройки → Задачи)")
        tok = self._token_request({
            "client_id": sec["client_id"],
            "client_secret": sec["client_secret"],
            "refresh_token": sec["refresh_token"],
            "grant_type": "refresh_token",
        })
        access = str(tok.get("access_token") or "").strip()
        if not access:
            raise ValueError("Не удалось обновить access_token Google")
        with self._lock:
            self._access_token = access
            self._access_exp_ts = time.time() + float(tok.get("expires_in") or 3500) - 60.0
        return access

    def _api_request(self, method: str, path: str, *, payload: dict[str, Any] | None = None, timeout: float = 8.0) -> Any:
        token = self._get_access_token()
        url = f"{TASKS_API_BASE}{path}"
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="ignore")
                return json.loads(raw) if raw else {}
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
            raise RuntimeError(f"Google Tasks API ({exc.code}): {msg}") from exc

    # ---------------- TASKLISTS & TASKS ----------------
    def list_tasklists(self, *, force: bool = False) -> list[dict[str, str]]:
        now = time.time()
        with self._lock:
            if not force and self._lists_cache is not None and (now - self._lists_ts) < 300.0:
                return list(self._lists_cache)
        d = self._api_request("GET", "/users/@me/lists?maxResults=50")
        items = d.get("items") or []
        out = [{"id": str(it.get("id") or ""), "title": str(it.get("title") or "Список")} for it in items if it.get("id")]
        with self._lock:
            self._lists_cache = out
            self._lists_ts = now
        return list(out)

    def _convert_task(self, item: dict[str, Any]) -> dict[str, Any]:
        notes = str(item.get("notes") or "")
        raw_title = str(item.get("title") or "").strip()
        due_raw = str(item.get("due") or "").strip()
        due_date_only = due_raw[:10] if len(due_raw) >= 10 else None
        time_hm = _extract_time_tag(notes) or _extract_time_tag(raw_title)
        display_title = TITLE_TIME_STRIP_RE.sub(" ", raw_title).strip() if _extract_time_tag(raw_title) else raw_title
        if due_date_only and time_hm:
            due_at = f"{due_date_only}T{time_hm}"
        elif due_date_only:
            due_at = due_date_only
        else:
            due_at = None

        is_done = str(item.get("status") or "") == "completed"
        done_date = None
        comp_raw = str(item.get("completed") or "").strip()
        if is_done and comp_raw:
            try:
                dt = datetime.fromisoformat(comp_raw.replace("Z", "+00:00")).astimezone(self.location.get_timezone())
                done_date = dt.date().isoformat()
            except ValueError:
                done_date = comp_raw[:10] if len(comp_raw) >= 10 else self._today()

        return {
            "id": str(item.get("id") or ""),
            "text": display_title or "(без названия)",
            "done": is_done,
            "priority": _has_prio_tag(notes),
            "source": "google",
            "created_at": str(item.get("updated") or self._now().isoformat(timespec="seconds")),
            "done_date": done_date,
            "due_date": due_date_only or self._today(),
            "due_at": due_at,
            "_notes": notes,
        }

    def _sorted_copy(self, tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        now = self._now()
        tz = now.tzinfo

        def sort_key(t: dict[str, Any]) -> tuple[Any, ...]:
            is_done = bool(t.get("done"))
            due_dt = parse_due_datetime(t.get("due_at"), tz)
            if is_done:
                urgency = 9
            elif due_dt is not None:
                diff = (due_dt - now).total_seconds()
                if diff < 0:
                    urgency = 0
                elif diff <= SOON_WINDOW_SECONDS:
                    urgency = 1
                else:
                    urgency = 2 if t.get("priority") else 3
            else:
                urgency = 2 if t.get("priority") else 4
            due_sort = due_dt.timestamp() if due_dt is not None else float("inf")
            return (is_done, urgency, due_sort, t.get("created_at") or "")

        out: list[dict[str, Any]] = []
        for t in sorted(tasks, key=sort_key):
            c = dict(t)
            c.pop("_notes", None)
            out.append(c)
        return out

    def _fetch_all(self, tasklist_id: str) -> list[dict[str, Any]]:
        lid = urllib.parse.quote(tasklist_id or "@default", safe="@")
        today = self._today()
        # NOTE: Google Tasks API v1's completedMin excludes incomplete tasks on some accounts,
        # so fetch without completedMin and filter old completed items locally (matching LocalTasksStore).
        raw_items: list[dict[str, Any]] = []
        page_token: str | None = None
        for _ in range(5):
            qs = "showCompleted=true&showHidden=true&maxResults=100"
            if page_token:
                qs += f"&pageToken={urllib.parse.quote(page_token, safe='')}"
            d = self._api_request("GET", f"/lists/{lid}/tasks?{qs}")
            raw_items.extend(d.get("items") or [])
            page_token = d.get("nextPageToken")
            if not page_token:
                break
        tasks: list[dict[str, Any]] = []
        for it in raw_items:
            if not isinstance(it, dict) or it.get("deleted") or it.get("hidden"):
                continue
            title = str(it.get("title") or "").strip()
            if not title:
                continue
            t = self._convert_task(it)
            if t["done"] and t["done_date"] and t["done_date"] < today:
                continue
            tasks.append(t)
        return tasks

    def list_tasks(self, tasklist_id: str = "@default", *, refresh_sec: float = 60.0, force: bool = False) -> dict[str, Any]:
        lid = (tasklist_id or "@default").strip() or "@default"
        now_ts = time.time()
        with self._lock:
            if (
                not force
                and self._cache_tasks is not None
                and self._cache_list_id == lid
                and (now_ts - self._cache_ts) < max(15.0, float(refresh_sec))
            ):
                now = self._now()
                return {
                    "tasks": self._sorted_copy(self._cache_tasks),
                    "source": "google",
                    "updated_at": datetime.fromtimestamp(self._cache_ts, tz=now.tzinfo).isoformat(timespec="seconds"),
                    "server_now": now.isoformat(timespec="seconds"),
                    "error": self._cache_error,
                }

        try:
            tasks = self._fetch_all(lid)
            with self._lock:
                self._cache_tasks = tasks
                self._cache_list_id = lid
                self._cache_ts = time.time()
                self._cache_error = None
            self._save_disk_cache(lid, tasks)
            now = self._now()
            return {
                "tasks": self._sorted_copy(tasks),
                "source": "google",
                "updated_at": now.isoformat(timespec="seconds"),
                "server_now": now.isoformat(timespec="seconds"),
                "error": None,
            }
        except Exception as exc:
            err = str(exc)
            with self._lock:
                self._cache_error = err
                self._cache_ts = time.time() - max(15.0, float(refresh_sec)) + 15.0
                cached = list(self._cache_tasks) if self._cache_tasks is not None else []
            now = self._now()
            return {
                "tasks": self._sorted_copy(cached),
                "source": "google",
                "stale": bool(cached),
                "updated_at": now.isoformat(timespec="seconds"),
                "server_now": now.isoformat(timespec="seconds"),
                "error": err,
            }

    def create_task(
        self,
        text: str,
        priority: bool = False,
        due_at: Any = None,
        tasklist_id: str = "@default",
    ) -> dict[str, Any]:
        cleaned = " ".join(text.strip().split())
        if not cleaned:
            raise ValueError("Текст задачи не может быть пустым")
        cleaned = cleaned[:MAX_TASK_LEN].rstrip()
        norm_due = normalize_due_at(due_at)
        time_hm = norm_due[11:16] if (norm_due and "T" in norm_due) else None
        notes = _update_notes_tags("", time_hm=time_hm, priority=bool(priority))
        payload: dict[str, Any] = {"title": cleaned, "status": "needsAction"}
        if notes:
            payload["notes"] = notes
        if norm_due:
            payload["due"] = f"{norm_due[:10]}T00:00:00.000Z"

        lid = urllib.parse.quote((tasklist_id or "@default").strip(), safe="@")
        created = self._api_request("POST", f"/lists/{lid}/tasks", payload=payload)
        task = self._convert_task(created)
        with self._lock:
            self._cache_ts = 0.0
            if self._cache_tasks is not None:
                self._cache_tasks.append(task)
        out = dict(task)
        out.pop("_notes", None)
        return out

    def update_task(self, task_id: str, patch: dict[str, Any], tasklist_id: str = "@default") -> dict[str, Any] | None:
        lid = urllib.parse.quote((tasklist_id or "@default").strip(), safe="@")
        tid = urllib.parse.quote(str(task_id).strip(), safe="")
        try:
            cur = self._api_request("GET", f"/lists/{lid}/tasks/{tid}")
        except RuntimeError as exc:
            if "(404)" in str(exc):
                return None
            raise

        notes = str(cur.get("notes") or "")
        body: dict[str, Any] = {"id": cur.get("id", task_id)}
        if "text" in patch and patch["text"] is not None:
            cleaned = " ".join(str(patch["text"]).strip().split())
            if not cleaned:
                raise ValueError("Текст задачи не может быть пустым")
            body["title"] = cleaned[:MAX_TASK_LEN].rstrip()
        if "priority" in patch and patch["priority"] is not None:
            notes = _update_notes_tags(notes, priority=bool(patch["priority"]))
            body["notes"] = notes
        if "due_at" in patch:
            norm_due = normalize_due_at(patch["due_at"])
            time_hm = norm_due[11:16] if (norm_due and "T" in norm_due) else None
            notes = _update_notes_tags(notes, time_hm=time_hm)
            body["notes"] = notes
            body["due"] = f"{norm_due[:10]}T00:00:00.000Z" if norm_due else None
        if "snooze_minutes" in patch and patch["snooze_minutes"] is not None:
            try:
                mins = max(1, min(int(patch["snooze_minutes"]), 10080))
            except (TypeError, ValueError) as exc:
                raise ValueError("Некорректное время переноса") from exc
            target = (self._now() + timedelta(minutes=mins)).replace(second=0, microsecond=0)
            norm_due = target.strftime("%Y-%m-%dT%H:%M")
            notes = _update_notes_tags(notes, time_hm=norm_due[11:16])
            body["notes"] = notes
            body["due"] = f"{norm_due[:10]}T00:00:00.000Z"
        if "done" in patch and patch["done"] is not None:
            if bool(patch["done"]):
                body["status"] = "completed"
                body["completed"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            else:
                body["status"] = "needsAction"
                body["completed"] = None

        updated = self._api_request("PATCH", f"/lists/{lid}/tasks/{tid}", payload=body)
        task = self._convert_task(updated)
        with self._lock:
            self._cache_ts = 0.0
            if self._cache_tasks is not None:
                self._cache_tasks = [task if t.get("id") == task_id else t for t in self._cache_tasks]
        out = dict(task)
        out.pop("_notes", None)
        return out

    def delete_task(self, task_id: str, tasklist_id: str = "@default") -> bool:
        lid = urllib.parse.quote((tasklist_id or "@default").strip(), safe="@")
        tid = urllib.parse.quote(str(task_id).strip(), safe="")
        try:
            self._api_request("DELETE", f"/lists/{lid}/tasks/{tid}")
        except RuntimeError as exc:
            if "(404)" in str(exc):
                return False
            raise
        with self._lock:
            self._cache_ts = 0.0
            if self._cache_tasks is not None:
                self._cache_tasks = [t for t in self._cache_tasks if t.get("id") != task_id]
        return True

    def clear_done(self, tasklist_id: str = "@default") -> int:
        lid = urllib.parse.quote((tasklist_id or "@default").strip(), safe="@")
        with self._lock:
            before_done = sum(1 for t in (self._cache_tasks or []) if t.get("done"))
        self._api_request("POST", f"/lists/{lid}/clear", payload={})
        with self._lock:
            self._cache_ts = 0.0
            if self._cache_tasks is not None:
                self._cache_tasks = [t for t in self._cache_tasks if not t.get("done")]
        return before_done
