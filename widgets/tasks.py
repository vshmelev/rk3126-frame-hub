"""Local JSON tasks store (swappable provider interface for Google Tasks / Todoist)."""

from __future__ import annotations

import json
import os
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from .location import LocationService

MAX_TASK_LEN = 140
MAX_TASKS_STORED = 200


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
        return sorted(
            (dict(t) for t in self._tasks),
            key=lambda t: (
                bool(t.get("done")),
                not bool(t.get("priority")),
                t.get("created_at") or "",
            ),
        )

    def list_tasks(self) -> dict[str, Any]:
        with self.lock:
            changed = self._prune_old_done_locked()
            if changed:
                self._save_locked()
            return {
                "tasks": self._sorted_copy(),
                "source": "local",
                "updated_at": self._now().isoformat(timespec="seconds"),
            }

    def create_task(self, text: str, priority: bool = False) -> dict[str, Any]:
        cleaned = " ".join(text.strip().split())
        if not cleaned:
            raise ValueError("Текст задачи не может быть пустым")
        if len(cleaned) > MAX_TASK_LEN:
            cleaned = cleaned[:MAX_TASK_LEN].rstrip()

        task = {
            "id": uuid.uuid4().hex[:10],
            "text": cleaned,
            "done": False,
            "priority": bool(priority),
            "source": "local",
            "created_at": self._now().isoformat(timespec="seconds"),
            "done_date": None,
            "due_date": self._today(),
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
