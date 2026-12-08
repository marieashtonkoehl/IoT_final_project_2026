"""Sensor drivers for the device script (#26).

Copied from the Sprint 1 tests (device/tests/test_combined.py and the single
tests), so station.py only has to call small functions. Pins and addresses:
docs/wiring.md.

Every read function returns a number in the unit from docs/data-model.md,
or raises an exception if the sensor does not answer. station.py turns a
failed read into `null` (never 0).
"""

import math
import struct
import time

from smbus2 import i2c_msg

# Pins and addresses (see docs/wiring.md)
BTN_LED_PIN = 5        # D5: LED inside the button
BTN_PIN = 6            # D5 second pin: button
US_PIN = 22            # D22: ultrasonic distance sensor (trigger and echo on one pin)
SERVO_PIN = 12         # PWM port (GPIO12): servo latch of the plant locker
LIGHT_CH = 0           # A0
SOIL_CH = 2            # A2
I2C_BUS = 1
ADC_ADDR = 0x08        # Grove Base HAT ADC
BME_ADDRS = (0x76, 0x77)

PRESSED = 0            # button reads 0 when pressed

# Calibration (from light-sensor.py / soil_moisture_sensor.py)
SAMPLES = 5            # ADC readings averaged
MAX_LIGHT_RAW = 2870   # light sensor ceiling
SOIL_DRY_RAW = 0       # soil probe in air
SOIL_WET_RAW = 1900    # soil probe in water


# Analogue sensors (light, soil moisture) via the Base HAT ADC

def read_adc(adc, channel):
    """Average a few raw ADC readings of one channel."""
    total = 0
    for _ in range(SAMPLES):
        total += adc.read_raw(channel)
        time.sleep(0.005)
    return total / SAMPLES


def read_light_pct(adc):
    """Light in % of the sensor range (0 = dark, 100 = full sun)."""
    raw = read_adc(adc, LIGHT_CH)
    return min(100.0, raw / MAX_LIGHT_RAW * 100)


def read_soil_moisture_pct(adc):
    """Soil moisture in % (0 = dry, 100 = wet)."""
    raw = read_adc(adc, SOIL_CH)
    pct = (SOIL_DRY_RAW - raw) / (SOIL_DRY_RAW - SOIL_WET_RAW) * 100
    return max(0.0, min(100.0, pct))


# BME280: temperature, humidity, air pressure (I2C)

class BME280:
    """BME280 / BMP280 driver (copied from barometer-sensor.py)."""

    CHIP_IDS = {0x56: "BMP280", 0x57: "BMP280", 0x58: "BMP280", 0x60: "BME280"}

    def __init__(self, bus):
        self.bus = bus
        self.addr = None
        for addr in BME_ADDRS:                        # 0x76 first, then 0x77
            try:
                chip_id = bus.read_byte_data(addr, 0xD0)
            except OSError:
                continue
            if chip_id in self.CHIP_IDS:
                self.addr, self.chip_id = addr, chip_id
                break
        if self.addr is None:
            raise OSError("nothing answers at 0x76 or 0x77")
        self.name = self.CHIP_IDS[self.chip_id]
        self.has_humidity = self.chip_id == 0x60
        d = bus.read_i2c_block_data(self.addr, 0x88, 24)
        self.cal = struct.unpack("<HhhHhhhhhhhh", bytes(d))
        if self.has_humidity:
            h1 = bus.read_byte_data(self.addr, 0xA1)
            e = bus.read_i2c_block_data(self.addr, 0xE1, 7)
            h2, h3, e4, e5, e6, h6 = struct.unpack("<hBbBbb", bytes(e))
            self.hcal = (h1, h2, h3, (e4 << 4) | (e5 & 0x0F), (e6 << 4) | (e5 >> 4), h6)
            bus.write_byte_data(self.addr, 0xF2, 0x01)
        bus.write_byte_data(self.addr, 0xF5, 0x00)
        bus.write_byte_data(self.addr, 0xF4, 0x57)
        time.sleep(0.1)

    def read(self):
        """Return (temperature_c, pressure_hpa, humidity_pct or None)."""
        d = self.bus.read_i2c_block_data(self.addr, 0xF7, 8)
        raw_p = (d[0] << 12) | (d[1] << 4) | (d[2] >> 4)
        raw_t = (d[3] << 12) | (d[4] << 4) | (d[5] >> 4)
        raw_h = (d[6] << 8) | d[7]
        t1, t2, t3, p1, p2, p3, p4, p5, p6, p7, p8, p9 = self.cal
        var1 = (raw_t / 16384.0 - t1 / 1024.0) * t2
        var2 = (raw_t / 131072.0 - t1 / 8192.0) ** 2 * t3
        t_fine = var1 + var2
        temp = t_fine / 5120.0
        var1 = t_fine / 2.0 - 64000.0
        var2 = var1 * var1 * p6 / 32768.0
        var2 = var2 + var1 * p5 * 2.0
        var2 = var2 / 4.0 + p4 * 65536.0
        var1 = (p3 * var1 * var1 / 524288.0 + p2 * var1) / 524288.0
        var1 = (1.0 + var1 / 32768.0) * p1
        if var1 == 0:
            hpa = 0.0
        else:
            p = 1048576.0 - raw_p
            p = (p - var2 / 4096.0) * 6250.0 / var1
            var1 = p9 * p * p / 2147483648.0
            var2 = p * p8 / 32768.0
            hpa = (p + (var1 + var2 + p7) / 16.0) / 100.0
        hum = None
        if self.has_humidity:
            h1, h2, h3, h4, h5, h6 = self.hcal
            v = t_fine - 76800.0
            v = (raw_h - (h4 * 64.0 + h5 / 16384.0 * v)) * (
                h2 / 65536.0 * (1.0 + h6 / 67108864.0 * v * (1.0 + h3 / 67108864.0 * v)))
            v = v * (1.0 - h1 * v / 524288.0)
            hum = max(0.0, min(100.0, v))
        return temp, hpa, hum


# SGP30: TVOC + eCO2 (I2C 0x58), from device/tests/test_sgp30.py (#30)
# Baseline and humidity compensation (#86): Sensirion SGP30 datasheet.

SGP30_ADDR = 0x58
SGP30_IAQ_INIT = (0x20, 0x03)        # start the air-quality algorithm
SGP30_MEASURE_IAQ = (0x20, 0x08)     # one measurement: eCO2 + TVOC
SGP30_GET_BASELINE = (0x20, 0x15)    # read the learned baseline: eCO2, TVOC
SGP30_SET_BASELINE = (0x20, 0x1E)    # restore it (after IAQ_INIT): TVOC, eCO2
SGP30_SET_HUMIDITY = (0x20, 0x61)    # absolute humidity for the compensation


def _crc8(data):
    """CRC from the SGP30 datasheet: polynomial 0x31, start value 0xFF."""
    crc = 0xFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ 0x31) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def _words_with_crc(words):
    """16-bit values -> bytes to send: high byte, low byte, CRC for each value."""
    data = []
    for word in words:
        high, low = (word >> 8) & 0xFF, word & 0xFF
        data += [high, low, _crc8([high, low])]
    return data


def _sgp30_command(bus, cmd, wait_s, words=0, send=()):
    """Send a 2-byte command (plus the 16-bit values in `send`), wait, read
    `words` 16-bit values (each with CRC).

    Raises OSError if the sensor does not answer, ValueError on a CRC error.
    """
    bus.i2c_rdwr(i2c_msg.write(SGP30_ADDR, list(cmd) + _words_with_crc(send)))
    time.sleep(wait_s)
    if words == 0:
        return []
    msg = i2c_msg.read(SGP30_ADDR, words * 3)
    bus.i2c_rdwr(msg)
    raw = list(msg)
    values = []
    for i in range(0, len(raw), 3):
        high, low, crc = raw[i], raw[i + 1], raw[i + 2]
        if _crc8([high, low]) != crc:
            raise ValueError("SGP30 CRC error")
        values.append((high << 8) | low)
    return values


def init_sgp30(bus):
    """Start the SGP30 measurement. After this, call read_sgp30() every 1 s."""
    _sgp30_command(bus, SGP30_IAQ_INIT, 0.01)


def read_sgp30(bus):
    """One SGP30 measurement. Returns (tvoc_ppb, eco2_ppm).

    The first ~15 readings after init_sgp30() are fixed warm-up values
    (0 ppb / 400 ppm); station.py discards them.
    """
    eco2_ppm, tvoc_ppb = _sgp30_command(bus, SGP30_MEASURE_IAQ, 0.012, words=2)
    return tvoc_ppb, eco2_ppm


def get_sgp30_baseline(bus):
    """The baseline the SGP30 has learned. Returns (eco2_base, tvoc_base)."""
    eco2_base, tvoc_base = _sgp30_command(bus, SGP30_GET_BASELINE, 0.01, words=2)
    return eco2_base, tvoc_base


def set_sgp30_baseline(bus, eco2_base, tvoc_base):
    """Restore a saved baseline. Only right after init_sgp30().
    The SGP30 wants the two values in the opposite order: TVOC first."""
    _sgp30_command(bus, SGP30_SET_BASELINE, 0.01, send=(tvoc_base, eco2_base))


def absolute_humidity(temp_c, humidity_pct):
    """Absolute humidity in g/m3 from temperature (C) and relative humidity (%).
    Formula from the SGP30 datasheet (humidity compensation)."""
    saturation = 6.112 * math.exp(17.62 * temp_c / (243.12 + temp_c))   # hPa
    return 216.7 * (humidity_pct / 100.0 * saturation) / (273.15 + temp_c)


def humidity_word(abs_humidity):
    """g/m3 -> the SGP30's 16-bit format: 8 bits before and 8 bits after the
    point (e.g. 11.5 g/m3 -> 0x0B80). 0 would turn the compensation off, so
    the smallest value sent is 1/256 g/m3."""
    return max(1, min(0xFFFF, round(abs_humidity * 256)))


def set_sgp30_humidity(bus, abs_humidity):
    """Send the absolute humidity (g/m3). The SGP30 uses it until the next one."""
    _sgp30_command(bus, SGP30_SET_HUMIDITY, 0.01, send=(humidity_word(abs_humidity),))


# LED bar: Grove LED Bar v2.0 (MY9221), from device/tests/test_button_ledbar.py (#28)

BAR_DATA_PIN = 18      # D18: data
BAR_CLK_PIN = 19       # D18 second pin: clock
BAR_SEGMENTS = 10


class LedBar:
    """Grove LED Bar v2.0 driver. Only ONE thread may call show()."""

    def __init__(self, gpio_class):
        # gpio_class = grove.gpio.GPIO (passed in, so this file needs no grove import)
        self.data = gpio_class(BAR_DATA_PIN, gpio_class.OUT)
        self.clk = gpio_class(BAR_CLK_PIN, gpio_class.OUT)
        self._clk_state = 0
        self.show(0)

    def _send16(self, value):
        """Send 16 bits; the chip reads one bit on every clock edge."""
        for _ in range(16):
            self.data.write(1 if value & 0x8000 else 0)
            self._clk_state ^= 1
            self.clk.write(self._clk_state)
            value <<= 1

    def _latch(self):
        """Tell the chip to show the data it just received."""
        self.data.write(0)
        time.sleep(0.0005)
        for _ in range(4):
            self.data.write(1)
            self.data.write(0)

    def show(self, segments):
        """Light the first `segments` LEDs (0..10)."""
        segments = max(0, min(BAR_SEGMENTS, segments))
        self.show_mask((1 << segments) - 1)

    def show_mask(self, mask):
        """Light the LEDs whose bit is set in `mask` (#83).

        Bit 0 = the first LED (the one show(1) lights), bit 9 = the last one.
        E.g. 0b0101010101 = every second LED.
        """
        self._send16(0x0000)                       # command word
        for i in range(BAR_SEGMENTS):
            self._send16(0xFF if mask >> i & 1 else 0x00)
        self._send16(0x0000)                       # 2 unused channels
        self._send16(0x0000)
        self._latch()


def segments_for(level, maximum):
    """How many of the 10 LEDs to light for `level` of `maximum`.

    7 of 10 -> 7, 3 of 5 -> 6. The bar is only full when level == maximum,
    and the first press always lights at least one LED (e.g. 1 of 20 -> 1).
    """
    if maximum <= 0 or level <= 0:
        return 0
    if level >= maximum:
        return BAR_SEGMENTS
    return min(BAR_SEGMENTS - 1, math.ceil(level * BAR_SEGMENTS / maximum))


# Ultrasonic distance sensor: Grove v2.0 on D22, from device/tests/test_ultrasonic_vs_pir.py (#75, #88)

US_ECHO_START_TIMEOUT = 0.002   # s: the echo must start within 2 ms after the trigger
US_ECHO_MAX = 0.025             # s: longer = nothing in range (~430 cm; the sensor measures 3-350 cm)


def measure_cm(sig, gpio_class):
    """One distance measurement in cm, or None (no echo / nothing in range).

    `sig` is the GPIO of the SIG pin: the same pin sends the trigger and
    receives the echo. `gpio_class` is grove.gpio.GPIO (for OUT / IN).
    """
    # Trigger: a short high pulse (>= 10 us)
    sig.dir(gpio_class.OUT)
    sig.write(0)
    time.sleep(0.000002)
    sig.write(1)
    time.sleep(0.00001)
    sig.write(0)

    # Echo: the same pin goes high; its length is the travel time of the sound
    sig.dir(gpio_class.IN)
    t0 = time.perf_counter()
    while not sig.read():
        if time.perf_counter() - t0 > US_ECHO_START_TIMEOUT:
            return None
    start = time.perf_counter()
    while sig.read():
        if time.perf_counter() - start > US_ECHO_MAX:
            return None
    echo_us = (time.perf_counter() - start) * 1_000_000
    return echo_us / 29 / 2     # sound: ~29 us per cm, there and back


class PasserByCounter:
    """Counts passers-by from distance readings (logic tested in #75).

    Someone is counted when ENTER_READINGS readings in a row are closer than
    `detect_cm`. The next person can only be counted after LEAVE_READINGS
    readings in a row are far again, so one person in the beam counts once.
    A reading without echo (None) is unknown and changes nothing.
    """

    ENTER_READINGS = 2      # "close" readings in a row to count someone
    LEAVE_READINGS = 10     # "far" readings in a row (~0.6 s) before the next count

    def __init__(self, detect_cm):
        self.detect_cm = detect_cm
        self.close_streak = 0
        self.far_streak = 0
        self.someone_there = False

    def update(self, cm):
        """One reading. Returns True when a new passer-by was counted."""
        if cm is None:
            return False
        if cm < self.detect_cm:
            self.close_streak += 1
            self.far_streak = 0
            if not self.someone_there and self.close_streak >= self.ENTER_READINGS:
                self.someone_there = True
                return True
        else:
            self.far_streak += 1
            self.close_streak = 0
            if self.someone_there and self.far_streak >= self.LEAVE_READINGS:
                self.someone_there = False
        return False


# Servo latch of the plant locker (#41), angles and timing from device/tests/test_servo.py (#22)

LATCH_LOCKED_ANGLE = 0   # degrees: locker closed (adjust after testing)
LATCH_OPEN_ANGLE = 90    # degrees: locker open
SERVO_MOVE = 0.6         # seconds the servo needs to get there


class Latch:
    """The servo. move() turns it, waits until it arrived, then stops the
    signal (detach): no jitter and no humming while it waits."""

    def __init__(self):
        from gpiozero import AngularServo
        # Typical hobby servo: 0.5 ms = 0 degrees, 2.5 ms = 180 degrees
        self.servo = AngularServo(SERVO_PIN, min_angle=0, max_angle=180,
                                  min_pulse_width=0.0005, max_pulse_width=0.0025)

    def move(self, open_):
        self.servo.angle = LATCH_OPEN_ANGLE if open_ else LATCH_LOCKED_ANGLE
        time.sleep(SERVO_MOVE)
        self.servo.detach()

    def close(self):
        self.servo.close()