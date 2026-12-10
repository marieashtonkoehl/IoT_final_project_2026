# The Pollinator Station

**A sighting becomes a plant.**
IoT Final Project · ADIoT 2026-27 · University of Deusto · Theme: *IoT for Reconnecting with Nature*

Team: Elisa Caldini · Hannah Kleutgens · Marie Sophie Köhl

> Status: **MVP**, release `v1.0.0`.

---

## What it does

A passer-by sees a bee or butterfly and presses a big button on the station.
Each press lights one more segment of an LED bar. When the bar is full, a small locker opens and the visitor takes a native, pollinator-friendly plant and plants it in the bed next to the station.

Every press is stored together with the conditions at that moment — temperature, humidity, light, air pressure, soil moisture, VOC and estimated CO2 (eCO2), and how many people walked past. Over time the data shows *when* and *in what conditions* people notice pollinators, and whether the planting helps.

- **For visitors: no app, no account, no screen**: one button, the LED bar and a printed info panel.
- **For operators and partners (Ayuntamiento)**: a web page with login: charts, station status, map, settings and manual locker opening.
- **Fair use**: a cooldown between presses and a daily cap stop one person from emptying the lockers.
- **Privacy**: no camera or microphone; the distance sensor only counts people walking past.

## Features

| Feature | What it does | Details |
|---|---|---|
| Cooldown + daily cap | The back end accepts a press only after the cooldown and below the daily cap (Europe/Madrid day); rejected presses are stored too. Values can be changed on the web page | [architecture.md: one button press](docs/architecture.md#data-flow-one-button-press) |
| LED bar + locker cycle | The LED bar shows the progress; when it is full the servo opens the locker and locks it again after `LATCH_RELOCK_SECONDS` (default 60 s) | [device/README.md](device/README.md#device-script-26) |
| Rewards / manual unlock | Every unlock is stored (`rewards`, trigger `target` or `manual`); logged-in operators can open the locker from the web page | [architecture.md: one button press](docs/architecture.md#data-flow-one-button-press) |
| Push alerts (#42) | ntfy notifications: station offline, dry soil, Pi hot, disk full, plant earned, unlock failed | [architecture.md: other data flows](docs/architecture.md#other-data-flows) |
| Map (#46) | Leaflet map with the station, planned sites and Bilbao green spaces | [frontend/README.md](frontend/README.md) |
| Weather + air quality | Outdoor weather from Open-Meteo (#36), official air quality from Open Data Euskadi (#47) | [architecture.md: REST endpoints](docs/architecture.md#rest-endpoints) |
| Analytics report (#44) | `GET /report`: presses per day and per hour, weekly trend, plants, sensor averages | [architecture.md: analytics report](docs/architecture.md#analytics-report) |
| Pi health (#38) | Cron script sends CPU temperature, load and disk usage every 5 min | [deploy/README.md](deploy/README.md#pi-status-script-cron-38) |
| Offline buffer (#83) | The device keeps presses and readings in a CSV file while the back end is down and sends them later | [device/README.md](device/README.md#device-script-26) |
| Night mode (#57) | In the dark the LEDs stay off and presses are ignored | [device/README.md](device/README.md#device-script-26) |

## System overview

```
 ┌─────────────────────────────── Raspberry Pi 5 (station) ────────────────────────────────┐
 │                                                                                         │
 │              ┌───────────────┐   REST: presses, readings  ┌──────────────────┐          │
 │ Sensors ───► │ Device script │ ─────────────────────────► │ Back end         │          │
 │              │ (device/)     │                            │ FastAPI          │          │
 │ Actuators ◄─ │ systemd       │ ◄── MQTT: commands ─────── │ (backend/)       │          │
 │              │               │     (unlock, LED)          │ systemd          │          │
 │              │               │ ─── MQTT: status ────────► │                  │          │
 │              └───────────────┘                            │                  │          │
 │ Pi status script ──────────────── MQTT: Pi health ──────► │                  │          │
 │ (scripts/, cron, every 5 min)                             └───┬──────────┬───┘          │
 │                                                  write, query │          │ REST/JSON    │
 │                                                               ▼          ▼ + login      │
 │                                                  ┌──────────────┐ ┌──────────────────┐  │
 │ MQTT messages pass through Mosquitto             │ InfluxDB 2   │ │ Web page         │  │
 │ (Docker, port bound to 127.0.0.1).               │ (Docker)     │ │ (frontend/)      │  │
 │                                                  └──────────────┘ │ ECharts, served  │  │
 │                                                                   │ by FastAPI       │  │
 │                                                                   │ operators +      │  │
 │                                                                   │ partners only    │  │
 │                                                                   └──────────────────┘  │
 │                                                                                         │
 └─────────────────────────────────────────────────────────────────────────────────────────┘
   ▲ external data, fetched by the back end: outdoor weather (Open-Meteo),
     official air quality (Open Data Euskadi). Bilbao green spaces: static file in frontend/data/
```

Everything runs on the Raspberry Pi 5. Full diagram and components → [docs/architecture.md](docs/architecture.md).

Three parts:

| Part | Folder | Role |
|---|---|---|
| **Device script** | `device/` | Reads all sensors, drives LED bar and servo latch, sends presses and readings to the back end (REST), publishes station status and receives commands (MQTT). Runs as a systemd service |
| **Back end** | `backend/` | FastAPI: REST API (documented with OpenAPI), cooldown + daily cap rules, storage in InfluxDB 2, commands to the device over MQTT, login, external APIs, alerts, analytics. Runs as a systemd service |
| **Front end** | `frontend/` | Web page for operators and partners, with login: charts and live gauges (Apache ECharts), status, progress, map (Leaflet), settings, manual unlock. Served by FastAPI |

## Hardware

All parts plug into the Grove Base HAT on the Pi.

| Type | Component | Interface (port) | Used for |
|---|---|---|---|
| Sensor | Large LED push button | Digital (D5) | Registers a pollinator sighting |
| Sensor | Ultrasonic distance sensor v2.0 | Digital (D22) | Counts passers-by (checks whether press numbers are realistic) |
| Sensor | Temperature & humidity: BME280 (same chip as the barometer) | I2C, address 0x76 or 0x77 | Conditions at each press |
| Sensor | Barometer: BME280 | I2C, address 0x76 or 0x77 | Air pressure → weather trend |
| Sensor | Light | Analogue (A0, HAT ADC) | Sun / shade at each press |
| Sensor | Soil moisture | Analogue (A2, HAT ADC) | Moisture of the planting bed → "please water" reminder |
| Sensor | SGP30 (VOC + eCO2) | I2C, address 0x58 | Air conditions at each press: TVOC and estimated CO2. Indoor air-quality sensor, so outdoor values are indicative |
| Actuator | LED bar v2.0 | Digital (D18) | Progress towards the next plant |
| Actuator | Servo latch | PWM (GPIO12) | Unlocks the plant locker; locks again after `LATCH_RELOCK_SECONDS` (default 60 s) |

- One BME280 gives temperature, humidity and air pressure. The driver (`device/sensors.py`) also accepts a BMP280; that chip has no humidity, so `humidity_pct` is then `null`.
- Wiring (ports, GPIO pins, I2C addresses) → [docs/wiring.md](docs/wiring.md), the main reference. Extra: [wiki: Hardware](https://github.com/marieashtonkoehl/IoT_final_project_2026/wiki/%2339-issue-%E2%80%90-Hardware).

## Data

The device script sends each press to the back end as one JSON message (`POST /presses`), for example:

```json
{
  "station_id": "deusto-ria-01",
  "timestamp": "2026-11-20T11:42:05Z",
  "press_id": "3f6c2a9e-8b1d-4e7a-9c55-0d2b7e41a6f3",
  "temperature_c": 17.4,
  "humidity_pct": 62.0,
  "light_pct": 71.3,
  "pressure_hpa": 1016.8,
  "soil_moisture_pct": 38.5,
  "tvoc_ppb": 120,
  "eco2_ppm": 450,
  "motion_count_10min": 14
}
```

The back end decides if the press counts (cooldown, daily cap) and stores it either way. Full message formats and database measurements: [docs/data-model.md](docs/data-model.md).

The web page (`frontend/index.html`) has four tabs:

- **Dashboard**: progress towards the next plant, live gauges, good / fair / poor levels, outdoor weather and air quality, "Please water the plants" reminder, presses per day and per hour, sightings vs passers-by and vs conditions, and the analytics report (24 h / 7 d / 30 d).
- **Map**: the station, planned sites and Bilbao green spaces.
- **The station**: the station explained, with live numbers and the exploded view.
- **Operations** (login): manual unlock, settings (cooldown, daily cap, presses per plant), Pi health, operator actions.

Details → [frontend/README.md](frontend/README.md).

## Repository structure

```
device/            Device script for the Raspberry Pi (sensors, LED bar, locker, offline buffer)
  tests/           One small hardware test script per sensor / actuator
  unit_tests/      pytest tests for the device logic (no hardware needed)
backend/app/       Back end: API, rules, storage, MQTT, login, external APIs, alerts, analytics
backend/tests/     pytest tests for the back end
frontend/          Web page (charts, status, map, operations), served by FastAPI
deploy/            Docker Compose (InfluxDB, Mosquitto), systemd units, cron, setup steps
docs/              Architecture, data model, wiring, exported OpenAPI spec
scripts/           Helper scripts: Pi status report, login password hash
```

Each folder has its own README with its files, how to run them and the settings they need (see [Documentation](#documentation)).

## Installation and running

Everything runs on one Raspberry Pi 5: InfluxDB 2 and Mosquitto in Docker, the back end and the device script as systemd services, the Pi status script from cron.

### 1. Get the code onto the Pi

```bash
ssh <user>@<pi-hostname>.local
git clone https://github.com/marieashtonkoehl/IoT_final_project_2026.git
cd IoT_final_project_2026
```

### 2. Python environment

The device script uses the system-installed Grove library (set up in Lab 4), so the venv needs `--system-site-packages`.

```bash
python3 -m venv --system-site-packages .venv
source .venv/bin/activate
pip install -r backend/requirements.txt    # back end (and pytest for the tests)
pip install -r device/requirements.txt     # device script and Pi status script
```

### 3. Secrets and settings

```bash
cp .env.example .env
nano .env        # fill in DB_TOKEN, DB_ADMIN_PASSWORD, login, start values
```

- Every setting is explained in [.env.example](.env.example).
- `.env` is in `.gitignore` and must **never** be committed, the repository is public. More in [CONTRIBUTING.md § 8](CONTRIBUTING.md#8-secrets-and-settings).

### 4. Database, broker, services and cron

Full steps with checks and a reboot test → [deploy/README.md](deploy/README.md). In short:

- **InfluxDB 2 + Mosquitto**: `docker compose up -d` in `deploy/` (one bucket `pollinator`, retention "never"; both ports bound to `127.0.0.1`).
- **Back end and device script**: systemd units `deploy/pollinator-backend.service` and `deploy/pollinator-device.service`.
- **Pi status script**: one crontab line, every 5 min.
- **Logs**: `logs/backend.log`, `logs/device.log`, `logs/pi_health.log` (rotated at 1 MB), and `journalctl -u <service>`.

To run the back end or the device script by hand → [backend/README.md](backend/README.md), [device/README.md](device/README.md).

### 5. Open it

| What | Address |
|---|---|
| Web page (login) | `http://<pi-hostname>.local:8000/` |
| API docs (OpenAPI) | `http://<pi-hostname>.local:8000/docs` |
| API spec (exported) | [docs/openapi.json](docs/openapi.json) in the repo; to view it without the Pi, paste it into https://editor.swagger.io |

Web page and API docs are served by FastAPI. The port is `API_PORT` in `.env`.

### Scaling beyond the MVP

The outdoor version replaces the Pi with a low-power microcontroller, LoRaWAN, and a solar panel + battery. The LoRaWAN network server forwards each press to the **same** REST endpoint as a webhook, so the back end and web page stay unchanged.

## Running the tests

pytest, no Pi, InfluxDB or broker needed: back end from `backend/` (`pytest -v`), device logic from the repo root (`python -m pytest device/unit_tests`). Details → [backend/README.md](backend/README.md#tests), [device/README.md](device/README.md#unit-tests).

## Documentation

| Document | What is in it |
|---|---|
| [Wiki](https://github.com/marieashtonkoehl/IoT_final_project_2026/wiki) | Extra material outside the repo (Home) |
| [Wiki: Hardware](https://github.com/marieashtonkoehl/IoT_final_project_2026/wiki/%2339-issue-%E2%80%90-Hardware) | Hardware page of the wiki |
| [Wiki: Setup](https://github.com/marieashtonkoehl/IoT_final_project_2026/wiki/%2339-issue-%E2%80%90-Setup) | Setup page of the wiki |
| [Wiki: API](https://github.com/marieashtonkoehl/IoT_final_project_2026/wiki/%2339-issue-%E2%80%90-API) | API page of the wiki |
| [Wiki: Team decisions](https://github.com/marieashtonkoehl/IoT_final_project_2026/wiki/%2358-issue) | Team decisions (#58) |
| [Wiki: Full-cycle test](https://github.com/marieashtonkoehl/IoT_final_project_2026/wiki/Full%E2%80%90cycle-test) | Test checklist and results of the full-cycle test on the Pi (#49) |
| [docs/architecture.md](docs/architecture.md) | System diagram, components, REST endpoints (with login), analytics report, data flows, what was decided not to build |
| [docs/data-model.md](docs/data-model.md) | JSON messages, MQTT topics, InfluxDB measurements, retention and privacy |
| [docs/wiring.md](docs/wiring.md) | Ports, GPIO pins and I2C addresses of every sensor and actuator |
| [docs/openapi.json](docs/openapi.json) | Exported OpenAPI spec of the REST API; how to regenerate it: [docs/README.md](docs/README.md#regenerate-openapijson) |
| [docs/README.md](docs/README.md) | Index of `docs/`, how to regenerate `openapi.json`, wiki links |
| [backend/README.md](backend/README.md) | Back end files, endpoints, how to run it, tests |
| [device/README.md](device/README.md) | Device script, hardware tests, unit tests, how to run it |
| [frontend/README.md](frontend/README.md) | Web page tabs, data sources, libraries |
| [deploy/README.md](deploy/README.md) | Docker, systemd, cron, logs, reboot test on the Pi |
| [scripts/README.md](scripts/README.md) | Pi status script and password hash script |
| [.env.example](.env.example) | Every setting, with a short comment |
| [CONTRIBUTING.md](CONTRIBUTING.md) | How we work: issues, branches, pull requests, board, secrets |

## Project management

- **Board:** [GitHub Project — Pollinator Station](https://github.com/users/marieashtonkoehl/projects/5)
- **Sprints:** Sprint 1 (3–17 Nov) · Sprint 2 (17 Nov–3 Dec) · Sprint 3 (3–11 Dec) · release `v1.0.0` on 11 Dec
- **Method:** SCRUM up to the MVP; every task is an issue, every change goes through a pull request.
