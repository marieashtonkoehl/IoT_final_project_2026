"""Pi status script (#38): CPU temperature, load and disk usage -> MQTT.

Runs from cron every 5 minutes (one message per run, then it exits):
    */5 * * * * cd /home/haem/IoT_final_project_2026 && .venv/bin/python scripts/pi_health.py > /dev/null 2>&1

Publishes to pollinator/<station_id>/pi_health (QoS 0, not retained):
    {"station_id": "deusto-ria-01", "timestamp": "2026-11-20T12:00:00Z",
     "cpu_temp_c": 52.3, "cpu_load_1m": 0.41, "disk_used_pct": 23.7}

The back end (app/mqtt.py, #34) receives it and stores it in InfluxDB
(measurement pi_status). Format and client ID: docs/data-model.md.

Log: console and <LOG_DIR>/pi_health.log (default logs/ in the repo root),
rotated at 1 MB with 5 old files kept, like the back end and device (#37).
cron throws the console output away, so the file is the log.

Try it by hand (from the repo folder, venv on):
    python scripts/pi_health.py            # measure and send
    python scripts/pi_health.py --print    # only measure and print, send nothing
"""

import json
import logging
import os
import shutil
import sys
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

from dotenv import load_dotenv

# scripts/pi_health.py -> parents[1] = repo root
REPO_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(REPO_ROOT / ".env", override=False)

STATION_ID = os.getenv("STATION_ID", "").strip() or "deusto-ria-01"
BROKER_HOST = os.getenv("BROKER_HOST", "").strip() or "localhost"
BROKER_PORT = int(os.getenv("BROKER_PORT", "").strip() or 1883)
# Same rule as the back end and device: empty = logs/, relative = from the repo root
LOG_DIR = REPO_ROOT / (os.getenv("LOG_DIR", "").strip() or "logs")

TOPIC = f"pollinator/{STATION_ID}/pi_health"
CLIENT_ID = "pollinator-pi-health"          # docs/data-model.md (MQTT section)
CPU_TEMP_FILE = Path("/sys/class/thermal/thermal_zone0/temp")

log = logging.getLogger("pi_health")


def setup_logging(to_file=True):
    """Log to the console and to <LOG_DIR>/pi_health.log (1 MB, 5 old files)."""
    formatter = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s",
                                  "%Y-%m-%d %H:%M:%S")
    console = logging.StreamHandler()
    console.setFormatter(formatter)
    log.addHandler(console)
    if to_file:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        file_log = RotatingFileHandler(LOG_DIR / "pi_health.log", maxBytes=1_000_000,
                                       backupCount=5, encoding="utf-8")
        file_log.setFormatter(formatter)
        log.addHandler(file_log)
    log.setLevel(logging.INFO)


def cpu_temp_c():
    """CPU temperature in °C (the file holds millidegrees, e.g. 52312)."""
    return int(CPU_TEMP_FILE.read_text().strip()) / 1000


def cpu_load_1m():
    """Average number of running processes over the last minute (like `uptime`)."""
    return os.getloadavg()[0]


def disk_used_pct():
    """How full the SD card is (root file system), in %, like `df -h /`.

    Not used / total: ext4 keeps ~5 % of the disk for root, and df counts
    used / (used + free), so we do the same to match what the Pi shows.
    """
    usage = shutil.disk_usage("/")
    return usage.used / (usage.used + usage.free) * 100


def measure():
    return {
        "station_id": STATION_ID,
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cpu_temp_c": round(cpu_temp_c(), 1),
        "cpu_load_1m": round(cpu_load_1m(), 2),
        "disk_used_pct": round(disk_used_pct(), 1),
    }


def main():
    # --print: only measure and show it, nothing sent, no log file
    only_print = "--print" in sys.argv
    setup_logging(to_file=not only_print)
    try:
        message = measure()
    except (OSError, ValueError) as err:
        log.error("could not measure: %s", err)
        return 1

    payload = json.dumps(message)
    if only_print:
        print(payload)
        return 0

    # Imported here, so --print also works without paho installed.
    import paho.mqtt.client as mqtt

    # One short connection: connect, send, disconnect. (Not paho's
    # publish.single(): it logs a misleading "Client is not connected" error
    # after every successful send.)
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=CLIENT_ID)
    try:
        client.connect(BROKER_HOST, BROKER_PORT, keepalive=10)
        client.loop_start()
        info = client.publish(TOPIC, payload, qos=0, retain=False)
        info.wait_for_publish(timeout=5)
        if not info.is_published():
            raise TimeoutError("broker did not take the message within 5 s")
    except Exception as err:   # broker down, wrong host / port...
        log.error("not sent to %s:%s: %s", BROKER_HOST, BROKER_PORT, err)
        return 1
    finally:
        client.disconnect()
        client.loop_stop()

    log.info("sent %s", payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())