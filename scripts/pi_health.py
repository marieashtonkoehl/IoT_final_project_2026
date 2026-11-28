"""Pi status script (#38): CPU temperature, load and disk usage -> MQTT.

Runs from cron every 5 minutes (one message per run, then it exits):
    */5 * * * * /home/haem/IoT_final_project_2026/.venv/bin/python /home/haem/IoT_final_project_2026/scripts/pi_health.py >> /home/haem/IoT_final_project_2026/logs/pi_health.log 2>&1

Publishes to pollinator/<station_id>/pi_health (QoS 0, not retained):
    {"station_id": "deusto-ria-01", "timestamp": "2026-11-20T12:00:00Z",
     "cpu_temp_c": 52.3, "cpu_load_1m": 0.41, "disk_used_pct": 23.7}

The back end (app/mqtt.py, #34) receives it and stores it in InfluxDB
(measurement pi_status). Format and client ID: docs/data-model.md.

Try it by hand (from the repo folder, venv on):
    python scripts/pi_health.py            # measure and send
    python scripts/pi_health.py --print    # only measure and print, send nothing
"""

import json
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

# scripts/pi_health.py -> parents[1] = repo root
REPO_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(REPO_ROOT / ".env", override=False)

STATION_ID = os.getenv("STATION_ID", "").strip() or "deusto-ria-01"
BROKER_HOST = os.getenv("BROKER_HOST", "").strip() or "localhost"
BROKER_PORT = int(os.getenv("BROKER_PORT", "").strip() or 1883)

TOPIC = f"pollinator/{STATION_ID}/pi_health"
CLIENT_ID = "pollinator-pi-health"          # docs/data-model.md (MQTT section)
CPU_TEMP_FILE = Path("/sys/class/thermal/thermal_zone0/temp")


def cpu_temp_c():
    """CPU temperature in °C (the file holds millidegrees, e.g. 52312)."""
    return int(CPU_TEMP_FILE.read_text().strip()) / 1000


def cpu_load_1m():
    """Average number of running processes over the last minute (like `uptime`)."""
    return os.getloadavg()[0]


def disk_used_pct():
    """How full the SD card is (root file system), in %."""
    usage = shutil.disk_usage("/")
    return usage.used / usage.total * 100


def measure():
    return {
        "station_id": STATION_ID,
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cpu_temp_c": round(cpu_temp_c(), 1),
        "cpu_load_1m": round(cpu_load_1m(), 2),
        "disk_used_pct": round(disk_used_pct(), 1),
    }


def main():
    try:
        message = measure()
    except (OSError, ValueError) as err:
        print(f"{datetime.now():%Y-%m-%d %H:%M:%S} ERROR could not measure: {err}")
        return 1

    payload = json.dumps(message)
    if "--print" in sys.argv:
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
        print(f"{datetime.now():%Y-%m-%d %H:%M:%S} ERROR not sent to "
              f"{BROKER_HOST}:{BROKER_PORT}: {err}")
        return 1
    finally:
        client.disconnect()
        client.loop_stop()

    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} sent {payload}")
    return 0


if __name__ == "__main__":
    sys.exit(main())