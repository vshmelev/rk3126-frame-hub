# rk3126-frame-hub

Lightweight local dashboard for **Wozinsky WRC-32** and similar **Rockchip RK3126 / Android 6.0.1 / Frameo** digital photo frames (`1280×800`), powered by a **Raspberry Pi 4** using only the Python 3 standard library (no npm, pip, or heavy frameworks).

![Dashboard (day mode)](docs/dashboard.png)

## Features

- **Automatic location & timezone** via the Raspberry Pi's Wi-Fi public IP (`ipwho.is` with `ip-api.com` fallback, cached for 12 hours in `data/location_cache.json`; the public IP is never exposed by `/api/config`). Drives the clock, date, weather forecast, city label, and radar center — all overridable via environment variables.
- **Clock & date** with automatic **Day / Night** dimming (`22:30–07:00`) and a manual `Auto / Day / Night` toggle (persisted in `localStorage`).
- **Weather** via Open-Meteo API: current temperature, conditions, sunrise/sunset, precipitation probability, feels-like, daily min/max range bar, humidity, wind speed, and 5-day forecast with `localStorage` caching and an offline indicator.
- **Local ADS-B SVG radar**: automatically detects `aircraft.json` from `dump1090`, `readsb`, or `fr24feed` (falls back to animated demo flights until an SDR antenna is connected).
- **Daily tasks**:
  - Frame view (`/`) — touch-friendly checkboxes.
  - Phone view (`/tasks`) — mobile web UI with priority toggle (`!`), delete, clear completed, and PWA manifest for adding to the home screen.
  - Persisted in `data/tasks.json`; completed tasks from previous days are automatically pruned.
  - Isolated behind `/api/tasks` so external providers (e.g., Google Tasks, Todoist) can be plugged in later.
- **24/7 panel protection**: subtle ±3 px drift every 15 minutes to reduce image retention.

## Project Files

- `server.py` — HTTP server (`0.0.0.0:8081`) and REST API (`/api/config`, `/api/tasks`, `/api/radar`, `/api/health`).
- `index.html` — main `1280×800` frame dashboard UI.
- `tasks.html` — mobile task manager UI (`/tasks`).
- `manifest.webmanifest` — PWA manifest for `/tasks`.

## Running on Raspberry Pi

```bash
mkdir -p ~/frame-hub/data
# copy server.py, index.html, tasks.html, manifest.webmanifest to ~/frame-hub/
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

Enable lingering and start the service:

```bash
loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now frame-hub.service
```

## Environment Variables

- `FRAME_HUB_HOST` — bind address (default `0.0.0.0`)
- `FRAME_HUB_PORT` — HTTP port (default `8081`)
- `FRAME_HUB_LAT` / `FRAME_HUB_LON` — explicit latitude/longitude (auto-detected if unset)
- `FRAME_HUB_CITY` — override displayed city name
- `FRAME_HUB_TZ` — override IANA timezone (e.g. `Europe/Warsaw`)
- `FRAME_HUB_LANG` — language for city name from IP geolocation (default `ru`)
- `FRAME_HUB_RADAR_KM` — radar range in kilometers (default `110.0`)

## Device Setup Notes (Wozinsky WRC-32)

- Android 6.0.1 (`rk312x`), `1280×800`, WebView 107.
- Runs inside **Fully Kiosk Browser** (with `Kiosk Mode` + `Disable Home Button` enabled and set as the default `ALWAYS` Home app so it launches automatically on boot without touching or disabling Frameo).
- Point Fully Kiosk `Start URL` to `http://<pi-ip>:8081`.
