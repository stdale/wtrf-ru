"""Observer position and time from a GPS: NMEA over USB serial, or gpsd.

Most "generic" USB GPS dongles (u-blox 7/8, SiRF, etc.) appear as a serial
port and stream NMEA 0183 at 4800-115200 baud:
  macOS:   /dev/cu.usbmodem*  or  /dev/cu.usbserial*
  Linux:   /dev/ttyACM*  or  /dev/ttyUSB*   (or use gpsd)
  Windows: COMn
Serial access needs ``pip install pyserial`` (the ``gps`` extra).
"""

from __future__ import annotations

import calendar
import glob
import json
import logging
import socket
import statistics
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable, Iterator

log = logging.getLogger(__name__)


@dataclass
class Fix:
    lat: float
    lon: float
    alt_m: float | None
    quality: int  # 0 none, 1 GPS, 2 DGPS, ...
    satellites: int | None
    hdop: float | None
    gps_time: float | None  # UTC epoch seconds from the GPS
    system_time: float

    @property
    def clock_offset(self) -> float | None:
        """System clock minus GPS time, seconds (USB latency adds ~0.1-0.5 s)."""
        return None if self.gps_time is None else self.system_time - self.gps_time


# --------------------------------------------------------------------------- NMEA


def nmea_checksum_ok(sentence: str) -> bool:
    sentence = sentence.strip()
    if not sentence.startswith("$") or "*" not in sentence:
        return False
    body, _, cs = sentence[1:].partition("*")
    calc = 0
    for ch in body:
        calc ^= ord(ch)
    try:
        return calc == int(cs[:2], 16)
    except ValueError:
        return False


def _coord(value: str, hemi: str) -> float | None:
    if not value:
        return None
    try:
        dot = value.index(".")
        deg = float(value[: dot - 2])
        minutes = float(value[dot - 2:])
    except ValueError:
        return None
    v = deg + minutes / 60.0
    return -v if hemi in ("S", "W") else v


class NmeaParser:
    """Combines GGA (position/altitude/quality) with RMC (date) into fixes."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self._date: tuple[int, int, int] | None = None
        self.last_rmc_time: float | None = None

    def _utc(self, hhmmss: str) -> float | None:
        if not self._date or len(hhmmss) < 6:
            return None
        try:
            h, m, s = int(hhmmss[0:2]), int(hhmmss[2:4]), float(hhmmss[4:])
        except ValueError:
            return None
        y, mo, d = self._date
        return calendar.timegm((y, mo, d, h, m, 0, 0, 0, 0)) + s

    def feed(self, sentence: str) -> Fix | None:
        if not nmea_checksum_ok(sentence):
            return None
        fields = sentence.strip()[1:].split("*")[0].split(",")
        kind = fields[0][2:] if len(fields[0]) >= 5 else fields[0]
        now = self.clock()
        if kind == "RMC" and len(fields) >= 10:
            date = fields[9]
            if len(date) == 6:
                self._date = (2000 + int(date[4:6]), int(date[2:4]), int(date[0:2]))
            self.last_rmc_time = self._utc(fields[1])
            return None
        if kind == "GGA" and len(fields) >= 10:
            try:
                quality = int(fields[6] or 0)
            except ValueError:
                return None
            lat = _coord(fields[2], fields[3])
            lon = _coord(fields[4], fields[5])
            if quality == 0 or lat is None or lon is None:
                return None
            sats = int(fields[7]) if fields[7].isdigit() else None
            try:
                hdop = float(fields[8]) if fields[8] else None
            except ValueError:
                hdop = None
            try:
                alt = float(fields[9]) if fields[9] else None
            except ValueError:
                alt = None
            return Fix(lat, lon, alt, quality, sats, hdop, self._utc(fields[1]), now)
        return None


# --------------------------------------------------------------------------- readers


def candidate_serial_ports() -> list[str]:
    ports: list[str] = []
    try:
        from serial.tools import list_ports  # type: ignore

        for p in list_ports.comports():
            desc = f"{p.description} {p.manufacturer or ''}".lower()
            score = 0 if any(k in desc for k in ("gps", "gnss", "u-blox", "ublox", "sirf", "prolific")) else 1
            ports.append((score, p.device))  # type: ignore[arg-type]
        ports = [d for _, d in sorted(ports)]  # type: ignore[misc]
    except ImportError:
        pass
    if sys.platform == "darwin":
        globs = ["/dev/cu.usbmodem*", "/dev/cu.usbserial*", "/dev/cu.SLAB*"]
    elif sys.platform.startswith("linux"):
        globs = ["/dev/ttyACM*", "/dev/ttyUSB*", "/dev/serial/by-id/*"]
    else:
        globs = []
    for g in globs:
        for dev in sorted(glob.glob(g)):
            if dev not in ports:
                ports.append(dev)
    # Ignore bluetooth pseudo-ports (macOS) and legacy on-board UARTs (Linux ttyS*)
    return [p for p in ports if "Bluetooth" not in p and not p.startswith("/dev/ttyS")]


def serial_lines(port: str, baud: int, stop: threading.Event) -> Iterator[str]:
    import serial  # type: ignore

    with serial.Serial(port, baud, timeout=1) as ser:
        while not stop.is_set():
            raw = ser.readline()
            if raw:
                yield raw.decode("ascii", "ignore")


def detect_baud(port: str, stop: threading.Event, bauds=(9600, 4800, 38400, 115200)) -> int | None:
    import serial  # type: ignore

    for baud in bauds:
        try:
            with serial.Serial(port, baud, timeout=1) as ser:
                deadline = time.time() + 3
                while time.time() < deadline and not stop.is_set():
                    line = ser.readline().decode("ascii", "ignore")
                    if nmea_checksum_ok(line):
                        return baud
        except Exception as exc:  # noqa: BLE001
            log.debug("baud probe %s@%d failed: %s", port, baud, exc)
            return None
    return None


def gpsd_fixes(host: str, port: int, stop: threading.Event) -> Iterator[Fix]:
    with socket.create_connection((host, port), timeout=10) as sock:
        sock.sendall(b'?WATCH={"enable":true,"json":true};\n')
        sock.settimeout(1.0)
        buf = b""
        while not stop.is_set():
            try:
                data = sock.recv(4096)
            except socket.timeout:
                continue
            if not data:
                return
            buf += data
            *lines, buf = buf.split(b"\n")
            for line in lines:
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get("class") != "TPV" or msg.get("mode", 0) < 2 or "lat" not in msg:
                    continue
                gps_t = None
                if msg.get("time"):
                    try:
                        t = msg["time"].rstrip("Z")
                        main, _, frac = t.partition(".")
                        gps_t = calendar.timegm(time.strptime(main, "%Y-%m-%dT%H:%M:%S")) + float("0." + (frac or "0"))
                    except ValueError:
                        gps_t = None
                alt = msg.get("altMSL", msg.get("alt"))
                yield Fix(msg["lat"], msg["lon"], alt, 1, None, None, gps_t, time.time())


# --------------------------------------------------------------------------- manager


class GpsManager:
    """Reads a GPS in the background and keeps a smoothed observer position.

    ``spec``: "auto", a serial device path / COM port (optionally ``PORT@BAUD``),
    ``gpsd://host:port``, or ``file:PATH`` (NMEA log replay).
    """

    def __init__(self, spec: str, on_fix: Callable[[Fix, tuple[float, float, float | None]], None],
                 window: int = 30, min_sats: int = 4) -> None:
        self.spec = spec
        self.on_fix = on_fix
        self.window = window
        self.min_sats = min_sats
        self.last_fix: Fix | None = None
        self.status = "starting"
        self._recent: list[Fix] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="gps", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=3)

    def _accept(self, fix: Fix) -> None:
        if fix.satellites is not None and fix.satellites < self.min_sats:
            self.status = f"waiting for satellites ({fix.satellites})"
            return
        self.last_fix = fix
        self._recent.append(fix)
        self._recent = self._recent[-self.window:]
        lat = statistics.median(f.lat for f in self._recent)
        lon = statistics.median(f.lon for f in self._recent)
        alts = [f.alt_m for f in self._recent if f.alt_m is not None]
        alt = statistics.median(alts) if alts else None
        self.status = "fix"
        self.on_fix(fix, (lat, lon, alt))

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._run_once()
            except ImportError:
                self.status = "pyserial not installed (pip install pyserial)"
                log.error("GPS: %s", self.status)
                return
            except Exception as exc:  # noqa: BLE001
                self.status = f"error: {exc}"
                log.warning("GPS: %s (retrying)", exc)
            self._stop.wait(5)

    def _run_once(self) -> None:
        spec = self.spec
        if spec.startswith("gpsd://"):
            hp = spec[7:].strip("/")
            host, _, port = hp.partition(":")
            for fix in gpsd_fixes(host or "localhost", int(port or 2947), self._stop):
                self._accept(fix)
            return
        if spec.startswith("file:"):
            parser = NmeaParser()
            with open(spec[5:], encoding="ascii", errors="ignore") as f:
                for line in f:
                    fix = parser.feed(line)
                    if fix:
                        self._accept(fix)
            self._stop.wait()
            return
        ports = candidate_serial_ports() if spec == "auto" else [spec.split("@")[0]]
        if not ports:
            self.status = "no serial GPS found"
            return
        for port in ports:
            baud = int(spec.split("@")[1]) if "@" in spec else detect_baud(port, self._stop)
            if not baud:
                continue
            log.info("GPS on %s @ %d baud", port, baud)
            self.status = f"reading {port}"
            parser = NmeaParser()
            for line in serial_lines(port, baud, self._stop):
                fix = parser.feed(line)
                if fix:
                    self._accept(fix)
            return
        self.status = "no NMEA data on any serial port"
