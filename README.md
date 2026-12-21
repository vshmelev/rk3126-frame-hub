# Wozinsky WRC-32 Photo Frame Hub (Raspberry Pi 4)

Лёгкий локальный дашборд для цифровой фоторамки **Wozinsky WRC-32** (`1280×800`, Rockchip RK3126, Android 6.0.1, Frameo + Fully Kiosk Browser), работающий с **Raspberry Pi 4** без внешних фреймворков и pip-зависимостей (только стандартная библиотека Python 3).

![Дашборд (дневной режим)](docs/dashboard.png)

## Возможности

- **Автоопределение местоположения и часового пояса** по внешнему IP домашнего Wi-Fi (`ipwho.is` → fallback `ip-api.com`, кэш на 12 ч в `data/location_cache.json`, публичный IP наружу в API не отдаётся). Используется сразу для часов, даты, погоды и центра радара; можно переопределить переменными окружения.
- **Часы и дата** + авторежим **День / Ночь** (`22:30–07:00`) и ручной переключатель `Авто / День / Ночь` (сохраняется в `localStorage`).
- **Погода** через Open-Meteo API: текущая температура, условия, восход/закат, вероятность осадков, ощущаемая, мин/макс со шкалой, влажность, ветер и прогноз на 5 дней. Есть кэш в `localStorage` и офлайн-индикатор.
- **Локальный SVG-радар ADS-B**: автоматически подхватывает `aircraft.json` от `dump1090` / `readsb` / `fr24feed` (при отсутствии приёмника показывает демо-орбиты).
- **Задачи на день**:
  - На рамке (`/`) — отметка выполнения тачем.
  - На телефоне (`/tasks`) — мобильный интерфейс (добавление, приоритет `!`, удаление, очистка выполненных, PWA manifest).
  - Данные хранятся в `data/tasks.json`, выполненные за прошлые дни очищаются автоматически.
- **Защита матрицы 24/7**: плавное смещение контента на ±3 px каждые 15 минут.

## Файлы

- `server.py` — HTTP-сервер (`0.0.0.0:8081`) и REST API (`/api/tasks`, `/api/radar`, `/api/health`).
- `index.html` — основной дашборд для рамки (`1280×800`).
- `tasks.html` — мобильная страница задач (`/tasks`).
- `manifest.webmanifest` — манифест для добавления `/tasks` на экран телефона.

## Запуск на Raspberry Pi

```bash
mkdir -p ~/frame-hub/data
# скопировать server.py, index.html, tasks.html, manifest.webmanifest в ~/frame-hub/
python3 ~/frame-hub/server.py
```

Порт по умолчанию: **`8081`** (порт `8080` оставлен свободным для `dump1090`).

### Автозапуск (`systemd --user`)

`~/.config/systemd/user/frame-hub.service`:

```ini
[Unit]
Description=Wroclaw Photo Frame Hub (port 8081)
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

## Переменные окружения

- `FRAME_HUB_HOST` (по умолчанию `0.0.0.0`)
- `FRAME_HUB_PORT` (по умолчанию `8081`)
- `FRAME_HUB_LAT` / `FRAME_HUB_LON` — явные координаты (если не заданы, определяются автоматически по IP Wi-Fi)
- `FRAME_HUB_CITY` — переопределение отображаемого названия города
- `FRAME_HUB_TZ` — переопределение IANA-часового пояса (например, `Europe/Warsaw`)
- `FRAME_HUB_LANG` — язык названия города из геолокации (по умолчанию `ru`)
- `FRAME_HUB_RADAR_KM` — радиус радара в км (по умолчанию `110.0`)
