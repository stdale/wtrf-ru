"""Mode S / ADS-B (1090 MHz Extended Squitter) message decoding.

Pure Python, no third-party dependencies, so it runs anywhere Python 3.11+
runs (macOS, Windows, Linux, x86 and ARM).

References: ICAO Annex 10 Vol IV, DO-260B, and "The 1090 Megahertz Riddle"
(Junzi Sun), whose published test vectors are used in tests/test_modes.py.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

# --------------------------------------------------------------------------
# CRC
# --------------------------------------------------------------------------

_GENERATOR = 0xFFF409  # Mode S 24-bit parity polynomial (without leading x^24)


def _build_crc_table() -> list[int]:
    table = []
    for byte in range(256):
        crc = byte << 16
        for _ in range(8):
            crc <<= 1
            if crc & 0x1000000:
                crc ^= 0x1FFF409
        table.append(crc & 0xFFFFFF)
    return table


_CRC_TABLE = _build_crc_table()


def crc_remainder(data: bytes) -> int:
    """Return the 24-bit CRC remainder over the whole message.

    For DF11/17/18 a valid message gives 0 (DF11 may carry an interrogator
    id in the low 7 bits).  For DF0/4/5/16/20/21 the remainder equals the
    transponder's ICAO address (address/parity field).
    """
    crc = 0
    for b in data[:-3]:
        crc = ((crc << 8) & 0xFFFFFF) ^ _CRC_TABLE[((crc >> 16) ^ b) & 0xFF]
    parity = (data[-3] << 16) | (data[-2] << 8) | data[-1]
    return crc ^ parity


def crc_compute(payload: bytes) -> int:
    """Return the parity to append to ``payload`` (message minus last 3 bytes)."""
    return crc_remainder(payload + b"\x00\x00\x00")


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

_CALLSIGN_CHARS = "#ABCDEFGHIJKLMNOPQRSTUVWXYZ##### ###############0123456789######"


def bits(value: int, total: int, start: int, length: int) -> int:
    """Extract ``length`` bits starting at 1-indexed bit ``start`` of a ``total``-bit int."""
    shift = total - (start - 1) - length
    return (value >> shift) & ((1 << length) - 1)


def _gray_to_int(n: int) -> int:
    n ^= n >> 8
    n ^= n >> 4
    n ^= n >> 2
    n ^= n >> 1
    return n


def _gillham_to_alt(ac13: int) -> int | None:
    """Decode a 13-bit Gillham (Mode C) altitude code with M=0, Q=0 layout.

    Layout (MSB first): C1 A1 C2 A2 C4 A4 M B1 Q/D1 B2 D2 B4 D4
    """
    b = [(ac13 >> (12 - i)) & 1 for i in range(13)]
    C1, A1, C2, A2, C4, A4, _M, B1, _D1, B2, D2, B4, D4 = b
    g500 = (D2 << 7) | (D4 << 6) | (A1 << 5) | (A2 << 4) | (A4 << 3) | (B1 << 2) | (B2 << 1) | B4
    g100 = (C1 << 2) | (C2 << 1) | C4
    n500 = _gray_to_int(g500)
    n100 = _gray_to_int(g100)
    if n100 in (0, 5, 6):
        return None
    if n100 == 7:
        n100 = 5
    if n500 % 2:
        n100 = 6 - n100
    return n500 * 500 + n100 * 100 - 1300


def decode_ac13(ac13: int) -> int | None:
    """Altitude (ft) from the 13-bit AC field of DF0/4/16/20."""
    if ac13 == 0:
        return None
    m_bit = (ac13 >> 6) & 1
    q_bit = (ac13 >> 4) & 1
    if m_bit:
        # Metric altitude: rarely used, not supported.
        return None
    if q_bit:
        n = ((ac13 & 0x1F80) >> 2) | ((ac13 & 0x0020) >> 1) | (ac13 & 0x000F)
        return n * 25 - 1000
    return _gillham_to_alt(ac13)


def decode_ac12(ac12: int) -> int | None:
    """Altitude (ft) from the 12-bit field of an airborne position (ME bits 9-20)."""
    if ac12 == 0:
        return None
    # Re-insert M=0 at position 7 to obtain the 13-bit layout.
    ac13 = ((ac12 & 0xFC0) << 1) | (ac12 & 0x3F)
    return decode_ac13(ac13)


def decode_squawk(id13: int) -> str:
    """4-digit octal squawk from the 13-bit identity field (DF5/21)."""
    b = [(id13 >> (12 - i)) & 1 for i in range(13)]
    C1, A1, C2, A2, C4, A4, _X, B1, D1, B2, D2, B4, D4 = b
    a = A4 * 4 + A2 * 2 + A1
    bb = B4 * 4 + B2 * 2 + B1
    c = C4 * 4 + C2 * 2 + C1
    d = D4 * 4 + D2 * 2 + D1
    return f"{a}{bb}{c}{d}"


def decode_callsign(me: int) -> str:
    chars = []
    for i in range(8):
        idx = bits(me, 56, 9 + 6 * i, 6)
        chars.append(_CALLSIGN_CHARS[idx])
    return "".join(chars).replace("#", "").strip()


# --------------------------------------------------------------------------
# Decoded message
# --------------------------------------------------------------------------


@dataclass
class ModeSMessage:
    raw: str  # hex string, upper case
    df: int
    icao: str | None = None  # 6 hex chars
    crc_ok: bool = False  # True when the address/parity was verifiable on its own
    timestamp: float = 0.0  # unix seconds (receive time)
    rssi: float | None = None  # dBFS if known
    tc: int | None = None
    callsign: str | None = None
    category: int | None = None
    altitude: int | None = None  # ft
    altitude_gnss: bool = False
    squawk: str | None = None
    # CPR (position) fields
    cpr_odd: int | None = None
    cpr_lat: int | None = None
    cpr_lon: int | None = None
    surface: bool = False
    # velocity
    speed: float | None = None  # kt
    heading: float | None = None  # deg true
    speed_type: str | None = None  # "GS", "TAS", "IAS"
    vertical_rate: int | None = None  # ft/min
    on_ground: bool | None = None
    emergency: bool = False
    extra: dict = field(default_factory=dict)


def parse_hex(msg_hex: str) -> bytes | None:
    msg_hex = msg_hex.strip()
    if len(msg_hex) not in (14, 28):
        return None
    try:
        return bytes.fromhex(msg_hex)
    except ValueError:
        return None


def decode(msg_hex: str, timestamp: float = 0.0, rssi: float | None = None) -> ModeSMessage | None:
    """Decode a Mode S frame given as a hex string (56 or 112 bits)."""
    data = parse_hex(msg_hex)
    if data is None:
        return None
    nbits = len(data) * 8
    value = int.from_bytes(data, "big")
    df = value >> (nbits - 5)
    if df >= 24:
        df = 24  # DF24 (Comm-D) uses only 2 bits
    expected_bits = 112 if df >= 16 else 56
    if nbits != expected_bits:
        return None

    msg = ModeSMessage(raw=msg_hex.upper(), df=df, timestamp=timestamp, rssi=rssi)
    rem = crc_remainder(data)

    if df in (17, 18):
        if rem != 0:
            return None
        msg.crc_ok = True
        msg.icao = f"{bits(value, 112, 9, 24):06X}"
        if df == 18:
            cf = bits(value, 112, 6, 3)
            # CF 0 = ADS-B from non-transponder device with ICAO address;
            # CF 1 uses anonymous/non-ICAO address; CF 2..: TIS-B / ADS-R.
            msg.extra["cf"] = cf
            if cf not in (0, 6):
                msg.extra["non_icao"] = cf in (1, 5)
                msg.extra["tisb"] = cf in (2, 3, 5)
        me = bits(value, 112, 33, 56)
        _decode_me(msg, me)
        ca = bits(value, 112, 6, 3)
        if df == 17:
            if ca == 4:
                msg.on_ground = True
            elif ca == 5:
                msg.on_ground = False
        return msg

    if df == 11:
        # All-call reply: CRC is XORed with interrogator id (low 7 bits).
        if rem & ~0x7F:
            return None
        msg.crc_ok = rem == 0
        msg.icao = f"{bits(value, 56, 9, 24):06X}"
        msg.extra["iid"] = rem
        return msg

    if df in (0, 4, 5, 16, 20, 21):
        # Address/parity: the remainder *is* the address, unverifiable alone.
        msg.icao = f"{rem:06X}"
        msg.crc_ok = False
        if df in (0, 4, 16, 20):
            msg.altitude = decode_ac13(bits(value, nbits, 20, 13))
        if df in (5, 21):
            msg.squawk = decode_squawk(bits(value, nbits, 20, 13))
            msg.emergency = msg.squawk in ("7500", "7600", "7700")
        if df in (4, 5, 20, 21):
            fs = bits(value, nbits, 6, 3)
            if fs in (1, 3):
                msg.on_ground = False
            elif fs == 0:
                msg.on_ground = None
            if fs in (2, 3, 4):
                msg.extra["alert"] = True
        if df in (20, 21):
            mb = bits(value, 112, 33, 56)
            if (mb >> 48) == 0x20:  # BDS 2,0 aircraft identification
                msg.callsign = decode_callsign(mb) or None
        return msg

    # Other DFs are not useful here.
    msg.extra["unhandled"] = True
    return msg


def _decode_me(msg: ModeSMessage, me: int) -> None:
    tc = me >> 51
    msg.tc = tc
    if 1 <= tc <= 4:
        msg.category = ((tc - 1) << 3) | ((me >> 48) & 0x7)
        msg.callsign = decode_callsign(me) or None
    elif 5 <= tc <= 8:
        msg.surface = True
        msg.on_ground = True
        mov = bits(me, 56, 6, 7)
        msg.speed = _surface_speed(mov)
        msg.speed_type = "GS"
        if bits(me, 56, 13, 1):
            msg.heading = bits(me, 56, 14, 7) * 360.0 / 128.0
        msg.cpr_odd = bits(me, 56, 22, 1)
        msg.cpr_lat = bits(me, 56, 23, 17)
        msg.cpr_lon = bits(me, 56, 40, 17)
    elif 9 <= tc <= 18 or 20 <= tc <= 22:
        ac12 = bits(me, 56, 9, 12)
        if tc <= 18:
            msg.altitude = decode_ac12(ac12)
        else:
            msg.altitude = int(ac12 * 3.28084) if ac12 else None  # GNSS height in metres
            msg.altitude_gnss = True
        msg.cpr_odd = bits(me, 56, 22, 1)
        msg.cpr_lat = bits(me, 56, 23, 17)
        msg.cpr_lon = bits(me, 56, 40, 17)
        msg.on_ground = False
    elif tc == 19:
        _decode_velocity(msg, me)
    elif tc == 28:
        subtype = bits(me, 56, 6, 3)
        if subtype == 1:
            es = bits(me, 56, 9, 3)
            msg.extra["emergency_state"] = es
            msg.emergency = es != 0
            msg.squawk = decode_squawk(bits(me, 56, 12, 13))


def _surface_speed(mov: int) -> float | None:
    if mov == 0 or mov > 124:
        return None
    if mov == 1:
        return 0.0
    table = [
        (2, 8, 0.125, 0.125),
        (9, 12, 1.0, 0.25),
        (13, 38, 2.0, 0.5),
        (39, 93, 15.0, 1.0),
        (94, 108, 70.0, 2.0),
        (109, 123, 100.0, 5.0),
    ]
    for lo, hi, base, step in table:
        if lo <= mov <= hi:
            return base + (mov - lo) * step
    return 175.0


def _decode_velocity(msg: ModeSMessage, me: int) -> None:
    subtype = bits(me, 56, 6, 3)
    if subtype in (1, 2):
        mult = 1 if subtype == 1 else 4
        dew, vew = bits(me, 56, 14, 1), bits(me, 56, 15, 10)
        dns, vns = bits(me, 56, 25, 1), bits(me, 56, 26, 10)
        if vew == 0 or vns == 0:
            return
        vx = (vew - 1) * mult * (-1 if dew else 1)
        vy = (vns - 1) * mult * (-1 if dns else 1)
        msg.speed = round(math.hypot(vx, vy), 1)
        msg.heading = round(math.degrees(math.atan2(vx, vy)) % 360.0, 2)
        msg.speed_type = "GS"
    elif subtype in (3, 4):
        mult = 1 if subtype == 3 else 4
        if bits(me, 56, 14, 1):
            msg.heading = round(bits(me, 56, 15, 10) * 360.0 / 1024.0, 2)
        aspd = bits(me, 56, 26, 10)
        if aspd:
            msg.speed = float((aspd - 1) * mult)
            msg.speed_type = "TAS" if bits(me, 56, 25, 1) else "IAS"
    else:
        return
    vr_sign, vr = bits(me, 56, 37, 1), bits(me, 56, 38, 9)
    if vr:
        msg.vertical_rate = (vr - 1) * 64 * (-1 if vr_sign else 1)
