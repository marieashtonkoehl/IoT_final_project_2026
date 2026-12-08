"""Pollinator Station device script (#26).

Runs on the Raspberry Pi all the time (systemd service, see
deploy/pollinator-device.service). It:

- sends every button press to the back end: POST /presses with all current
  sensor values. The timestamp is taken at the moment of the press, and every
  press gets its own press_id (UUID), kept when it is sent again (#98).
- sends timed readings: POST /readings. Each sensor has its own interval
  (READ_INTERVAL_*_SECONDS in .env). A reading only contains the sensors
  that are due at that moment.
- reads the SGP30 every 1 s in the background and ignores the first ~15 s
  (warm-up).
- counts passers-by with the ultrasonic distance sensor (#88): it measures
  every 60 ms in the background and counts someone closer than
  ULTRASONIC_DETECT_CM. The count goes with every press (last 10 min) and
  with the timed reading (since the last one).
- publishes the station status on MQTT pollinator/<station_id>/status
  (retained), with a last will that says online = false.
- night mode (#57): when the light sensor stays below NIGHT_LIGHT_PCT, the
  LED bar and the button LED stay off and presses are ignored (not sent).
  Timed readings go on as usual.
- offline buffer (#83): every press and reading is first saved in a CSV file
  (OFFLINE_BUFFER_FILE) and only removed after the back end answered. If the
  back end can't be reached, they wait there (also over a restart) and are
  sent later, oldest first, with their original timestamp. Meanwhile the LED
  bar shows an error pattern.

The device script does NOT decide anything about cooldown, daily cap or
plants: the back end does (backend/app/rules.py) and later sends commands
over MQTT (LED bar: #28, unlock: #41).

Locker (#41): on cmd/unlock the servo opens the latch and locks it again
after LATCH_RELOCK_SECONDS (device/locker.py). The locker state (open /
locked) goes into the station status.

Message formats: docs/data-model.md. Pins: docs/wiring.md.

Start by hand (from the repo folder, venv on):  python device/station.py
"""

import json
import logging
import os
import queue
import signal
import sys
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from statistics import median
from logging.handlers import RotatingFileHandler
from pathlib import Path

import paho.mqtt.client as mqtt
import requests
from dotenv import load_dotenv
from smbus2 import SMBus

import sensors
from locker import Locker
from offline_buffer import OfflineBuffer
from sgp30_baseline import SaveSchedule, load_baseline, save_baseline

# Settings (.env)

# device/station.py -> parents[1] = repo root
REPO_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(REPO_ROOT / ".env", override=False)


def env_int(name, default):
    """Whole number from .env, or the default if missing or empty."""
    value = os.getenv(name, "").strip()
    return max(1, int(value)) if value else default


STATION_ID = os.getenv("STATION_ID", "").strip() or "deusto-ria-01"
API_URL = (os.getenv("API_URL", "").strip() or "http://localhost:8000").rstrip("/")
BROKER_HOST = os.getenv("BROKER_HOST", "").strip() or "localhost"
BROKER_PORT = env_int("BROKER_PORT", 1883)

# Seconds between two timed readings, per sensor. The defaults are only used
# while the team has not set the values in .env yet.
INTERVALS = {
    "temp_humidity": env_int("READ_INTERVAL_TEMP_HUMIDITY_SECONDS", 300),
    "light": env_int("READ_INTERVAL_LIGHT_SECONDS", 60),
    "pressure": env_int("READ_INTERVAL_PRESSURE_SECONDS", 600),
    "soil_moisture": env_int("READ_INTERVAL_SOIL_MOISTURE_SECONDS", 900),
    "sgp30": env_int("READ_INTERVAL_SGP30_SECONDS", 60),
    # Passer-by count (#88). The old name READ_INTERVAL_PIR_COUNT_SECONDS still works.
    "passerby_count": env_int("READ_INTERVAL_PASSERBY_COUNT_SECONDS",
                              env_int("READ_INTERVAL_PIR_COUNT_SECONDS", 600)),
}

# Ultrasonic sensor (#88): someone closer than this (cm) is counted as a
# passer-by. Must be clearly smaller than the free distance in front of the
# station (e.g. wall at 250 cm -> 150). Empty = 100.
ULTRASONIC_DETECT_CM = env_int("ULTRASONIC_DETECT_CM", 100)

# Offline buffer (#83): CSV file for presses and readings that are not sent yet.
# Empty = data/offline_buffer.csv. A relative path counts from the repo root.
OFFLINE_BUFFER_FILE = REPO_ROOT / (os.getenv("OFFLINE_BUFFER_FILE", "").strip()
                                   or "data/offline_buffer.csv")

# Locker (#41): seconds the latch stays open after an unlock command
LATCH_RELOCK_SECONDS = env_int("LATCH_RELOCK_SECONDS", 60)
# SGP30 baseline (#86): minutes of running before the FIRST save when the sensor
# learned from zero. Empty = 720 (12 h, Sensirion). Shorter (e.g. 60) saves a
# less settled baseline earlier; the sensor keeps correcting it afterwards.
SGP30_FIRST_SAVE_MINUTES = env_int("SGP30_FIRST_SAVE_MINUTES", 720)
# Night mode (#57): below this light value (light_pct, %) it is night. LEDs off,
# presses ignored. Empty = 10 (same "dark" limit as backend/app/conditions.py).
# 0 = night mode off (e.g. for a demo in a dark room).
NIGHT_LIGHT_PCT = int(os.getenv("NIGHT_LIGHT_PCT", "").strip() or 10)

# Sensors sent with every button press (the passer-by count is added separately)
PRESS_GROUPS = {"temp_humidity", "light", "pressure", "soil_moisture", "sgp30"}

# Fixed values (not in .env)
SGP30_READ_EVERY = 1.0   # seconds; the SGP30 needs this for its baseline
SGP30_WARMUP = 15        # seconds after start whose values are ignored
SGP30_HUMIDITY_EVERY = 60  # s: absolute humidity from the BME280 to the SGP30 (#86)
SGP30_BASELINE_FILE = REPO_ROOT / "data" / "sgp30_baseline.json"   # #86
MOTION_WINDOW = 600      # seconds for motion_count_10min
US_MEASURE_EVERY = 0.06  # seconds; the ultrasonic sensor needs ~60 ms between measurements
US_SETUP_READINGS = 50   # measurements (~3 s) for the "free distance" log line at start
US_FAIL_READINGS = 50    # no echo this many times in a row (~3 s) = sensor not working
HTTP_TIMEOUT = 5         # seconds to wait for the back end
RETRY_DELAY = 5          # seconds between tries while the back end is down
BUFFER_MAX = 1000        # messages kept while the back end is down (~8 h of readings)
DEBOUNCE = 0.05          # seconds: button changes closer together are contact bounce

STATUS_TOPIC = f"pollinator/{STATION_ID}/status"
CMD_LED_TOPIC = f"pollinator/{STATION_ID}/cmd/led"
CMD_UNLOCK_TOPIC = f"pollinator/{STATION_ID}/cmd/unlock"
MQTT_CLIENT_ID = "pollinator-device"   # docs/data-model.md (MQTT section)

FULL_HOLD = 3.0          # seconds the full bar is shown when a plant is earned
REJECT_BLINK_MAX_AGE = 10  # s: only blink for a rejected press that just happened
OFFLINE_BLINK = 0.5      # s per step of the offline pattern (#83)
OFFLINE_PATTERNS = (0b0101010101, 0b1010101010)   # every second LED, alternating

NIGHT_CHECK_EVERY = 10   # seconds between two light checks for the night mode
NIGHT_CONFIRM = 3        # checks in a row needed to switch (a shadow doesn't switch it)
NIGHT_HYSTERESIS = 5     # % above NIGHT_LIGHT_PCT needed to switch back to day

# Checked here, after NIGHT_HYSTERESIS is known: above 95 the station could
# never switch back to day, below 0 makes no sense.
if not 0 <= NIGHT_LIGHT_PCT <= 100 - NIGHT_HYSTERESIS:
    sys.exit(f"NIGHT_LIGHT_PCT={NIGHT_LIGHT_PCT} in .env is not valid: "
             f"use 0 (night mode off) to {100 - NIGHT_HYSTERESIS}.")
    
# The sensor measures 3-350 cm (#75).
if not 3 <= ULTRASONIC_DETECT_CM <= 350:
    sys.exit(f"ULTRASONIC_DETECT_CM={ULTRASONIC_DETECT_CM} in .env is not valid: "
             "use 3 to 350 (cm).")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

# Also write the log to <LOG_DIR>/device.log (#37).
LOG_DIR = REPO_ROOT / (os.getenv("LOG_DIR", "").strip() or "logs")
LOG_DIR.mkdir(parents=True, exist_ok=True)
_file_log = RotatingFileHandler(LOG_DIR / "device.log", maxBytes=1_000_000,
                                backupCount=5, encoding="utf-8")
_file_log.setFormatter(logging.root.handlers[0].formatter)   # same format as the console
logging.getLogger().addHandler(_file_log)
log = logging.getLogger("station")


def utc_now_iso():
    """Current time as ISO 8601 UTC with Z, e.g. 2026-11-20T11:42:05Z."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def rounded(value, digits=1):
    return None if value is None else round(value, digits)


# Warnings: once per sensor, again only after it recovered
_failing = set()


def sensor_failed(name, err):
    if name not in _failing:
        _failing.add(name)
        log.warning("%s not working (%s). Sending null for it.", name, err)


def sensor_ok(name):
    if name in _failing:
        _failing.discard(name)
        log.info("%s works again.", name)


# Hardware

class Hardware:
    """Opens all sensors once at start. A part that fails stays None."""

    def __init__(self):
        from grove.adc import ADC
        from grove.gpio import GPIO

        log.info("Opening sensors...")
        self.i2c_lock = threading.Lock()   # main loop and SGP30 thread share the bus
        self.bus = self._try_open("I2C bus 1", lambda: SMBus(sensors.I2C_BUS))
        self.btn = self._try_open("button (D5)", lambda: GPIO(sensors.BTN_PIN, GPIO.IN))
        self.btn_led = self._try_open("button LED (D5)",
                                      lambda: GPIO(sensors.BTN_LED_PIN, GPIO.OUT))
        self.gpio_class = GPIO
        self.us = self._try_open("ultrasonic (D22)", lambda: GPIO(sensors.US_PIN))
        self.adc = self._try_open("HAT ADC (0x08)", lambda: ADC(address=sensors.ADC_ADDR))
        self.bme = None
        if self.bus:
            self.bme = self._try_open("BME280 (0x76/0x77)", lambda: sensors.BME280(self.bus))
        self.bar = self._try_open("LED bar (D18)", lambda: sensors.LedBar(GPIO))
        self.latch = self._try_open("servo (GPIO12)", sensors.Latch)           

    @staticmethod
    def _try_open(name, make):
        try:
            part = make()
            log.info("  OK    %s", name)
            return part
        except Exception as err:   # missing, unplugged, wrong address...
            log.warning("  FAIL  %s: %s", name, err)
            return None

    def close(self):
        if self.btn_led:
            self.btn_led.write(0)
        if self.latch:
            self.latch.close()
        if self.bus:
            self.bus.close()


# SGP30 (background thread)

class Sgp30Reader:
    """Reads the SGP30 every 1 s and keeps the latest value.

    #86: after every IAQ_INIT a saved baseline is given back to the sensor
    (sgp30_baseline.py). The learned baseline is saved in SGP30_BASELINE_FILE
    (after 12 h of running when it learned from zero, after 1 h when a saved
    one was restored, then every hour). Every SGP30_HUMIDITY_EVERY s the
    absolute humidity from the BME280 is sent for the humidity compensation.

    If the SGP30 does not answer at start, the thread does not start and
    tvoc_ppb / eco2_ppm are sent as null.
    """

    def __init__(self, hw):
        self.hw = hw
        self._lock = threading.Lock()
        self._latest = (None, None)        # (tvoc_ppb, eco2_ppm)
        self.available = False             # True once the SGP30 thread runs
        self._schedule = None              # when to save the baseline next (#86)
        self._next_humidity = 0.0          # when to send the humidity next (#86)
        self._humidity_ok = None           # last result, only to log changes

    def start(self):
        if self.hw.bus is None:
            log.warning("  FAIL  SGP30 (0x58): no I2C bus. tvoc_ppb / eco2_ppm are sent as null.")
            return
        try:
            with self.hw.i2c_lock:
                self._init_sensor()
        except Exception as err:   # missing, unplugged...
            log.warning("  FAIL  SGP30 (0x58): %s. tvoc_ppb / eco2_ppm are sent as null.", err)
            return
        log.info("  OK    SGP30 (0x58), warm-up %d s", SGP30_WARMUP)
        if self.hw.bme is None:
            log.warning("SGP30 humidity compensation off: no BME280.")
        self.available = True
        threading.Thread(target=self._run, args=(sensors.read_sgp30,), daemon=True).start()

    def latest(self):
        with self._lock:
            return self._latest

    def _init_sensor(self):
        """IAQ_INIT, then give back the saved baseline (#86). Caller holds i2c_lock."""
        sensors.init_sgp30(self.hw.bus)
        restored = False
        saved = load_baseline(SGP30_BASELINE_FILE)
        if saved:
            try:
                sensors.set_sgp30_baseline(self.hw.bus, *saved)
                restored = True
                log.info("SGP30 baseline restored (eCO2 0x%04X, TVOC 0x%04X), next save in 1 h.",
                         *saved)
            except (OSError, ValueError) as err:
                log.warning("SGP30 baseline could not be restored (%s).", err)
        if not restored:
            log.info("SGP30: no saved baseline (or older than 7 days), learning from zero. "
                     "First save after %d min of running.", SGP30_FIRST_SAVE_MINUTES)
        now = time.monotonic()
        self._schedule = SaveSchedule(restored, now, first_save=SGP30_FIRST_SAVE_MINUTES * 60)
        self._next_humidity = now          # send the humidity right away

    def _send_humidity(self):
        """Absolute humidity from the BME280 to the SGP30 (#86). Caller holds i2c_lock.
        An error here never stops the SGP30 readings."""
        if self.hw.bme is None:
            return
        try:
            temp, _, humidity = self.hw.bme.read()
            if humidity is None:
                raise ValueError("the sensor has no humidity (BMP280)")
            abs_humidity = sensors.absolute_humidity(temp, humidity)
            sensors.set_sgp30_humidity(self.hw.bus, abs_humidity)
            if self._humidity_ok is not True:
                log.info("SGP30 humidity compensation on (%.1f g/m3).", abs_humidity)
                self._humidity_ok = True
        except Exception as err:
            if self._humidity_ok is not False:
                log.warning("SGP30 humidity compensation not working (%s), trying again "
                            "every %d s.", err, SGP30_HUMIDITY_EVERY)
                self._humidity_ok = False

    def _save_baseline(self, now):
        """Read the learned baseline and save it in the file (#86). Caller holds i2c_lock."""
        try:
            eco2_base, tvoc_base = sensors.get_sgp30_baseline(self.hw.bus)
            save_baseline(SGP30_BASELINE_FILE, eco2_base, tvoc_base)
            self._schedule.saved(now)
            log.info("SGP30 baseline saved (eCO2 0x%04X, TVOC 0x%04X).", eco2_base, tvoc_base)
        except Exception as err:
            self._schedule.next_save = now + 60
            log.warning("SGP30 baseline not saved (%s), trying again in 1 min.", err)

    def _run(self, read_fn):
        started = time.monotonic()
        next_read = started
        needs_init = False      # True after the sensor stopped answering
        while True:
            try:
                with self.hw.i2c_lock:
                    if needs_init:
                        # After a power loss the SGP30 needs IAQ_INIT again
                        # (Sensirion: init after every power-up), then warm-up again.
                        # It also forgot its baseline: restore it again (#86).
                        self._init_sensor()
                        started = time.monotonic()
                        needs_init = False
                    tvoc, eco2 = read_fn(self.hw.bus)
                    now = time.monotonic()
                    if now >= self._next_humidity:
                        self._next_humidity = now + SGP30_HUMIDITY_EVERY
                        self._send_humidity()
                    if self._schedule.due(now):
                        self._save_baseline(now)
                sensor_ok("SGP30")
                if time.monotonic() - started >= SGP30_WARMUP:
                    with self._lock:
                        self._latest = (int(tvoc), int(eco2))
            except Exception as err:
                sensor_failed("SGP30", err)
                if isinstance(err, OSError):    # no answer: maybe power loss -> init again
                    needs_init = True           # (not on a single CRC glitch)
                with self._lock:
                    self._latest = (None, None)
            next_read += SGP30_READ_EVERY
            time.sleep(max(0.0, next_read - time.monotonic()))


# Ultrasonic passer-by counter (background thread, #88)

class UltrasonicCounter:
    """Measures the distance every 60 ms and counts passers-by (#88).

    Own thread: one measurement waits up to ~27 ms for the echo, which would
    slow down the button in the main loop. The main loop only asks for the
    numbers: total() for the timed reading, count_last() for a press.
    
    Unplugged sensor (review #102): the GPIO pin still opens, it just never
    gets an echo, which looks like "nobody walked past". So: if the sensor saw
    the free distance at start (echoes) and then gets no echo for
    US_FAIL_READINGS readings in a row, it counts as not working (ok() is
    False, the counts are sent as null) until echoes come back.
    """

    def __init__(self, sig, gpio_class, detect_cm):
        self.sig = sig
        self.gpio_class = gpio_class
        self.detect_cm = detect_cm
        self.counter = sensors.PasserByCounter(detect_cm)
        self._lock = threading.Lock()
        self._total = 0          # passers-by since start
        self._times = deque()    # times (monotonic) of the passers-by in the last MOTION_WINDOW s
        self._stop = threading.Event()
        self._working = True     # False while the sensor gives no echo at all

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def stop(self):
        self._stop.set()

    def total(self):
        with self._lock:
            return self._total

    def ok(self):
        """False while the sensor seems unplugged or broken (counts are null then)."""
        with self._lock:
            return self._working

    def count_last(self, seconds, now):
        """Passers-by in the last `seconds` before `now` (time.monotonic())."""
        with self._lock:
            return sum(1 for t in self._times if now - t <= seconds)

    def _run(self):
        setup_cm = []            # first measurements, for the "free distance" log line
        setup_done = False
        check_failure = False    # True once echoes were seen at start (free distance known)
        no_echo = 0              # readings without echo in a row
        next_measure = time.monotonic()
        while not self._stop.is_set():
            try:
                cm = sensors.measure_cm(self.sig, self.gpio_class)
            except Exception as err:   # GPIO error: same as no echo
                log.debug("Ultrasonic measurement failed: %s", err)
                cm = None
            now = time.monotonic()

            # Unplugged / broken? (see the class docstring)
            if cm is None:
                no_echo += 1
                if check_failure and no_echo == US_FAIL_READINGS:
                    with self._lock:
                        self._working = False
                    sensor_failed("ultrasonic", f"no echo for {US_FAIL_READINGS} readings, unplugged?")
            else:
                no_echo = 0
                if not self.ok():
                    with self._lock:
                        self._working = True
                    sensor_ok("ultrasonic")
            if self.counter.update(cm):
                with self._lock:
                    self._total += 1
                    self._times.append(now)
                log.info("Passer-by counted at %d cm", cm)
            with self._lock:
                while self._times and now - self._times[0] > MOTION_WINDOW:
                    self._times.popleft()

            if not setup_done:
                setup_cm.append(cm)
                if len(setup_cm) >= US_SETUP_READINGS:
                    setup_done = True
                    self._log_setup(setup_cm)
                    # Only with echoes at start: in an open space without
                    # anything within 350 cm, "no echo" is normal.
                    check_failure = any(c is not None for c in setup_cm)

            next_measure += US_MEASURE_EVERY
            if next_measure < time.monotonic():     # fell behind: don't catch up
                next_measure = time.monotonic()
            time.sleep(max(0.0, next_measure - time.monotonic()))

    def _log_setup(self, readings):
        """Help for setting up the station: what does the sensor see at start?"""
        echoes = [cm for cm in readings if cm is not None]
        if not echoes:
            log.warning("Ultrasonic: no echo in the first %d measurements. Unplugged, "
                        "or nothing within 350 cm in front of the sensor?", len(readings))
            return
        free = median(echoes)
        log.info("Ultrasonic: free distance about %d cm, counting passers-by closer than %d cm.",
                 free, self.detect_cm)
        if free <= self.detect_cm:
            log.warning("Ultrasonic: the free distance is not larger than ULTRASONIC_DETECT_CM. "
                        "If nobody stood in front of the sensor, lower ULTRASONIC_DETECT_CM in .env.")

            
# Reading sensor values

def read_values(hw, sgp, groups):
    """Read the sensors in `groups` and return their JSON fields.

    A sensor that is missing or fails gives None (= null in JSON, never 0).
    """
    values = {}

    if groups & {"temp_humidity", "pressure"}:
        temp = hpa = hum = None
        if hw.bme:
            try:
                with hw.i2c_lock:
                    temp, hpa, hum = hw.bme.read()
                sensor_ok("BME280")
            except Exception as err:
                sensor_failed("BME280", err)
        if "temp_humidity" in groups:
            values["temperature_c"] = rounded(temp)
            values["humidity_pct"] = rounded(hum)
        if "pressure" in groups:
            values["pressure_hpa"] = rounded(hpa)

    if "light" in groups:
        values["light_pct"] = read_adc_value(hw, sensors.read_light_pct, "light sensor")

    if "soil_moisture" in groups:
        values["soil_moisture_pct"] = read_adc_value(
            hw, sensors.read_soil_moisture_pct, "soil moisture sensor")

    if "sgp30" in groups:
        values["tvoc_ppb"], values["eco2_ppm"] = sgp.latest()

    return values


def read_adc_value(hw, read_fn, name):
    if hw.adc is None:
        return None
    try:
        with hw.i2c_lock:
            value = read_fn(hw.adc)
        sensor_ok(name)
        return rounded(value)
    except Exception as err:
        sensor_failed(name, err)
        return None


# Sending to the back end (REST, with offline buffer)

class ApiSender:
    """Sends messages to the back end in a background thread, in order.

    Every message is first saved in the offline buffer (CSV file, #83) and
    only removed after the back end answered: 200, or a rejection like 422
    or a cooldown. On a timeout, a connection error or a 503 it stays in the
    file and is sent again later, with its original timestamp. So nothing is
    lost while the back end is down, also not over a restart.
    """

    def __init__(self, buffer, on_rejected=None, on_waiting=None):
        self.buffer = buffer             # offline_buffer.OfflineBuffer, already loaded
        self.cond = threading.Condition()
        self.session = requests.Session()
        self.offline = False             # back end not reachable (for the log)
        self.waiting = False             # a send failed and the buffer is not empty yet
        self.on_rejected = on_rejected   # called when a fresh press is rejected (#28)
        self.on_waiting = on_waiting     # called with True / False: LED error pattern (#83)

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def send(self, path, body):
        with self.cond:
            if self.buffer.add(path, body):
                log.warning("Offline buffer full (%d): dropped the oldest waiting reading "
                            "(a press only if no reading was left).",
                            BUFFER_MAX)
            self.cond.notify()

    def waiting_count(self):
        with self.cond:
            return len(self.buffer)

    def _run(self):
        while True:
            with self.cond:
                while not len(self.buffer):
                    self.cond.wait()
                item = self.buffer.first()
            try:
                done = self._post(*item)
            except Exception:
                log.exception("Unexpected error while sending %s, retrying.", item[0])
                done = False
            if not done:
                self._set_waiting(True)
                time.sleep(RETRY_DELAY)
                continue
            with self.cond:
                self.buffer.remove_first(item)   # only now, after the answer
                empty = not len(self.buffer)
            if empty:
                self._set_waiting(False)

    def _set_waiting(self, waiting):
        """Error pattern on the LED bar from the first failed send until the
        buffer is empty again (#83)."""
        if waiting == self.waiting:
            return
        self.waiting = waiting
        if not waiting:
            log.info("All waiting messages sent.")
        if self.on_waiting:
            self.on_waiting(waiting)

    def _rejected(self, timestamp):
        """Blink the LED bar for a rejected press, but only if it just happened.

        A press that waited in the offline buffer for minutes should not make
        the bar blink now, when the visitor has long gone.
        """
        if self.on_rejected is None:
            return
        pressed = datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        if (datetime.now(timezone.utc) - pressed).total_seconds() <= REJECT_BLINK_MAX_AGE:
            self.on_rejected()

    def _post(self, path, body):
        """True = done (sent or rejected for good), False = try again later."""
        try:
            response = self.session.post(API_URL + path, json=body, timeout=HTTP_TIMEOUT)
        except requests.RequestException as err:
            if not self.offline:
                self.offline = True
                log.warning("Back end not reachable (%s). Keeping messages, "
                            "retrying every %d s.", err.__class__.__name__, RETRY_DELAY)
            return False

        if self.offline:
            self.offline = False
            log.info("Back end reachable again. Sending %d waiting message(s).",
                     self.waiting_count())

        if response.status_code == 503:           # database down: try again later
            log.warning("%s: back end busy (503), retrying.", path)
            return False

        if response.status_code >= 500:           # back-end bug: retrying won't help
            log.error("%s failed (%d), dropping it: %s", path, response.status_code, response.text)
            return True

        if response.status_code != 200:           # 400 / 422: would never work
            log.error("%s rejected (%d): %s", path, response.status_code, response.text)
            return True

        if path == "/presses":
            try:
                answer = response.json()
                result = answer["result"]
                log.info("Press %s (%s) -> %s, count %s/%s", body["timestamp"],
                         body.get("press_id"), result,
                         answer["count"], answer["presses_per_plant"])
            except (ValueError, KeyError) as err:
                log.warning("Press %s sent, but the answer looked wrong (%s)", body["timestamp"], err)
                return True
            if result != "accepted":
                self._rejected(body["timestamp"])
        else:
            fields = [k for k in body if k not in ("station_id", "timestamp")]
            log.info("Reading sent: %s", ", ".join(fields))
        return True

# LED bar (#28)

class LedBarController:
    """Shows the progress toward the next plant on the LED bar.

    The MQTT thread (cmd/led) and the sending thread (rejected press) only put
    events into a queue. One worker thread is the only one that writes to the
    bar, so two threads never send bits to the chip at the same time.
    """

    def __init__(self, bar):
        self.bar = bar               # sensors.LedBar, or None if it did not open
        self.events = queue.Queue()
        self.level = 0
        self.maximum = 10
        self._thread = None
        self._blink_waiting = threading.Event()   # a blink is already in the queue
        self.night = False           # night mode (#57): bar stays off
        self.offline = False         # offline (#83): error pattern instead of the level
        self._pattern_step = 0

    def start(self):
        if self.bar is None:
            log.warning("LED bar not available: LED commands are received but not shown.")
            return
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def set_level(self, level, maximum):
        """New level from the back end (cmd/led)."""
        if self.bar is None:      # no bar = no worker thread reading the queue
            return
        self.events.put(("level", level, maximum))

    def blink_rejected(self):
        """A press was rejected (cooldown / daily cap): blink, level stays the same.

        If a blink is already waiting, don't queue another one: a visitor
        pressing 10 times in a row should get a short blink, not 6 s of blinking.
        """
        if self.bar is None or self._blink_waiting.is_set():
            return
        self._blink_waiting.set()
        self.events.put(("reject",))

    def set_night(self, night):
        """Night mode on / off (#57). At night the bar stays off; the level
        from the back end is still remembered and shown again in the morning."""
        if self.bar is None:
            return
        self.events.put(("night", night))

    def set_offline(self, offline):
        """Back end not reachable / messages waiting (#83): error pattern on / off.
        The level from the back end is still remembered and shown again after."""
        if self.bar is None:
            return
        self.events.put(("offline", offline))

    def stop(self):
        if self._thread is None:
            return
        self.events.put(("stop",))
        self._thread.join(timeout=FULL_HOLD + 2)

    def _run(self):
        while True:
            # Offline (and not night): wake up every OFFLINE_BLINK s for the
            # next step of the error pattern, otherwise wait for an event.
            animating = self.offline and not self.night
            try:
                event = self.events.get(timeout=OFFLINE_BLINK if animating else None)
            except queue.Empty:
                event = ("pattern",)
            try:
                if event[0] == "stop":
                    self.bar.show(0)
                    return
                if event[0] == "pattern":
                    self._show_pattern()
                elif event[0] == "offline":
                    self.offline = event[1]
                    self._refresh()
                elif event[0] == "night":
                    self.night = event[1]
                    self._refresh()
                elif event[0] == "level":
                    _, self.level, self.maximum = event
                    if self.night or self.offline:
                        pass                # remembered, shown again later
                    elif self.maximum > 0 and self.level >= self.maximum:
                        self._plant_earned()
                    else:
                        self.bar.show(sensors.segments_for(self.level, self.maximum))
                elif event[0] == "reject":
                    self._blink_waiting.clear()
                    if not self.night and not self.offline:
                        self._blink()
            except Exception:
                log.exception("LED bar error, ignored")

    def _current(self):
        return sensors.segments_for(self.level, self.maximum)

    def _refresh(self):
        """Show what fits the current mode: night = off, offline = pattern, else the level."""
        if self.night:
            self.bar.show(0)
        elif self.offline:
            self._show_pattern()
        else:
            self.bar.show(self._current())

    def _show_pattern(self):
        """Offline error pattern (#83): every second LED, switching every OFFLINE_BLINK s.
        Looks different from a level, the reject blink and the plant blink."""
        self.bar.show_mask(OFFLINE_PATTERNS[self._pattern_step % 2])
        self._pattern_step += 1

    def _plant_earned(self):
        """Full bar, blinking, held for FULL_HOLD seconds.

        The back end sends "level = max" and right after it "level = 0". The 0
        waits in the queue meanwhile, so visitors really see the full bar.
        """
        log.info("Plant earned: showing the full LED bar for %.0f s", FULL_HOLD)
        end = time.monotonic() + FULL_HOLD
        while time.monotonic() < end:
            self.bar.show(sensors.BAR_SEGMENTS)
            time.sleep(0.3)
            self.bar.show(0)
            time.sleep(0.2)
        self.bar.show(sensors.BAR_SEGMENTS)

    def _blink(self):
        """Blink the whole bar twice (all off / all on), then show the current level again."""
        for _ in range(2):
            self.bar.show(0)
            time.sleep(0.15)
            self.bar.show(sensors.BAR_SEGMENTS)
            time.sleep(0.15)
        self.bar.show(self._current())

# Night mode (#57)

class NightMode:
    """Decides day / night from the light sensor.

    Switches only after NIGHT_CONFIRM checks in a row agree, so a shadow or a
    car's headlights don't switch it. Back to day only above
    NIGHT_LIGHT_PCT + NIGHT_HYSTERESIS, so it doesn't flicker at dusk.
    The first valid value decides right away (no waiting after a start).
    A failed light sensor (None) keeps the current mode.
    """

    def __init__(self, threshold):
        self.threshold = threshold
        self.night = None        # unknown until the first light value
        self._streak = 0         # checks in a row that want the other mode

    @property
    def is_night(self):
        return self.night is True

    def update(self, light_pct):
        """One light value. Returns True / False when the mode changes, else None."""
        if light_pct is None:
            return None
        if self.night is None:
            self.night = light_pct < self.threshold
            return self.night
        if self.night:
            wants_other = light_pct >= self.threshold + NIGHT_HYSTERESIS
        else:
            wants_other = light_pct < self.threshold
        self._streak = self._streak + 1 if wants_other else 0
        if self._streak < NIGHT_CONFIRM:
            return None
        self._streak = 0
        self.night = not self.night
        return self.night


# Station status (MQTT)

class StatusPublisher:
    """Publishes the station status (retained) and sets the last will."""

    def __init__(self, on_led=None, on_unlock=None):
        self.locker = "locked"   # set by the Locker (set_locker), #41
        self.stopping = False    # True while we disconnect on purpose
        self.on_led = on_led     # called with (level, maximum) for each new cmd/led
        self.on_unlock = on_unlock   # called for each new cmd/unlock (#41)
        self._seen_ids = deque(maxlen=100)   # QoS 1 can deliver a command twice
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                  client_id=MQTT_CLIENT_ID)
        # Sent by the broker if the script disappears without saying goodbye
        self.client.will_set(STATUS_TOPIC,
                             json.dumps({"station_id": STATION_ID, "online": False}),
                             qos=0, retain=True)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message

    def start(self):
        # connect_async + loop_start: the script keeps running if the broker is
        # down, and paho reconnects by itself.
        self.client.connect_async(BROKER_HOST, BROKER_PORT, keepalive=30)
        self.client.loop_start()

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            log.warning("MQTT connect failed: %s", reason_code)
            return
        log.info("MQTT connected to %s:%d", BROKER_HOST, BROKER_PORT)
        # Subscribe BEFORE saying "online": the back end answers "online: true"
        # with the current LED level, and we must already be listening.
        # (Also after every reconnect: the broker forgets subscriptions.)
        client.subscribe(CMD_LED_TOPIC, qos=1)
        client.subscribe(CMD_UNLOCK_TOPIC, qos=1)
        self.publish(online=True)

    def _on_disconnect(self, client, userdata, flags, reason_code, properties):
        if not self.stopping:
            log.warning("MQTT disconnected (%s), reconnecting...", reason_code)

    def _on_message(self, client, userdata, message):
        # Runs in paho's thread: never let an error escape, or no more messages arrive.
        try:
            if message.topic == CMD_LED_TOPIC:
                self._handle_led(message.payload)
            elif message.topic == CMD_UNLOCK_TOPIC:
                self._handle_unlock(message.payload)
        except Exception:
            log.exception("Error while handling MQTT message on %s, ignored", message.topic)

    def _handle_led(self, payload):
        """cmd/led: {"command_id", "timestamp", "level", "max"} (docs/data-model.md)."""
        try:
            command = json.loads(payload)
            command_id = command["command_id"]
            level = int(command["level"])
            maximum = int(command["max"])
        except (ValueError, KeyError, TypeError) as err:
            log.warning("Ignored bad cmd/led message (%s): %r", err, payload[:200])
            return
        if level < 0 or maximum <= 0 or level > maximum:
            log.warning("Ignored cmd/led with level %d of %d", level, maximum)
            return
        if command_id in self._seen_ids:
            log.info("cmd/led %s already handled, ignored", command_id)
            return
        self._seen_ids.append(command_id)
        log.info("LED command: level %d of %d", level, maximum)
        if self.on_led:
            self.on_led(level, maximum)

    def _handle_unlock(self, payload):
        """cmd/unlock: {"command_id", "timestamp", "trigger"} (docs/data-model.md, #41)."""
        try:
            command = json.loads(payload)
            command_id = command["command_id"]
        except (ValueError, KeyError, TypeError) as err:
            log.warning("Ignored bad cmd/unlock message (%s): %r", err, payload[:200])
            return
        if command_id in self._seen_ids:     # QoS 1 can deliver it twice
            log.info("cmd/unlock %s already handled, ignored", command_id)
            return
        self._seen_ids.append(command_id)
        log.info("Unlock command (%s, sent %s)", command.get("trigger", "?"),
                 command.get("timestamp", "?"))
        if self.on_unlock:
            self.on_unlock()

    def set_locker(self, state):
        """New locker state from the Locker: "open" / "locked" -> station status (#41)."""
        self.locker = state
        if self.client.is_connected():
            self.publish(online=True)

    def publish(self, online):
        message = {"station_id": STATION_ID, "timestamp": utc_now_iso(),
                   "online": online, "locker": self.locker}
        return self.client.publish(STATUS_TOPIC, json.dumps(message), qos=0, retain=True)

    def stop(self):
        self.stopping = True
        # A clean disconnect does not trigger the last will, so say "offline" ourselves.
        try:
            self.publish(online=False).wait_for_publish(timeout=2)
        except Exception:
            pass
        self.client.disconnect()
        self.client.loop_stop()

# Main loop

def main():
    log.info("Station %s, back end %s, broker %s:%d",
             STATION_ID, API_URL, BROKER_HOST, BROKER_PORT)
    log.info("Intervals (s): %s", INTERVALS)

    hw = Hardware()
    led = LedBarController(hw.bar)
    led.start()
    buffer = OfflineBuffer(OFFLINE_BUFFER_FILE, BUFFER_MAX)
    waiting = buffer.load()
    if waiting:
        log.info("Offline buffer: %d message(s) from before the restart, sending them first.",
                 waiting)
    sender = ApiSender(buffer, on_rejected=led.blink_rejected, on_waiting=led.set_offline)
    sender.start()
    status = StatusPublisher(on_led=led.set_level)
    # Locker (#41): lock first (always at start), then go online with locker: locked
    locker = Locker(hw.latch, LATCH_RELOCK_SECONDS, on_change=status.set_locker)
    locker.start()
    status.on_unlock = locker.unlock
    status.start()
    sgp = Sgp30Reader(hw)
    sgp.start()
    if not sgp.available:
        INTERVALS.pop("sgp30")          # SGP30 missing: no timed SGP30 readings
    us = None
    if hw.us:
        us = UltrasonicCounter(hw.us, hw.gpio_class, ULTRASONIC_DETECT_CM)
        us.start()
    else:
        INTERVALS.pop("passerby_count")  # no sensor: no counts (null with presses)

    # systemd stops the service with SIGTERM: exit cleanly (finally block below)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    now = time.monotonic()
    # First timed reading right away, except SGP30 (warm-up) and the passer-by
    # count (only after a full interval of counting)
    next_due = {group: now for group in INTERVALS}
    if "sgp30" in next_due:
        next_due["sgp30"] = now + max(SGP30_WARMUP, INTERVALS["sgp30"])
    if "passerby_count" in next_due:
        next_due["passerby_count"] = now + INTERVALS["passerby_count"]

    total_at_last_sent = 0          # passers-by since start, at the last timed reading
    last_count_sent = now
    last_btn = hw.btn.read() if hw.btn else 1 - sensors.PRESSED
    last_btn_change = 0.0           # time of the last accepted button change (debounce)

    night = NightMode(NIGHT_LIGHT_PCT)
    next_night_check = now
    if NIGHT_LIGHT_PCT <= 0:
        log.info("Night mode off (NIGHT_LIGHT_PCT=0).")
    elif hw.adc is None:
        log.warning("Night mode off: no light sensor (HAT ADC missing).")

    log.info("Running. Ctrl+C to stop.")
    try:
        while True:
            now = time.monotonic()

            # Button: one press -> one POST /presses
            # Debounce: a change within DEBOUNCE of the last one is contact
            # bounce and is ignored, when pressing AND when releasing.
            if hw.btn:
                state = hw.btn.read()
                if state != last_btn and now - last_btn_change >= DEBOUNCE:
                    last_btn_change = now
                    last_btn = state
                    if state == sensors.PRESSED and night.is_night:
                        log.info("Button pressed at night: ignored (#57)")
                    elif state == sensors.PRESSED:
                        timestamp = utc_now_iso()      # moment of the press
                        if hw.btn_led:
                            hw.btn_led.write(1)
                        # press_id: a new UUID for every press. The sender keeps this
                        # same body when it retries, so a resend after a timeout has
                        # the same id and the back end doesn't count it twice (#81, #98).
                        body = {"station_id": STATION_ID, "timestamp": timestamp,
                                "press_id": str(uuid.uuid4())}
                        body.update(read_values(hw, sgp, PRESS_GROUPS))
                        # passers-by in the last 10 min (null without a working sensor)
                        body["motion_count_10min"] = (
                            us.count_last(MOTION_WINDOW, now) if us and us.ok() else None)
                        sender.send("/presses", body)
                        log.info("Button pressed at %s", timestamp)
                    elif hw.btn_led:
                        hw.btn_led.write(0)

            # Night mode (#57): check the light every NIGHT_CHECK_EVERY s
            if NIGHT_LIGHT_PCT > 0 and hw.adc and now >= next_night_check:
                next_night_check = now + NIGHT_CHECK_EVERY
                light = read_adc_value(hw, sensors.read_light_pct, "light sensor")
                changed = night.update(light)
                if changed is True:
                    log.info("Night (light %s %% < %d %%): LEDs off, presses are ignored.",
                             light, NIGHT_LIGHT_PCT)
                    led.set_night(True)
                    if hw.btn_led:
                        hw.btn_led.write(0)
                elif changed is False:
                    log.info("Day (light %s %%): LEDs on, presses count.", light)
                    led.set_night(False)
                    
            # Timed readings: one POST /readings with all sensors due now
            due = {group for group, t in next_due.items() if now >= t}
            if due:
                for group in due:
                    next_due[group] += INTERVALS[group]
                    if next_due[group] <= now:         # fell behind: don't catch up
                        next_due[group] = now + INTERVALS[group]

                body = {"station_id": STATION_ID, "timestamp": utc_now_iso()}
                body.update(read_values(hw, sgp, due - {"passerby_count"}))
                if "passerby_count" in due and us:
                    total = us.total()
                    if us.ok():
                        body["motion_count"] = total - total_at_last_sent
                        body["interval_s"] = round(now - last_count_sent)
                    else:                              # sensor not working: null, not 0
                        body["motion_count"] = None
                    total_at_last_sent = total
                    last_count_sent = now
                if len(body) > 2:                      # more than station_id + timestamp
                    sender.send("/readings", body)

            time.sleep(0.01)
    except KeyboardInterrupt:
        log.info("Stopping (Ctrl+C)...")
    finally:
        if us:
            us.stop()
        locker.stop()                   # an open latch is locked again
        status.stop()
        led.stop()
        hw.close()
        waiting = sender.waiting_count()
        if waiting:
            log.info("%d message(s) not sent yet: kept in %s, sent after the next start.",
                     waiting, OFFLINE_BUFFER_FILE)
        log.info("Stopped.")


if __name__ == "__main__":
    main()