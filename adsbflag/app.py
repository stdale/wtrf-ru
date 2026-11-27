"""Wires sources, tracker, lookups, GPS, storage and the UI together."""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass, field

from . import geo
from .gps import Fix, GpsManager
from .lookup import (DEMO_RECORDS, AdsbdbProvider, FaaProvider, HexdbProvider, LookupOutcome, LookupService,
                     LookupWorker, OpenSkyProvider, StaticProvider)
from .sources import Decoded, Frame, open_source
from .store import Store
from .tracker import Aircraft, Observer, Tracker

log = logging.getLogger(__name__)


@dataclass
class Config:
    source: str = "sdr"
    gain: str = "max"
    ppm: int = 0
    speed: float = 0.0
    data_dir: str = ""
    lat: float | None = None
    lon: float | None = None
    alt_m: float | None = None
    gps: str = "none"  # none | auto | /dev/... | COMn | gpsd://host:port | file:path
    providers: list[str] = field(default_factory=lambda: ["faa", "adsbdb", "hexdb"])
    opensky_token: str | None = None
    offline: bool = False  # no internet lookups at all
    min_messages: int = 2  # verified messages before an address is looked up
    expire_after: float = 300.0
    max_range_km: float = 650.0
    track_interval: float = 5.0
    record: str | None = None
    web: str | None = "127.0.0.1:8080"
    status_interval: float = 10.0
    quiet: bool = False
    on_flag_command: str | None = None
    lcd: str | None = None  # auto | /dev/fbN | png:PATH  (small-screen UI, e.g. Cardputer Zero)
    keyboard: str | None = "auto"  # auto | /dev/input/eventN | none
    lcd_rotate: int = 0


def build_providers(cfg: Config) -> list:
    out: list = []
    for name in cfg.providers:
        if name == "faa":
            path = os.path.join(cfg.data_dir, "faa.sqlite3")
            if os.path.exists(path):
                from .faa import FaaDatabase

                db = FaaDatabase(path)
                if db.count():
                    out.append(FaaProvider(db))
            continue
        if name == "demo":
            out.append(StaticProvider(DEMO_RECORDS, "demo"))
            continue
        if cfg.offline:
            continue
        if name == "adsbdb":
            out.append(AdsbdbProvider())
        elif name == "hexdb":
            out.append(HexdbProvider())
        elif name == "opensky":
            out.append(OpenSkyProvider(token=cfg.opensky_token))
        else:
            log.warning("unknown provider %s ignored", name)
    if not out:
        log.warning("no lookup providers enabled: every aircraft will be flagged as unknown")
    return out


class App:
    def __init__(self, cfg: Config, providers: list | None = None) -> None:
        self.cfg = cfg
        self.store = Store(cfg.data_dir)
        observer = None
        if cfg.lat is not None and cfg.lon is not None:
            observer = Observer(cfg.lat, cfg.lon, cfg.alt_m, "manual", time.time())
        self.tracker = Tracker(observer, cfg.expire_after, cfg.max_range_km,
                               data_clock=cfg.source.startswith("file:") or os.path.exists(cfg.source))
        self.tracker.subscribe(self._on_tracker_event)
        self.providers = providers if providers is not None else build_providers(cfg)
        self.lookups = LookupService(self.providers, self.store)
        self.worker = LookupWorker(self.lookups, self._on_lookup)
        self.gps: GpsManager | None = None
        self.stop_event = threading.Event()
        self.started = time.time()
        self.last_fix: Fix | None = None
        self.counts = {"known": 0, "unknown": 0, "error": 0, "skipped": 0}
        self._last_track: dict[str, float] = {}
        self._last_persist: dict[str, float] = {}
        self._submitted: set[str] = set()
        self._record_fh = open(cfg.record, "a", encoding="utf-8") if cfg.record else None
        self._lock = threading.Lock()
        self.recent_flags: list[dict] = []

    # ------------------------------------------------------------------ events
    def handle_item(self, item: Frame | Decoded) -> None:
        if isinstance(item, Frame):
            if self._record_fh:
                self._record_fh.write(f"{item.timestamp or time.time():.3f},{item.hex},"
                                      f"{'' if item.rssi is None else item.rssi}\n")
            self.tracker.handle_hex(item.hex, item.timestamp, item.rssi)
        else:
            self.tracker.handle_decoded(item.icao, item.timestamp, **item.fields)

    def _on_tracker_event(self, event: str, ac: Aircraft) -> None:
        if event == "expired":
            if ac.flagged:
                self.store.flag(ac, LookupOutcome(ac.icao, "unknown", [], time.time(), ac.lookup_info or {}),
                                self.tracker.observer)
                self.store.log_event("lost", {"icao": ac.icao, "callsign": ac.callsign,
                                              "min_range_km": _km(ac.min_range_m)})
            self._submitted.discard(ac.icao)
            self._last_track.pop(ac.icao, None)
            return
        if ac.lookup_status == "pending" and ac.icao not in self._submitted:
            if ac.non_icao:
                ac.lookup_status = "skipped"
                self.counts["skipped"] += 1
                return
            if ac.verified_messages >= self.cfg.min_messages:
                self._submitted.add(ac.icao)
                cached = self.lookups.cached(ac.icao)
                if cached is not None:
                    self._apply(cached, ac, new_sighting=True)
                else:
                    self.worker.submit(ac.icao)
        if ac.flagged and ac.lat is not None:
            now = time.time()
            if ac.position_time - self._last_track.get(ac.icao, 0) >= self.cfg.track_interval:
                self._last_track[ac.icao] = ac.position_time
                self.store.add_track_point(ac)
            if now - self._last_persist.get(ac.icao, 0) >= 30:
                self._last_persist[ac.icao] = now
                self.store.flag(ac, LookupOutcome(ac.icao, "unknown", [], now, ac.lookup_info or {}),
                                self.tracker.observer)

    def _on_lookup(self, outcome: LookupOutcome) -> None:
        ac = self.tracker.aircraft.get(outcome.icao)
        if ac is None:
            # Gone before the answer came back: still flag from what we know.
            if outcome.status == "unknown":
                self.store.log_event("flagged_after_loss", outcome.to_dict())
            return
        with self.tracker._lock:
            self._apply(outcome, ac, new_sighting=False)

    def _apply(self, outcome: LookupOutcome, ac: Aircraft, new_sighting: bool) -> None:
        ac.lookup_info = outcome.info
        if outcome.status == "known":
            ac.lookup_status = "known"
            self.counts["known"] += 1
            return
        if outcome.status in ("error", "unchecked"):
            ac.lookup_status = outcome.status
            return
        ac.lookup_status = "unknown"
        ac.flagged = True
        self.counts["unknown"] += 1
        first = self.store.flag(ac, outcome, self.tracker.observer, new_sighting=new_sighting)
        if ac.lat is not None:
            self.store.add_track_point(ac)
        payload = {
            "icao": ac.icao, "callsign": ac.callsign, "squawk": ac.squawk, "altitude": ac.altitude,
            "range_km": _km(ac.range_m), "bearing": _r(ac.bearing),
            "compass": geo.compass_point(ac.bearing) if ac.bearing is not None else None,
            "lat": ac.lat, "lon": ac.lon, "country_hint": outcome.info.get("country_hint"),
            "n_number_hint": outcome.info.get("n_number_hint"), "first_time": first,
            "providers": {r.provider: r.status for r in outcome.results},
        }
        self.store.log_event("flagged", payload)
        with self._lock:
            self.recent_flags.insert(0, {"time": time.time(), **payload})
            del self.recent_flags[50:]
        if not self.cfg.quiet:
            where = (f"{payload['range_km']:.1f} km {payload['compass']} ({payload['bearing']:.0f}°)"
                     if payload["range_km"] is not None else "position unknown")
            print(f"\a⚑ FLAGGED {ac.icao} {ac.callsign or ''} alt {ac.altitude or '?'} ft, {where}, "
                  f"hint: {payload['country_hint'] or '-'} {payload['n_number_hint'] or ''}", flush=True)
        if self.cfg.on_flag_command:
            self._run_hook(payload)

    def _run_hook(self, payload: dict) -> None:
        import json
        import shlex
        import subprocess

        env = {**os.environ, "ADSBFLAG_EVENT": json.dumps(payload, default=str), "ADSBFLAG_ICAO": payload["icao"]}
        try:
            subprocess.Popen(shlex.split(self.cfg.on_flag_command), env=env)
        except OSError as exc:
            log.warning("on_flag_command failed: %s", exc)

    def _on_fix(self, fix: Fix, smoothed: tuple[float, float, float | None]) -> None:
        self.last_fix = fix
        lat, lon, alt = smoothed
        self.tracker.set_observer(Observer(lat, lon, alt, "gps", fix.system_time))

    # ------------------------------------------------------------------ run
    def state(self) -> dict:
        obs = self.tracker.observer
        fix = self.last_fix
        return {
            "now": time.time(),
            "uptime": time.time() - self.started,
            "source": self.cfg.source,
            "observer": obs.__dict__ if obs else None,
            "gps": {
                "status": self.gps.status if self.gps else "disabled",
                "satellites": fix.satellites if fix else None,
                "hdop": fix.hdop if fix else None,
                "clock_offset_s": round(fix.clock_offset, 3) if fix and fix.clock_offset is not None else None,
            },
            "stats": {**self.tracker.stats, **self.counts, "lookup_pending": self.worker.pending(),
                      **{f"lookup_{k}": v for k, v in self.lookups.stats.items()}},
            "providers": [p.name for p in self.providers],
            "aircraft": self.tracker.snapshot(),
            "recent_flags": list(self.recent_flags),
        }

    def run(self, source=None) -> None:
        cfg = self.cfg
        src = source or open_source(cfg.source, gain=cfg.gain, ppm=cfg.ppm, speed=cfg.speed)
        if hasattr(src, "obs_lat") and self.tracker.observer is not None:
            src.obs_lat, src.obs_lon = self.tracker.observer.lat, self.tracker.observer.lon
        self.worker.start()
        if cfg.gps and cfg.gps != "none":
            self.gps = GpsManager(cfg.gps, self._on_fix)
            self.gps.start()
        web = None
        if cfg.web:
            from .web import start_web

            try:
                web = start_web(self, cfg.web)
            except OSError as exc:
                log.warning("dashboard not started on %s: %s (use --web HOST:PORT)", cfg.web, exc)
        lcd = None
        if cfg.lcd and cfg.lcd not in ("off", "none"):
            try:
                from .lcd import start_lcd

                lcd = start_lcd(self, cfg.lcd, cfg.keyboard, cfg.lcd_rotate)
            except ImportError as exc:
                log.warning("LCD UI needs Pillow (apt install python3-pil, or pip install pillow): %s", exc)
            except (OSError, RuntimeError) as exc:
                log.warning("LCD UI not started: %s", exc)
        src_done = threading.Event()

        def run_source() -> None:
            try:
                src.run(self.handle_item, self.stop_event)
            except Exception as exc:  # noqa: BLE001
                log.error("source %s failed: %s", getattr(src, "name", src), exc)
            finally:
                src_done.set()

        t = threading.Thread(target=run_source, name="source", daemon=True)
        t.start()
        log.info("reading from %s; data in %s", getattr(src, "name", cfg.source), cfg.data_dir)
        last_status = time.time()
        try:
            while not self.stop_event.is_set():
                if src_done.wait(1.0):
                    break
                self.tracker.expire()
                if not cfg.quiet and time.time() - last_status >= cfg.status_interval:
                    last_status = time.time()
                    print(self.status_line(), flush=True)
        except KeyboardInterrupt:
            pass
        finally:
            self.shutdown(web)
            t.join(timeout=6)  # let the source stop its child process (readsb / rtl_adsb)
            if lcd:
                lcd.stop()

    def drain(self, timeout: float = 30.0) -> None:
        """Wait until outstanding lookups have finished (used after replays)."""
        deadline = time.time() + timeout
        while self.worker.pending() and time.time() < deadline:
            time.sleep(0.1)

    def shutdown(self, web=None) -> None:
        self.stop_event.set()
        if not self.cfg.speed and self.cfg.source.startswith("file:"):
            self.drain()
        for ac in list(self.tracker.aircraft.values()):
            if ac.flagged:
                self.store.flag(ac, LookupOutcome(ac.icao, "unknown", [], time.time(), ac.lookup_info or {}),
                                self.tracker.observer)
        self.worker.stop()
        if self.gps:
            self.gps.stop()
        if web:
            web.shutdown()
        if self._record_fh:
            self._record_fh.close()
        if not self.cfg.quiet:
            print(self.status_line(), flush=True)

    def status_line(self) -> str:
        st = self.tracker.stats
        obs = self.tracker.observer
        loc = f"{obs.lat:.4f},{obs.lon:.4f} ({obs.source})" if obs else "no location"
        flagged_now = [a for a in self.tracker.aircraft.values() if a.flagged]
        line = (f"[{time.strftime('%H:%M:%S')}] tracking {len(self.tracker.aircraft)} aircraft | "
                f"frames {st['frames']} | known {self.counts['known']} | flagged {self.counts['unknown']} | "
                f"lookups pending {self.worker.pending()} | observer {loc}")
        for a in flagged_now:
            where = (f"{a.range_m / 1000:.1f} km {geo.compass_point(a.bearing)}" if a.range_m is not None
                     else "no position")
            line += f"\n    ⚑ {a.icao} {a.callsign or '':8} {a.altitude or '?':>6} ft  {where}"
        return line


def _km(m):
    return None if m is None else round(m / 1000.0, 2)


def _r(v):
    return None if v is None else round(v, 1)
