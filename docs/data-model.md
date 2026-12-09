# Data model

REST messages from the device script, MQTT topics and messages, and the InfluxDB measurements. Diagram and components: see [architecture.md](architecture.md).

General rules:

- One station = one `station_id`. MVP station: `deusto-ria-01`.
- Timestamps: ISO 8601, UTC, with `Z`, to the second. Example: `2026-11-20T11:42:05Z`. The Pi clock is synced with NTP.
- The back end refuses (`422`, nothing stored) a press or reading whose timestamp is more than `MAX_FUTURE_SKEW_SECONDS` (default 300 s) ahead of its own clock. Timestamps in the past are always accepted, so the device script can send buffered messages later with their original time.
- The unit is part of the field name (`_c`, `_pct`, `_hpa`, `_ppb`, `_ppm`, `_s`). See the unit table below.
- JSON uses `snake_case`. A sensor that fails sends `null`, not `0`. InfluxDB cannot store `null`, so the back end leaves a `null` field out of the InfluxDB point; the other fields are written as usual.
- The daily cap resets at midnight Europe/Madrid. Timestamps are still stored in UTC.

## Units

| Suffix / field | Unit |
|---|---|
| `_c` | degrees Celsius |
| `_pct` | percent, 0–100 |
| `_hpa` | hectopascal |
| `_ppb` | parts per billion |
| `_ppm` | parts per million |
| `_s` | seconds |
| `tvoc_ppb` | total volatile organic compounds (TVOC) from the SGP30, ppb |
| `eco2_ppm` | estimated CO2 (eCO2) from the SGP30, ppm. Calculated by the sensor from its gas readings, not a real CO2 measurement |
| `light_pct` | percent of sensor range, 0 = dark, 100 = raw ADC value 2870 or more, e.g. bright daylight (calibration in `device/sensors.py`, see [wiring.md](wiring.md) notes) |
| `soil_moisture_pct` | percent, 0 = probe in air (dry), 100 = probe in water (wet) (calibration in `device/sensors.py`, issue #20) |
| `motion_count_10min` | number of passers-by counted by the ultrasonic sensor in the last 10 minutes |

The SGP30 (I2C, issue #30) is an indoor air-quality sensor, so outdoor values are indicative.

## REST messages from the device script

### Button press: `POST /presses`

Sent on every press (issue #26).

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

Response:

```json
{ "result": "accepted", "count": 7, "presses_per_plant": 10 }
```

- The device does not decide if the press counts. The back end applies cooldown and daily cap (current values from `settings`, see below).
- `presses_per_plant` is the target of the current round. A changed setting applies from the next round (see `settings`).
- At night (light below `NIGHT_LIGHT_PCT`, #57) the device sends no presses at all.
- `result` is one of `accepted`, `cooldown`, `daily_cap`.
- `press_id` is a UUID the device creates for every press. When the device sends a press again because its first try timed out (#81), it must keep the same `press_id`. A press with the same `press_id` as the last accepted press is treated as that resend: it gets the same answer as the first time, taken from the stored press (`progress_count` and `presses_per_plant`, so e.g. 10 of 10 if that press earned the plant, also when the setting changed since). Nothing is stored, the count does not change, and no unlock is sent; only the LED level is sent again (the current level, so 0 if that press earned the plant). A press without `press_id` (optional, e.g. old device code or curl) is never treated as a resend and goes through the normal rules. A resent rejected press is still stored twice, which only affects statistics. If saving the first try failed with 503 but InfluxDB had written the point anyway, and that press earned a plant, the unlock is not sent: use the manual unlock (#60).
- `tvoc_ppb` and `eco2_ppm` are the latest SGP30 values (see below).

### Timed sensor reading: `POST /readings`

Sent by the device script on a timer. The read interval per sensor comes from `.env` (set after Sprint 1 tests). A message contains only the sensors read at that moment; the others are left out.

```json
{
  "station_id": "deusto-ria-01",
  "timestamp": "2026-11-20T11:45:00Z",
  "temperature_c": 17.6,
  "humidity_pct": 61.5,
  "light_pct": 69.8,
  "pressure_hpa": 1016.7,
  "soil_moisture_pct": 38.4,
  "tvoc_ppb": 115,
  "eco2_ppm": 445,
  "motion_count": 9,
  "interval_s": 600
}
```

The back end writes the sensor values to `environment` and `motion_count` / `interval_s` to `footfall`.

SGP30 (issue #30): the device script reads it every 1 s, because the sensor needs this for its built-in baseline correction. The first ~15 s after start return fixed values (400 ppm / 0 ppb) and are discarded. The script sends the latest value at the interval set in `READ_INTERVAL_SGP30_SECONDS`.

## MQTT

The broker (Mosquitto) runs in Docker on the Pi. Its port is bound to `127.0.0.1`. MQTT is used only for station status, Pi health and commands. Presses and readings use REST.

Client IDs: `pollinator-backend` (back end), `pollinator-device` (device script), `pollinator-pi-health` (Pi status script). Each must be different: the broker drops an existing connection when a second client connects with the same ID.

### Topics

Pattern: `pollinator/<station_id>/<type>`.

| Topic | From → to | Content | QoS | Retained |
|---|---|---|---|---|
| `pollinator/<station_id>/status` | device script → back end | Station status; also the MQTT last will | 0 | yes |
| `pollinator/<station_id>/pi_health` | Pi status script → back end | CPU temperature, load, disk | 0 | no |
| `pollinator/<station_id>/cmd/led` | back end → device script | Set LED bar level | 1 | never |
| `pollinator/<station_id>/cmd/unlock` | back end → device script | Unlock the cupboard | 1 | never |

### Messages

Station status (on start, on every change):

```json
{ "station_id": "deusto-ria-01", "timestamp": "2026-11-20T11:58:13Z", "online": true, "locker": "open" }
```

`locker` is `locked` or `open`.

Last will (sent by the broker if the device script disconnects without saying goodbye, e.g. crash or power loss): same topic, retained:

```json
{ "station_id": "deusto-ria-01", "online": false }
```

The last will is set once, when the device script connects, so it cannot carry a current timestamp or locker state. That is why `timestamp` and `locker` are **optional** in status messages (only there: all other messages must have a `timestamp`). `station_id` and `online` are always required. When they are missing, the back end:

- uses the time it **received** the message (UTC, whole seconds) as `status_time`,
- keeps the **last known** `locker` value (or `null` if it has not received one since it started),
- logs this at INFO level.

Note: because the will is retained, a back end that restarts after the device went offline gets the will again from the broker, and `status_time` is then the back end's start time, not the time the device went offline.

Pi health (every 5 min, from cron):

```json
{ "station_id": "deusto-ria-01", "timestamp": "2026-11-20T12:00:00Z", "cpu_temp_c": 52.3, "cpu_load_1m": 0.41, "disk_used_pct": 23.7 }
```

LED command:

```json
{ "command_id": "c-3f2b9c1e8d0a4b7c9e6f5a4d3c2b1a09", "timestamp": "2026-11-20T11:42:06Z", "level": 7, "max": 10 }
```

Unlock command:

```json
{ "command_id": "c-8a7b6c5d4e3f42a1b0c9d8e7f6a5b4c3", "timestamp": "2026-11-20T11:58:12Z", "trigger": "target" }
```

- `trigger` is `target` (count reached) or `manual` (`POST /locker/unlock` on the web page, #60).
- `command_id` is `"c-"` + a random UUID4 in hex (32 characters). The device ignores a `command_id` it has already handled, because QoS 1 can deliver a command twice. A random ID instead of a counter, so the IDs stay unique after a back end restart.
- Commands are not retained, so the back end sends `cmd/led` with the current level again when the device script comes (back) online (#112). The device publishes `"online": true` when it starts, after every MQTT reconnect, and after every latch change. The back end resends on `"online": true` if it has no status yet (back end just started or reconnected to the broker: the retained status counts as the first one), if the last status was `"online": false`, or if `locker` is unchanged. An identical `"online": true` again also resends: after a short network drop the broker may not have sent the last will (keepalive 30 s), and `cmd/led` sent during the drop were lost. If the station was online and only `locker` changed (latch opened or locked again), nothing is sent. `"online": false` never sends anything.
- While the broker is down, commands are skipped (not queued): the back end logs it and the press is still stored and answered normally. A late unlock could open the cupboard when nobody is there.
- `level` is absolute, so a repeated LED command does no harm. An unlock command while the locker is already open does nothing.
- After an unlock, the device script locks the latch again after 60 s and publishes status `locker: locked`.
- When the device script starts, it always moves the latch to locked first and publishes `locker: locked`, so the locker cannot stay open after a crash or power loss.

## InfluxDB measurements

InfluxDB 2, in Docker on the Pi. It is the only database.

- One bucket: `pollinator`. Retention: never (keep all data for now).
- Tags are short text values used for filtering. Fields are the values. Each point has the timestamp from the message (or the time of the action for `settings`, `operator_actions`, `rewards`).
- Only the FastAPI back end reads and writes these measurements. The web page gets the data as JSON from the back end (endpoints in [architecture.md](architecture.md#rest-endpoints)).

### `presses`

| Measurement | Tags | Fields (type, unit) | Written when |
|---|---|---|---|
| `presses` | `station_id`, `result` (`accepted` / `cooldown` / `daily_cap`) | `count` (int, always 1)<br/>`progress_count` (int, accepted presses in current cycle after this press)<br/>`presses_per_plant` (int, target of the round this press belongs to; missing in points stored before #27)<br/>`press_id` (string, UUID from the device; a field, not a tag, because it is unique per press; missing if the device sent none)<br/>`temperature_c` (float, °C)<br/>`humidity_pct` (float, %)<br/>`light_pct` (float, %)<br/>`pressure_hpa` (float, hPa)<br/>`soil_moisture_pct` (float, %)<br/>`tvoc_ppb` (int, ppb)<br/>`eco2_ppm` (int, ppm)<br/>`motion_count_10min` (int, count)<br/>`weather_temp_c` (float, °C, outdoor, Open-Meteo)<br/>`weather_precipitation_mm` (float, mm in the preceding 15 min)<br/>`weather_wind_kmh` (float, km/h at 10 m)<br/>`weather_code` (int, WMO weather code) | Every press, accepted or rejected |

- On start (first request), the back end restores the current progress from the newest `presses` point: `progress_count` and its `presses_per_plant`. The press that earns a plant is stored with `progress_count` = `presses_per_plant` (e.g. 10 of 10), so `progress_count >= presses_per_plant` (or 0) means a new round at 0 with the current setting. Otherwise the round goes on with its own `presses_per_plant`, even if the setting was changed since. A point without `presses_per_plant` (stored before #27) is compared with the current setting.
- The daily cap counts `accepted` presses since midnight Europe/Madrid (the query converts that local midnight to UTC).
- A sensor value that was `null` in the JSON is missing from the point (see general rules).
- The four `weather_*` fields (#36) are optional: the back end adds its cached outdoor weather (see `weather` below) only if it was fetched less than 1 hour ago and observed within 1 hour of the press. Otherwise they are missing (no internet, `WEATHER_ENABLED=false`, a press sent late from the offline buffer, points stored before #36). The back end never calls Open-Meteo during a press.
- The tag `result` has the same name as the `result` column InfluxDB adds to every query answer. So the back end's queries end with `|> keep(columns: ["_time", "_value"])` and the tag never reaches the answer (otherwise: a "duplicated names" warning on every query, and `record.values["result"]` is ambiguous). To read the tag in Python, rename it in Flux first (e.g. `|> rename(columns: {result: "press_result"})`) and keep the new name, or use `record.row`.

### `environment`

| Measurement | Tags | Fields (type, unit) | Written when |
|---|---|---|---|
| `environment` | `station_id` | `temperature_c` (float, °C)<br/>`humidity_pct` (float, %)<br/>`light_pct` (float, %)<br/>`pressure_hpa` (float, hPa)<br/>`soil_moisture_pct` (float, %)<br/>`tvoc_ppb` (int, ppb)<br/>`eco2_ppm` (int, ppm) | Every `POST /readings`; interval per sensor from `.env` (set after Sprint 1 tests) |

### `footfall`

| Measurement | Tags | Fields (type, unit) | Written when |
|---|---|---|---|
| `footfall` | `station_id` | `motion_count` (int, count)<br/>`interval_s` (int, seconds) | Every `POST /readings` that includes a passer-by count; interval from `.env` (set after Sprint 1 tests) |

### `rewards`

| Measurement | Tags | Fields (type, unit) | Written when |
|---|---|---|---|
| `rewards` | `station_id`, `trigger` (`target` / `manual`) | `presses_in_cycle` (int, count)<br/>`presses_per_plant` (int, count) | Each time the back end sends an unlock command |

- `trigger=target`: the count reached the target (`POST /presses`). `presses_in_cycle` = `presses_per_plant` = the round that just ended.
- `trigger=manual`: an operator pressed the unlock button (`POST /locker/unlock`). `presses_in_cycle` = the count at the moment of the unlock (can be 0 or less than the target; the round goes on), `presses_per_plant` = the current round's target.
- Plants earned by visitors = points with `trigger=target` only. A manual unlock opens the cupboard, but it is not a plant earned by presses.

### `pi_status`

| Measurement | Tags | Fields (type, unit) | Written when |
|---|---|---|---|
| `pi_status` | `station_id` | `cpu_temp_c` (float, °C)<br/>`cpu_load_1m` (float, load average)<br/>`disk_used_pct` (float, %) | Every Pi health message (every 5 min, from cron) |

### `weather`

| Measurement | Tags | Fields (type, unit) | Written when |
|---|---|---|---|
| `weather` | `station_id` | `temp_c` (float, °C, at 2 m)<br/>`humidity_pct` (float, %, relative, at 2 m)<br/>`precipitation_mm` (float, mm, rain + showers + snow in the preceding 15 min)<br/>`wind_kmh` (float, km/h, at 10 m)<br/>`cloud_cover_pct` (float, %)<br/>`weather_code` (int, WMO code, e.g. 0 = clear sky, 3 = overcast, 61 = slight rain)<br/>`is_day` (bool) | Every `WEATHER_REFRESH_SECONDS` (default 900 = 15 min) when the fetch from Open-Meteo worked (#36) |

- Outdoor weather at `WEATHER_LAT` / `WEATHER_LON` (default: the station position from `frontend/data/stations.geojson`, 43.2710, -2.9455) from Open-Meteo (`/v1/forecast`, `current=...`): no API key, free for non-commercial use. Attribution "Weather data by Open-Meteo.com" (CC BY 4.0), returned by `GET /weather` for the page.
- Time = when Open-Meteo observed the values (`current.time`, converted to UTC), not when the back end fetched them. Open-Meteo updates every 15 min, so fetching the same value twice writes the same point again (same series and time), not a second one.
- Fetch failed (no internet, Open-Meteo down, unexpected answer) → no point; the back end keeps the last value in memory and tries again next time. `WEATHER_ENABLED=false` → no points at all.
- Purpose: compare pollinator sightings (presses) with outdoor temperature, rain and wind (user story #10).

### `settings`

| Measurement | Tags | Fields (type, unit) | Written when |
|---|---|---|---|
| `settings` | `station_id`, `source` (`env` / `web`) | `cooldown_s` (int, seconds)<br/>`daily_cap` (int, presses per day)<br/>`presses_per_plant` (int, count) | On first start (start values from `.env`, `source=env`) and on every real change on the web page (`source=web`; a `PUT` with the same values as now writes nothing) |

- Each point holds all three values. The newest point is the current setting.
- InfluxDB wins over `.env`: the `.env` start values are written only when the station has no `settings` point yet (first use after the very first start, or an emptied bucket). Changing them in `.env` later has no effect.
- The back end keeps the current settings in memory and reads them once, on the first request (not at start-up, so it also starts while InfluxDB is down).
- A new point is always at least 1 s after the previous one, so the newest point is never a tie between the `env` and `web` series.
- `cooldown_s` and `daily_cap` apply to the next press. `presses_per_plant` applies from the next round: right away when the count is 0, otherwise after the next plant. `GET /settings` shows both the setting (`presses_per_plant`) and the target of the current round (`presses_per_plant_active`).
- Each change is also logged in `operator_actions` (same time as the `settings` point). A `PUT /settings` that changes nothing writes no point at all.

### `operator_actions`

| Measurement | Tags | Fields (type, unit) | Written when |
|---|---|---|---|
| `operator_actions` | `station_id`, `action` (see below) | `detail` (string, see below) | Every real settings change and every manual unlock on the web page |

| `action` | Written by | `detail` |
|---|---|---|
| `settings_change` | `PUT /settings`, only when at least one value changed (same time as its `settings` point) | The changed values, e.g. `cooldown_s=60 (was 300), presses_per_plant=5 (was 10)` |
| `locker_unlock` | `POST /locker/unlock`, after the unlock command was sent | `manual unlock` |

- Records what and when only. There is one shared login, so there is no "who".
- Logins and failed logins are NOT written here (only to `backend.log`, without username or password): a stream of wrong passwords would otherwise fill the database.
- `GET /operator-actions?limit=20` (login required) returns the newest ones first.
- Time in whole seconds: two `locker_unlock` in the same second become one point (same series and time). Nothing is lost by that.
- Possible next step: separate accounts per person, then a `user` tag could be added.

Station status (online, locker state) is not stored in InfluxDB. The broker keeps the latest status (retained) and the back end keeps it in memory for `GET /status`.

Example in InfluxDB line protocol (one accepted press):

```
presses,station_id=deusto-ria-01,result=accepted count=1i,progress_count=7i,presses_per_plant=10i,temperature_c=17.4,humidity_pct=62.0,light_pct=71.3,pressure_hpa=1016.8,soil_moisture_pct=38.5,tvoc_ppb=120i,eco2_ppm=450i,motion_count_10min=14i 1795174925000000000
```

Official outdoor air quality (issue #47) is kept in memory only (cache in `app/air_quality.py`, served by `GET /air-quality`), not stored in InfluxDB.

## Retention and privacy

- No personal data about visitors. No camera, no microphone, no names, no IP addresses, no phone IDs.
- The ultrasonic sensor only gives counts. It cannot tell who walked past.
- A press stores only the time and the sensor values.
- No names or usernames are stored. The action log records what and when, not who.
- Retention: the bucket keeps all data ("never" expires) for now.
- The login password hash, the InfluxDB token and other secrets stay in `.env` on the Pi, never in the repo.
