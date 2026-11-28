"""Offline ICAO 24-bit address helpers: allocation country and US N-number.

These are *hints* shown next to flagged aircraft; they are never treated as
"public information" on their own because an address block says nothing
about whether a specific airframe is registered.
"""

from __future__ import annotations

# (start, end, country) for the larger / commonly seen ICAO Annex 10 allocations.
_ALLOCATIONS = [
    (0x004000, 0x0043FF, "Zimbabwe"),
    (0x006000, 0x006FFF, "Mozambique"),
    (0x008000, 0x00FFFF, "South Africa"),
    (0x010000, 0x017FFF, "Egypt"),
    (0x018000, 0x01FFFF, "Libya"),
    (0x020000, 0x027FFF, "Morocco"),
    (0x028000, 0x02FFFF, "Tunisia"),
    (0x0A0000, 0x0A7FFF, "Algeria"),
    (0x0C0000, 0x0C0FFF, "Costa Rica"),
    (0x0D0000, 0x0D7FFF, "Mexico"),
    (0x0D8000, 0x0DFFFF, "Venezuela"),
    (0x0B0000, 0x0B0FFF, "Cuba"),
    (0x100000, 0x1FFFFF, "Russia"),
    (0x300000, 0x33FFFF, "Italy"),
    (0x340000, 0x37FFFF, "Spain"),
    (0x380000, 0x3BFFFF, "France"),
    (0x3C0000, 0x3FFFFF, "Germany"),
    (0x400000, 0x43FFFF, "United Kingdom"),
    (0x440000, 0x447FFF, "Austria"),
    (0x448000, 0x44FFFF, "Belgium"),
    (0x450000, 0x457FFF, "Bulgaria"),
    (0x458000, 0x45FFFF, "Denmark"),
    (0x460000, 0x467FFF, "Finland"),
    (0x468000, 0x46FFFF, "Greece"),
    (0x470000, 0x477FFF, "Hungary"),
    (0x478000, 0x47FFFF, "Norway"),
    (0x480000, 0x487FFF, "Netherlands"),
    (0x488000, 0x48FFFF, "Poland"),
    (0x490000, 0x497FFF, "Portugal"),
    (0x498000, 0x49FFFF, "Czechia"),
    (0x4A0000, 0x4A7FFF, "Romania"),
    (0x4A8000, 0x4AFFFF, "Sweden"),
    (0x4B0000, 0x4B7FFF, "Switzerland"),
    (0x4B8000, 0x4BFFFF, "Turkey"),
    (0x4C0000, 0x4C7FFF, "Serbia"),
    (0x4CA000, 0x4CAFFF, "Ireland"),
    (0x4CC000, 0x4CCFFF, "Iceland"),
    (0x4D0000, 0x4D03FF, "Luxembourg"),
    (0x500000, 0x5003FF, "San Marino"),
    (0x508000, 0x50FFFF, "Ukraine"),
    (0x700000, 0x700FFF, "Afghanistan"),
    (0x710000, 0x717FFF, "Saudi Arabia"),
    (0x718000, 0x71FFFF, "South Korea"),
    (0x720000, 0x727FFF, "North Korea"),
    (0x728000, 0x72FFFF, "Iraq"),
    (0x730000, 0x737FFF, "Iran"),
    (0x738000, 0x73FFFF, "Israel"),
    (0x740000, 0x747FFF, "Jordan"),
    (0x750000, 0x757FFF, "Malaysia"),
    (0x758000, 0x75FFFF, "Philippines"),
    (0x760000, 0x767FFF, "Pakistan"),
    (0x768000, 0x76FFFF, "Singapore"),
    (0x770000, 0x777FFF, "Sri Lanka"),
    (0x778000, 0x77FFFF, "Syria"),
    (0x780000, 0x7BFFFF, "China"),
    (0x7C0000, 0x7FFFFF, "Australia"),
    (0x800000, 0x83FFFF, "India"),
    (0x840000, 0x87FFFF, "Japan"),
    (0x880000, 0x887FFF, "Thailand"),
    (0x888000, 0x88FFFF, "Vietnam"),
    (0x896000, 0x896FFF, "United Arab Emirates"),
    (0x8A0000, 0x8A7FFF, "Indonesia"),
    (0x899000, 0x8993FF, "Taiwan"),
    (0x06A000, 0x06A3FF, "Qatar"),
    (0xA00000, 0xAFFFFF, "United States"),
    (0xADF7C8, 0xAFFFFF, "United States (non-civil block, often military)"),
    (0xC00000, 0xC3FFFF, "Canada"),
    (0xC80000, 0xC87FFF, "New Zealand"),
    (0xE00000, 0xE3FFFF, "Argentina"),
    (0xE40000, 0xE7FFFF, "Brazil"),
    (0xE80000, 0xE80FFF, "Chile"),
    (0xE84000, 0xE84FFF, "Ecuador"),
    (0xE8C000, 0xE8CFFF, "Peru"),
    (0xE94000, 0xE94FFF, "Bolivia"),
    (0xF00000, 0xF07FFF, "ICAO (temporary)"),
    (0xF09000, 0xF093FF, "ICAO (special use)"),
]


def country_for(icao: str) -> str | None:
    try:
        v = int(icao, 16)
    except ValueError:
        return None
    best = None
    for start, end, country in _ALLOCATIONS:
        if start <= v <= end and (best is None or end - start < best[1] - best[0]):
            best = (start, end, country)
    return best[2] if best else None


# --------------------------------------------------------------------------- US N-numbers

_CHARSET = "ABCDEFGHJKLMNPQRSTUVWXYZ"  # no I or O
_DIGITS = "0123456789"
_SUFFIX_SIZE = 1 + len(_CHARSET) * (1 + len(_CHARSET))  # 601
_B4 = 1 + len(_CHARSET) + len(_DIGITS)  # 35
_B3 = len(_DIGITS) * _B4 + _SUFFIX_SIZE  # 951
_B2 = len(_DIGITS) * _B3 + _SUFFIX_SIZE  # 10111
_B1 = len(_DIGITS) * _B2 + _SUFFIX_SIZE  # 101711
_US_FIRST = 0xA00001
_US_COUNT = 915399


def _suffix(offset: int) -> str:
    if offset == 0:
        return ""
    first = _CHARSET[(offset - 1) // (len(_CHARSET) + 1)]
    rem = (offset - 1) % (len(_CHARSET) + 1)
    return first if rem == 0 else first + _CHARSET[rem - 1]


def us_n_number(icao: str) -> str | None:
    """Map a US ICAO address to its N-number (algorithmic, FAA scheme)."""
    try:
        i = int(icao, 16) - _US_FIRST
    except ValueError:
        return None
    if i < 0 or i >= _US_COUNT:
        return None
    out = "N" + str(i // _B1 + 1)
    rem = i % _B1
    for bucket in (_B2, _B3):
        if rem < _SUFFIX_SIZE:
            return out + _suffix(rem)
        rem -= _SUFFIX_SIZE
        out += str(rem // bucket)
        rem %= bucket
    if rem < _SUFFIX_SIZE:
        return out + _suffix(rem)
    rem -= _SUFFIX_SIZE
    out += str(rem // _B4)
    rem %= _B4
    if rem == 0:
        return out
    return out + (_CHARSET + _DIGITS)[rem - 1]


def n_number_to_icao(n: str) -> str | None:
    """Inverse of :func:`us_n_number` (brute-force free, by structure)."""
    n = n.upper()
    if not n.startswith("N") or len(n) < 2 or len(n) > 6:
        return None
    body = n[1:]
    if not body[0].isdigit() or body[0] == "0":
        return None
    off = (int(body[0]) - 1) * _B1
    rest = body[1:]
    buckets = [_B2, _B3]
    for bucket in buckets:
        if not rest:
            return f"{_US_FIRST + off:06X}"
        if rest[0].isalpha():
            return _with_suffix(off, rest)
        off += _SUFFIX_SIZE + int(rest[0]) * bucket
        rest = rest[1:]
    if not rest:
        return f"{_US_FIRST + off:06X}"
    if rest[0].isalpha():
        return _with_suffix(off, rest)
    off += _SUFFIX_SIZE + int(rest[0]) * _B4
    rest = rest[1:]
    if not rest:
        return f"{_US_FIRST + off:06X}"
    if len(rest) != 1:
        return None
    idx = (_CHARSET + _DIGITS).find(rest)
    if idx < 0:
        return None
    return f"{_US_FIRST + off + idx + 1:06X}"


def _with_suffix(off: int, s: str) -> str | None:
    if len(s) > 2 or any(c not in _CHARSET for c in s):
        return None
    v = _CHARSET.index(s[0]) * (len(_CHARSET) + 1) + 1
    if len(s) == 2:
        v += _CHARSET.index(s[1]) + 1
    return f"{_US_FIRST + off + v:06X}"
