"""Lets the tests import device/sensors.py (the device folder is no package)."""

import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# sensors.py imports smbus2, and smbus2 only works on Linux (it needs fcntl).
# These tests never use I2C, so on Windows a stand-in module is enough.
try:
    import smbus2  # noqa: F401
except ImportError:
    stand_in = types.ModuleType("smbus2")
    stand_in.SMBus = stand_in.i2c_msg = None
    sys.modules["smbus2"] = stand_in