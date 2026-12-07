# frontend/

The web page for operators and partners (Ayuntamiento). Served by the FastAPI back end (same server as the API). One shared login.

Shows: charts and live gauges, station status, progress towards the next plant, today's conditions level, analytics report, a map of the station and Bilbao green spaces, settings, and a manual unlock button.

Files:

- `index.html`: station overview at `/` (progress, conditions levels, "Please water the plants" reminder when the soil is dry, #43; station and locker state in the footer).
- `dashboard.html`: dashboard at `/dashboard.html` (gauges, presses per day, condition charts; issue #33; station and locker state in the status row). `?demo` shows sample values without the back end.
- `echarts.min.js`: Apache ECharts 5.5.1.

Notes:

- Charts and gauges: **Apache ECharts**. The ECharts file (`echarts.min.js`) is kept in this folder, not loaded from a CDN, so the page works without internet.
- Data: only from the back end's REST endpoints (JSON): `/api/dashboard`, `/conditions`, `/status`. The page never talks to MQTT or the database.
- Refresh: gauges, levels and progress every 10 s (`REFRESH_SECONDS` in `index.html`, `GAUGE_REFRESH_MS` in `dashboard.html`, at the top of the page script). The charts load `/api/dashboard` on opening and when the range changes. They show the last 24 h by default (picker: 24 h / 7 d / 30 d), with times in local time (Europe/Madrid).
- Map library: still open, see [#46](https://github.com/marieashtonkoehl/IoT_final_project_2026/issues/46).

Endpoints → [docs/architecture.md](../docs/architecture.md#rest-endpoints).
