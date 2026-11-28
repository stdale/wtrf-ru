"""Compact Position Reporting (CPR) decoding for ADS-B positions."""

from __future__ import annotations

import math

_NZ = 15
_CPR_MAX = 131072.0  # 2^17


def _build_nl_table() -> list[tuple[float, int]]:
    # Transition latitudes: NL changes value at these latitudes.
    table = []
    for nl in range(59, 1, -1):
        a = 1 - math.cos(math.pi / (2 * _NZ))
        b = 1 - math.cos(2 * math.pi / nl)
        lat = math.degrees(math.acos(math.sqrt(a / b)))
        table.append((lat, nl))
    return table


_NL_TABLE = _build_nl_table()


def nl(lat: float) -> int:
    """Number of longitude zones at a given latitude."""
    lat = abs(lat)
    if lat == 0:
        return 59
    if lat >= 87:
        return 2 if lat == 87 else 1
    for transition, value in _NL_TABLE:
        if lat < transition:
            return value
    return 1


def _mod(a: float, b: float) -> float:
    return a - b * math.floor(a / b)


def airborne_global(
    even_lat: int, even_lon: int, odd_lat: int, odd_lon: int, newest_is_odd: bool
) -> tuple[float, float] | None:
    """Globally unambiguous position from one even and one odd airborne frame.

    The two frames must be no more than ~10 s apart (caller enforces this).
    """
    lat_e = even_lat / _CPR_MAX
    lat_o = odd_lat / _CPR_MAX
    lon_e = even_lon / _CPR_MAX
    lon_o = odd_lon / _CPR_MAX

    j = math.floor(59 * lat_e - 60 * lat_o + 0.5)
    rlat_e = (360.0 / 60) * (_mod(j, 60) + lat_e)
    rlat_o = (360.0 / 59) * (_mod(j, 59) + lat_o)
    if rlat_e >= 270:
        rlat_e -= 360
    if rlat_o >= 270:
        rlat_o -= 360
    if not (-90 <= rlat_e <= 90 and -90 <= rlat_o <= 90):
        return None
    if nl(rlat_e) != nl(rlat_o):
        return None  # frames straddle a zone boundary; wait for more

    if newest_is_odd:
        lat = rlat_o
        n = nl(lat)
        ni = max(n - 1, 1)
        m = math.floor(lon_e * (n - 1) - lon_o * n + 0.5)
        lon = (360.0 / ni) * (_mod(m, ni) + lon_o)
    else:
        lat = rlat_e
        n = nl(lat)
        ni = max(n, 1)
        m = math.floor(lon_e * (n - 1) - lon_o * n + 0.5)
        lon = (360.0 / ni) * (_mod(m, ni) + lon_e)
    if lon >= 180:
        lon -= 360
    return round(lat, 6), round(lon, 6)


def local(
    cpr_lat: int, cpr_lon: int, odd: bool, ref_lat: float, ref_lon: float, surface: bool = False
) -> tuple[float, float]:
    """Locally unambiguous position relative to a reference point.

    Valid if the aircraft is within ~180 NM (airborne) or ~45 NM (surface)
    of the reference.
    """
    span = 90.0 if surface else 360.0
    i = 1 if odd else 0
    lat_c = cpr_lat / _CPR_MAX
    lon_c = cpr_lon / _CPR_MAX
    d_lat = span / (60 - i)
    j = math.floor(ref_lat / d_lat) + math.floor(0.5 + _mod(ref_lat, d_lat) / d_lat - lat_c)
    lat = d_lat * (j + lat_c)
    n = nl(lat) - i
    d_lon = span / max(n, 1)
    m = math.floor(ref_lon / d_lon) + math.floor(0.5 + _mod(ref_lon, d_lon) / d_lon - lon_c)
    lon = d_lon * (m + lon_c)
    if lon >= 180:
        lon -= 360
    return round(lat, 6), round(lon, 6)


def encode(lat: float, lon: float, odd: bool, surface: bool = False) -> tuple[int, int]:
    """CPR-encode a position (used by the simulator and tests)."""
    span = 90.0 if surface else 360.0
    i = 1 if odd else 0
    d_lat = span / (60 - i)
    yz = math.floor(_CPR_MAX * _mod(lat, d_lat) / d_lat + 0.5)
    rlat = d_lat * (yz / _CPR_MAX + math.floor(lat / d_lat))
    n = nl(rlat) - i
    d_lon = span / max(n, 1)
    xz = math.floor(_CPR_MAX * _mod(lon, d_lon) / d_lon + 0.5)
    return int(yz) & 0x1FFFF, int(xz) & 0x1FFFF
