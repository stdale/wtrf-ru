"""SQLite persistence: lookup cache, flagged aircraft, and their tracks.

Also writes a human-readable JSON-lines event log next to the database.
"""

from __future__ import annotations

import csv
import json
import os
import sqlite3
import sys
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS lookup_cache (
    icao TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    checked_at REAL NOT NULL,
    info TEXT,
    results TEXT
);
CREATE TABLE IF NOT EXISTS flagged (
    icao TEXT PRIMARY KEY,
    first_seen REAL, last_seen REAL,
    first_flagged REAL,
    sightings INTEGER DEFAULT 1,
    callsigns TEXT, squawks TEXT,
    min_alt INTEGER, max_alt INTEGER,
    min_range_m REAL, min_range_bearing REAL, min_range_time REAL,
    last_lat REAL, last_lon REAL, last_range_m REAL, last_bearing REAL,
    messages INTEGER, positions INTEGER,
    max_rssi REAL,
    adsb INTEGER, emergency INTEGER,
    country_hint TEXT, n_number_hint TEXT,
    lookup TEXT,
    observer TEXT,
    notes TEXT
);
CREATE TABLE IF NOT EXISTS track (
    icao TEXT, ts REAL, lat REAL, lon REAL, alt INTEGER,
    range_m REAL, bearing REAL, speed REAL, heading REAL, rssi REAL
);
CREATE INDEX IF NOT EXISTS track_icao ON track(icao, ts);
"""


def default_data_dir() -> str:
    if sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    elif sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.path.expanduser("~\\AppData\\Roaming")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(base, "adsbflag")


class Store:
    def __init__(self, data_dir: str) -> None:
        os.makedirs(data_dir, exist_ok=True)
        self.data_dir = data_dir
        self.db_path = os.path.join(data_dir, "adsbflag.sqlite3")
        self.events_path = os.path.join(data_dir, "flagged_events.jsonl")
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.commit()

    # ----------------------------------------------------------------- lookups
    def get_lookup(self, icao: str) -> dict | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM lookup_cache WHERE icao=?", (icao.upper(),)).fetchone()
        if row is None:
            return None
        return {"icao": row["icao"], "status": row["status"], "checked_at": row["checked_at"],
                "info": json.loads(row["info"] or "{}"), "results": json.loads(row["results"] or "[]")}

    def put_lookup(self, outcome) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO lookup_cache VALUES (?,?,?,?,?)",
                (outcome.icao, outcome.status, outcome.checked_at, json.dumps(outcome.info),
                 json.dumps([r.__dict__ for r in outcome.results])),
            )
            self.conn.commit()

    # ----------------------------------------------------------------- flagged
    def is_flagged(self, icao: str) -> bool:
        with self._lock:
            return self.conn.execute("SELECT 1 FROM flagged WHERE icao=?", (icao,)).fetchone() is not None

    def flag(self, ac, outcome, observer=None, new_sighting: bool = False) -> bool:
        """Insert or update a flagged aircraft. Returns True when first flagged now."""
        d = ac.to_dict() if hasattr(ac, "to_dict") else dict(ac)
        now = time.time()
        obs = json.dumps(observer.__dict__) if observer is not None else None
        with self._lock:
            row = self.conn.execute("SELECT * FROM flagged WHERE icao=?", (d["icao"],)).fetchone()
            callsigns = set(d.get("callsigns") or [])
            squawks = {d["squawk"]} if d.get("squawk") else set()
            alt = d.get("altitude")
            if row is None:
                self.conn.execute(
                    "INSERT INTO flagged (icao, first_seen, last_seen, first_flagged, sightings, callsigns, squawks,"
                    " min_alt, max_alt, min_range_m, min_range_bearing, min_range_time, last_lat, last_lon,"
                    " last_range_m, last_bearing, messages, positions, max_rssi, adsb, emergency, country_hint,"
                    " n_number_hint, lookup, observer) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (d["icao"], d["first_seen"], d["last_seen"], now, 1, ",".join(sorted(callsigns)),
                     ",".join(sorted(squawks)), alt, alt, d.get("min_range_m"), d.get("min_range_bearing"),
                     d.get("min_range_time"), d.get("lat"), d.get("lon"), d.get("range_m"), d.get("bearing"),
                     d.get("messages"), d.get("position_count"), d.get("rssi"), int(bool(d.get("adsb"))),
                     int(bool(d.get("emergency"))), outcome.info.get("country_hint"),
                     outcome.info.get("n_number_hint"), json.dumps(outcome.to_dict()), obs),
                )
                self.conn.commit()
                first = True
            else:
                callsigns |= set(filter(None, (row["callsigns"] or "").split(",")))
                squawks |= set(filter(None, (row["squawks"] or "").split(",")))
                min_alt = _min(row["min_alt"], alt)
                max_alt = _max(row["max_alt"], alt)
                min_r, min_b, min_t = row["min_range_m"], row["min_range_bearing"], row["min_range_time"]
                if d.get("min_range_m") is not None and (min_r is None or d["min_range_m"] < min_r):
                    min_r, min_b, min_t = d["min_range_m"], d.get("min_range_bearing"), d.get("min_range_time")
                self.conn.execute(
                    "UPDATE flagged SET last_seen=?, sightings=sightings+?, callsigns=?, squawks=?, min_alt=?,"
                    " max_alt=?, min_range_m=?, min_range_bearing=?, min_range_time=?, last_lat=COALESCE(?,last_lat),"
                    " last_lon=COALESCE(?,last_lon), last_range_m=COALESCE(?,last_range_m),"
                    " last_bearing=COALESCE(?,last_bearing), messages=?, positions=?,"
                    " max_rssi=MAX(COALESCE(max_rssi,-999),COALESCE(?,-999)), adsb=MAX(adsb,?),"
                    " emergency=MAX(emergency,?) WHERE icao=?",
                    (d["last_seen"], 1 if new_sighting else 0, ",".join(sorted(callsigns)),
                     ",".join(sorted(squawks)), min_alt, max_alt, min_r, min_b, min_t, d.get("lat"), d.get("lon"),
                     d.get("range_m"), d.get("bearing"), d.get("messages"), d.get("position_count"), d.get("rssi"),
                     int(bool(d.get("adsb"))), int(bool(d.get("emergency"))), d["icao"]),
                )
                self.conn.commit()
                first = False
        return first

    def add_track_point(self, ac) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO track VALUES (?,?,?,?,?,?,?,?,?,?)",
                (ac.icao, ac.position_time, ac.lat, ac.lon, ac.altitude, ac.range_m, ac.bearing, ac.speed,
                 ac.heading, ac.rssi),
            )
            self.conn.commit()

    def log_event(self, event: str, payload: dict) -> None:
        rec = {"time": time.time(), "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": event,
               **payload}
        with self._lock, open(self.events_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, default=str) + "\n")

    def flagged_rows(self) -> list[dict]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM flagged ORDER BY last_seen DESC").fetchall()
        return [dict(r) for r in rows]

    def track(self, icao: str) -> list[dict]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM track WHERE icao=? ORDER BY ts", (icao.upper(),)).fetchall()
        return [dict(r) for r in rows]

    def export_csv(self, path: str) -> int:
        rows = self.flagged_rows()
        cols = [c for c in (rows[0].keys() if rows else []) if c not in ("lookup", "observer")]
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            for r in rows:
                for k in ("first_seen", "last_seen", "first_flagged", "min_range_time"):
                    if r.get(k):
                        r[k] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r[k]))
                w.writerow(r)
        return len(rows)

    def close(self) -> None:
        self.conn.close()


def _min(a, b):
    vals = [v for v in (a, b) if v is not None]
    return min(vals) if vals else None


def _max(a, b):
    vals = [v for v in (a, b) if v is not None]
    return max(vals) if vals else None
