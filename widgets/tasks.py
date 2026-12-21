"""Local JSON tasks store with optional deadlines & snooze support.

Swappable provider interface so external providers (Google Tasks, Todoist)
can be plugged in behind /api/tasks later.
"""

from __future__ import annotations

import json
import os
import re
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .location import LocationService

MAX_TASK_LEN = 140
MAX_TASKS_STORED = 200
SOON_WINDOW_SECONDS = 15 * 60

DUE_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})$")
DUE_DATETIME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})")


def normalize_due_at(raw: Any) -> str | None:
    """Validate and normalize deadline string to YYYY-MM-DD or YYYY-MM-DDTHH:MM."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    m_dt = DUE_DATETIME_RE.match(s)
    if m_dt:
        date_part, time_part = m_dt.group(1), m_dt.group(2)
        try:
            datetime.strptime(f"{date_part}T{time_part}", "%Y-%m-%dT%H:%M")
            return f"{date_part}T{time_part}"
        except ValueError as exc:
            raise ValueError("Некорректная дата или время дедлайна") from exc
    m_d = DUE_DATE_RE.match(s)
    if m_d:
        date_part = m_d.group(1)
        try:
            datetime.strptime(date_part, "%Y-%m-%d")
            return date_part
        except ValueError as exc:
            raise ValueError("Некорректная дата дедлайна") from exc
    raise ValueError("Формат дедлайна: YYYY-MM-DD или YYYY-MM-DDTHH:MM")


def parse_due_datetime(due_at: str | None, tz: Any) -> datetime | None:
    if not due_at:
        return None
    try:
        if "T" in due_at:
            naive = datetime.strptime(due_at[:16], "%Y-%m-%dT%H:%M")
            return naive.replace(tzinfo=tz)
        naive = datetime.strptime(due_at[:10], "%Y-%m-%d").replace(hour=23, minute=59, second=59)
        return naive.replace(tzinfo=tz)
    except ValueError:
        return None


class LocalTasksStore:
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
                "due_at": None,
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
                "due_at": None,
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
                    urgency = 0  # overdue
                elif diff <= SOON_WINDOW_SECONDS:
                    urgency = 1  # due soon (<= 15 min)
                else:
                    urgency = 2 if t.get("priority") else 3
            else:
                urgency = 2 if t.get("priority") else 4

            due_sort = due_dt.timestamp() if due_dt is not None else float("inf")
            return (is_done, urgency, due_sort, t.get("created_at") or "")

        return sorted((dict(t) for t in self._tasks), key=sort_key)

    def list_tasks(self) -> dict[str, Any]:
        with self.lock:
            changed = self._prune_old_done_locked()
            if changed:
                self._save_locked()
            now = self._now()
            return {
                "tasks": self._sorted_copy(),
                "source": "local",
                "updated_at": now.isoformat(timespec="seconds"),
                "server_now": now.isoformat(timespec="seconds"),
            }

    def create_task(
        self,
        text: str,
        priority: bool = False,
        due_at: Any = None,
    ) -> dict[str, Any]:
        cleaned = " ".join(text.strip().split())
        if not cleaned:
            raise ValueError("Текст задачи не может быть пустым")
        if len(cleaned) > MAX_TASK_LEN:
            cleaned = cleaned[:MAX_TASK_LEN].rstrip()

        norm_due = normalize_due_at(due_at)
        now = self._now()
        task = {
            "id": uuid.uuid4().hex[:10],
            "text": cleaned,
            "done": False,
            "priority": bool(priority),
            "source": "local",
            "created_at": now.isoformat(timespec="seconds"),
            "done_date": None,
            "due_date": norm_due[:10] if norm_due else now.date().isoformat(),
            "due_at": norm_due,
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
                    if "due_at" in patch:
                        norm_due = normalize_due_at(patch["due_at"])
                        t["due_at"] = norm_due
                        t["due_date"] = norm_due[:10] if norm_due else self._today()
                    if "snooze_minutes" in patch and patch["snooze_minutes"] is not None:
                        try:
                            mins = int(patch["snooze_minutes"])
                        except (TypeError, ValueError) as exc:
                            raise ValueError("Некорректное время переноса") from exc
                        mins = max(1, min(mins, 10080))
                        now = self._now()
                        target = (now + timedelta(minutes=mins)).replace(second=0, microsecond=0)
                        norm_due = target.strftime("%Y-%m-%dT%H:%M")
                        t["due_at"] = norm_due
                        t["due_date"] = norm_due[:10]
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
