"""Markets widget backend: configurable multi-page quotes, screeners & trends via Yahoo Finance."""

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
UA = "Mozilla/5.0 (compatible; rk3126-frame-hub/1.0)"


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
            "currency": item["currency"] if "currency" in item else None,
        }
    return {"symbol": "", "label": "", "decimals": None, "currency": None}


def _short_company_name(raw: Any) -> str:
    if not raw:
        return ""
    name = str(raw).strip()
    for suffix in (
        ", Inc.", " Inc.", " Inc", " Corporation", " Corp.", " Corp",
        " Company", " Co.", " Limited", " Ltd.", " Ltd", " PLC", " plc",
        " Group", " Holdings", " Biosciences", " Therapeutics", " N.V.", " S.A.",
    ):
        if name.endswith(suffix) and len(name) > len(suffix) + 2:
            name = name[: -len(suffix)].rstrip(", ")
            break
    if len(name) > 16:
        name = name[:15].rstrip() + "…"
    return name


class MarketsService:
    """Fetches multi-page market data from Yahoo Finance with disk caching."""

    def __init__(self, cache_path: Path) -> None:
        self.cache_path = cache_path
        self.lock = threading.Lock()
        self._cache: dict[str, Any] = {}
        self._cache_ts = 0.0
        self._cache_sig = ""
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self._load_cache()

    def invalidate_cache(self) -> None:
        with self.lock:
            self._cache_ts = 0.0
            self._cache_sig = ""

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

    def _http_json(self, url: str, timeout: float = 6.0) -> dict[str, Any]:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="ignore"))

    def _fetch_chart_item(
        self,
        entry: dict[str, Any],
        chart_range: str = "5d",
        change_base: str = "open",
    ) -> dict[str, Any] | None:
        sym = entry["symbol"]
        if not sym:
            return None
        encoded = urllib.parse.quote(sym, safe="")
        interval = "15m" if chart_range == "1d" else "1d"
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}?interval={interval}&range={urllib.parse.quote(chart_range)}"
        payload = self._http_json(url)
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
        raw_opens = quotes.get("open") or []
        points: list[tuple[int, float]] = [
            (int(ts), float(c))
            for ts, c in zip(timestamps, raw_closes)
            if ts is not None and c is not None
        ]
        closes = [round(c, 4) for _, c in points]
        opens = [float(o) for o in raw_opens if o is not None]

        mkt_ts = meta.get("regularMarketTime")
        mkt_dt = datetime.fromtimestamp(int(mkt_ts), tz=timezone.utc).date() if mkt_ts else None

        # Previous session close (never accidentally fall back to 5d/1mo chartPreviousClose for daily change)
        prev_close: float | None = float(meta["previousClose"]) if meta.get("previousClose") else None
        if prev_close is None and points:
            if chart_range == "1d":
                prev_close = float(meta["chartPreviousClose"]) if meta.get("chartPreviousClose") else None
            else:
                if mkt_dt is not None:
                    prior = [c for ts, c in points if datetime.fromtimestamp(ts, tz=timezone.utc).date() < mkt_dt]
                    if prior:
                        prev_close = prior[-1]
                if prev_close is None and len(points) >= 2:
                    prev_close = points[-2][1]

        # Current session open
        session_open: float | None = opens[-1] if opens else None
        if chart_range == "1d" and opens:
            session_open = opens[0]

        # Full chart range baseline
        range_base: float | None = float(meta["chartPreviousClose"]) if meta.get("chartPreviousClose") else (closes[0] if closes else None)

        if change_base == "range":
            ref_price = range_base
        elif change_base == "prev_close":
            ref_price = prev_close if prev_close is not None else session_open
        else:  # "open" (default)
            ref_price = session_open if (session_open and session_open > 0) else prev_close

        change_pct: float | None = None
        if ref_price and float(ref_price) != 0.0:
            change_pct = ((price_f - float(ref_price)) / float(ref_price)) * 100.0

        spark = closes[-24:] if chart_range in ("1d", "1mo", "3mo", "1y") else closes[-8:]
        if not spark or abs(spark[-1] - price_f) > 1e-6:
            spark = (spark + [round(price_f, 4)])[-(25 if chart_range != "5d" else 9):]

        currency = entry["currency"] if entry["currency"] is not None else (meta.get("currency") or "")
        return {
            "symbol": sym,
            "label": entry["label"],
            "subtitle": "",
            "price": price_f,
            "currency": currency,
            "decimals": entry["decimals"],
            "change_pct": round(change_pct, 2) if change_pct is not None else None,
            "sparkline": spark,
            "market_state": meta.get("marketState") or "",
            "ok": True,
        }

    def _fetch_screener_items(self, scr_id: str, count: int = 5) -> list[dict[str, Any]]:
        count = max(1, min(int(count), 8))
        url = (
            "https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved"
            f"?scrIds={urllib.parse.quote(scr_id, safe='')}&count={count}"
        )
        payload = self._http_json(url)
        results = (payload.get("finance") or {}).get("result") or []
        if not results:
            return []
        raw_quotes = results[0].get("quotes") or []
        items: list[dict[str, Any]] = []
        for q in raw_quotes[:count]:
            price = q.get("regularMarketPrice")
            if price is None:
                continue
            chg = q.get("regularMarketChangePercent")
            items.append({
                "symbol": str(q.get("symbol") or "").strip(),
                "label": str(q.get("symbol") or "").strip(),
                "subtitle": _short_company_name(q.get("shortName") or q.get("longName")),
                "price": float(price),
                "currency": str(q.get("currency") or ""),
                "decimals": 2 if float(price) < 500 else 0,
                "change_pct": round(float(chg), 2) if chg is not None else None,
                "sparkline": [],
                "market_state": str(q.get("marketState") or ""),
                "ok": True,
            })
        return items

    def _fetch_trending_items(
        self,
        region: str = "US",
        count: int = 5,
        chart_range: str = "5d",
        change_base: str = "open",
    ) -> list[dict[str, Any]]:
        count = max(1, min(int(count), 8))
        url = f"https://query1.finance.yahoo.com/v1/finance/trending/{urllib.parse.quote(region, safe='')}?count={count}"
        payload = self._http_json(url)
        results = (payload.get("finance") or {}).get("result") or []
        if not results:
            return []
        quotes = results[0].get("quotes") or []
        items: list[dict[str, Any]] = []
        for q in quotes[:count]:
            sym = str(q.get("symbol") or "").strip()
            if not sym:
                continue
            try:
                it = self._fetch_chart_item({"symbol": sym, "label": sym, "decimals": None, "currency": None}, chart_range, change_base)
                if it is not None:
                    items.append(it)
            except Exception:
                continue
        return items

    def _normalize_pages(self, options: dict[str, Any]) -> list[dict[str, Any]]:
        raw_pages = options.get("pages")
        if isinstance(raw_pages, list) and raw_pages:
            return [p for p in raw_pages if isinstance(p, dict) and p.get("enabled", True)]
        # Backwards compatibility with legacy flat options.symbols
        legacy_symbols = options.get("symbols") or []
        if legacy_symbols:
            return [{"id": "default", "title": "Рынки", "type": "symbols", "symbols": legacy_symbols}]
        return []

    def get_quotes(
        self,
        symbols: list[Any] | None = None,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        chart_range: str = "5d",
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        opts = options if isinstance(options, dict) else {"symbols": symbols or [], "range": chart_range}
        chart_range = str(opts.get("range") or chart_range or "5d")
        change_base = str(opts.get("change_base") or "open")
        if change_base not in ("open", "prev_close", "range"):
            change_base = "open"
        pages_cfg = self._normalize_pages(opts)
        sig = json.dumps({"pages": pages_cfg, "range": chart_range, "change_base": change_base}, sort_keys=True, ensure_ascii=False)

        with self.lock:
            now = time.time()
            fresh = (
                self._cache
                and self._cache_sig == sig
                and (now - self._cache_ts) < max(60, int(ttl_seconds))
            )
            if fresh:
                return dict(self._cache, stale=False)

            prev_pages = {
                p.get("id"): p
                for p in (self._cache.get("pages") or [])
                if isinstance(p, dict) and p.get("id")
            }

            result_pages: list[dict[str, Any]] = []
            any_live = False
            any_error = False

            for idx, p_cfg in enumerate(pages_cfg):
                pid = str(p_cfg.get("id") or f"page-{idx}")
                title = str(p_cfg.get("title") or pid)
                ptype = str(p_cfg.get("type") or "symbols")
                items: list[dict[str, Any]] = []
                page_live = False

                try:
                    if ptype == "screener":
                        scr_id = str(p_cfg.get("scr_id") or "day_gainers")
                        count = int(p_cfg.get("count", 5))
                        items = self._fetch_screener_items(scr_id, count=count)
                        page_live = bool(items)
                    elif ptype == "trending":
                        region = str(p_cfg.get("region") or "US")
                        count = int(p_cfg.get("count", 5))
                        items = self._fetch_trending_items(region=region, count=count, chart_range=chart_range, change_base=change_base)
                        page_live = bool(items)
                    else:
                        prev_map = {
                            it["symbol"]: it
                            for it in ((prev_pages.get(pid) or {}).get("items") or [])
                            if isinstance(it, dict) and it.get("symbol")
                        }
                        for raw_sym in (p_cfg.get("symbols") or []):
                            entry = normalize_symbol_entry(raw_sym)
                            if not entry["symbol"]:
                                continue
                            try:
                                fetched = self._fetch_chart_item(entry, chart_range=chart_range, change_base=change_base)
                                if fetched is not None:
                                    items.append(fetched)
                                    page_live = True
                                    continue
                            except Exception:
                                pass
                            any_error = True
                            if entry["symbol"] in prev_map:
                                fb = dict(prev_map[entry["symbol"]])
                                fb["label"] = entry["label"]
                                fb["decimals"] = entry["decimals"]
                                fb["stale"] = True
                                items.append(fb)
                            else:
                                items.append({
                                    "symbol": entry["symbol"],
                                    "label": entry["label"],
                                    "subtitle": "",
                                    "price": None,
                                    "currency": entry["currency"] or "",
                                    "decimals": entry["decimals"],
                                    "change_pct": None,
                                    "sparkline": [],
                                    "ok": False,
                                })
                except Exception:
                    any_error = True

                if page_live:
                    any_live = True
                elif not items and pid in prev_pages:
                    items = list(prev_pages[pid].get("items") or [])

                if items:
                    result_pages.append({
                        "id": pid,
                        "title": title,
                        "type": ptype,
                        "items": items,
                    })

            first_items = result_pages[0]["items"] if result_pages else []
            result = {
                "pages": result_pages,
                "items": first_items,  # backwards compatibility
                "provider": "yahoo",
                "range": chart_range,
                "change_base": change_base,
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
