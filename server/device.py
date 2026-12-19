"""Real RTL-SDR access via pyrtlsdr, pointed at bin\\rtlsdr.dll."""
import ctypes
import os
import re
import sys
import tempfile

import numpy as np

BIN = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin")
if sys.platform == "win32":
    os.add_dll_directory(BIN)
os.environ["PATH"] = BIN + os.pathsep + os.environ["PATH"]

from rtlsdr import RtlSdr, librtlsdr  # noqa: E402  (needs the DLL path above)

from .dsp import FS, N  # noqa: E402

NO_DEVICE = "No RTL-SDR detected — plug it in."
NO_DRIVER = ("RTL-SDR found but its USB driver isn't installed. Run Zadig, pick 'Bulk-In, Interface "
             "(Interface 0)', install WinUSB, then replug.")
BUSY = "RTL-SDR can't be opened — is another program (SDR#, rtl_adsb...) using it?"


def usb_name():
    m, p, s = ((ctypes.c_ubyte * 256)() for _ in range(3))
    if librtlsdr.rtlsdr_get_device_usb_strings(0, m, p, s) == 0:
        prod = bytes(p).split(b"\0")[0].decode(errors="replace")
        if prod:
            return "RTL-SDR " + prod.replace("V4L", "V4 Lite")
    return None


class RealSource:
    """Opens device 0; raises OSError(user-facing message) on failure."""

    demo = False

    def __init__(self, center_hz, gain):
        if librtlsdr.rtlsdr_get_device_count() == 0:
            raise OSError(NO_DEVICE)
        self.name = usb_name() or "RTL-SDR"   # must be read before the device is opened
        with tempfile.TemporaryFile() as f:
            # librtlsdr only reports the libusb code on stderr: -5 = no WinUSB driver, -3/-6 = held by another process
            keep = os.dup(2)
            os.dup2(f.fileno(), 2)
            try:
                self.sdr = RtlSdr()
            except Exception as e:
                os.dup2(keep, 2)
                f.seek(0)
                raise OSError(BUSY if re.search(rb"error -(3|6)\b", f.read()) else NO_DRIVER) from e
            finally:
                os.dup2(keep, 2)
                os.close(keep)
        self.gains = list(self.sdr.valid_gains_db)
        self.sdr.sample_rate = FS
        self.retune(center_hz)
        self.set_gain(gain)

    def retune(self, hz):
        self.sdr.center_freq = int(hz)

    def set_gain(self, gain):
        self.sdr.gain = float(gain)               # always manual: "auto" is the software AGC

    def read(self):
        return np.frombuffer(self.sdr.read_bytes(2 * N), np.uint8).copy()   # driver reuses its buffer

    def close(self):
        self.sdr.close()


def probe_error():
    """Why the device can't be opened right now (None if it can; the probe handle is released)."""
    try:
        RealSource(100e6, 20.7).close()
    except OSError as e:
        return str(e)
