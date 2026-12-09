# Architecture

The Pollinator Station MVP runs on one Raspberry Pi 5. A Python device script reads the Grove sensors, drives the actuators and sends presses and readings to a FastAPI back end over REST. The back end applies the rules (cooldown, daily cap, presses per plant), stores everything in InfluxDB and sends commands back to the device over MQTT. Operators and partners (Ayuntamiento) log in to our own web page. FastAPI serves the page files; the page runs in their browser. It gets its data from the back end and draws the charts with Apache ECharts. Visitors only use the button, the LED bar and the printed panel.

Message formats and database measurements: see [data-model.md](data-model.md). Decisions: wiki and issue #58.

## Diagram

```mermaid
flowchart LR
  subgraph PI["Raspberry Pi 5"]
    direction LR

    subgraph DEV["Device"]
      direction TB
      SENS["Sensors (Grove)<br/>button, ultrasonic distance, temp & humidity,<br/>light, soil moisture, barometer,<br/>SGP30 (VOC + eCO2)"]
      ACT["Actuators<br/>LED bar, servo latch"]
      DS["Device script<br/>Python · device/ · systemd"]
      PS["Pi status script<br/>scripts/ · cron, every 5 min"]
    end

    subgraph BE["Back end"]
      direction TB
      API["FastAPI back end<br/>backend/app/ · systemd<br/>REST + OpenAPI, rules, login"]
      MQ["Mosquitto MQTT broker<br/>Docker · 127.0.0.1 only"]
    end

    subgraph DATA["Data"]
      DB[("InfluxDB 2 · Docker<br/>bucket: pollinator")]
    end

    subgraph FE["Front end files"]
      WEB["Web page files · frontend/<br/>HTML, CSS, JS, ECharts<br/>stored on the Pi, served by FastAPI"]
    end
  end

  BR["Browser (operator / partner)<br/>runs the web page:<br/>shared login, ECharts charts + gauges,<br/>status, progress, map, settings, unlock"]

  SENS -- "readings" --> DS
  DS -- "REST POST<br/>/presses, /readings" --> API
  DS -- "MQTT: station status<br/>(QoS 0, retained)" --> MQ
  PS -- "MQTT: Pi health<br/>(QoS 0)" --> MQ
  MQ -- "subscribe:<br/>status, health" --> API
  API -- "MQTT: commands<br/>unlock, LED (QoS 1)" --> MQ
  MQ -- "commands" --> DS
  DS -- "LED level, servo unlock,<br/>relock after 60 s" --> ACT
  API -- "write points" --> DB
  DB -- "query" --> API
  WEB -. "page files" .-> API
  BR -- "HTTP: page + REST<br/>(login, JSON)" --> API
```

Notes:

- The web page files (`frontend/`) are stored on the Pi and served by FastAPI, but the page runs in the operator's or partner's browser, outside the Pi.
- The web page only talks to FastAPI over HTTP (page files + REST). It never connects to the MQTT broker or the database.
- The back end is the only part that reads from or writes to InfluxDB.
- The Mosquitto port is bound to `127.0.0.1`, so only programs on the Pi can reach the broker.
- InfluxDB 2 and Mosquitto run in Docker, from the same `compose.yaml`.
- External data, not shown in the diagram: the back end fetches outdoor weather from Open-Meteo (#36, see "Other data flows") and official air quality from Open Data Euskadi (#47). The Bilbao green spaces are a static GeoJSON file (`frontend/data/bilbao-parks.geojson`, from OpenStreetMap) loaded by the web page map (#46, #116), not fetched by the back end.
- No Grafana. The web page is the only dashboard.

## Components

| Component | Technology | What it does | Runs as |
|---|---|---|---|
| Sensors | Grove sensors on the Pi HAT (digital, analogue via HAT ADC, I2C) | Button press, footfall, temperature, humidity, light, soil moisture, air pressure, TVOC and estimated CO2 (SGP30, I2C, issue #30) | Hardware |
| Actuators | Grove LED bar, servo | LED bar shows progress toward the next plant; servo unlocks the plant cupboard. No buzzer | Hardware |
| Device script | Python 3, Grove library / gpiozero, HTTP client, MQTT client (e.g. paho-mqtt) | Runs all the time. Reads sensors on a timer (interval per sensor from `.env`), sends presses and readings to FastAPI (REST), publishes station status (MQTT), carries out commands (unlock, LED) | systemd service |
| Pi status script | Python, `scripts/` | Reads CPU temperature, load, disk; publishes Pi health to MQTT | cron, every 5 min |
| MQTT broker | Mosquitto | Station status and Pi health → back end; commands → device. Port bound to `127.0.0.1` | Docker (`compose.yaml`) |
| Back end | FastAPI + Uvicorn, InfluxDB client, MQTT client | Receives presses and readings, applies cooldown / daily cap / presses per plant, writes to and reads from InfluxDB, subscribes to status and health, publishes commands, REST API and login for the web page | systemd service |
| Database | InfluxDB 2, one bucket `pollinator`, retention "never" | Only database. Stores presses, readings, footfall, unlocks, Pi health, outdoor weather, settings, operator actions | Docker (`compose.yaml`) |
| Web page | HTML / CSS / JavaScript, Apache ECharts (file kept in `frontend/`, no CDN), Leaflet 1.9.4 + OpenStreetMap tiles (Leaflet file kept in `frontend/leaflet/`, no CDN; tiles load from OSM) | Dashboard for operators and partners: login, charts, live gauges, station status, progress, map, settings, manual unlock | Files served by FastAPI (same server as the API); the page runs in the user's browser |

Nothing else runs from cron. Timed sensor readings happen inside the device script.

## Settings and login

- **Editable settings** (cooldown, daily cap, presses per plant) are stored in InfluxDB, measurement `settings`. Each change is a new point. The newest point is the current setting. `.env` gives the start values, used only when there is no `settings` point yet; after that InfluxDB wins and later `.env` changes are ignored (issue #27).
- **Login**: one shared login for operators and partners. One username (`OPERATOR_USERNAME`) and one password hash (`OPERATOR_PASSWORD_HASH`, PBKDF2-SHA256, made with `scripts/hash_password.py`) in `.env` on the Pi, never the plain password (issue #60). **Already set on the Pi**; the password is shared privately within the team, never in the repo, chat or wiki. Don't make a new hash on the Pi: that changes the password for everyone. Change it only when the whole team agreed. `POST /login` starts a session: a random token in the cookie `session` (HttpOnly, SameSite=Strict, Path=/, 8 h). The cookie is not Secure because we use plain http: opened directly at `http://<pi-ip>:8000` on the Wi-Fi, the login and the session cookie are sent unencrypted, so anyone on the same network could read them. Fine for the demo on our own network, not for a public network; an SSH tunnel (or https) would encrypt it. Sessions are kept in the back end's memory only, so they end after 8 h or when the back end restarts. Empty or invalid hash → nobody can log in (ERROR "login disabled" in the log at start).
- **What needs the login**: `GET` / `PUT /settings`, `POST /locker/unlock`, `GET /operator-actions`. Without a valid session → `401 {"detail": "Login required"}`. The read-only endpoints (`/status`, `/conditions`, `/api/dashboard`, `/report`, `/pi-status`) and `/health` are open for now (still to decide); the device endpoints (`/presses`, `/readings`) have no login but are only accepted from the Pi itself (127.0.0.1 / ::1), else `403`.
- **Action log**: real settings changes (a `PUT /settings` with the same values as now is not logged) and manual unlocks are logged in measurement `operator_actions`: what and when (not who, because the login is shared). Logins are not written there, only to `backend.log`.
- Possible next step: separate accounts per person, so the log can also record who did what.
- **Read interval per sensor** comes from `.env` (set after Sprint 1 tests).
- `.env` is never committed. The repo holds only `.env.example` without real values.

## REST endpoints

All return JSON. Paths and parameters (to confirm). The full list will be in the OpenAPI docs (`/docs`, exported to `docs/openapi.json`, issue #51).

Used by the device script. **Only from the Pi itself** (loopback, 127.0.0.1 / ::1), else `403 {"detail": "Only the device on the Pi may send this"}`: the back end listens on `0.0.0.0` for the web page, and without this anyone on the same Wi-Fi could send presses and earn plants. The device script uses `API_URL=http://localhost:8000`; requests through an SSH tunnel also count as local (they need an SSH login to the Pi).

| Method | Path | What it does |
|---|---|---|
| POST | `/presses` | One button press with all readings (issue #26). Returns result and progress |
| POST | `/readings` | Timed sensor readings and passer-by count |

Used by the web page. **Login** = needs the cookie from `POST /login`, else `401`. The page calls these with `fetch()` on the same server, so the browser sends the cookie on its own (`credentials: "same-origin"`, the default).

| Method | Path | Login | Returns / does |
|---|---|---|---|
| POST | `/login` | – | Body `{"username", "password"}`. Right → `{"logged_in": true}` + cookie `session` (8 h). Wrong username or password → `401 {"detail": "Wrong username or password"}` (same for both) (issue #60) |
| POST | `/logout` | – | Ends the session, deletes the cookie. Always `200 {"logged_in": false}` |
| GET | `/session` | – | `{"logged_in": true / false}`: show the login form or not |
| GET / PUT | `/settings` | Login | Read / change `cooldown_s`, `daily_cap`, `presses_per_plant` (issue #27). GET → the three values + `presses_per_plant_active` (target of the current round), `source` (`env` / `web`), `changed_at`. PUT: any of the three (partial update); `cooldown_s` ≥ 1, `daily_cap` ≥ 1, `presses_per_plant` 1–10, else `422`; answers like GET. Takes effect at once, no restart. Same values as now → nothing stored or logged, same answer `503` when InfluxDB is down |
| POST | `/locker/unlock` | Login | Manual unlock: MQTT `cmd/unlock` with `trigger: manual`, logged in `operator_actions` (`locker_unlock`). Answers `{"sent": true, "command_id": "c-…"}`. Does not change the progress count. `503` when the broker is not connected (nothing sent). If only the log write fails (InfluxDB down): still `200`, ERROR in the log |
| GET | `/operator-actions?limit=20` | Login | Newest operator actions first: `[{"timestamp", "action", "detail"}]`. `limit` 1–100 (default 20), else `422`. `503` when InfluxDB is down |
| GET | `/health` | – | Back end is running (issue #23) |
| GET | `/status` | – | Progress (`count` / `presses_per_plant`), last press, presses today (`presses_today`, since local midnight), station status, locker state |
| GET | `/conditions` | – | Latest value of every sensor + good / fair / poor level (issue #32) + `soil_dry` for the "Please water the plants" reminder (#43) |
| GET | `/api/dashboard?range=24h\|7d\|30d` | – | Newest value of every sensor + its timestamp, accepted presses per local day (Europe/Madrid), condition series averaged per window: 10 min (24 h) / 1 h (7 d) / 6 h (30 d), times in local time (issue #33) |
| GET | `/presses/summary?group=day\|hour&from=&to=` | to decide | Presses per day or per hour of day, by result |
| GET | `/history/{field}?from=&to=&every=` | to decide | Time series for one sensor field (e.g. `temperature_c`), averaged per `every` (e.g. `15m`) |
| GET | `/footfall?from=&to=` | to decide | Passer-by counts per interval |
| GET | `/rewards?from=&to=` | to decide | Unlocks: time, trigger, presses in cycle |
| GET | `/pi-status` | – | Latest Pi health: CPU temperature, load, disk, and when it was measured (issue #38) |
| GET | `/weather` | – | Newest outdoor weather from Open-Meteo (cache, never a live call): `temp_c`, `humidity_pct`, `precipitation_mm`, `wind_kmh`, `cloud_cover_pct`, `weather_code`, `is_day`, `observed_at`, `fetched_at`, `stale` (older than 1 h), `source` (`Open-Meteo`), `attribution` ("Weather data by Open-Meteo.com", the page must show it) + `attribution_url`. Nothing fetched yet → still `200`, values `null`, `stale: true` (issue #36) |
| GET | `/report?range=24h\|7d\|30d` | – | Analytics report over today (`24h`: local 00:00 until now) or the last 7 or 30 local days (default `30d`, anything else → `422`): presses per day (total, average, median, best day), median and average presses per clock hour, one entry per day (presses, passers-by, plants, presses per 100 passers-by, sensor averages), sensor averages over the range, Monday-start weeks with the change in presses, plant totals. `503` when InfluxDB is down. See [Analytics report](#analytics-report) (issue #44) |
| GET | `/air-quality` | – | Newest official outdoor air quality of Open Data Euskadi station `OFFICIAL_AQ_STATION` (default `60` = MAZARREDO, Bilbao): `level` (e.g. `Muy buena`), `pollutants`, `measured_at`, `cached`, `stale`, `error`, `disclaimer`. Cached for `AQ_CACHE_SECONDS` (default 30 min); API down → old value with `stale: true`, or `available: false`. Always `200` (issue #47) |

- FastAPI also serves the web page (`frontend/`) and the OpenAPI docs (`/docs`), on the same server as the API.
- For now, `/api/dashboard` covers what `/presses/summary` and `/history/{field}` were planned for (presses per day, sensor history). Those two are not built yet.
- `from` / `to` are ISO 8601 UTC timestamps. Charts show the last 24 h by default; a picker switches to 7 d or 30 d.
- Live gauges and status: the web page polls `/status` and `/conditions` every 10 s (`GAUGE_REFRESH_MS` at the top of the page script in `index.html`). It loads `/api/dashboard` (the charts) and `/report` (the #45 charts and the Report section, #114) only on opening and when the range changes: `/report` for the selected range (`24h` = today) plus `/report?range=30d` for "plants planted (last 30 days)"; with 30 d it is one request. `/air-quality` and `/weather` are polled every 10 min (`WEATHER_REFRESH_MS`); the back end itself refreshes the weather from Open-Meteo every 15 min, so polling `/weather` more often would show nothing new.

## Analytics report

`GET /report?range=24h|7d|30d` (issue #44, user story #8; `24h` since #114). InfluxDB only sums or averages per hour or per day (`backend/app/storage.py`); the statistics are done in Python (`backend/app/analytics.py`, standard `statistics` module). All days and hours are local time (Europe/Madrid, like the daily cap). Numbers have 1 decimal.

**Which days count.** The range is the last 7 or 30 local days, today included (today only so far). `24h` means **today**: the current local day from 00:00 until now, not the last 24 hours. It is a 1-day range (`from` = `to` = today), so it uses the same day logic; right after midnight it starts again from 0. `from` / `to` show that range. But days are counted only from `first_day`, the first day with any data (press, reading, passer-by or plant) in the range. Before that day the station was not running yet; counting those days as 0 presses would pull every average and median down. `days_counted` = days from `first_day` to today.

**Missing data.** A count with no data is 0 (no presses, passers-by or plants that day or hour). A sensor average with no data is `null`: no reading is not the same as 0 °C or 0 %.

What each number means:

- `presses.total`: accepted presses in the counted days (rejected presses, cooldown or daily cap, never count).
- `presses.average_per_day`: `total` / `days_counted`.
- `presses.median_per_day`: the middle value when the daily presses are sorted: half of the days had fewer, half had more. Unlike the average, one very busy day (a school visit) hardly moves it.
- `presses.best_day`: the day with the most presses (the earliest one on a tie), `null` if there are none.
- `by_hour`: 24 entries, one per clock hour (hour 17 = 17:00–17:59). For each hour: the presses in that hour on every counted day (0 if none), then their `median` and `average`. This is "median presses per hour": e.g. median 2 at hour 17 means that on at least half of the days there were 2 or more presses between 17:00 and 18:00. Hours of today that have not started yet are left out. With `24h` (one day) `median` = `average` = the presses in that hour today, and `null` for the hours that have not started yet. At the summer-time change the clock hour 02:00 happens twice (October; both count for hour 2) or not at all (March; 0).
- `daily`: one entry per counted day: `presses`, `passersby` (sum of the ultrasonic `motion_count`), `plants_target` (earned by presses), `plants_manual` (manual unlocks), `presses_per_100_passersby` (`presses / passersby × 100`, `null` when no passers-by were counted), and the daily average of every sensor (`temperature_c`, `humidity_pct`, `light_pct`, `pressure_hpa`, `soil_moisture_pct`, `tvoc_ppb`, `eco2_ppm`).
- `environment_averages`: per sensor, the average of its daily averages (every day weighs the same, also when it had more readings).
- `weekly`: Monday-to-Sunday weeks, oldest first: `presses`, `passersby`, `plants_target` (earned by presses), `plants_manual` (manual unlocks) and `change_pct`, the change in presses from the week before in %. `partial: true` when fewer than 7 days of that week are counted (this week, or the first week of the range or of the data). `change_pct` only compares two full weeks: it is `null` when this week or the week before is partial (so also for the first week), or when the week before had 0 presses. The front end can show `change_pct` as it is, without its own rule. With `24h` there is only the current (partial) week.
- `plants`: `total_target` and `total_manual` over the counted days.

No uptime or offline numbers: the station status (online, locker) is not stored in InfluxDB (only the newest status, in memory), so there is no history to compute them from.

## Data flow: one button press

1. A visitor presses the button.
2. The device script debounces the button.
3. The device script reads all sensors at that moment and adds the passer-by count of the last 10 minutes.
4. It sends one JSON message with `POST /presses` to FastAPI.
5. The back end takes the current settings (newest `settings` point, kept in memory after the first read) and checks the rules:
   - inside the cooldown → `cooldown`
   - above the daily cap → `daily_cap` (the day runs from midnight to midnight Europe/Madrid; timestamps are still stored in UTC)
   - otherwise → `accepted`
6. The back end writes the press to the `presses` measurement with tag `result`. Rejected presses are stored too. If its cached outdoor weather is younger than 1 h, it adds `weather_temp_c`, `weather_precipitation_mm`, `weather_wind_kmh`, `weather_code` (from memory only, see "Outdoor weather" below).
7. The back end answers with the result and the progress (`count` = accepted presses since the last unlock).
8. If the press was accepted, the back end publishes an LED command (`cmd/led`, QoS 1) with the new level. The device script sets the LED bar.
9. If `count` reaches `presses_per_plant` of the current round (fixed when the round's first press is accepted):
   1. The back end publishes an unlock command (`cmd/unlock`, QoS 1) and writes a `rewards` point (`trigger=target`). Not if the press is older than `MAX_UNLOCK_DELAY_SECONDS` (default 120, sent late from the offline buffer): the visitor has left, so no unlock and no `rewards` point.
   2. The back end resets the count to 0 and publishes an LED command with level 0. The new round gets the current `presses_per_plant` setting, so this command carries its `max`.
   3. The device script unlocks the servo and resets the LED bar. It publishes station status with `locker: open`.
   4. After 60 s the device script locks the latch again and publishes `locker: locked`.
10. On its next poll, the web page shows the new press, progress and locker state.

Manual unlock: a logged-in user presses the unlock button → `POST /locker/unlock` → the back end publishes `cmd/unlock` (`trigger: manual`), logs it in `operator_actions` (`action: locker_unlock`) and writes `rewards` with `trigger=manual` (`presses_in_cycle` = the count at that moment, can be 0 or less than the target; `presses_per_plant` = the current round's target) → steps 9.3–9.4. The progress count and the LED bar do not change: a manual unlock is not a plant earned by presses. Broker down → `503`, nothing sent, nothing stored. InfluxDB down → still `200` (the cupboard is already opening), the missing `rewards` / `operator_actions` point is logged as an error.

The MVP does not detect whether a plant was taken.

Commands use QoS 1, so the device may receive the same command twice. Each command has a `command_id`. The device ignores an id it has already handled. LED commands set an absolute level, so repeating one does no harm.

## Other data flows

- **Timed readings**: the device script reads each sensor at its own interval (from `.env`, set after Sprint 1 tests) and sends `POST /readings`. The back end writes `environment` and `footfall` points.
- **Station status**: the device script publishes its status (QoS 0, retained) when it changes and on start. Its MQTT last will sets `online: false` if it disconnects.
- **Outdoor weather** (#36): a background thread in the back end asks Open-Meteo (`api.open-meteo.com/v1/forecast`, no API key, free for non-commercial use; not Euskalmet, which needs a registration and a key) for the current weather at `WEATHER_LAT` / `WEATHER_LON`, once at start and then every `WEATHER_REFRESH_SECONDS` (default 900). Timeout 5 s. A good value is kept in memory and written as a `weather` point. On an error the old value stays and the next try is 15 min later; `backend.log` gets one WARNING per failure streak and one INFO when it works again. Presses and `GET /weather` only read the value in memory, so a press never waits for the internet and works offline. `WEATHER_ENABLED=false` → no thread, no requests.
- **Pi health**: cron starts the Pi status script every 5 min. It publishes CPU temperature, load and disk (QoS 0). The back end writes a `pi_status` point.
- **Alerts** (#42): the back end sends a push notification with ntfy (one HTTPS POST to `ntfy.sh/<ALERT_TARGET>`, in its own thread, timeout 5 s) when a problem starts: station offline (status `online: false`, usually the last will), soil drier than `SOIL_DRY_PCT` (same rule as the web page icon, #43), Pi CPU ≥ 75 °C, disk ≥ 90 %, when a plant is earned, and when a plant is earned but the unlock can't be sent (broker down: "Unlock failed!", priority high, so someone uses the manual unlock). Only on a change (ok → problem), and the same alert at most once per `ALERT_COOLDOWN_SECONDS` (default 1 h). An error is logged, never raised: presses and readings never wait for ntfy. `ALERT_TARGET` empty → alerts off. The topic name is secret (anyone who knows it can read the alerts): only in `.env`.
- **Settings change**: a logged-in user changes a setting on the web page → `PUT /settings` (login required, #60) → new `settings` point (`source=web`) + `operator_actions` point, written together. If no value actually changed, nothing is written (no `settings` point, no `operator_actions` point) and the answer is the same as `GET /settings`. `cooldown_s` and `daily_cap` apply to the next press. `presses_per_plant` applies from the next round, never in the middle of one: if the count is 0 it applies at once and the back end sends `cmd/led` with level 0 and the new `max`; otherwise the current round keeps its old target until the plant is earned, and the LED command with level 0 after that unlock carries the new `max`. No restart needed.
- **First start**: on the first request, if there is no `settings` point for the station, the back end stores the `.env` start values (`source=env`). Not at start-up, so the back end also starts while InfluxDB is down.
- **Back-end start / restart**: the back end restores the current progress (`count`) and the target of the current round from the `progress_count` and `presses_per_plant` fields of the newest `presses` point, so a restart does not lose progress toward the next plant, and a changed setting still waits for the next round.
- **Back end not reachable**: the device script first saves every press and reading in a CSV file on the Pi (`OFFLINE_BUFFER_FILE`) and removes it only after the back end has answered, so while FastAPI or InfluxDB is down nothing is lost (also over a restart): the messages are sent later, oldest first, with their original timestamp, and the LED bar shows an error pattern until the buffer is empty (#83).
- **Device script start**: the device script always moves the latch to "locked" when it starts, then publishes station status with `locker: locked`. So the locker cannot stay open after a crash or power loss.
- **Daily cap reset**: the daily cap counts accepted presses per calendar day in Europe/Madrid time and resets at local midnight. All timestamps are still stored in UTC.

## Open decisions

| Topic | Options / current plan | Issue |
|---|---|---|
| Edge AI | Flag suspicious press bursts (presses vs footfall), model from Lab 6. Runs in the device script or the back end | #48 |
