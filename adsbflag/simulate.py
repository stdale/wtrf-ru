"""Synthetic ADS-B traffic: encoders + a simulated source for demos and tests."""

from __future__ import annotations

import math
import random
import threading
import time
from dataclasses import dataclass

from . import cpr, geo, modes
from .sources.formats import Frame

_CHARS = {c: i for i, c in enumerate(modes._CALLSIGN_CHARS) if c != "#"}


def _frame(df: int, ca: int, icao: str, me: int) -> str:
    head = (df << 3 | ca).to_bytes(1, "big") + bytes.fromhex(icao) + me.to_bytes(7, "big")
    return (head + modes.crc_compute(head).to_bytes(3, "big")).hex().upper()


def encode_identification(icao: str, callsign: str, category: int = 3, tc: int = 4) -> str:
    me = (tc << 51) | (category << 48)
    cs = (callsign.upper() + " " * 8)[:8]
    for i, ch in enumerate(cs):
        me |= _CHARS.get(ch, 32) << (42 - 6 * i)
    return _frame(17, 5, icao, me)


def encode_altitude12(alt_ft: int) -> int:
    n = int(round((alt_ft + 1000) / 25))
    n = max(0, min(n, 0x7FF))
    # 11 bits -> insert Q=1 at position 8 of 12 (bit index 4 from LSB)
    return ((n & 0x7F0) << 1) | 0x10 | (n & 0xF)


def encode_position(icao: str, lat: float, lon: float, alt_ft: int, odd: bool, tc: int = 11) -> str:
    yz, xz = cpr.encode(lat, lon, odd)
    me = (tc << 51) | (encode_altitude12(alt_ft) << 36) | (int(odd) << 34) | (yz << 17) | xz
    return _frame(17, 5, icao, me)


def encode_velocity(icao: str, speed_kt: float, heading: float, vr_fpm: int = 0) -> str:
    vx = speed_kt * math.sin(math.radians(heading))
    vy = speed_kt * math.cos(math.radians(heading))
    dew, vew = int(vx < 0), min(int(round(abs(vx))) + 1, 1023)
    dns, vns = int(vy < 0), min(int(round(abs(vy))) + 1, 1023)
    svr, vr = int(vr_fpm < 0), min(int(round(abs(vr_fpm) / 64)) + 1, 511)
    me = (19 << 51) | (1 << 48) | (dew << 42) | (vew << 32) | (dns << 31) | (vns << 21) | (svr << 19) | (vr << 10)
    return _frame(17, 5, icao, me)


def encode_df11(icao: str) -> str:
    head = bytes([(11 << 3) | 5]) + bytes.fromhex(icao)
    return (head + modes.crc_compute(head).to_bytes(3, "big")).hex().upper()


@dataclass
class SimAircraft:
    icao: str
    callsign: str | None
    lat: float
    lon: float
    alt: int
    speed: float
    heading: float
    vr: int = 0
    adsb: bool = True


def default_fleet(obs_lat: float, obs_lon: float, seed: int = 1) -> list[SimAircraft]:
    rng = random.Random(seed)

    def at(brg, km):
        return geo.destination(obs_lat, obs_lon, brg, km * 1000)

    fleet = []
    # Real, publicly registered addresses (should be ignored after lookup)
    for icao, cs in (("4840D6", "KLM1023"), ("A835AF", "UAL123"), ("C06F86", "ACA855"), ("400F01", "BAW77")):
        lat, lon = at(rng.uniform(0, 360), rng.uniform(20, 150))
        fleet.append(SimAircraft(icao, cs, lat, lon, rng.randrange(8000, 39000, 100), rng.uniform(250, 480),
                                 rng.uniform(0, 360)))
    # Addresses with no public record (should be flagged)
    for icao, cs in (("AE5F2A", "RCH4521"), ("F0A001", None), ("43C7D9", None)):
        lat, lon = at(rng.uniform(0, 360), rng.uniform(10, 120))
        fleet.append(SimAircraft(icao, cs, lat, lon, rng.randrange(1500, 30000, 100), rng.uniform(120, 420),
                                 rng.uniform(0, 360)))
    return fleet


class SimSource:
    name = "sim"

    def __init__(self, obs_lat: float = 37.6213, obs_lon: float = -122.3790, seed: int = 1, speed: float = 1.0,
                 duration: float | None = None, fleet: list[SimAircraft] | None = None) -> None:
        self.obs_lat, self.obs_lon = obs_lat, obs_lon
        self.seed, self.speed, self.duration = seed, speed, duration
        self.fleet = fleet

    def frames(self, start: float, seconds: float, step: float = 0.5):
        fleet = self.fleet or default_fleet(self.obs_lat, self.obs_lon, self.seed)
        rng = random.Random(self.seed)
        t = 0.0
        tick = 0
        while t < seconds:
            out = []
            for ac in fleet:
                dist = ac.speed * 0.514444 * step
                ac.lat, ac.lon = geo.destination(ac.lat, ac.lon, ac.heading, dist)
                ac.alt = max(0, int(ac.alt + ac.vr * step / 60))
                ts = start + t + rng.uniform(0, step)
                rssi = round(rng.uniform(-30, -5), 1)
                out.append(Frame(encode_position(ac.icao, ac.lat, ac.lon, ac.alt, odd=bool(tick % 2)), ts, rssi))
                if tick % 4 == 0:
                    out.append(Frame(encode_velocity(ac.icao, ac.speed, ac.heading, ac.vr), ts + 0.01, rssi))
                if tick % 10 == 0 and ac.callsign:
                    out.append(Frame(encode_identification(ac.icao, ac.callsign), ts + 0.02, rssi))
                if tick % 6 == 0:
                    out.append(Frame(encode_df11(ac.icao), ts + 0.03, rssi))
            out.sort(key=lambda f: f.timestamp)
            yield from out
            t += step
            tick += 1

    def run(self, emit, stop: threading.Event) -> None:
        start = time.time()
        for fr in self.frames(start, self.duration or 10 ** 9):
            if stop.is_set():
                return
            delay = start + (fr.timestamp - start) / self.speed - time.time()
            if delay > 0:
                stop.wait(delay)
            emit(fr)


def write_recording(path: str, seconds: float = 120.0, **kw) -> int:
    """Write a replayable CSV recording (``ts,hex,rssi``)."""
    src = SimSource(**kw)
    n = 0
    with open(path, "w", encoding="utf-8") as f:
        f.write("# adsbflag synthetic recording: unix_ts,hex,rssi\n")
        for fr in src.frames(1_764_000_000.0, seconds):
            f.write(f"{fr.timestamp:.3f},{fr.hex},{fr.rssi}\n")
            n += 1
    return n
