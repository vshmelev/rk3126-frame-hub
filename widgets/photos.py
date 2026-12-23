"""Google Drive API v3 read-only photo slideshow provider with local preview cache (pure stdlib).

Stores its own OAuth2 token in data/google_drive_secrets.json (chmod 600, gitignored).
Can reuse client_id/client_secret from data/google_tasks_secrets.json automatically so
users don't have to re-enter Google Cloud credentials.
"""

from __future__ import annotations

import json
import os
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

TOKEN_URL = "https://oauth2.googleapis.com/token"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"
SCOPE = "https://www.googleapis.com/auth/drive.readonly"
DEFAULT_REDIRECT_URI = "http://localhost"

FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,128}$")
MAX_CACHE_FILES = 300
MAX_LIST_FILES = 300
MAX_SCAN_FOLDERS = 60
MAX_IMAGE_BYTES = 8 * 1024 * 1024
SKIP_FOLDER_NAMES = {"node_modules", "__pycache__", "venv", ".venv", "dist", "build", "target"}


FOLDER_URL_RE = re.compile(r"/folders/([A-Za-z0-9_-]{6,128})")


def _normalize_folder_id(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    if s.lower() == "root":
        return "root"
    m = FOLDER_URL_RE.search(s)
    if m:
        return m.group(1)
    if "://" in s or "id=" in s:
        q = urllib.parse.urlparse(s).query if "://" in s else s.lstrip("?")
        ids = urllib.parse.parse_qs(q).get("id") or []
        if ids and FILE_ID_RE.match(ids[0].strip()):
            return ids[0].strip()
    return s if FILE_ID_RE.match(s) else ""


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


def _hi_res_thumb(url: str, width: int = 1280) -> str:
    if not url:
        return ""
    if re.search(r"=s\d+", url):
        return re.sub(r"=s\d+.*$", f"=w{width}", url)
    if re.search(r"=w\d+", url):
        return re.sub(r"=w\d+.*$", f"=w{width}", url)
    return url


class GoogleDrivePhotosService:
    def __init__(
        self,
        secrets_file: Path,
        cache_dir: Path,
        tasks_secrets_file: Path | None = None,
    ) -> None:
        self.secrets_file = secrets_file
        self.cache_dir = cache_dir
        self.tasks_secrets_file = tasks_secrets_file
        self._lock = threading.Lock()
        self._access_token: str | None = None
        self._access_exp_ts: float = 0.0
        self._folders_ts: float = 0.0
        self._folders_cache: list[dict[str, str]] | None = None
        self._folder_names: dict[str, str] = {"root": "Мой диск"}
        self._scan_cache: dict[tuple[str, bool], tuple[float, dict[str, Any]]] = {}
        self._thumb_map: dict[str, str] = {}
        self._last_error: str | None = None
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    # ---------------- SECRETS ----------------
    def _load_json(self, path: Path | None) -> dict[str, Any]:
        if path is None or not path.is_file():
            return {}
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _load_secrets(self) -> dict[str, str]:
        raw = self._load_json(self.secrets_file)
        cid = str(raw.get("client_id") or "").strip()
        csec = str(raw.get("client_secret") or "").strip()
        # Seamless reuse of Google Tasks OAuth client if Drive client isn't entered separately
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
            "own_client": "1" if (raw.get("client_id") and raw.get("client_secret")) else "",
        }

    def _save_secrets(self, sec: dict[str, str]) -> None:
        self.secrets_file.parent.mkdir(parents=True, exist_ok=True)
        out = {
            "client_id": sec.get("client_id", ""),
            "client_secret": sec.get("client_secret", ""),
            "refresh_token": sec.get("refresh_token", ""),
            "redirect_uri": sec.get("redirect_uri", DEFAULT_REDIRECT_URI) or DEFAULT_REDIRECT_URI,
        }
        tmp = self.secrets_file.with_suffix(".tmp")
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
            self._folders_cache = None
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
            raise ValueError("Google не вернул refresh_token — попробуйте снова")
        if refresh:
            sec["refresh_token"] = refresh
        self._save_secrets(sec)
        with self._lock:
            self._access_token = access or None
            self._access_exp_ts = time.time() + float(tok.get("expires_in") or 3500) - 60.0
            self._last_error = None
            self._folders_ts = 0.0
            self._scan_cache.clear()
        folders = self.list_folders(force=True)
        return {"ok": True, "status": self.get_public_status(), "folders": folders}

    def disconnect(self) -> dict[str, Any]:
        sec = self._load_secrets()
        sec["refresh_token"] = ""
        self._save_secrets(sec)
        with self._lock:
            self._access_token = None
            self._access_exp_ts = 0.0
            self._folders_cache = None
            self._scan_cache.clear()
            self._thumb_map = {}
            self._last_error = None
        return self.get_public_status()

    def _get_access_token(self) -> str:
        now = time.time()
        with self._lock:
            if self._access_token and now < self._access_exp_ts:
                return self._access_token
        sec = self._load_secrets()
        if not (sec["client_id"] and sec["client_secret"] and sec["refresh_token"]):
            raise ValueError("Google Drive не подключён (проверьте Настройки → Фото)")
        tok = self._token_request({
            "client_id": sec["client_id"],
            "client_secret": sec["client_secret"],
            "refresh_token": sec["refresh_token"],
            "grant_type": "refresh_token",
        })
        access = str(tok.get("access_token") or "").strip()
        if not access:
            raise ValueError("Не удалось обновить access_token Google Drive")
        with self._lock:
            self._access_token = access
            self._access_exp_ts = time.time() + float(tok.get("expires_in") or 3500) - 60.0
        return access

    def _api_get(self, path: str, timeout: float = 10.0) -> dict[str, Any]:
        token = self._get_access_token()
        req = urllib.request.Request(
            f"{DRIVE_API_BASE}{path}",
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
            raise RuntimeError(f"Google Drive API ({exc.code}): {msg}") from exc

    # ---------------- FOLDERS & PHOTOS ----------------
    def list_folders(self, *, force: bool = False) -> list[dict[str, str]]:
        now = time.time()
        with self._lock:
            if not force and self._folders_cache is not None and (now - self._folders_ts) < 300.0:
                return list(self._folders_cache)

        out: list[dict[str, str]] = [{"id": "root", "name": "Мой диск (корень)"}]
        seen: set[str] = {"root"}

        # Top-level folders in My Drive (avoids listing nested .git/.cache/.github folders)
        q_root = urllib.parse.quote(
            "'root' in parents and mimeType = 'application/vnd.google-apps.folder' and trashed = false",
            safe="",
        )
        d_root = self._api_get(f"/files?q={q_root}&fields=files(id,name)&pageSize=200&orderBy=name")
        root_items = []
        for f in (d_root.get("files") or []):
            fid = str(f.get("id") or "").strip()
            name = str(f.get("name") or "Папка").strip()
            if not fid or fid in seen or name.startswith("."):
                continue
            seen.add(fid)
            root_items.append({"id": fid, "name": name})
        root_items.sort(key=lambda x: x["name"].lower())
        out.extend(root_items)

        # Shared folders (top-level only as shared with me)
        try:
            q_shared = urllib.parse.quote(
                "sharedWithMe = true and mimeType = 'application/vnd.google-apps.folder' and trashed = false",
                safe="",
            )
            d_shared = self._api_get(f"/files?q={q_shared}&fields=files(id,name)&pageSize=100&orderBy=name")
            shared_items = []
            for f in (d_shared.get("files") or []):
                fid = str(f.get("id") or "").strip()
                name = str(f.get("name") or "Папка").strip()
                if not fid or fid in seen or name.startswith("."):
                    continue
                seen.add(fid)
                shared_items.append({"id": fid, "name": f"{name} (общая)"})
            shared_items.sort(key=lambda x: x["name"].lower())
            out.extend(shared_items)
        except Exception:
            pass

        with self._lock:
            self._folders_cache = out
            self._folders_ts = now
            for item in out:
                self._folder_names[item["id"]] = item["name"].removesuffix(" (общая)")
        return list(out)

    def _get_folder_name(self, fid: str) -> str:
        if fid == "root":
            return "Мой диск"
        with self._lock:
            cached = self._folder_names.get(fid)
        if cached:
            return cached
        try:
            meta = self._api_get(f"/files/{urllib.parse.quote(fid, safe='')}?fields=id,name")
            name = str(meta.get("name") or "Папка").strip() or "Папка"
            with self._lock:
                self._folder_names[fid] = name
            return name
        except Exception:
            return "Папка"

    def _query_children_folders(self, parent_ids: list[str]) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for i in range(0, len(parent_ids), 15):
            chunk = parent_ids[i : i + 15]
            cond = " or ".join(f"'{pid}' in parents" for pid in chunk)
            q_raw = f"({cond}) and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
            q = urllib.parse.quote(q_raw, safe="")
            page_token = ""
            for _ in range(5):
                tok = f"&pageToken={urllib.parse.quote(page_token, safe='')}" if page_token else ""
                d = self._api_get(f"/files?q={q}&fields=nextPageToken,files(id,name)&pageSize=200{tok}")
                for f in (d.get("files") or []):
                    fid = str(f.get("id") or "").strip()
                    name = str(f.get("name") or "Папка").strip()
                    if not fid or not FILE_ID_RE.match(fid):
                        continue
                    if name.startswith(".") or name.lower() in SKIP_FOLDER_NAMES:
                        continue
                    out.append({"id": fid, "name": name})
                page_token = str(d.get("nextPageToken") or "").strip()
                if not page_token:
                    break
        out.sort(key=lambda x: x["name"].lower())
        return out

    def _query_images_in_parents(self, parent_ids: list[str]) -> tuple[list[dict[str, Any]], dict[str, str], bool]:
        items: list[dict[str, Any]] = []
        thumbs: dict[str, str] = {}
        seen: set[str] = set()
        truncated = False
        fields = urllib.parse.quote("nextPageToken,files(id,name,mimeType,thumbnailLink)", safe="")
        for i in range(0, len(parent_ids), 15):
            if len(items) >= MAX_LIST_FILES:
                truncated = True
                break
            chunk = parent_ids[i : i + 15]
            cond = " or ".join(f"'{pid}' in parents" for pid in chunk)
            q = urllib.parse.quote(f"({cond}) and mimeType contains 'image/' and trashed = false", safe="")
            page_token = ""
            for _ in range(6):
                remaining = MAX_LIST_FILES - len(items)
                if remaining <= 0:
                    truncated = True
                    break
                tok = f"&pageToken={urllib.parse.quote(page_token, safe='')}" if page_token else ""
                page_sz = min(100, remaining)
                d = self._api_get(f"/files?q={q}&fields={fields}&pageSize={page_sz}{tok}")
                for f in (d.get("files") or []):
                    img_id = str(f.get("id") or "").strip()
                    if not img_id or img_id in seen or not FILE_ID_RE.match(img_id):
                        continue
                    seen.add(img_id)
                    tl = _hi_res_thumb(str(f.get("thumbnailLink") or ""), 1280)
                    if tl:
                        thumbs[img_id] = tl
                    items.append({
                        "id": img_id,
                        "name": str(f.get("name") or ""),
                        "url": f"/api/photos/image/{img_id}",
                    })
                    if len(items) >= MAX_LIST_FILES:
                        truncated = True
                        break
                page_token = str(d.get("nextPageToken") or "").strip()
                if not page_token or truncated:
                    break
        return items, thumbs, truncated

    def list_photos(
        self,
        folder_id: str,
        *,
        recursive: bool = True,
        shuffle: bool = True,
        force: bool = False,
    ) -> dict[str, Any]:
        fid = _normalize_folder_id(folder_id)
        if not self.is_configured():
            return {"configured": False, "folder_id": fid, "folder_name": "", "recursive": recursive, "subfolders": [], "items": [], "error": None}
        if not fid:
            return {"configured": True, "folder_id": "", "folder_name": "", "recursive": recursive, "subfolders": [], "items": [], "error": "Выберите папку Google Drive в Настройках"}

        cache_key = (fid, bool(recursive))
        now = time.time()
        with self._lock:
            hit = self._scan_cache.get(cache_key)
            if not force and hit is not None and (now - hit[0]) < 600.0:
                payload = hit[1]
                items = list(payload["items"])
                if shuffle:
                    random.shuffle(items)
                return {
                    "configured": True,
                    "folder_id": fid,
                    "folder_name": payload["folder_name"],
                    "recursive": bool(recursive),
                    "subfolders": list(payload["subfolders"]),
                    "scanned_folders": payload["scanned_folders"],
                    "truncated": payload["truncated"],
                    "items": items,
                    "count": len(items),
                    "error": self._last_error,
                }

        try:
            folder_name = self._get_folder_name(fid)
            direct_subfolders = self._query_children_folders([fid])
            with self._lock:
                for sf in direct_subfolders:
                    self._folder_names[sf["id"]] = sf["name"]

            scan_ids = [fid]
            truncated = False
            if recursive and direct_subfolders:
                seen_f = {fid}
                frontier = []
                for sf in direct_subfolders:
                    if sf["id"] not in seen_f and len(scan_ids) < MAX_SCAN_FOLDERS:
                        seen_f.add(sf["id"])
                        scan_ids.append(sf["id"])
                        frontier.append(sf["id"])
                if len(direct_subfolders) > len(frontier):
                    truncated = True
                while frontier and len(scan_ids) < MAX_SCAN_FOLDERS:
                    children = self._query_children_folders(frontier)
                    next_frontier = []
                    for ch in children:
                        if ch["id"] in seen_f:
                            continue
                        if len(scan_ids) >= MAX_SCAN_FOLDERS:
                            truncated = True
                            break
                        seen_f.add(ch["id"])
                        scan_ids.append(ch["id"])
                        next_frontier.append(ch["id"])
                    frontier = next_frontier
                if frontier:
                    truncated = True

            items, thumbs, img_truncated = self._query_images_in_parents(scan_ids)
            truncated = truncated or img_truncated

            payload = {
                "folder_name": folder_name,
                "subfolders": direct_subfolders,
                "scanned_folders": len(scan_ids),
                "truncated": truncated,
                "items": items,
            }
            with self._lock:
                self._scan_cache[cache_key] = (time.time(), payload)
                self._thumb_map.update(thumbs)
                self._last_error = None

            out_items = list(items)
            if shuffle:
                random.shuffle(out_items)
            return {
                "configured": True,
                "folder_id": fid,
                "folder_name": folder_name,
                "recursive": bool(recursive),
                "subfolders": list(direct_subfolders),
                "scanned_folders": len(scan_ids),
                "truncated": truncated,
                "items": out_items,
                "count": len(out_items),
                "error": None,
            }
        except Exception as exc:
            err = str(exc)
            with self._lock:
                self._last_error = err
                hit = self._scan_cache.get(cache_key)
                cached = hit[1] if hit is not None else None
            if cached:
                out_items = list(cached["items"])
                if shuffle:
                    random.shuffle(out_items)
                return {
                    "configured": True,
                    "folder_id": fid,
                    "folder_name": cached["folder_name"],
                    "recursive": bool(recursive),
                    "subfolders": list(cached["subfolders"]),
                    "scanned_folders": cached["scanned_folders"],
                    "truncated": cached["truncated"],
                    "items": out_items,
                    "count": len(out_items),
                    "stale": True,
                    "error": err,
                }
            return {
                "configured": True,
                "folder_id": fid,
                "folder_name": "",
                "recursive": bool(recursive),
                "subfolders": [],
                "scanned_folders": 0,
                "truncated": False,
                "items": [],
                "count": 0,
                "error": err,
            }

    def _prune_cache(self) -> None:
        try:
            files = sorted(self.cache_dir.glob("*.img"), key=lambda p: p.stat().st_mtime)
            if len(files) > MAX_CACHE_FILES:
                for p in files[: len(files) - MAX_CACHE_FILES]:
                    try:
                        p.unlink()
                    except OSError:
                        pass
        except Exception:
            pass

    def get_image_bytes(self, file_id: str) -> tuple[bytes, str] | None:
        """Return lightweight cached JPEG/image bytes for 1280x800 display."""
        fid = (file_id or "").strip()
        if not FILE_ID_RE.match(fid):
            return None
        cache_path = self.cache_dir / f"{fid}.img"
        meta_path = self.cache_dir / f"{fid}.ct"
        if cache_path.is_file():
            try:
                ct = meta_path.read_text(encoding="utf-8").strip() if meta_path.is_file() else "image/jpeg"
                # Touch mtime for LRU pruning
                os.utime(cache_path, None)
                return cache_path.read_bytes(), ct or "image/jpeg"
            except Exception:
                pass

        if not self.is_configured():
            return None

        # 1. Prefer Google's lightweight =w1280 thumbnail (fast on Pi & RK3126, ~150 KB)
        with self._lock:
            thumb_url = self._thumb_map.get(fid, "")
        token = self._get_access_token()

        def _download(url: str, with_auth: bool) -> tuple[bytes, str] | None:
            hdrs = {"Authorization": f"Bearer {token}"} if with_auth else {}
            req = urllib.request.Request(url, headers=hdrs)
            try:
                with urllib.request.urlopen(req, timeout=15.0) as resp:
                    ct = str(resp.headers.get("Content-Type") or "image/jpeg").split(";", 1)[0].strip()
                    if not ct.startswith("image/"):
                        return None
                    data = resp.read(MAX_IMAGE_BYTES + 1)
                    if not data or len(data) > MAX_IMAGE_BYTES:
                        return None
                    return data, ct
            except Exception:
                return None

        result = _download(thumb_url, False) if thumb_url else None
        if result is None:
            # Refresh file metadata once to get a fresh thumbnailLink (fallback to alt=media)
            try:
                meta = self._api_get(f"/files/{urllib.parse.quote(fid, safe='')}?fields=thumbnailLink,mimeType")
                fresh_tl = _hi_res_thumb(str(meta.get("thumbnailLink") or ""), 1280)
                if fresh_tl:
                    with self._lock:
                        self._thumb_map[fid] = fresh_tl
                    result = _download(fresh_tl, False)
            except Exception:
                pass
        if result is None:
            result = _download(f"{DRIVE_API_BASE}/files/{urllib.parse.quote(fid, safe='')}?alt=media", True)

        if result is None:
            return None
        data, ct = result
        try:
            tmp = cache_path.with_suffix(".tmp")
            tmp.write_bytes(data)
            os.replace(tmp, cache_path)
            meta_path.write_text(ct, encoding="utf-8")
            self._prune_cache()
        except Exception:
            pass
        return data, ct
