"""Minimal ctypes binding to librtlsdr (no pyrtlsdr dependency).

librtlsdr is found in the usual places:
  macOS:   brew install librtlsdr   -> /opt/homebrew/lib/librtlsdr.dylib
  Linux:   apt install librtlsdr0 (or rtl-sdr)
  Windows: rtlsdr.dll from the osmocom/rtl-sdr release zip, next to the app
           or on PATH; the dongle needs the WinUSB driver (install with Zadig).
Set ADSBFLAG_LIBRTLSDR to a full path to override.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import sys

_CANDIDATES = [
    os.environ.get("ADSBFLAG_LIBRTLSDR", ""),
    "/opt/homebrew/lib/librtlsdr.dylib",
    "/usr/local/lib/librtlsdr.dylib",
    "/opt/local/lib/librtlsdr.dylib",
    "librtlsdr.so.2",
    "librtlsdr.so.0",
    "librtlsdr.so",
    "rtlsdr.dll",
    "librtlsdr.dll",
]


class RtlSdrError(RuntimeError):
    pass


def load_library() -> ctypes.CDLL:
    errors = []
    found = ctypes.util.find_library("rtlsdr")
    names = [c for c in _CANDIDATES if c] + ([found] if found else [])
    if sys.platform == "win32":
        names.insert(0, os.path.join(os.path.dirname(os.path.abspath(sys.argv[0] or ".")), "rtlsdr.dll"))
    for name in names:
        try:
            lib = ctypes.CDLL(name)
        except OSError as exc:
            errors.append(f"{name}: {exc}")
            continue
        _declare(lib)
        return lib
    raise RtlSdrError(
        "librtlsdr not found. Install it (macOS: `brew install librtlsdr`, "
        "Debian/Ubuntu/Raspberry Pi: `sudo apt install rtl-sdr`, Windows: put rtlsdr.dll next to the app) "
        "or set ADSBFLAG_LIBRTLSDR. Tried: " + "; ".join(errors[-3:])
    )


def _declare(lib: ctypes.CDLL) -> None:
    p = ctypes.c_void_p
    lib.rtlsdr_get_device_count.restype = ctypes.c_uint32
    lib.rtlsdr_get_device_name.restype = ctypes.c_char_p
    lib.rtlsdr_get_device_name.argtypes = [ctypes.c_uint32]
    lib.rtlsdr_open.argtypes = [ctypes.POINTER(p), ctypes.c_uint32]
    for fn in ("rtlsdr_set_sample_rate", "rtlsdr_set_center_freq"):
        getattr(lib, fn).argtypes = [p, ctypes.c_uint32]
    for fn in ("rtlsdr_set_freq_correction", "rtlsdr_set_tuner_gain_mode", "rtlsdr_set_tuner_gain",
               "rtlsdr_set_agc_mode"):
        getattr(lib, fn).argtypes = [p, ctypes.c_int]
    lib.rtlsdr_get_tuner_gains.argtypes = [p, ctypes.POINTER(ctypes.c_int)]
    lib.rtlsdr_reset_buffer.argtypes = [p]
    lib.rtlsdr_read_sync.argtypes = [p, ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
    lib.rtlsdr_close.argtypes = [p]


def list_devices() -> list[str]:
    lib = load_library()
    return [lib.rtlsdr_get_device_name(i).decode(errors="replace") for i in range(lib.rtlsdr_get_device_count())]


class RtlSdr:
    def __init__(self, index: int = 0, gain: float | str = "max", ppm: int = 0,
                 freq: int = 1_090_000_000, rate: int = 2_000_000) -> None:
        self.lib = load_library()
        count = self.lib.rtlsdr_get_device_count()
        if count == 0:
            raise RtlSdrError("No RTL-SDR device found. Is the dongle plugged in (and on Windows, WinUSB driver installed)?")
        if index >= count:
            raise RtlSdrError(f"Device index {index} requested but only {count} found")
        self.dev = ctypes.c_void_p()
        rc = self.lib.rtlsdr_open(ctypes.byref(self.dev), index)
        if rc != 0:
            raise RtlSdrError(
                f"rtlsdr_open failed ({rc}). On Linux, the DVB kernel driver may have claimed the "
                "dongle: `sudo rmmod dvb_usb_rtl28xxu` or blacklist it."
            )
        self.name = self.lib.rtlsdr_get_device_name(index).decode(errors="replace")
        self._check(self.lib.rtlsdr_set_sample_rate(self.dev, rate), "set_sample_rate")
        self._check(self.lib.rtlsdr_set_center_freq(self.dev, freq), "set_center_freq")
        if ppm:
            self.lib.rtlsdr_set_freq_correction(self.dev, int(ppm))
        self.set_gain(gain)
        self._check(self.lib.rtlsdr_reset_buffer(self.dev), "reset_buffer")

    def _check(self, rc: int, what: str) -> None:
        if rc < 0:
            raise RtlSdrError(f"rtlsdr_{what} failed ({rc})")

    def gains(self) -> list[float]:
        n = self.lib.rtlsdr_get_tuner_gains(self.dev, None)
        if n <= 0:
            return []
        arr = (ctypes.c_int * n)()
        self.lib.rtlsdr_get_tuner_gains(self.dev, arr)
        return [g / 10.0 for g in arr]

    def set_gain(self, gain: float | str) -> None:
        if gain == "auto":
            self.lib.rtlsdr_set_tuner_gain_mode(self.dev, 0)
            self.lib.rtlsdr_set_agc_mode(self.dev, 1)
            return
        self.lib.rtlsdr_set_tuner_gain_mode(self.dev, 1)
        self.lib.rtlsdr_set_agc_mode(self.dev, 0)
        gains = self.gains() or [49.6]
        target = max(gains) if gain == "max" else float(gain)
        best = min(gains, key=lambda g: abs(g - target))
        self.lib.rtlsdr_set_tuner_gain(self.dev, int(round(best * 10)))
        self.gain = best

    def read(self, nbytes: int = 256 * 1024) -> bytes:
        buf = ctypes.create_string_buffer(nbytes)
        n = ctypes.c_int(0)
        rc = self.lib.rtlsdr_read_sync(self.dev, buf, nbytes, ctypes.byref(n))
        if rc < 0:
            raise RtlSdrError(f"rtlsdr_read_sync failed ({rc}); device unplugged?")
        return buf.raw[: n.value]

    def close(self) -> None:
        if self.dev:
            self.lib.rtlsdr_close(self.dev)
            self.dev = ctypes.c_void_p()
