"""Light sensor test
Reads the sensor every second and prints the raw ADC value, the voltage,
the light level in % and a qualitative level (dark / shade / bright / saturated).
 
How to check it: cover it with your hand (about 1-4 %), then uncover it
by a window in daylight or point a torch at it (about 100 %).

Calibration (measured on the Pi): daylight by a window (overcast, no lamps)
and a torch both gave raw ~2870, which is the sensor's ceiling (MAX_RAW).
Readings above it are capped at 100 %. Re-measure if the sensor or port changes.

"""
import time
from grove.adc import ADC

# --- Settings (see port plan) ---
CHANNEL = 0        # A0: light sensor (as in Lab 4, change to your port)
ADC_MAX = 4095     # the HAT ADC is 12 bit
VREF_MV = 3300     # ADC reference voltage in mV
SAMPLES = 5        # readings averaged per line (less noise)
MAX_RAW = 2870     # sensor ceiling: same raw for daylight and a torch is both 100 %
DARK_BELOW = 10    # % under which it is dark
SHADE_BELOW = 40   # % under which it is shade
SATURATED_RAW = 2800   # from this raw the sensor is at its ceiling

adc = ADC(address=0x08)  

# --- Helpers ---
def read_raw():
    """Average of a few raw readings."""
    total = 0
    for _ in range(SAMPLES):
        total += adc.read_raw(CHANNEL)
        time.sleep(0.02)
    return total / SAMPLES

def level(pct, raw):
    """Qualitative level: dark / shade / bright / saturated."""
    if raw >= SATURATED_RAW:
        return "saturated"
    if pct < DARK_BELOW:
        return "dark"
    if pct < SHADE_BELOW:
        return "shade"
    return "bright"


# --- Test ---
print(f"Light sensor on A{CHANNEL}. Ctrl+C to stop.")
print(f"{raw:8.0f} {mv:8.0f} {pct:9.1f}  {level(pct, raw)}")
try:
    while True:
        raw = read_raw()
        pct = min(100, raw / MAX_RAW * 100)
        mv = raw / ADC_MAX * VREF_MV
        print(f"{raw:8.0f} {mv:8.0f} {pct:9.1f}  {level(pct)}")
        time.sleep(1)
except KeyboardInterrupt:
    print("\nStopped.")
