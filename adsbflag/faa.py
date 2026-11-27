"""Optional offline copy of the FAA releasable aircraft registry.

``adsbflag faa-sync`` downloads https://registry.faa.gov/database/ReleasableAircraft.zip
(~60 MB, updated daily by the FAA) and indexes MASTER.txt by Mode S hex code.
"""

from __future__ import annotations

import csv
import io
import logging
import os
import sqlite3
import tempfile
import urllib.request
import zipfile

log = logging.getLogger(__name__)

FAA_URL = "https://registry.faa.gov/database/ReleasableAircraft.zip"


class FaaDatabase:
    def __init__(self, path: str) -> None:
        self.path = path
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS faa (icao TEXT PRIMARY KEY, registration TEXT, manufacturer TEXT,"
            " model TEXT, owner TEXT, city TEXT, state TEXT, year TEXT, serial TEXT)"
        )

    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM faa").fetchone()[0]

    def get(self, icao: str) -> dict | None:
        row = self.conn.execute(
            "SELECT registration, manufacturer, model, owner, city, state, year, serial FROM faa WHERE icao=?",
            (icao.upper(),),
        ).fetchone()
        if row is None:
            return None
        keys = ("registration", "manufacturer", "type", "owner", "city", "state", "year", "serial")
        return dict(zip(keys, row))

    def import_zip(self, zip_path: str) -> int:
        with zipfile.ZipFile(zip_path) as zf:
            names = {n.upper(): n for n in zf.namelist()}
            models: dict[str, tuple[str, str]] = {}
            if "ACFTREF.TXT" in names:
                with zf.open(names["ACFTREF.TXT"]) as f:
                    for row in _rows(f):
                        models[row.get("CODE", "")] = (row.get("MFR", ""), row.get("MODEL", ""))
            with zf.open(names["MASTER.TXT"]) as f:
                return self.import_master(_rows(f), models)

    def import_master(self, rows, models: dict | None = None) -> int:
        models = models or {}
        batch = []
        n = 0
        self.conn.execute("DELETE FROM faa")
        for row in rows:
            hexcode = (row.get("MODE S CODE HEX") or "").strip().upper()
            if len(hexcode) != 6:
                continue
            mfr, model = models.get(row.get("MFR MDL CODE", "").strip(), ("", ""))
            batch.append((
                hexcode, "N" + row.get("N-NUMBER", "").strip(), mfr, model, row.get("NAME", "").strip(),
                row.get("CITY", "").strip(), row.get("STATE", "").strip(), row.get("YEAR MFR", "").strip(),
                row.get("SERIAL NUMBER", "").strip(),
            ))
            if len(batch) >= 5000:
                self._insert(batch)
                n += len(batch)
                batch = []
        if batch:
            self._insert(batch)
            n += len(batch)
        self.conn.commit()
        return n

    def _insert(self, batch: list) -> None:
        self.conn.executemany("INSERT OR REPLACE INTO faa VALUES (?,?,?,?,?,?,?,?,?)", batch)


def _rows(fileobj):
    text = io.TextIOWrapper(fileobj, encoding="utf-8-sig", errors="replace")
    reader = csv.reader(text)
    header = None
    for raw in reader:
        if header is None:
            header = [h.strip().upper() for h in raw]
            continue
        yield {h: (raw[i].strip() if i < len(raw) else "") for i, h in enumerate(header) if h}


def sync(db_path: str, url: str = FAA_URL) -> int:
    fd, tmp = tempfile.mkstemp(suffix=".zip")
    os.close(fd)
    try:
        log.info("downloading %s", url)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 adsbflag"})
        with urllib.request.urlopen(req, timeout=300) as resp, open(tmp, "wb") as out:
            while chunk := resp.read(1 << 20):
                out.write(chunk)
        return FaaDatabase(db_path).import_zip(tmp)
    finally:
        os.unlink(tmp)
