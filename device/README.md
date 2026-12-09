# device/

The device script. Runs on the Raspberry Pi 5 all the time, as a systemd service.

- Reads all sensors. Timed readings happen inside the script; the read interval per sensor comes from `.env` (set after Sprint 1 tests).
- SGP30 (VOC + eCO2, issue #30): read every 1 s, because the sensor needs this for its built-in baseline correction. The first ~15 s after start return fixed values (400 ppm / 0 ppb) and are discarded. The script sends the latest value at the interval set in `READ_INTERVAL_SGP30_SECONDS`.
  - Baseline (#86, `sgp30_baseline.py`): the SGP30 compares the air with what it has learned as "normal air" (its baseline), which takes up to 12 h after every start. The script saves the learned baseline in `data/sgp30_baseline.json` and restores it after the next start (only if it is not older than 7 days). Without a restored baseline the first save is after 12 h of running (Sensirion: earlier it would save a half-learned value), then every hour. `SGP30_FIRST_SAVE_MINUTES` in `.env` makes the first save earlier (e.g. `60` when the station can't run 12 h in one go); the sensor keeps correcting that baseline and it is saved again every hour. Log: `SGP30 baseline restored ...` / `... learning from zero ...` / `SGP30 baseline saved ...`
  - Humidity compensation (#86): every 60 s the script sends the absolute humidity (g/m³, from the BME280 temperature and humidity) to the SGP30, which corrects its TVOC / eCO2 values with it. Log once: `SGP30 humidity compensation on (... g/m3)`
- Sends each button press and the timed readings to the back end over REST (`POST /presses`, `POST /readings`).
- Publishes station status over MQTT (local Mosquitto broker).
- Receives commands from the back end over MQTT: set the LED bar level, unlock the latch. The servo locks the latch again after 60 s (`LATCH_RELOCK_SECONDS`).
- Drives the LED bar and the servo latch. No buzzer.
- GPIO access via the Grove library / gpiozero (RPi.GPIO does not work on the Pi 5)

Messages and topics → [docs/data-model.md](../docs/data-model.md). Pins and addresses → [docs/wiring.md](../docs/wiring.md).

## Files

| File | What it does |
|---|---|
| `station.py` | The device script (#26): main loop, button, timed readings, REST sender, MQTT status and commands, night mode. Details in [Device script](#device-script-26) |
| `sensors.py` | Sensor and actuator drivers: light, soil moisture (HAT ADC), BME280 / BMP280, SGP30, LED bar, ultrasonic passer-by counter, servo latch. Pins and calibration values at the top |
| `locker.py` | Locker latch (#41): open on an unlock command, lock again after `LATCH_RELOCK_SECONDS` |
| `offline_buffer.py` | Offline buffer (#83): CSV file where presses and readings wait while the back end can't be reached |
| `sgp30_baseline.py` | SGP30 baseline (#86): save it to `data/sgp30_baseline.json` and restore it after a restart |
| `requirements.txt` | Python packages for the device script and `scripts/pi_health.py` (`requests`, `paho-mqtt`, `python-dotenv`, `smbus2`). The `grove` library and `gpiozero` (servo) come from the system Python, so the venv needs `--system-site-packages` (see below) |
| `tests/` | Hardware test scripts, one per sensor / actuator (Sprint 1). Run on the Pi, see [Hardware test scripts](#hardware-test-scripts) |
| `unit_tests/` | pytest tests for the logic, no hardware needed. See [Unit tests](#unit-tests) |

## Settings (`.env`)

All optional: empty = the default. Every one is explained in [.env.example](../.env.example).

| Setting | Default | Used for |
|---|---|---|
| `STATION_ID` | `deusto-ria-01` | Sent with every message, part of the MQTT topics |
| `API_URL` | `http://localhost:8000` | Where presses and readings are sent |
| `BROKER_HOST`, `BROKER_PORT` | `localhost`, `1883` | MQTT broker |
| `READ_INTERVAL_TEMP_HUMIDITY_SECONDS`, `_LIGHT_`, `_PRESSURE_`, `_SOIL_MOISTURE_`, `_SGP30_`, `_PASSERBY_COUNT_` | 300, 60, 600, 900, 60, 600 | Seconds between timed readings, per sensor |
| `ULTRASONIC_DETECT_CM` | 100 | Passer-by closer than this is counted |
| `NIGHT_LIGHT_PCT` | 10 | Night mode below this light value, `0` = off |
| `LATCH_RELOCK_SECONDS` | 60 | Locker locks again after this time |
| `SGP30_FIRST_SAVE_MINUTES` | 720 | First SGP30 baseline save when learning from zero |
| `OFFLINE_BUFFER_FILE` | `data/offline_buffer.csv` | Offline buffer file |
| `LOG_DIR` | `logs` | Folder for `device.log` |

## Hardware test scripts

In `tests/`. Run on the Pi from the repo folder, venv on, e.g. `python device/tests/test_servo.py`. Stop `pollinator-device` first: two programs can't share the sensors.

| File | Tests |
|---|---|
| `test_button_ledbar.py` | LED button + LED bar (#16): each press lights one more segment |
| `test_servo.py` | Servo latch (#22): Enter toggles LOCKED / OPEN |
| `light-sensor.py` | Light sensor: raw value, voltage, %, level |
| `soil_moisture_sensor.py` | Soil moisture sensor: raw value, voltage, %, level (calibration values in the file) |
| `barometer-sensor.py` | BME280: temperature, pressure, humidity |
| `test_sgp30.py` | SGP30 (#30): TVOC and eCO2 every 1 s |
| `test_pir.py` | PIR motion sensor (#17). The PIR is no longer used (replaced in #75) |
| `test_ultrasonic_vs_pir.py` | Ultrasonic sensor vs PIR side by side (#75) |
| `test_combined.py` | All sensors and actuators together (#59), see below |
| `.gitkeep` | Empty placeholder file |

## Combined sensor test (#59)

`tests/test_combined.py` reads all sensors and drives all actuators in one loop, to check they work together (pins, I2C bus, ADC). Pins as in [docs/wiring.md](../docs/wiring.md).

Run it on the Pi, from the repo folder, with the venv on:

```bash
cd ~/IoT_final_project_2026
source .venv/bin/activate
pip install smbus2 gpiozero      # only if not installed yet
i2cdetect -y 1                   # should list 08 (HAT) and 76 or 77 (BME280)
python device/tests/test_combined.py
```

Expected output (one status line every ~2 s, events in between):

```text
Opening sensors and actuators...
  OK    button (D5)
  ...
  OK    servo (GPIO12)
        BME280 is a BME280 at 0x76
Running. Press the button, wave at the PIR. Ctrl+C to stop.

10:15:02 | light 45% bright | soil 12% dry | 21.3 C | 49 %RH | 1013.2 hPa | motion 0 | button up | bar 0/10
10:15:03  motion detected (#1)
10:15:04  pressed -> level 1/10
...
10:15:40  pressed -> level 10/10
Bar full!
10:15:40  servo -> OPEN (90°)
10:15:44  servo -> LOCKED (0°)
10:15:44  bar reset
```

- A missing I2C sensor shows `FAIL` at the start and `--` in the status lines; the rest keeps running.
- An unplugged analogue sensor (light, soil) gives no error, just a value near 0.
- Ctrl+C: LED bar and button LED off, servo back to LOCKED.

## Device script (#26)

`station.py` is the real device script (sensor drivers in `sensors.py`). It runs all the time and:

- sends every button press to `POST /presses` with all current sensor values (timestamp = moment of the press) and a `press_id` (UUID, kept when the press is sent again after a timeout, so the back end doesn't count it twice, #98)
- sends timed readings to `POST /readings`; interval per sensor from `READ_INTERVAL_*_SECONDS` in `.env` (defaults are used while empty)
- publishes the station status on MQTT `pollinator/<station_id>/status` (retained), last will = `online: false`
- shows the progress toward the next plant on the LED bar (D18): listens on MQTT `pollinator/<station_id>/cmd/led`. The full bar blinks for 3 s when a plant is earned, and the whole bar blinks twice when a press is rejected (cooldown / daily cap)
- counts passers-by with the ultrasonic distance sensor (D22, #88): someone closer than `ULTRASONIC_DETECT_CM` (default 100 cm) is counted. The count goes with every press (`motion_count_10min`, last 10 min) and with the timed reading (`motion_count`, interval `READ_INTERVAL_PASSERBY_COUNT_SECONDS`). At start it logs the free distance in front of the sensor: the threshold must be clearly smaller. If the sensor saw echoes at start and then gets no echo for ~3 s (unplugged / broken), it logs a warning and sends the counts as `null` instead of `0` until echoes come back
- night mode (#57): when the light stays below `NIGHT_LIGHT_PCT` (default 10 %, checked every 10 s, 3 checks in a row), the LED bar and the button LED stay off and presses are ignored (not sent to the back end, agreed in the team). Timed readings go on. Back to day above `NIGHT_LIGHT_PCT` + 5 %. `NIGHT_LIGHT_PCT=0` turns it off
- offline buffer (#83): every press and reading is first saved in `data/offline_buffer.csv` (`OFFLINE_BUFFER_FILE` in `.env`) and only removed after the back end answered (200, or a rejection like 422 / cooldown). On a timeout, connection error or 503 it stays in the file and is sent again every 5 s, oldest first, with its original timestamp, also after a restart of the script or the Pi. Meanwhile the LED bar shows an error pattern (every second LED, alternating); the normal level comes back once the buffer is empty. At most 1000 messages are kept (about 8 h of readings), then the oldest reading is dropped (a press only if no reading is left)
- locker latch (#41, `locker.py`): on MQTT `pollinator/<station_id>/cmd/unlock` the servo (GPIO12) opens the latch, and after `LATCH_RELOCK_SECONDS` (default 60 s) it locks it again. Every change goes into the station status (`locker: open` / `locked`). A repeated `command_id` is ignored (QoS 1 can deliver a command twice), and an unlock while the locker is already open does nothing. At start the latch is always moved to "locked" first, and when the script stops an open latch is locked again. Servo angles: `LATCH_LOCKED_ANGLE` / `LATCH_OPEN_ANGLE` in `sensors.py` (from `tests/test_servo.py`)
- apart from the night mode, it does not decide anything itself: cooldown, daily cap and plants are decided by the back end


### Run it by hand

On the Pi, from the repo folder, venv on, back end running:

```bash
pip install -r device/requirements.txt
python device/station.py
```

The device also imports the system-installed `grove` library; create the venv with `python3 -m venv --system-site-packages .venv` so it can access it.

Watch the status: `mosquitto_sub -h localhost -t 'pollinator/#' -v`

For tests, set short intervals in `.env` (e.g. `10`) and `PRESS_COOLDOWN_SECONDS=10`.
Don't run `device/tests/test_sgp30.py` while `station.py` is running: both talk to the SGP30 and restart its measurement.

Expected log:

```text
INFO      OK    BME280 (0x76/0x77)
INFO      OK    SGP30 (0x58), warm-up 15 s
INFO    Ultrasonic: free distance about 240 cm, counting passers-by closer than 100 cm.
INFO    Running. Ctrl+C to stop.
INFO    MQTT connected to localhost:1883
INFO    Reading sent: temperature_c, humidity_pct, pressure_hpa, light_pct, soil_moisture_pct
INFO    Button pressed at 2026-11-24T14:09:13Z
INFO    Press 2026-11-24T14:09:13Z -> accepted, count 1/10
INFO    Passer-by counted at 62 cm
```

### Run it as a service (starts after reboot)

The unit file is [deploy/pollinator-device.service](../deploy/pollinator-device.service). It assumes user `haem` and the repo in `/home/haem/IoT_final_project_2026`.

```bash
sudo systemctl enable systemd-time-wait-sync    # once: lets the service wait for the synced clock
sudo cp deploy/pollinator-device.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now pollinator-device
journalctl -u pollinator-device -f              # live log
tail -f logs/device.log                         # same log, from the file
sudo systemctl disable --now pollinator-device  # turn off again
```

The script also writes its log to `logs/device.log` in the repo root (`LOG_DIR` in `.env`), rotated at 1 MB with 5 old files kept. Also when started by hand.

Full steps for both services (back end + device), log files and a reboot test → [deploy/README.md](../deploy/README.md#start-everything-after-reboot-issue-37).

## Unit tests

pytest tests for the logic that needs no hardware, so they also run on a laptop. `conftest.py` makes `device/` importable and puts a stand-in for `smbus2` where it can't be installed (Windows).

| File | Tests |
|---|---|
| `test_segments.py` | `sensors.segments_for()`: how many LEDs of the bar light up (#93) |
| `test_locker.py` | `locker.py` (#41) |
| `test_offline_buffer.py` | `offline_buffer.py` (#83) |
| `test_sgp30_baseline.py` | `sgp30_baseline.py`, humidity compensation (#86) |

From the repo root, venv on (pytest comes with `backend/requirements.txt`):

```bash
python -m pytest device/unit_tests
```
