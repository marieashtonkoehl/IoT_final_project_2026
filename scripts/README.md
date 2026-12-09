# scripts/

Helper scripts around the station. Run them from the repo root with the venv on (`source .venv/bin/activate`). Both read the repo-root `.env`.

| File | What it does |
|---|---|
| `pi_health.py` | Pi status script (#38): measures CPU temperature, load (1 min) and disk usage, sends one message to MQTT `pollinator/<station_id>/pi_health` and exits. Runs from cron every 5 min. The back end stores it in InfluxDB (`pi_status`) |
| `hash_password.py` | Makes the password hash for the web page login (#60). Asks for the password twice (at least 12 characters) and prints the `OPERATOR_PASSWORD_HASH='...'` line to paste into `.env`. Never changes `.env` itself |
| `.gitkeep` | Empty placeholder file |

## Usage

```bash
python scripts/pi_health.py --print   # only measure and print, send nothing
python scripts/pi_health.py           # measure and send
python scripts/hash_password.py       # make a login hash for .env
```

- `pi_health.py` needs `paho-mqtt` and `python-dotenv` (in `device/requirements.txt`). Settings: `STATION_ID`, `BROKER_HOST`, `BROKER_PORT`, `LOG_DIR`. Log: `logs/pi_health.log` (rotated at 1 MB). The crontab line and checks → [deploy/README.md](../deploy/README.md#pi-status-script-cron-38).
- `hash_password.py` uses the back end's own hash function (`backend/app/auth.py`), so it needs `backend/requirements.txt`. After pasting the line, set `OPERATOR_USERNAME` and restart the back end.
- Note: on the Pi the login is already set. A new hash changes the password for everyone and logs everyone out; only do it when the whole team agreed. On your own laptop it is fine for local tests.
