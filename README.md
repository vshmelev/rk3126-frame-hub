# rk3126-frame-hub

Lightweight modular dashboard for **Wozinsky WRC-32** and similar **Rockchip RK3126 / Android 6.0.1 / Frameo** digital photo frames (`1280×800`), powered by a **Raspberry Pi 4** using only the Python 3 standard library (no npm, pip, or heavy frameworks).

![Dashboard (day mode)](docs/dashboard.png)

## Built-in Widgets

Configured via `data/config.json` (copied from `config.example.json` if absent):

- **`radar`** — local ADS-B SVG radar with heading vectors and smooth keyed plane interpolation. Automatically detects `aircraft.json` from `dump1090`, `readsb`, or `fr24feed`, and falls back to animated demo flights until an SDR antenna is connected.
- **`weather`** — Open-Meteo current conditions, sunrise/sunset, precipitation probability, daily min/max range bar, humidity, wind, and 5-day forecast with `localStorage` caching and offline status.
- **`tasks`** — touch-friendly daily tasks on the frame (`/`) plus a mobile PWA task manager (`/tasks`) with priority (`!`), delete, and clear completed. Persisted in `data/tasks.json`; previous days' completed tasks are automatically pruned. Isolated behind `/api/tasks` so external providers (Google Tasks, Todoist) can be plugged in later.
- **`markets`** — compact bottom strip for FX, ETFs, indices, and crypto via Yahoo Finance (no API key required), with daily `%` change, 5-day SVG sparklines, and server-side disk caching.

Additional features:
- **Automatic location & timezone** via the Pi's Wi-Fi public IP (`ipwho.is` → `ip-api.com` fallback, cached 12 h in `data/location_cache.json`; public IP is never exposed via `/api/config`).
- **Auto Day / Night dimming** (configurable `night_start` / `night_end`) with manual `Auto / Day / Night` toggle.
- **24/7 panel protection**: subtle ±3 px drift every 15 minutes.

## Project Structure

```
server.py              # Config loader, HTTP server (0.0.0.0:8081), REST API
config.example.json    # Sample layout & widgets config
index.html             # Dashboard shell + WIDGET_REGISTRY
tasks.html             # Mobile task manager (/tasks)
manifest.webmanifest   # PWA manifest for /tasks
widgets/
  location.py          # IP geolocation + env overrides
  radar.py             # ADS-B reader + demo fallback
  tasks.py             # Local JSON task store
  markets.py           # Yahoo Finance quotes + sparkline cache
data/                  # Gitignored runtime config, tasks & caches
```

## Configuration (`data/config.json`)

Copy `config.example.json` to `data/config.json` to customize slots (`left`, `right`, `bottom`), enable/disable widgets, adjust refresh intervals, or edit market tickers:

```json
{
  "id": "markets",
  "type": "markets",
  "slot": "bottom",
  "enabled": true,
  "options": {
    "symbols": [
      { "symbol": "USDPLN=X", "label": "USD / PLN", "decimals": 3 },
      { "symbol": "EURPLN=X", "label": "EUR / PLN", "decimals": 3 },
      { "symbol": "^GSPC", "label": "S&P 500", "decimals": 0 },
      { "symbol": "VWCE.DE", "label": "FTSE All-World", "decimals": 2 },
      { "symbol": "BTC-USD", "label": "BTC", "decimals": 0, "currency": "USD" }
    ],
    "refresh_min": 10,
    "range": "5d",
    "sparkline": true
  }
}
```

## Running on Raspberry Pi

```bash
mkdir -p ~/frame-hub/data ~/frame-hub/widgets
# copy server.py, config.example.json, index.html, tasks.html, manifest.webmanifest, and widgets/
cp ~/frame-hub/config.example.json ~/frame-hub/data/config.json
python3 ~/frame-hub/server.py
```

Default port is **`8081`** so port `8080` stays free for `dump1090`.

### Auto-start (`systemd --user`)

Create `~/.config/systemd/user/frame-hub.service`:

```ini
[Unit]
Description=RK3126 Photo Frame Hub (port 8081)
After=network-online.target

[Service]
Type=simple
WorkingDirectory=%h/frame-hub
ExecStart=/usr/bin/python3 %h/frame-hub/server.py
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
```

```bash
loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now frame-hub.service
```

## Environment Variables

- `FRAME_HUB_HOST` — bind address (default `0.0.0.0`)
- `FRAME_HUB_PORT` — HTTP port (default `8081`)
- `FRAME_HUB_LAT` / `FRAME_HUB_LON` — explicit coordinates (auto-detected if unset)
- `FRAME_HUB_CITY` — override displayed city name
- `FRAME_HUB_TZ` — override IANA timezone (e.g. `Europe/Warsaw`)
- `FRAME_HUB_LANG` — language for city name from IP geolocation (default `ru`)
- `FRAME_HUB_RADAR_KM` — override radar range in km

## API Endpoints

- `GET /api/config` — resolved location, layout, theme, and widget definitions
- `GET /api/widgets/<id>` — unified data endpoint for `radar`, `tasks`, and `markets`
- `GET /api/radar`, `GET /api/markets`, `GET /api/health`
- `GET /api/tasks`, `POST /api/tasks`, `PATCH /api/tasks/<id>`, `DELETE /api/tasks/<id>`, `POST /api/tasks/clear-done`

## Device Setup Notes (Wozinsky WRC-32)

- Android 6.0.1 (`rk312x`), `1280×800`, WebView 107.
- Runs inside **Fully Kiosk Browser** (with `Kiosk Mode` + `Disable Home Button` enabled and selected as the default `ALWAYS` Home app so it auto-launches on boot without touching or disabling Frameo).
- Point Fully Kiosk `Start URL` to `http://<pi-ip>:8081`.
