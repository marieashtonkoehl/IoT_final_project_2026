# backend/

The back end: a **FastAPI** app (REST over HTTP with JSON, documented with OpenAPI at `/docs`). Runs on the Pi as a systemd service.

What it does:

- receives presses and timed sensor readings from the device script (REST)
- applies the cooldown, daily cap and presses-per-plant rules (current values from the `settings` measurement)
- reads from and writes to InfluxDB 2 (bucket `pollinator`)
- subscribes to MQTT (station status, Pi health) and publishes commands to the device (unlock, LED)
- serves the web page (`frontend/`) and its REST endpoints, with one shared login
- fetches outside data: outdoor weather from Open-Meteo every 15 min (#36) and official air quality from Open Data Euskadi (#47). The Bilbao green spaces on the web page map are a static GeoJSON file in `frontend/data/` (#46, #116), not fetched by the back end
- serves the analytics report (`GET /report`, #44)
- sends push alerts to the team's phones with ntfy (#42)

- `app/`: the server code itself
- this folder: things about the server: README, list of Python packages, tests

Endpoints, messages and measurements → [docs/architecture.md](../docs/architecture.md), [docs/data-model.md](../docs/data-model.md).

## Files

| File | What it does |
|---|---|
| `app/__init__.py` | Marks `app/` as a Python package |
| `app/main.py` | Creates the FastAPI app, defines the endpoints, serves `frontend/` at `/` |
| `app/models.py` | Pydantic models: the JSON the API accepts and returns (as in `docs/data-model.md`) |
| `app/rules.py` | Cooldown, daily cap (Europe/Madrid day) and presses-per-plant decisions |
| `app/conditions.py` | Good / fair / poor levels for `GET /conditions` (pollinators, air quality) and the dry-soil check (#43) |
| `app/analytics.py` | Statistics for `GET /report` (#44): per day, per clock hour, per week, plants, sensor averages. Pure functions, no database code |
| `app/storage.py` | Writes presses, readings, Pi health, rewards (unlocks), settings and operator actions to InfluxDB and reads them back (last accepted press, presses today, progress count, current settings). Keeps the progress and the current settings in memory. Also has a small in-memory store used by the tests |
| `app/mqtt.py` | MQTT client (paho-mqtt): receives station status (kept in memory for `GET /status`) and Pi health (stored in `pi_status`), sends LED and unlock commands. Reconnects on its own |
| `app/weather.py` | Outdoor weather from Open-Meteo (#36): background thread every `WEATHER_REFRESH_SECONDS`, cache in memory (for presses and `GET /weather`), `weather` points in InfluxDB. `WEATHER_ENABLED=false` turns it off |
| `app/alerts.py` | Push alerts with ntfy (#42): station offline, dry soil, Pi hot, disk full, plant earned, unlock failed (broker down). Only on a change, cooldown per alert, sent in a background thread. `ALERT_TARGET` empty = off |
| `app/air_quality.py` | Official outdoor air quality from Open Data Euskadi (#47): fetches the last 24 h of the station `OFFICIAL_AQ_STATION`, keeps the newest hour in memory (`AQ_CACHE_SECONDS`), old value or error when the API is down |
| `app/config.py` | Reads `STATION_ID`, `PRESS_COOLDOWN_SECONDS`, `DAILY_PRESS_CAP`, `PRESSES_PER_PLANT` (start values only, see below), `MAX_FUTURE_SKEW_SECONDS`, `MAX_UNLOCK_DELAY_SECONDS`, `ALERT_TARGET` / `ALERT_TOKEN` / `ALERT_COOLDOWN_SECONDS`, `DB_URL` / `DB_ORG` / `DB_BUCKET` / `DB_TOKEN`, `BROKER_HOST` / `BROKER_PORT`, `API_HOST` / `API_PORT`, `SOIL_DRY_PCT`, `WEATHER_LAT` / `WEATHER_LON` / `WEATHER_REFRESH_SECONDS` / `WEATHER_ENABLED`, `OFFICIAL_AQ_URL` / `OFFICIAL_AQ_STATION` / `AQ_CACHE_SECONDS`, `LOG_DIR` and `OPERATOR_USERNAME` / `OPERATOR_PASSWORD_HASH` from the repo-root `.env` |
| `app/auth.py` | Web page login (#60): password hash (PBKDF2), sessions in memory (8 h), the `require_login` dependency |
| `app/__main__.py` | `python -m app`: starts the server with `API_HOST` / `API_PORT` from `.env`. Used by the systemd service |
| `app/logging_setup.py` | Log to the console and to `logs/backend.log` (rotated at 1 MB, 5 old files). Runs once at start-up |
| `requirements.txt` | Python packages for the back end and its tests (`pip install -r backend/requirements.txt`) |
| `pytest.ini` | pytest settings: run from `backend/`, tests in `tests/` |
| `tests/` | pytest tests, see [Tests](#tests) |

Endpoints: `GET /health`, `POST /presses`, `POST /readings`, `GET /status`, `GET /conditions`, `GET /api/dashboard`, `GET /pi-status`, `GET /weather`, `GET /report`, `GET /air-quality`, and for the operations page (#60, login required except the first three): `POST /login`, `POST /logout`, `GET /session`, `GET /settings`, `PUT /settings`, `POST /locker/unlock`, `GET /operator-actions`. Presses and readings are stored in InfluxDB. MQTT (#34): status and Pi health in, LED and unlock commands out. The back end also starts while the broker is down and connects when it comes up. Each unlock command sent when the target is reached also writes a `rewards` point (`trigger=target`, #41); none when the broker is down. A manual unlock (`POST /locker/unlock`) writes one with `trigger=manual` and the count at that moment (#111); broker down → `503` and no point. A press that earns the plant but is older than `MAX_UNLOCK_DELAY_SECONDS` (default 120, sent late from the offline buffer, #83) sends no unlock and writes no `rewards` point: the visitor has left.

## How to run

All commands start in the **repo root** (`IoT_final_project_2026/`).

1. Create the virtual environment (once) and activate it (every new terminal):

   ```bash
   python3 -m venv .venv          # once (on the Pi: add --system-site-packages, see main README)
   source .venv/bin/activate      # the prompt now starts with (.venv)
   ```

2. Install the packages (once, and again when `requirements.txt` changes):

   ```bash
   pip install -r backend/requirements.txt
   ```

3. Settings: make sure `.env` exists in the repo root (`cp .env.example .env`). Without it, the defaults are used (cooldown 300 s, daily cap 50, 10 presses per plant). For a demo, set e.g. `PRESS_COOLDOWN_SECONDS=10`.

   Cooldown, daily cap and presses per plant in `.env` are only **start values**: stored in InfluxDB (`settings`) on the first request, and from then on InfluxDB wins. To change them later, use `PUT /settings` (e.g. on <http://localhost:8000/docs>), not `.env`.

   The back end needs **InfluxDB** for `/presses`, `/readings` and `/status` (see [Run on the Pi with InfluxDB](#run-on-the-pi-with-influxdb)). Without it, those endpoints answer `503`; `/health`, `/docs` and the web page still work.

4. Start the server by hand:

   ```bash
   cd backend
   python -m app
   ```

   - Host and port come from `API_HOST` and `API_PORT` in `.env` (default `0.0.0.0` and `8000`). This is the same command the systemd service uses.
   - `API_HOST=0.0.0.0` lets other computers on the network reach it (e.g. your laptop → the Pi). Use `127.0.0.1` to allow only the same machine.
   - Stop it with `Ctrl+C`.

   For development, with automatic restart when you save a file:

   ```bash
   cd backend
   uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
   ```

   - `app.main:app` = "in the file `app/main.py`, use the object called `app`".
   - Here `--host` / `--port` are used, not the values in `.env`.
   - `--reload`: only for development, not on the running station.

   Both ways also write the log to `logs/backend.log` in the repo root (`LOG_DIR` in `.env`).

   On the Pi the back end runs as a systemd service (starts at boot, restarts on crash): [deploy/README.md → Start everything after reboot](../deploy/README.md#start-everything-after-reboot-issue-37).

5. Open in a browser:

   - <http://localhost:8000/>: the web page (`frontend/index.html`, see [frontend/README.md](../frontend/README.md))
   - <http://localhost:8000/docs>: interactive API docs. Click an endpoint → **Try it out** → **Execute**
   - <http://localhost:8000/health>: should show `{"status":"ok"}`

   On the Pi, replace `localhost` with `<pi-hostname>.local`.

6. Try a press from the terminal:

   ```bash
   NOW=$(date -u +%Y-%m-%dT%H:%M:%SZ)   # current UTC time
   curl -X POST http://localhost:8000/presses \
     -H "Content-Type: application/json" \
     -d "{\"station_id\": \"deusto-ria-01\", \"timestamp\": \"$NOW\", \"temperature_c\": 17.4}"
   ```

   The timestamp must not be in the future: more than 5 min ahead of the server clock gets `422`.

   Answer: `{"result":"accepted","count":1,"presses_per_plant":10}`. Send it again → `"cooldown"`.

## Run on the Pi with InfluxDB

1. Start InfluxDB (and Mosquitto) in Docker: follow [deploy/README.md](../deploy/README.md) once. Check it runs:

   ```bash
   docker ps     # "influxdb" should be "Up"
   ```

2. Check the database values in the repo-root `.env`. They are the same ones Docker used on its first start:

   ```bash
   DB_URL=http://localhost:8086
   DB_ORG=pollinator-station
   DB_BUCKET=pollinator
   DB_TOKEN=<the token from deploy step 3>   # secret: only in .env, never in the repo
   ```

3. Start the server as in step 4 above.

4. Send a press with the current time and check that it is in the database:

   ```bash
   NOW=$(date -u +%Y-%m-%dT%H:%M:%SZ)
   curl -X POST http://localhost:8000/presses -H "Content-Type: application/json" \
     -d "{\"station_id\": \"deusto-ria-01\", \"timestamp\": \"$NOW\", \"temperature_c\": 17.4}"

   docker exec influxdb influx query 'from(bucket: "pollinator") |> range(start: -1h) |> filter(fn: (r) => r._measurement == "presses")'
   ```

5. Restart the back end (`Ctrl+C`, start again; as a service: `sudo systemctl restart pollinator-backend`) and open <http://localhost:8000/status>: `count` is the same as before the restart.

If something is wrong, the endpoints answer `503` with a message saying why:

- `NewConnectionError` / `ConnectTimeoutError`: InfluxDB is not running, or `DB_URL` is wrong. Check `docker ps`.
- `401 Unauthorized`: `DB_TOKEN` in `.env` is not the token InfluxDB was set up with.
- `404 Not Found`: `DB_ORG` or `DB_BUCKET` don't exist in InfluxDB.

The back end does not need InfluxDB to start: it connects on the first request. So the order in which the Pi starts Docker and the back end does not matter.

## Tests

```bash
cd backend          # with .venv active
pytest -v
```

The tests use their own settings (cooldown 10 s, daily cap 5, 3 presses per plant, set in `tests/conftest.py`), so your `.env` does not change the results.

They don't need InfluxDB: `conftest.py` gives every test an empty in-memory store, and fixes the server clock (so test timestamps like `2026-11-20` are never "in the future").

`tests/test_influx_integration.py` runs against a real InfluxDB (on the Pi). It is skipped automatically when InfluxDB is not reachable or `DB_TOKEN` is empty. It creates its own temporary bucket and deletes it afterwards, so the `pollinator` bucket is never touched:

```bash
pytest -v tests/test_influx_integration.py
```

`tests/test_mqtt_integration.py` does the same with a real Mosquitto: skipped when no broker answers at `BROKER_HOST:BROKER_PORT`, and it uses a random `station_id`, so the real station's topics are not touched.

| Test file | Tests |
|---|---|
| `conftest.py` | Shared setup: fixed test settings, in-memory store, fake MQTT broker, no internet, test login |
| `test_api.py` | The endpoints |
| `test_rules.py` | Time-zone logic and resend detection |
| `test_storage.py` | How records are built, progress restore rule |
| `test_config.py` | Reading settings from the environment |
| `test_settings.py` | `GET` / `PUT /settings` and their effect (#27) |
| `test_rewards.py` | The `rewards` measurement, one point per unlock (#41) |
| `test_local_device.py` | `POST /presses` and `/readings` only from the Pi itself |
| `test_auth.py`, `test_operations.py` | Password hash, sessions, login and operations endpoints (#60) |
| `test_mqtt.py` | MQTT commands, station status, Pi health (#34) |
| `test_conditions.py` | Good / fair / poor levels |
| `test_dashboard.py` | `GET /api/dashboard` (#33) |
| `test_analytics.py`, `test_report.py` | Report statistics and `GET /report` (#44) |
| `test_weather.py` | Outdoor weather from Open-Meteo (#36), with `weather_sample.json` |
| `test_air_quality.py` | Official air quality (#47), with `air_quality_sample.json` |
| `test_alerts.py` | ntfy alerts (#42) |
| `test_influx_integration.py`, `test_mqtt_integration.py` | Against a real InfluxDB / Mosquitto (skipped when not reachable) |

## Good to know

- The rules use the `timestamp` in the message, not the server clock. A timestamp more than `MAX_FUTURE_SKEW_SECONDS` (default 300) ahead of the server clock gets `422` and is not stored, because one press dated in the future would block all later presses (cooldown). Past timestamps are always fine (the device script may send buffered presses later).
- Every press is stored in `presses`, also rejected ones (tag `result`). Readings go to `environment` and `footfall`. `null` sensor values are left out of the point.
- After a restart, the progress count comes back from `progress_count` of the newest stored press, and the target of the current round from its `presses_per_plant`. The press that earned a plant is stored with `progress_count` = `presses_per_plant`, which means the next cycle starts at 0.
- Settings (#27): `GET /settings` / `PUT /settings` (partial update; `cooldown_s` ≥ 1, `daily_cap` ≥ 1, `presses_per_plant` 1–10, else `422`). Current values = newest InfluxDB `settings` point, kept in memory. `cooldown_s` and `daily_cap` apply to the next press; `presses_per_plant` from the next round (at once if the count is 0). Every real change also writes an `operator_actions` point; a `PUT` with the same values as now writes nothing. Login required (#60).
- `POST /presses` and `POST /readings` are only accepted from the Pi itself (127.0.0.1 / ::1, e.g. the device script with `API_URL=http://localhost:8000`, or curl through the SSH tunnel). From another address → `403`, nothing stored. All other endpoints stay reachable on the network.
- Login (#60): one shared login. **On the Pi it is already set**: the password was shared privately within the team, so ask the team for it, and don't change `OPERATOR_USERNAME` / `OPERATOR_PASSWORD_HASH` there (a new hash changes the password for everyone and logs everyone out; only when the whole team agreed). For local tests on your laptop, set your own in your own `.env` (hash from `python scripts/hash_password.py`). `POST /login` sets the cookie `session` (8 h, kept in memory: a restart logs everyone out). Without it, the operations endpoints answer `401`.
- Quick try (curl keeps the cookie in a file outside the repo, so it is never committed):

  ```bash
  curl -c /tmp/pollinator-cookies.txt -X POST http://localhost:8000/login -H "Content-Type: application/json" -d '{"username": "YOUR_USERNAME", "password": "YOUR_PASSWORD"}'
  curl -b /tmp/pollinator-cookies.txt -X PUT http://localhost:8000/settings -H "Content-Type: application/json" -d '{"cooldown_s": 10}'
  ```
- The day for the daily cap runs from midnight to midnight Europe/Madrid. Timestamps stay in UTC.
- A press or reading with a different `station_id` than `STATION_ID` gets `400`. A wrong type (e.g. `"temperature_c": "warm"`) or an unknown field (e.g. a typo like `temp_c`) gets `422`.
- `count` in the answer shows the full cycle (e.g. 10 of 10) on the press that earns a plant; the next accepted press starts at 1.
- Alerts (#42): install the **ntfy** app, tap **+** and subscribe to the topic (server `ntfy.sh`). Ask the team for the topic name: it is shared privately, never in the repo. In your own `.env` you can leave `ALERT_TARGET` empty: then your laptop sends no alerts. The tests never send any (`conftest.py`).
