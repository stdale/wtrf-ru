"""Range / bearing / elevation from the observer to an aircraft."""

from __future__ import annotations

import math
from dataclasses import dataclass

EARTH_RADIUS_M = 6371008.8
FT_TO_M = 0.3048
M_TO_NM = 1 / 1852.0

_COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
            "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]


@dataclass
class RangeBearing:
    ground_m: float
    slant_m: float | None
    bearing_deg: float
    elevation_deg: float | None

    @property
    def ground_km(self) -> float:
        return self.ground_m / 1000.0

    @property
    def ground_nm(self) -> float:
        return self.ground_m * M_TO_NM

    @property
    def compass(self) -> str:
        return compass_point(self.bearing_deg)


def compass_point(bearing: float) -> str:
    return _COMPASS[int((bearing % 360) / 22.5 + 0.5) % 16]


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def initial_bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0


def range_bearing(
    obs_lat: float,
    obs_lon: float,
    obs_alt_m: float | None,
    ac_lat: float,
    ac_lon: float,
    ac_alt_ft: float | None,
) -> RangeBearing:
    ground = haversine_m(obs_lat, obs_lon, ac_lat, ac_lon)
    brg = initial_bearing(obs_lat, obs_lon, ac_lat, ac_lon)
    slant = elev = None
    if ac_alt_ft is not None:
        h = ac_alt_ft * FT_TO_M - (obs_alt_m or 0.0)
        # Account for earth curvature when computing elevation angle.
        theta = ground / EARTH_RADIUS_M
        r1 = EARTH_RADIUS_M + (obs_alt_m or 0.0)
        r2 = EARTH_RADIUS_M + ac_alt_ft * FT_TO_M
        slant = math.sqrt(max(0.0, r1 * r1 + r2 * r2 - 2 * r1 * r2 * math.cos(theta)))
        if slant > 0:
            elev = math.degrees(math.asin(max(-1.0, min(1.0, (r2 * math.cos(theta) - r1) / slant))))
        else:
            elev = 90.0 if h > 0 else 0.0
    return RangeBearing(ground, slant, brg, elev)


def destination(lat: float, lon: float, bearing_deg: float, dist_m: float) -> tuple[float, float]:
    """Point at a given bearing and distance (used by the simulator)."""
    d = dist_m / EARTH_RADIUS_M
    b = math.radians(bearing_deg)
    p1, l1 = math.radians(lat), math.radians(lon)
    p2 = math.asin(math.sin(p1) * math.cos(d) + math.cos(p1) * math.sin(d) * math.cos(b))
    l2 = l1 + math.atan2(math.sin(b) * math.sin(d) * math.cos(p1), math.cos(d) - math.sin(p1) * math.sin(p2))
    return math.degrees(p2), (math.degrees(l2) + 540) % 360 - 180


def radio_horizon_m(obs_alt_m: float, ac_alt_ft: float) -> float:
    """Approximate max line-of-sight range (4/3 earth model)."""
    k = 4.0 / 3.0
    re = EARTH_RADIUS_M * k
    return math.sqrt(2 * re * max(obs_alt_m, 0)) + math.sqrt(2 * re * max(ac_alt_ft * FT_TO_M, 0))
