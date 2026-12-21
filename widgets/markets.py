"""Markets widget backend (FX, ETFs, indices, crypto via Yahoo Finance)."""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_TTL_SECONDS = 10 * 60


def normalize_symbol_entry(item: Any) -> dict[str, Any]:
    if isinstance(item, str):
        sym = item.strip()
        return {"symbol": sym, "label": sym, "decimals": None, "currency": None}
    if isinstance(item, dict):
        sym = str(item.get("symbol", "")).strip()
        return {
            "symbol": sym,
            "label": str(item.get("label") or sym).strip(),
            "decimals": item.get("decimals"),
            "currency": item.get("currency"),
        }
    return {"symbol": "", "label": "", "decimals": None, "currency": None}


class MarketsService:
    """Fetches quotes & compact sparklines from Yahoo Finance with disk cache."""

    def __init__(self, cache_path: Path) -> None:
        self.cache_path = cache_path
        self.lock = threading.Lock()
        self._cache: dict[str, Any] = {}
        self._cache_ts = 0.0
        self._cache_sig = ""
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self._load_cache()

    def _load_cache(self) -> None:
        if not self.cache_path.is_file():
            return
        try:
            raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("data"), dict):
                self._cache = raw["data"]
                self._cache_ts = float(raw.get("ts", 0.0))
                self._cache_sig = str(raw.get("sig", ""))
        except Exception:
            pass

    def _save_cache(self, sig: str, data: dict[str, Any], ts: float) -> None:
        try:
            tmp = self.cache_path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({"sig": sig, "ts": ts, "data": data}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp, self.cache_path)
        except Exception:
            pass

    def _fetch_one(self, entry: dict[str, Any], chart_range: str = "5d") -> dict[str, Any] | None:
        sym = entry["symbol"]
        if not sym:
            return None
        encoded = urllib.parse.quote(sym, safe="")
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}?interval=1d&range={urllib.parse.quote(chart_range)}"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; rk3126-frame-hub/1.0)"})
        with urllib.request.urlopen(req, timeout=6.0) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="ignore"))

        results = (payload.get("chart") or {}).get("result") or []
        if not results:
            return None
        res = results[0]
        meta = res.get("meta") or {}
        price = meta.get("regularMarketPrice")
        if price is None:
            return None
        price_f = float(price)

        timestamps = res.get("timestamp") or []
        quotes = ((res.get("indicators") or {}).get("quote") or [{}])[0]
        raw_closes = quotes.get("close") or []
        points: list[tuple[int, float]] = [
            (int(ts), float(c))
            for ts, c in zip(timestamps, raw_closes)
            if ts is not None and c is not None
        ]
        closes = [round(c, 4) for _, c in points]

        # Compute daily % change cleanly (avoid using 5d chartPreviousClose)
        prev_close = meta.get("previousClose")
        if prev_close is None and len(points) >= 2:
            last_dt = datetime.fromtimestamp(points[-1][0], tz=timezone.utc).date()
            mkt_ts = meta.get("regularMarketTime")
            mkt_dt = datetime.fromtimestamp(int(mkt_ts), tz=timezone.utc).date() if mkt_ts else last_dt
            if last_dt == mkt_dt:
                prev_close = points[-2][1]
            else:
                prev_close = points[-1][1]
        elif prev_close is None:
            prev_close = meta.get("chartPreviousClose")

        change_pct: float | None = None
        if prev_close and float(prev_close) != 0.0:
            change_pct = ((price_f - float(prev_close)) / float(prev_close)) * 100.0

        # Ensure sparkline ends with current live price
        spark = closes[-8:]
        if not spark or abs(spark[-1] - price_f) > 1e-6:
            spark = (spark + [round(price_f, 4)])[-9:]

        return {
            "symbol": sym,
            "label": entry["label"],
            "price": price_f,
            "currency": entry["currency"] or meta.get("currency") or "",
            "decimals": entry["decimals"],
            "change_pct": round(change_pct, 2) if change_pct is not None else None,
            "sparkline": spark,
            "ok": True,
        }

    def get_quotes(
        self,
        symbols: list[Any],
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        chart_range: str = "5d",
    ) -> dict[str, Any]:
        entries = [normalize_symbol_entry(s) for s in symbols]
        entries = [e for e in entries if e["symbol"]]
        sig = json.dumps({"s": [e["symbol"] for e in entries], "l": [e["label"] for e in entries], "r": chart_range})

        with self.lock:
            now = time.time()
            fresh = (
                self._cache
                and self._cache_sig == sig
                and (now - self._cache_ts) < max(60, int(ttl_seconds))
            )
            if fresh:
                return dict(self._cache, stale=False)

            prev_items = {
                item["symbol"]: item
                for item in (self._cache.get("items") or [])
                if isinstance(item, dict) and item.get("symbol")
            }

            items: list[dict[str, Any]] = []
            any_live = False
            any_error = False
            for entry in entries:
                try:
                    fetched = self._fetch_one(entry, chart_range=chart_range)
                    if fetched is not None:
                        items.append(fetched)
                        any_live = True
                        continue
                except Exception:
                    pass

                any_error = True
                if entry["symbol"] in prev_items:
                    fallback = dict(prev_items[entry["symbol"]])
                    fallback["label"] = entry["label"]
                    fallback["decimals"] = entry["decimals"]
                    fallback["stale"] = True
                    items.append(fallback)
                else:
                    items.append({
                        "symbol": entry["symbol"],
                        "label": entry["label"],
                        "price": None,
                        "currency": entry["currency"] or "",
                        "decimals": entry["decimals"],
                        "change_pct": None,
                        "sparkline": [],
                        "ok": False,
                    })

            result = {
                "items": items,
                "provider": "yahoo",
                "range": chart_range,
                "updated_at": int(now),
                "stale": bool(any_error and not any_live),
            }
            if any_live:
                self._cache = result
                self._cache_ts = now
                self._cache_sig = sig
                self._save_cache(sig, result, now)
            elif self._cache:
                return dict(self._cache, stale=True)
            return result
