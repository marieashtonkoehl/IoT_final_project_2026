# frontend/

The web page for operators and partners (Ayuntamiento). Served by the FastAPI back end (same server as the API). One shared login.

Shows: charts and live gauges, station status, progress towards the next plant, today's conditions level, analytics report, a map of the station and Bilbao green spaces, settings, and a manual unlock button.

Files:

- `index.html`: the web page at `/`, with four tabs (#33, #35, #45, #46, #109, #114):
  - **Dashboard**: progress towards the next plant, conditions levels, outdoor air quality, outdoor weather, "Please water the plants" reminder when the soil is dry (#43), live gauges, presses per day, the Report section, sightings vs passers-by, presses per clock hour (average as bars, median as a line; today only in the 24 h view), sightings vs conditions, condition charts, station and locker state in the status row.
  - **Map**: the station and planned sites, and Bilbao green spaces.
  - **The station** (#109): page for presenting the station: concept render with live numbers (sightings today, plants, online), how it works in 4 steps, the exploded view with clickable numbered parts (what each part does, its port and its live value from `/conditions` and `/status`), and the data flow from the button to the dashboard. Pictures in `img/`.
  - **Operations** (login): open the locker, change cooldown / daily limit / presses per plant, device health with maintenance hints, latest operator actions.
  `?demo` shows sample values without the back end.
- `echarts.min.js`: Apache ECharts 5.6.0 (charts and gauges).
- `leaflet/`: Leaflet 1.9.4 (map library): `leaflet.js`, `leaflet.css` and the marker / layer icons in `leaflet/images/`.
- `img/station-render.jpg`, `img/station-exploded.jpg`: concept render and exploded view of the station, used on "The station" tab.
- `data/stations.geojson`: our active station and the planned sites (own data; planned sites are proposals).
- `data/bilbao-parks.geojson`: green spaces in Bilbao from OpenStreetMap (© OpenStreetMap contributors, ODbL).

Notes:

- Charts and gauges: **Apache ECharts**. The ECharts file (`echarts.min.js`) is kept in this folder, not loaded from a CDN, so the page works without internet.
- Data: only from the back end's REST endpoints (JSON): `/api/dashboard`, `/report`, `/conditions`, `/status`, `/air-quality`, `/weather`, `/session`, `/login`, `/logout`, `/settings`, `/pi-status`, `/locker/unlock`, `/operator-actions`. The page never talks to MQTT or the database.
- Refresh: gauges, levels and progress every 5 s (`GAUGE_REFRESH_MS` at the top of the page script). The charts load `/api/dashboard` on opening and when the range changes. They show the last 24 h by default (picker: 24 h / 7 d / 30 d), with times in local time (Europe/Madrid).
- #45 charts (sightings vs passers-by, presses per clock hour, sightings vs conditions) come from `/report` for the selected range; "24 h" asks `/report?range=24h`, which means **today** (local 00:00 until now, #114). "Plants planted" always counts the last 30 days. Per load: one `/report` request for the selected range plus one for 30 d (with 30 d the same answer is used, so only one).
- "When do people press?": the average per clock hour as bars and the median (a typical day) as a line with dots. The median is often 0: on most days nobody pressed at that hour, and the dots still show it. In the 24 h view there is only one day, so one series "Today".
- **Report** section (#114, after "Sightings per day"): from the same `/report` answer as the #45 charts (no extra request), for the range picked at the top: "Today (since 00:00)" or "Last 7 / 30 days" with the dates in the subtitle. Summary tiles (sightings, average and median per day, best day, plants earned by presses, manual unlocks, days counted), a weekly table (presses, change vs the week before in green / red, passers-by, plants; partial weeks are marked, the change only shows between two full weeks; hidden in the 24 h view, one day has no trend) and the environment averages. A value the back end sends as `null` shows as "–", never 0. No data in the range, or `/report` fails → "No data in this period yet"; the rest of the page keeps working.
- **Weather outside** card (#114, next to "Outdoor air quality"): temperature, precipitation, wind and a short text for the WMO weather code from `/weather` (the back end asks Open-Meteo every 15 min; the page reloads `/weather` every 10 min, `WEATHER_REFRESH_MS`). "Observed HH:MM" in local time (Europe/Madrid). Older than 1 h (`stale`) → values greyed out with "Weather not updated for over 1 h". Nothing fetched yet (e.g. `WEATHER_ENABLED=false`) or `/weather` fails → "Weather not available", no banner.
- Weather colours: the card is green / orange / red (same classes as "Good for pollinators?") for how good the weather is for pollinators to fly: poor with rain, drizzle, snow or a thunderstorm, below 10 °C or wind from 24 km/h; good from 15 °C with wind under 15 km/h and a clear or partly cloudy sky; fair in between; no colour at night, when the values are old or missing. The thresholds and their sources are the `WEATHER_*` constants at the top of the page script.
- In the 24 h view the Report shows only sightings today, plants earned by presses and manual unlocks (no per-day statistics, no weekly table: one day has no trend).
- Credit: the weather card always shows "Weather data by Open-Meteo.com" with a link to open-meteo.com, as Open-Meteo's licence (CC BY 4.0) asks.
- Map: **Leaflet**, kept in `leaflet/` (no CDN). The background map tiles come from OpenStreetMap and need internet; without internet the stations and green spaces still show, but without the background map.

## How to open it

- Start the back end (see [backend/README.md](../backend/README.md)); it serves this folder at `/`. Open `http://<pi-hostname>.local:8000/` (or `http://localhost:8000/` on the same machine).
- The Operations tab needs the shared login (`OPERATOR_USERNAME` / `OPERATOR_PASSWORD_HASH` in the back end's `.env`).
- `http://localhost:8000/?demo` shows sample values without InfluxDB or the device.
- No build step and no settings of its own: refresh times and weather thresholds are constants at the top of the page script (`GAUGE_REFRESH_MS`, `WEATHER_REFRESH_MS`, `WEATHER_*`). The dry-soil limit is `SOIL_DRY_PCT` in the back end's `.env`.

Endpoints → [docs/architecture.md](../docs/architecture.md#rest-endpoints).
