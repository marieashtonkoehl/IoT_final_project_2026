# frontend/

The web page for operators and partners (Ayuntamiento). Served by the FastAPI back end (same server as the API). One shared login.

Shows: charts and live gauges, station status, progress towards the next plant, today's conditions level, analytics report, a map of the station and Bilbao green spaces, settings, and a manual unlock button.

Files:

- `index.html`: the web page at `/`, with three tabs (#33, #35, #45, #46):
  - **Dashboard**: progress towards the next plant, conditions levels, "Please water the plants" reminder when the soil is dry (#43), live gauges, presses per day, sightings vs passers-by, presses per clock hour, sightings vs conditions, condition charts, station and locker state in the status row.
  - **Map**: the station and planned sites, and Bilbao green spaces.
  - **Operations** (login): open the locker, change cooldown / daily limit / presses per plant, device health with maintenance hints, latest operator actions.
  `?demo` shows sample values without the back end.
- `echarts.min.js`: Apache ECharts 5.5.1.
- `leaflet/`: Leaflet 1.9 (map library).
- `data/stations.geojson`: our active station and the planned sites (own data; planned sites are proposals).
- `data/bilbao-parks.geojson`: green spaces in Bilbao from OpenStreetMap (© OpenStreetMap contributors, ODbL).

Notes:

- Charts and gauges: **Apache ECharts**. The ECharts file (`echarts.min.js`) is kept in this folder, not loaded from a CDN, so the page works without internet.
- Data: only from the back end's REST endpoints (JSON): `/api/dashboard`, `/report`, `/conditions`, `/status`, `/air-quality`, `/session`, `/login`, `/logout`, `/settings`, `/pi-status`, `/locker/unlock`, `/operator-actions`. The page never talks to MQTT or the database.
- Refresh: gauges, levels and progress every 10 s (`GAUGE_REFRESH_MS` at the top of the page script). The charts load `/api/dashboard` on opening and when the range changes. They show the last 24 h by default (picker: 24 h / 7 d / 30 d), with times in local time (Europe/Madrid).
- #45 charts (sightings vs passers-by, presses per clock hour, sightings vs conditions) come from `/report`, which only has 7 d or 30 d: with "24 h" they show the last 7 days. "Plants planted" counts the last 30 days.
- Map: **Leaflet**, kept in `leaflet/` (no CDN). The background map tiles come from OpenStreetMap and need internet; without internet the stations and green spaces still show, but without the background map.

Endpoints → [docs/architecture.md](../docs/architecture.md#rest-endpoints).
