"""Parsers for the common ADS-B wire/file formats.

* raw / AVR text:   ``*8D4840D6202CC371C32CE0576098;``  (dump1090 port 30002, rtl_adsb)
* AVR with MLAT:    ``@0123456789AB8D4840D6...;``
* recording CSV:    ``<unix_ts>,<hex>[,<rssi>]``  (written by ``adsbflag --record``)
* Beast binary:     0x1A-escaped frames (dump1090/readsb port 30005)
* SBS/BaseStation:  ``MSG,3,...`` CSV (dump1090 port 30003)
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field

_HEXCHARS = set("0123456789abcdefABCDEF")


@dataclass
class Frame:
    hex: str
    timestamp: float | None = None
    rssi: float | None = None


@dataclass
class Decoded:
    icao: str
    timestamp: float | None = None
    fields: dict = field(default_factory=dict)


def _is_hex(s: str) -> bool:
    return bool(s) and all(c in _HEXCHARS for c in s)


def parse_text_line(line: str) -> Frame | Decoded | None:
    """Parse one line of any supported text format."""
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if line.startswith("MSG,"):
        return parse_sbs_line(line)
    if line[0] in "*@" and line.endswith(";"):
        body = line[1:-1]
        if line[0] == "@":
            body = body[12:]  # strip 48-bit MLAT counter
        if len(body) in (14, 28) and _is_hex(body):
            return Frame(body.upper())
        return None
    if "," in line:
        parts = [p.strip() for p in line.split(",")]
        try:
            ts = float(parts[0])
        except ValueError:
            return None
        if len(parts) >= 2 and len(parts[1]) in (14, 28) and _is_hex(parts[1]):
            rssi = None
            if len(parts) >= 3 and parts[2]:
                try:
                    rssi = float(parts[2])
                except ValueError:
                    rssi = None
            return Frame(parts[1].upper(), ts, rssi)
        return None
    if len(line) in (14, 28) and _is_hex(line):
        return Frame(line.upper())
    return None


# --------------------------------------------------------------------------- SBS


def _int(s: str) -> int | None:
    try:
        return int(float(s))
    except (TypeError, ValueError):
        return None


def _float(s: str) -> float | None:
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def parse_sbs_line(line: str) -> Decoded | None:
    p = line.strip().split(",")
    if len(p) < 11 or p[0] != "MSG":
        return None
    icao = p[4].strip().upper()
    if len(icao) != 6 or not _is_hex(icao):
        return None
    p += [""] * (22 - len(p))
    fields: dict = {}
    if p[10].strip():
        fields["callsign"] = p[10].strip()
    for idx, key, conv in (
        (11, "altitude", _int),
        (12, "speed", _float),
        (13, "heading", _float),
        (14, "lat", _float),
        (15, "lon", _float),
        (16, "vertical_rate", _int),
    ):
        val = conv(p[idx])
        if val is not None:
            fields[key] = val
    if p[17].strip():
        fields["squawk"] = p[17].strip().zfill(4)
    if p[19].strip() in ("-1", "1"):
        fields["emergency"] = True
    if p[21].strip() in ("-1", "1"):
        fields["on_ground"] = True
    elif p[21].strip() == "0":
        fields["on_ground"] = False
    return Decoded(icao, None, fields)


# --------------------------------------------------------------------------- Beast

_BEAST_LEN = {0x31: 2, 0x32: 7, 0x33: 14}


class BeastDecoder:
    """Incremental decoder for the Beast binary protocol."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, data: bytes) -> list[Frame]:
        self._buf.extend(data)
        out: list[Frame] = []
        buf = self._buf
        i = 0
        n = len(buf)
        while True:
            start = buf.find(0x1A, i)
            if start < 0 or start + 1 >= n:
                i = start if start >= 0 else n
                break
            mtype = buf[start + 1]
            if mtype not in _BEAST_LEN:
                i = start + 1
                continue
            need = 6 + 1 + _BEAST_LEN[mtype]
            payload = bytearray()
            j = start + 2
            ok = True
            while len(payload) < need:
                if j >= n:
                    ok = False
                    break
                b = buf[j]
                if b == 0x1A:
                    if j + 1 >= n:
                        ok = False
                        break
                    if buf[j + 1] == 0x1A:
                        payload.append(0x1A)
                        j += 2
                        continue
                    # unescaped 0x1A => start of a new frame; this one is broken
                    break
                payload.append(b)
                j += 1
            if not ok:
                i = start
                break
            if len(payload) < need:
                i = j
                continue
            i = j
            if mtype == 0x31:
                continue  # Mode A/C: not useful for identification
            sig = payload[6]
            rssi = 10 * math.log10(max(sig, 1) ** 2 / 255.0**2) if sig else None
            out.append(Frame(bytes(payload[7:]).hex().upper(), None, round(rssi, 1) if rssi is not None else None))
        del buf[:i]
        return out


def beast_encode(msg_hex: str, signal: int = 128, mlat: int = 0) -> bytes:
    """Build a Beast frame (used for tests / simulator output)."""
    data = bytes.fromhex(msg_hex)
    mtype = 0x33 if len(data) == 14 else 0x32
    body = mlat.to_bytes(6, "big") + bytes([signal]) + data
    return b"\x1a" + bytes([mtype]) + body.replace(b"\x1a", b"\x1a\x1a")


def now() -> float:
    return time.time()
