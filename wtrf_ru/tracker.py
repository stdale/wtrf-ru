"""Aircraft state tracking built from decoded Mode S messages."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from . import cpr, geo, modes

GLOBAL_PAIR_MAX_AGE = 10.0  # s between even/odd frames for global CPR decoding
LOCAL_REF_MAX_AGE = 30.0  # s a previous position may serve as local reference
CONFIRM_TTL = 120.0  # s an address stays "confirmed" after a verifiable message
MAX_PLAUSIBLE_SPEED_KT = 1500.0


@dataclass
class Observer:
    lat: float
    lon: float
    alt_m: float | None = None
    source: str = "manual"  # "manual" | "gps" | "gpsd"
    fix_time: float = 0.0


@dataclass
class Aircraft:
    icao: str
    first_seen: float
    last_seen: float
    messages: int = 0
    verified_messages: int = 0  # DF11/17/18 with good CRC
    callsign: str | None = None
    callsigns: set[str] = field(default_factory=set)
    squawk: str | None = None
    category: int | None = None
    altitude: int | None = None
    speed: float | None = None
    speed_type: str | None = None
    heading: float | None = None
    vertical_rate: int | None = None
    on_ground: bool | None = None
    lat: float | None = None
    lon: float | None = None
    position_time: float = 0.0
    position_count: int = 0
    rssi: float | None = None
    adsb: bool = False  # heard DF17/18 extended squitter
    non_icao: bool = False  # DF18 anonymous / TIS-B address, not a real ICAO address
    emergency: bool = False
    dfs: set[int] = field(default_factory=set)
    # range/bearing from observer (latest)
    range_m: float | None = None
    bearing: float | None = None
    elevation: float | None = None
    min_range_m: float | None = None
    min_range_bearing: float | None = None
    min_range_time: float | None = None
    # lookup state (set by the app)
    lookup_status: str = "pending"  # pending|known|unknown|error|skipped
    lookup_info: dict | None = None
    flagged: bool = False
    # internal CPR state: parity -> (lat_cpr, lon_cpr, timestamp, surface)
    _cpr: dict = field(default_factory=dict, repr=False)

    def to_dict(self) -> dict:
        d = {k: v for k, v in self.__dict__.items() if not k.startswith("_")}
        d["callsigns"] = sorted(self.callsigns)
        d["dfs"] = sorted(self.dfs)
        if self.bearing is not None:
            d["compass"] = geo.compass_point(self.bearing)
        return d


EventCallback = Callable[[str, Aircraft], None]


class Tracker:
    """Keeps per-aircraft state; thread-safe."""

    def __init__(
        self,
        observer: Observer | None = None,
        expire_after: float = 300.0,
        max_range_km: float = 650.0,
        clock: Callable[[], float] = time.time,
        data_clock: bool = False,
    ) -> None:
        self.observer = observer
        self.data_clock = data_clock  # replay: "now" is the newest message timestamp
        self.latest_ts = 0.0
        self.expire_after = expire_after
        self.max_range_m = max_range_km * 1000.0
        self.clock = clock
        self.aircraft: dict[str, Aircraft] = {}
        self._confirmed: dict[str, float] = {}
        self._listeners: list[EventCallback] = []
        self._lock = threading.RLock()
        self.stats = {"frames": 0, "decoded": 0, "rejected_unconfirmed": 0, "bad": 0, "positions": 0,
                      "positions_rejected": 0}

    # ----------------------------------------------------------------- events
    def subscribe(self, cb: EventCallback) -> None:
        self._listeners.append(cb)

    def _emit(self, event: str, ac: Aircraft) -> None:
        for cb in self._listeners:
            cb(event, ac)

    def set_observer(self, observer: Observer | None) -> None:
        with self._lock:
            self.observer = observer

    # ----------------------------------------------------------------- input
    def handle_hex(self, msg_hex: str, timestamp: float | None = None, rssi: float | None = None) -> Aircraft | None:
        ts = self.clock() if timestamp is None else timestamp
        with self._lock:
            self.stats["frames"] += 1
            msg = modes.decode(msg_hex, ts, rssi)
            if msg is None or msg.icao is None or msg.extra.get("unhandled"):
                self.stats["bad"] += 1
                return None
            return self.handle_message(msg)

    def handle_message(self, msg: modes.ModeSMessage) -> Aircraft | None:
        with self._lock:
            ts = msg.timestamp or self.clock()
            self.latest_ts = max(self.latest_ts, ts)
            if msg.crc_ok or msg.df == 11:
                self._confirmed[msg.icao] = ts
            elif ts - self._confirmed.get(msg.icao, -1e18) > CONFIRM_TTL:
                # Address/parity replies whose address we have never verified:
                # most likely a corrupted frame -> would create phantom aircraft.
                self.stats["rejected_unconfirmed"] += 1
                return None
            self.stats["decoded"] += 1

            ac = self.aircraft.get(msg.icao)
            new = ac is None
            if new:
                ac = Aircraft(icao=msg.icao, first_seen=ts, last_seen=ts)
                self.aircraft[msg.icao] = ac
            ac.last_seen = max(ac.last_seen, ts)
            ac.messages += 1
            ac.dfs.add(msg.df)
            if msg.crc_ok or msg.df == 11:
                ac.verified_messages += 1
            if msg.df in (17, 18):
                ac.adsb = True
            if msg.extra.get("non_icao") or msg.extra.get("tisb"):
                ac.non_icao = True
            if msg.rssi is not None:
                ac.rssi = msg.rssi
            if msg.callsign:
                ac.callsign = msg.callsign
                ac.callsigns.add(msg.callsign)
            if msg.category is not None:
                ac.category = msg.category
            if msg.squawk:
                ac.squawk = msg.squawk
            if msg.emergency:
                ac.emergency = True
            if msg.altitude is not None and not msg.altitude_gnss:
                ac.altitude = msg.altitude
            elif msg.altitude is not None and ac.altitude is None:
                ac.altitude = msg.altitude
            if msg.speed is not None:
                ac.speed, ac.speed_type = msg.speed, msg.speed_type
            if msg.heading is not None:
                ac.heading = msg.heading
            if msg.vertical_rate is not None:
                ac.vertical_rate = msg.vertical_rate
            if msg.on_ground is not None:
                ac.on_ground = msg.on_ground
            if msg.cpr_lat is not None:
                self._update_position(ac, msg, ts)

            self._emit("new" if new else "update", ac)
            return ac

    def handle_decoded(self, icao: str, timestamp: float | None = None, **fields) -> Aircraft:
        """Accept already-decoded data (e.g. SBS/BaseStation feed)."""
        ts = self.clock() if timestamp is None else timestamp
        icao = icao.upper()
        with self._lock:
            self.latest_ts = max(self.latest_ts, ts)
            self.stats["frames"] += 1
            self.stats["decoded"] += 1
            self._confirmed[icao] = ts
            ac = self.aircraft.get(icao)
            new = ac is None
            if new:
                ac = Aircraft(icao=icao, first_seen=ts, last_seen=ts)
                self.aircraft[icao] = ac
            ac.last_seen = max(ac.last_seen, ts)
            ac.messages += 1
            ac.verified_messages += 1
            for key in ("altitude", "speed", "heading", "vertical_rate", "squawk", "on_ground"):
                if fields.get(key) is not None:
                    setattr(ac, key, fields[key])
            if fields.get("callsign"):
                ac.callsign = fields["callsign"]
                ac.callsigns.add(fields["callsign"])
            if fields.get("emergency"):
                ac.emergency = True
            if ac.squawk in ("7500", "7600", "7700"):
                ac.emergency = True
            if fields.get("lat") is not None and fields.get("lon") is not None:
                self._set_position(ac, fields["lat"], fields["lon"], ts)
            self._emit("new" if new else "update", ac)
            return ac

    # ----------------------------------------------------------------- position
    def _update_position(self, ac: Aircraft, msg: modes.ModeSMessage, ts: float) -> None:
        odd = bool(msg.cpr_odd)
        ac._cpr[odd] = (msg.cpr_lat, msg.cpr_lon, ts, msg.surface)
        pos = None
        other = ac._cpr.get(not odd)

        if not msg.surface and other and not other[3] and abs(ts - other[2]) <= GLOBAL_PAIR_MAX_AGE:
            even = ac._cpr[False]
            oddf = ac._cpr[True]
            pos = cpr.airborne_global(even[0], even[1], oddf[0], oddf[1], newest_is_odd=odd)

        if pos is None and ac.lat is not None and ts - ac.position_time <= LOCAL_REF_MAX_AGE:
            pos = cpr.local(msg.cpr_lat, msg.cpr_lon, odd, ac.lat, ac.lon, msg.surface)
        elif pos is None and msg.surface and self.observer is not None:
            pos = cpr.local(msg.cpr_lat, msg.cpr_lon, odd, self.observer.lat, self.observer.lon, True)

        if pos is not None:
            self._set_position(ac, pos[0], pos[1], ts)

    def _set_position(self, ac: Aircraft, lat: float, lon: float, ts: float) -> None:
        # plausibility vs. previous position
        if ac.lat is not None and ac.position_time and ts > ac.position_time:
            dt = ts - ac.position_time
            if dt < 60:
                dist = geo.haversine_m(ac.lat, ac.lon, lat, lon)
                if dist > MAX_PLAUSIBLE_SPEED_KT * 0.514444 * dt + 2000:
                    self.stats["positions_rejected"] += 1
                    return
        obs = self.observer
        rb = None
        if obs is not None:
            rb = geo.range_bearing(obs.lat, obs.lon, obs.alt_m, lat, lon, ac.altitude)
            if rb.ground_m > self.max_range_m:
                self.stats["positions_rejected"] += 1
                return
        ac.lat, ac.lon, ac.position_time = lat, lon, ts
        ac.position_count += 1
        self.stats["positions"] += 1
        if rb is not None:
            ac.range_m = rb.slant_m if rb.slant_m is not None else rb.ground_m
            ac.bearing = rb.bearing_deg
            ac.elevation = rb.elevation_deg
            if ac.min_range_m is None or ac.range_m < ac.min_range_m:
                ac.min_range_m, ac.min_range_bearing, ac.min_range_time = ac.range_m, rb.bearing_deg, ts

    # ----------------------------------------------------------------- maintenance
    def expire(self, now: float | None = None) -> list[Aircraft]:
        if now is None:
            now = self.latest_ts if self.data_clock else self.clock()
        gone = []
        with self._lock:
            for icao, ac in list(self.aircraft.items()):
                if now - ac.last_seen > self.expire_after:
                    gone.append(self.aircraft.pop(icao))
            for icao, t in list(self._confirmed.items()):
                if now - t > CONFIRM_TTL * 5:
                    del self._confirmed[icao]
        for ac in gone:
            self._emit("expired", ac)
        return gone

    def snapshot(self) -> list[dict]:
        with self._lock:
            return [ac.to_dict() for ac in sorted(self.aircraft.values(), key=lambda a: a.icao)]
