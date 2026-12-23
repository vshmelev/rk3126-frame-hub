# rk3126-frame-hub

Lightweight modular dashboard for **Android / Frameo digital photo frames** (10.1" `1280×800`, RK3126 and similar low-power hardware) and old Android tablets, powered by a **Raspberry Pi 4** using only the Python 3 standard library (no npm, pip, or heavy frameworks).

![Dashboard running on a 10.1" Frameo digital photo frame](docs/frame.jpg)

## Screenshots

| Live ADS-B Radar (`South Focus`, `1280×800`) | Mobile Radar (`390×844`) |
| :---: | :---: |
| ![Live ADS-B Radar](docs/radar.png) | ![Mobile Radar](docs/radar-mobile.png) |

| Weather (7-day, 24h curve & world cities) | Markets (synced `1d` sparklines & screeners) |
| :---: | :---: |
| ![Weather](docs/weather.png) | ![Markets](docs/markets.png) |

| Smart Home (Home Assistant, 3-phase power & energy forecast) |
| :---: |
| ![Smart Home](docs/smarthome.png) |

## Dashboard Pages (Left Tab Rail)

Configured via `pages[]` and `layout` in `data/config.json` (`idle_return_min`: `0` = never return, default `120` min; `layout.home_cards` toggles individual Home cards):

- **`home`** — calm overview: large clock & date (with optional world clocks), compact weather, radar summary, top active/urgent tasks (with overdue/≤15 min banner), optional slim **Smart Home strip** (`Water`, `Heating`, `Light`, `Sockets`, `Power`, `Today` + active alerts), clickable **Pi temperature mini-badge** (`Pi 36.0°`), and a bottom strip of your core market tickers.
- **`radar`** — live ADS-B scope with **`360°` / `South Focus`** toggle (clean rectangular coordinate grid + axis ticks, no cropped arcs) and **`50 / 110 / 180 km`** range selector (`/api/radar?range=...`, persisted in `localStorage`). Displays real 24h antenna coverage outline (`/run/readsb/outline.json`), restart-proof flight trails (`/run/tar1090/` chunks), altitude color coding + legend, military (`MIL`) & emergency squawk (`7700`/`7600`/`7500`) alerts, nearest airport marker (e.g. `EPWR`), live message rate (`msg/s`), airline names, prettified aircraft models, **pinned route badges** (`hexdb.io` primary + `api.adsbdb.com` fallback), autopilot target altitude (`nav_altitude_mcp`), smart label anti-overlap, and persistent daily stats (`data/radar_stats.json` with max-range record holder & direction). Tap any plane or table row to open a **live aircraft detail modal** (`/api/radar/aircraft`) with cached photo thumbnail, owner/country, route cities, Mach/wind/OAT telemetry, and a direct `tar1090` link.
- **`weather`** — detailed current metrics (feels-like, humidity, wind, pressure, UV max, sunrise/sunset), **7-day selectable forecast**, a stretched **24-hour breakdown** aligned with its SVG curve (starting from `Now` for today), and an optional **world weather** row for up to **3 cities** (`options.world_weather`, responsive 1-column on mobile).
- **`tasks`** — full-screen task manager with filters (`Active`, `Urgent / overdue`, `Today`, `Done`), overdue/≤15 min alert banner, and one-tap `Done` / `+1 h` snooze buttons. Supports both **local JSON (`data/tasks.json`)** and **2-way Google Tasks API v1** sync (switchable anytime in Settings without deleting local tasks).
- **`markets`** — **all 4 market groups simultaneously** in a `2×2` grid (`Core`, `Macro`, `Gainers`, `Losers`) with a **single synced period** (`1d` default vs previous close, `5d`, `1mo`, `3mo`, `1y`), dashed `ref_price` baselines on every sparkline (including screeners), and strong-move highlights (`highlight_pct`).
- **`smarthome`** — **Home Assistant & Appartme** smart-home control panel with **`Overview` / `Sensors`** sub-tabs (zero scrolling on `1280×800`), one-tap toggles for lights/switches/fans, **confirmation modals** for water valve & master breakers, optional **`Away` / `Home` scenarios** (leaving kitchen/fridge sockets untouched), thermostat & AC controls (tested with `Appartme` + `AUX Cloud`), **3-phase power panel** with avg voltage, **energy tracking & monthly PLN forecast** (reads `utility_meter` `last_reset` elapsed time with fallback to 24h average power), stretched 24h power chart with Y-axis + `Log / Lin` toggle, and composite sensor cards (Climate, Security, Batteries, Printer).
- **`system`** — **Raspberry Pi health monitor**: CPU temperature, `vcgencmd get_throttled` decoded status, CPU frequency & load average, RAM/swap & disk usage bars, 24h CPU temperature SVG chart (1-min background sampler), live status of `readsb` (+ `msg/s`), `fr24feed`, `frame-hub`, and `homeassistant` with direct links, uptime, IP, Wi-Fi RSSI (`/proc/net/wireless`), kernel/Python version, and a quiet red alert dot on the rail when something needs attention.
- **`settings`** — built-in admin tab (`/settings` / `/#settings`) to toggle/reorder pages, configure idle auto-return & night schedule, adjust radar range, tasks provider (`local` / `Google Tasks` OAuth2 setup & list picker), tasks limit, market range, and electricity tariff (`tariff_pln_kwh`, `fixed_monthly_pln`), link Home Assistant (URL + write-only token + entity picker pre-selecting auto-selected entities), and edit world clocks, world weather cities, and market groups/tickers using live autocomplete (`/api/search/city`, `/api/search/symbol`). Saves atomically to `data/config.json` (HA and Google Tasks credentials stay isolated in `data/ha_secrets.json` and `data/google_tasks_secrets.json`).

The `Auto / Day / Night` toggle sits at the bottom of the left rail (and stays pinned on the right of the **horizontally scrollable mobile bottom rail**). Live mini-badges show overdue task count (red), `LIVE ADS-B` status (green dot), Smart Home status/alerts, and System alerts (red dot on overheat/throttle/service down).

## Built-in Widget Backends

Configured via `data/config.json` (copied from `config.example.json` if absent):

- **`clock`** (optional `world_clocks` inside `widgets[]`) — up to **3 world clock cities** shown inside the Home clock card with live hour offset (e.g., New York, Los Angeles, Minsk). Automatically handles DST via IANA timezone names; hidden if omitted.
- **`radar`** — local ADS-B SVG radar with `360°` / `South Focus` grid views, `50/110/180 km` scaling, `readsb` 24h reception outline, `tar1090` gzipped history trails, local `tar1090` aircraft DB (`reg`, model, `MIL`), airport marker (`airport-coords.json`), async route lookups (`hexdb.io` primary + `api.adsbdb.com` fallback), on-demand aircraft photo/owner modal (`api.adsbdb.com`), emergency squawk alerts, persistent daily stats (`data/radar_stats.json`), and animated demo fallback until an SDR antenna is connected.
- **`weather`** — Open-Meteo current conditions, sunrise/sunset, precipitation probability, daily min/max range bar, humidity, wind, and 5-day forecast with `localStorage` caching and offline status.
- **`tasks`** — touch-friendly daily tasks on the frame (`/`) plus a mobile PWA task manager (`/tasks`) with priority (`!`), optional deadlines (`due_at`: date or date+time), quick presets, delete, and clear completed. Supports two swappable backends behind `/api/tasks`: **local JSON** (`widgets/tasks.py`, `data/tasks.json`) and **Google Tasks API v1** (`widgets/google_tasks.py`, pure stdlib OAuth2 with auto-refreshing `access_token`, disk cache `data/google_tasks_cache.json`, tasklist picker, `[time:HH:MM]`/`[!]` tags preserved in `notes`, secrets in `data/google_tasks_secrets.json` `chmod 600`).
- **`system`** — pure-stdlib Raspberry Pi health monitor (`widgets/system.py`) reading CPU temp, `vcgencmd get_throttled`, load average, RAM/disk, Wi-Fi RSSI, service states, and a 24h temperature ring buffer.
- **`markets`** — compact bottom strip with **multi-page rotation** (smooth fade, tap to switch) for FX, ETFs, indices, crypto, and movers via Yahoo Finance (no API key required): supports `symbols`, `screener` (`day_gainers`, `day_losers`, `most_actives`), and `trending` (`region`) pages, 5-day SVG sparklines, big-move highlights (`highlight_pct`), and server-side disk caching.
- **`homeassistant`** — pure-stdlib Home Assistant REST API bridge (`widgets/homeassistant.py`) for controlling **Appartme** (via official `Appartme/Appartme-System-HACI`) or any other Home Assistant entities. Enforces an explicit domain/service whitelist, requires confirmation on the frame for water valves, auto-selects up to 24 entities until customized, and stores the Long-Lived Access Token separately in `data/ha_secrets.json` (chmod `600`, gitignored, never returned by `/api/config`).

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
  markets.py             # Yahoo Finance quotes + sparkline cache
  homeassistant.py       # Home Assistant / Appartme REST API bridge
data/                    # Gitignored runtime config, tasks, secrets & caches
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
    "refresh_min": 10,
    "rotate_sec": 12,
    "highlight_pct": 2.5,
    "range": "5d",
    "sparkline": true,
    "pages": [
      {
        "id": "core",
        "title": "Core",
        "type": "symbols",
        "symbols": [
          { "symbol": "USDPLN=X", "label": "USD / PLN", "decimals": 3 },
          { "symbol": "EURPLN=X", "label": "EUR / PLN", "decimals": 3 },
          { "symbol": "^GSPC", "label": "S&P 500", "decimals": 0 },
          { "symbol": "VWCE.DE", "label": "FTSE All-World", "decimals": 2 },
          { "symbol": "BTC-USD", "label": "BTC", "decimals": 0, "currency": "USD" }
        ]
      },
      { "id": "gainers", "title": "Gainers", "type": "screener", "scr_id": "day_gainers", "count": 5 },
      { "id": "losers", "title": "Losers", "type": "screener", "scr_id": "day_losers", "count": 5 },
      {
        "id": "macro",
        "title": "Macro",
        "type": "symbols",
        "symbols": [
          { "symbol": "GC=F", "label": "Gold", "decimals": 0 },
          { "symbol": "BZ=F", "label": "Brent", "decimals": 2 },
          { "symbol": "^IXIC", "label": "NASDAQ", "decimals": 0 },
          { "symbol": "^VIX", "label": "VIX", "decimals": 2, "currency": "" },
          { "symbol": "WIG20.WA", "label": "WIG20", "decimals": 0 }
        ]
      }
    ]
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
- `FRAME_HUB_HA_URL` — override Home Assistant URL (default `http://127.0.0.1:8123`)
- `FRAME_HUB_HA_TOKEN` — override Home Assistant Long-Lived Access Token (otherwise stored in `data/ha_secrets.json`)

## API Endpoints

- `GET /api/config`, `PUT /api/config` — read or validate & save `data/config.json` (location, layout, theme, pages, widgets)
- `GET /api/search/city?q=...` — Open-Meteo Geocoding proxy for city/timezone autocomplete
- `GET /api/search/symbol?q=...` — Yahoo Finance Search proxy for ticker autocomplete
- `GET /api/home`, `GET /api/home/discover` — smart-home entity states and discovery list from Home Assistant
- `GET /api/home/settings`, `PUT /api/home/settings` — Home Assistant URL & write-only token management
- `POST /api/home/call` — whitelisted Home Assistant service call (`light`, `switch`, `valve`, `climate`, `cover`, `fan`, `input_boolean`)
- `GET /api/widgets/<id>` — unified data endpoint for `radar`, `tasks`, `markets`, and `homeassistant`
- `GET /api/radar?range=<km>`, `GET /api/radar/aircraft?hex=...&reg=...&callsign=...`, `GET /api/markets`, `GET /api/system`, `GET /api/health`
- `GET /api/tasks`, `POST /api/tasks`, `PATCH /api/tasks/<id>`, `DELETE /api/tasks/<id>`, `POST /api/tasks/clear-done`
- `GET /api/tasks/google/status`, `GET /api/tasks/google/lists`, `PUT /api/tasks/google/credentials`, `POST /api/tasks/google/exchange`, `POST /api/tasks/google/disconnect`

## Google Tasks Setup (Optional)

1. In [Google Cloud Console](https://console.cloud.google.com/), create/select a project and enable **Google Tasks API**.
2. Configure **Google Auth Platform → Branding / Audience** (set **External**; either add your email to **Test users** or click **Publish app** so `refresh_token` does not expire every 7 days — no verification is needed for personal use).
3. Under **Clients / Credentials → Create Credentials → OAuth client ID**, select **`Desktop app`** and copy the `Client ID` and `Client Secret`.
4. Open `http://<pi-ip>:8081/#settings` → **Tasks**, switch **Source** to **Google Tasks**, save keys, click **Open Google Sign-In**, approve access, paste the full `http://localhost/?...&code=...` redirect URL, click **Connect**, pick a task list, and click **Save**.
5. Credentials stay strictly local in `data/google_tasks_secrets.json` (`chmod 600`, gitignored). You can switch back to **Local JSON** anytime without deleting `data/tasks.json`.

## Smart Home (Appartme via Home Assistant)

Because Appartme uses a cloud PaaS OAuth2 API pinned to `my.home-assistant.io`, the recommended path is running **Home Assistant** on the same Raspberry Pi (`http://<pi-ip>:8123`) with the official **[Appartme-System-HACI](https://github.com/Appartme/Appartme-System-HACI)** custom integration:

1. Install Home Assistant Core in a user-space venv (`~/homeassistant/venv`, `python3.13` → `homeassistant==2026.2.3`) or Docker (`ghcr.io/home-assistant/home-assistant:stable`), keeping port **`8080`** free for `dump1090` / `fr24feed`.
2. Place `custom_components/appartme/` from `Appartme/Appartme-System-HACI` into `<ha_config>/custom_components/appartme/` and start Home Assistant.
3. Open `http://<pi-ip>:8123`, complete HA onboarding, then go to **Settings → Devices & Services → Add Integration → Appartme System** and authenticate via the official OAuth flow.
4. Create a **Long-Lived Access Token** under **Profile → Security → Long-Lived Access Tokens**.
5. Paste the token in the dashboard's **Settings → Smart Home** tab (`http://<pi-ip>:8081/#settings`), click **Save & Test**, then optionally load and select specific entities to display.

## Compatible Frames & Hardware

This project is **not tied to a single brand or model**. It works on almost any **Android-based digital photo frame** or spare tablet that meets these basic requirements:

- **Android 6.0+** with Wi-Fi and access to **ADB / Developer Options** (or sideloading APKs via USB).
- **1280×800** (or any similar landscape resolution — CSS scales cleanly).
- An updated **Android System WebView / Chromium** (or a kiosk browser such as **Fully Kiosk Browser**).
- Low RAM / weak CPU is fine: the UI avoids heavy frameworks, `backdrop-filter` blur, and continuous SVG repaints.

Common families that fit well:
- **Frameo-based Wi-Fi frames** (many 10.1" / 15.6" clones built on **Rockchip RK3126 / RK3128** or **Allwinner A33 / A64** — typically expose an *ADB access* toggle right inside *Frameo Settings → About*).
- Other Android photo frames & smart calendars (e.g., **Uhale**, **AEEZO**, **Dragon Touch**, **Skylight**, **Biuframe** — availability of ADB varies by firmware).
- Any spare **Android tablet** running Fully Kiosk Browser or fullscreen Chrome.

> **Tested example:** [Wozinsky WRC-32 (Memo 10.1" WiFi Frameo)](https://shop.wozinsky.com/pl/products/ramka-na-zdjecia-cyfrowa-brazowa-memo-10-1-wifi-z-aplikacja-frameo-32-gb-197001.html) — Android 6.0.1 (`rk312x`), `1280×800`, WebView 107.

### Kiosk Setup (Fully Kiosk Browser, reversible & no root)

On Frameo-style frames where the stock app is the sole `HOME` activity:
1. Enable **ADB** in the frame settings and install **Fully Kiosk Browser** (`v1.61.x` supports Android 6.0.1).
2. Set `Start URL` to `http://<pi-ip>:8081` (and enable `Keep Screen On`).
3. To auto-launch on reboot without touching or removing Frameo:
   - Enable **`Kiosk Mode`** + **`Disable Home Button`** (leave `Disable Other Apps` off if you still want access to Frameo/Settings).
   - Grant **`Display Over Other Apps`** and **`Read Device Storage`** when prompted.
   - Select **`Fully Kiosk Browser` → `ALWAYS`** in the Android *Select a Home app* dialog.
   - Note: `Kiosk Mode` is a **PLUS** feature in Fully Kiosk (free to test with a watermark; one-time per-device license removes it). Change the default Kiosk PIN (`1234`) when ready.

## Flightradar24 (ADS-B) Setup on Raspberry Pi

The `radar` widget starts in **`DEMO`** mode and switches to **`LIVE ADS-B`** automatically as soon as local `aircraft.json` data appears — no code changes required.

### Hardware
- A Raspberry Pi (tested on **Pi 4**).
- A **1090 MHz ADS-B USB SDR receiver** (e.g., **AirNav RadarBox FlightStick**, **RTL-SDR Blog**, or **FlightAware Pro Stick**).
- A **1090 MHz antenna** placed as close to a window or balcony as possible (indoor placement deep inside a room severely reduces range).

### Installing `fr24feed` on existing Raspberry Pi OS

> **Important:** Do **not** flash the full Pi24 SD card image if you already run this dashboard (or other services) on your Raspberry Pi OS — install `fr24feed` on top of your existing system instead.

1. Run the official Flightradar24 installer:
   ```bash
   sudo bash -c "$(wget -O - https://repo-feed.flightradar24.com/install_fr24_rpi.sh)"
   ```
2. Complete the setup wizard (`fr24feed --signup`) with your email and receiver coordinates (select `dvbt` / `dump1090` if using a USB SDR stick).
3. Ensure `dump1090` publishes local web/JSON output (port **`8080`** is kept free specifically for this — `frame-hub` runs on **`8081`**):
   - Open the FR24 feeder UI at `http://<pi-ip>:8754` → **Settings**.
   - If using the built-in `dump1090`, make sure `--net` is enabled in **Process Arguments** so `http://127.0.0.1:8080/data/aircraft.json` is served locally.
4. Restart the feeder if you changed settings:
   ```bash
   sudo systemctl restart fr24feed
   ```

#### Note for Debian 13 (Trixie) 64-bit (`arm64`)
- Debian 13's `sqv` rejects Flightradar24's legacy SHA-1 repository key (`[trusted=yes]` on the HTTPS `fr24feed.list` entry works around this).
- FR24's bundled `dump1090-mutability:armhf` is a 32-bit binary and fails to run on 64-bit `arm64`, while Debian's `readsb` package omits `rtlsdr` support. Install [`wiedehopf/readsb`](https://github.com/wiedehopf/adsb-scripts) (builds native `arm64` `readsb` with `rtlsdr`, writes `/run/readsb/aircraft.json`, and serves Beast TCP on `127.0.0.1:30005`), then point `/etc/fr24feed.ini` to `receiver="beast-tcp"` and `host="127.0.0.1:30005"`.

### Supported Live Data Sources (auto-detected)

`widgets/radar.py` automatically polls the first fresh source it finds:
- `/run/readsb/aircraft.json`
- `/run/dump1090-fa/aircraft.json`
- `/run/dump1090-mutability/aircraft.json`
- `/var/run/dump1090-fa/aircraft.json`
- `/usr/lib/fr24/public_html/data/aircraft.json`
- `http://127.0.0.1:8080/data/aircraft.json`
- `http://127.0.0.1/dump1090/data/aircraft.json`

Once detected, the radar badge flips to **`LIVE ADS-B`**, tracks daily unique aircraft & max range, and reads optional feeder status from `http://127.0.0.1:8754/monitor.json`. *(Tip: active Flightradar24 feeders also qualify for a free **Flightradar24 Business** subscription.)*

## TODO

- **Local Tuya weather station (`Manta Windy MT0200B` / product ID `sp2w5cif8susdefp`):** the official cloud Tuya sharing integration only exposes a placeholder `va_temperature = -200` (`-20.0 °C`), omitting real indoor/outdoor temperature & humidity. Currently hidden from the dashboard; later install [`make-all/tuya-local`](https://github.com/make-all/tuya-local) in Home Assistant (`custom_components/tuya_local/`), obtain the device `local_key`, and add it by LAN IP (the station supports `support_local: true`).
- **Safety automation:** optionally add a Home Assistant automation to close the Appartme water valve automatically if a leak sensor triggers.
