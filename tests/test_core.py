import json
import threading
import time

import pytest

from adsbflag import geo, icao
from adsbflag.app import App, Config
from adsbflag.gps import NmeaParser, nmea_checksum_ok
from adsbflag.lookup import (AdsbdbProvider, HexdbProvider, HttpStatusError, LookupService, LookupWorker,
                             OpenSkyProvider, ProviderResult, RateLimiter, StaticProvider)
from adsbflag.simulate import SimSource, encode_df11, encode_identification, encode_position, write_recording
from adsbflag.store import Store
from adsbflag.tracker import Observer, Tracker

# ----------------------------------------------------------------------------- geo / icao


def test_range_bearing():
    rb = geo.range_bearing(51.4700, -0.4543, 80, 51.5074, -0.1278, 3000)
    assert rb.ground_km == pytest.approx(22.9, abs=0.3)
    assert rb.bearing_deg == pytest.approx(79, abs=2)
    assert rb.compass == "E"
    assert rb.elevation_deg == pytest.approx(2.1, abs=0.3)
    assert rb.slant_m > rb.ground_m
    lat, lon = geo.destination(10, 20, 135, 50_000)
    back = geo.range_bearing(10, 20, None, lat, lon, None)
    assert back.ground_m == pytest.approx(50_000, rel=1e-6) and back.bearing_deg == pytest.approx(135, abs=0.01)


def test_icao_hints():
    assert icao.us_n_number("A00001") == "N1"
    assert icao.us_n_number("ADF7C7") == "N99999"
    assert icao.us_n_number("AE1234") is None
    for h in ("A00001", "A12345", "AB0000", "ADF7C7"):
        assert icao.n_number_to_icao(icao.us_n_number(h)) == h
    assert icao.country_for("4840D6") == "Netherlands"
    assert icao.country_for("AE1234").startswith("United States (non-civil")
    assert icao.country_for("000001") is None


# ----------------------------------------------------------------------------- tracker


def test_tracker_global_position_and_range():
    obs = Observer(52.3, 4.76)  # near Schiphol
    t = Tracker(obs)
    t.handle_hex("8D40621D58C386435CC412692AD6", timestamp=1000.0)
    t.handle_hex("8D40621D58C382D690C8AC2863A7", timestamp=1002.0)
    ac = t.aircraft["40621D"]
    assert ac.lat == pytest.approx(52.2572, abs=1e-4) and ac.lon == pytest.approx(3.9194, abs=1e-4)
    assert ac.altitude == 38000
    assert ac.range_m / 1000 == pytest.approx(57.6, abs=1.0)
    assert geo.compass_point(ac.bearing) == "W"


def test_tracker_rejects_unconfirmed_address_parity():
    t = Tracker()
    # DF20 from an address never seen in a CRC-verifiable message -> likely phantom
    assert t.handle_hex("A0001838CA3E51F0A8000047A36A", timestamp=1.0) is None
    assert t.stats["rejected_unconfirmed"] == 1 and not t.aircraft
    # After a DF11 from the same address it is accepted
    t.handle_hex(encode_df11("EF614D"), timestamp=2.0)
    ac = t.handle_hex("A0001838CA3E51F0A8000047A36A", timestamp=3.0)
    assert ac is not None and ac.altitude == 38000


def test_tracker_rejects_implausible_jump_and_out_of_range():
    t = Tracker(Observer(40.0, -74.0), max_range_km=400)
    t.handle_hex(encode_position("ABCDEF", 40.5, -74.0, 30000, False), timestamp=10)
    t.handle_hex(encode_position("ABCDEF", 40.5, -74.0, 30000, True), timestamp=11)
    ac = t.aircraft["ABCDEF"]
    assert ac.lat == pytest.approx(40.5, abs=1e-3)
    # Teleport 300 km in 1 second
    t.handle_hex(encode_position("ABCDEF", 43.2, -74.0, 30000, False), timestamp=12)
    t.handle_hex(encode_position("ABCDEF", 43.2, -74.0, 30000, True), timestamp=12.5)
    assert ac.lat == pytest.approx(40.5, abs=1e-2)
    assert t.stats["positions_rejected"] >= 1
    # Far away aircraft (> max range) never gets a position
    t.handle_hex(encode_position("123456", 48.0, -74.0, 30000, False), timestamp=20)
    t.handle_hex(encode_position("123456", 48.0, -74.0, 30000, True), timestamp=21)
    assert t.aircraft["123456"].lat is None


def test_tracker_expire_and_events():
    events = []
    t = Tracker(expire_after=60, clock=lambda: 1000.0)
    t.subscribe(lambda e, ac: events.append((e, ac.icao)))
    t.handle_hex(encode_identification("ABC123", "TEST1"), timestamp=900.0)
    t.handle_hex(encode_identification("ABC123", "TEST1"), timestamp=901.0)
    t.expire()
    assert events == [("new", "ABC123"), ("update", "ABC123"), ("expired", "ABC123")]


def test_tracker_sbs_input():
    t = Tracker(Observer(52.3, 4.76))
    ac = t.handle_decoded("4840d6", 5.0, callsign="KLM1023", altitude=38000, lat=52.2572, lon=3.9194)
    assert ac.icao == "4840D6" and ac.callsign == "KLM1023" and ac.range_m is not None


# ----------------------------------------------------------------------------- lookups


def fake_get(table):
    calls = []

    def get(url, **kw):
        calls.append(url)
        for key, resp in table.items():
            if key in url:
                if isinstance(resp, Exception):
                    raise resp
                return resp
        return 404, None

    get.calls = calls
    return get


def test_adsbdb_parsing():
    get = fake_get({
        "4840D6": (200, {"response": {"aircraft": {"registration": "PH-BXL", "type": "737-8K2",
                                                   "registered_owner": "KLM", "manufacturer": "Boeing",
                                                   "url_photo": None}}}),
        "ABCDEF": (404, {"response": "unknown aircraft"}),
    })
    p = AdsbdbProvider(get)
    r = p.lookup("4840d6")
    assert r.status == "found" and r.info["registration"] == "PH-BXL" and "photo" not in r.info
    assert p.lookup("ABCDEF").status == "not_found"
    assert get.calls[0].endswith("/aircraft/4840D6")


def test_hexdb_and_opensky_parsing():
    get = fake_get({
        "hexdb.io/api/v2/aircraft/4840D6": (200, {"hex": "4840D6", "registration": "PH-BXL", "type": "737"}),
        "hexdb.io/api/v2/aircraft/000000": (404, {"error": {"status": 404, "code": "aircraft_not_found"}}),
        "icao/4840d6": (200, {"registration": "PH-BXL", "model": "737-8K2", "typecode": "B738"}),
        "icao/aaaaaa": (200, {"registration": "", "model": "", "typecode": ""}),
    })
    assert HexdbProvider(get).lookup("4840D6").status == "found"
    assert HexdbProvider(get).lookup("000000").status == "not_found"
    assert OpenSkyProvider(get).lookup("4840D6").info["icao_type"] == "B738"
    assert OpenSkyProvider(get).lookup("AAAAAA").status == "not_found"  # empty record = no info


class ErrProvider:
    name = "flaky"
    min_interval = 0.0

    def __init__(self, exc):
        self.exc = exc
        self.calls = 0

    def lookup(self, icao):
        self.calls += 1
        raise self.exc


def test_lookup_decision_rules(tmp_path):
    store = Store(str(tmp_path))
    known = StaticProvider({"4840D6": {"registration": "PH-BXL"}}, "a")
    empty = StaticProvider({}, "b")
    svc = LookupService([known, empty], store)
    k = svc.resolve("4840D6")
    assert k.status == "known" and k.info["registration"] == "PH-BXL"
    assert len(k.results) == 1  # stopped after first hit
    u = svc.resolve("ABCDEF")
    assert u.status == "unknown" and [r.status for r in u.results] == ["not_found", "not_found"]
    # Cached now
    assert svc.resolve("ABCDEF").from_cache
    # Errors never produce "unknown"
    svc2 = LookupService([empty, ErrProvider(OSError("no network"))], Store(str(tmp_path / "x")))
    e = svc2.resolve("ABCDEF")
    assert e.status == "error"
    assert Store(str(tmp_path / "x")).get_lookup("ABCDEF") is None  # errors not cached
    # No providers at all -> unchecked, never flagged
    assert LookupService([], None).resolve("ABCDEF").status == "unchecked"


def test_rate_limiter_and_429_backoff():
    t = [0.0]
    slept = []
    lim = RateLimiter(clock=lambda: t[0], sleep=lambda s: (slept.append(s), t.__setitem__(0, t[0] + s)))
    lim.wait("p", 1.0)
    lim.wait("p", 1.0)
    lim.wait("p", 1.0)
    assert slept == [1.0, 1.0]
    p = ErrProvider(HttpStatusError(429, "slow down", retry_after=120))
    svc = LookupService([p], None, limiter=lim, max_provider_wait=60)
    assert svc.resolve("AAAAAA").status == "error"
    assert lim.blocked_for("flaky") >= 119
    # While blocked longer than max wait, provider is skipped without calling it
    assert svc.resolve("BBBBBB").results[0].error == "rate limited" and p.calls == 1


def test_worker_retries_then_flags_partial():
    results = []
    calls = {"n": 0}

    class Svc:
        def resolve(self, icao):
            calls["n"] += 1
            from adsbflag.lookup import LookupOutcome

            return LookupOutcome(icao, "error", [ProviderResult("a", "not_found"), ProviderResult("b", "error")],
                                 time.time(), {})

    w = LookupWorker(Svc(), results.append)
    w.RETRY_DELAYS = (0.0, 0.0)
    w.start()
    w.submit("ABCDEF")
    deadline = time.time() + 5
    while len(results) < 3 and time.time() < deadline:
        time.sleep(0.05)
    w.stop()
    assert calls["n"] == 3
    assert [r.status for r in results] == ["error", "error", "unknown"]
    assert results[-1].info["partial"] is True


# ----------------------------------------------------------------------------- GPS


def _nmea(body):
    cs = 0
    for ch in body:
        cs ^= ord(ch)
    return f"${body}*{cs:02X}"


def test_nmea_parsing():
    rmc = _nmea("GPRMC,123519.00,A,4807.038,N,01131.000,E,0.0,0.0,230326,,,A")
    gga = _nmea("GPGGA,123519.00,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,")
    assert nmea_checksum_ok(rmc) and not nmea_checksum_ok(rmc[:-1] + "0")
    p = NmeaParser(clock=lambda: 1774269319.5)
    assert p.feed(rmc) is None
    fix = p.feed(gga)
    assert fix.lat == pytest.approx(48.1173) and fix.lon == pytest.approx(11.516667)
    assert fix.alt_m == 545.4 and fix.satellites == 8 and fix.hdop == 0.9
    assert fix.gps_time == 1774269319.0  # 2026-03-23 12:35:19 UTC
    assert fix.clock_offset == pytest.approx(0.5)
    assert p.feed(_nmea("GNGGA,123519,4807.038,S,01131.000,W,1,08,0.9,10,M,,M,,")).lat < 0
    assert p.feed(_nmea("GPGGA,123519,,,,,0,00,,,M,,M,,")) is None  # no fix


def test_gps_manager_from_file(tmp_path):
    from adsbflag.gps import GpsManager

    lines = [_nmea("GPRMC,010203,A,3737.278,N,12222.740,W,0,0,251126,,,A"),
             _nmea("GPGGA,010203,3737.278,N,12222.740,W,1,09,0.8,4.0,M,,M,,")] * 3
    f = tmp_path / "gps.nmea"
    f.write_text("\n".join(lines))
    got = []
    m = GpsManager(f"file:{f}", lambda fix, s: got.append(s))
    m.start()
    deadline = time.time() + 3
    while not got and time.time() < deadline:
        time.sleep(0.05)
    m.stop()
    assert got[-1][0] == pytest.approx(37.6213, abs=1e-4) and got[-1][1] == pytest.approx(-122.379, abs=1e-4)


# ----------------------------------------------------------------------------- end to end


def test_end_to_end_replay(tmp_path):
    rec = tmp_path / "sample.csv"
    write_recording(str(rec), seconds=60, seed=1, obs_lat=37.6213, obs_lon=-122.379)
    cfg = Config(source=f"file:{rec}", data_dir=str(tmp_path / "data"), lat=37.6213, lon=-122.379, web=None,
                 quiet=True, providers=[])
    provider = StaticProvider({"4840D6": {"registration": "PH-BXL"}, "A835AF": {"registration": "N628TS"},
                               "C06F86": {"registration": "C-XXXX"}, "400F01": {"registration": "G-XXXX"}})
    app = App(cfg, providers=[provider])
    app.run()
    rows = {r["icao"]: r for r in app.store.flagged_rows()}
    assert set(rows) == {"AE5F2A", "F0A001", "43C7D9"}
    assert rows["AE5F2A"]["callsigns"] == "RCH4521"
    for r in rows.values():
        assert r["min_range_m"] is not None and r["min_range_bearing"] is not None
        assert 5_000 < r["min_range_m"] < 200_000
    assert app.store.track("AE5F2A")
    events = [json.loads(l) for l in open(app.store.events_path)]
    assert {e["icao"] for e in events if e["event"] == "flagged"} == set(rows)
    # Second run over the same data: served from cache, counted as another sighting
    app2 = App(cfg, providers=[provider])
    app2.run()
    assert app2.lookups.stats["cache_hits"] >= 7
    rows2 = {r["icao"]: r for r in app2.store.flagged_rows()}
    assert rows2["AE5F2A"]["sightings"] == 2
    out = tmp_path / "flagged.csv"
    assert app2.store.export_csv(str(out)) == 3


def test_sim_source_realtime_stop():
    src = SimSource(speed=50.0, duration=2.0)
    got = []
    stop = threading.Event()
    th = threading.Thread(target=src.run, args=(got.append, stop))
    th.start()
    th.join(timeout=5)
    assert got and not th.is_alive()


def test_faa_import(tmp_path):
    from adsbflag.faa import FaaDatabase
    from adsbflag.lookup import FaaProvider

    db = FaaDatabase(str(tmp_path / "faa.sqlite3"))
    rows = [{"N-NUMBER": "628TS", "MODE S CODE HEX": "A835AF", "MFR MDL CODE": "1234567", "NAME": "SOMEONE LLC",
             "CITY": "X", "STATE": "CA", "YEAR MFR": "2008", "SERIAL NUMBER": "123"}]
    assert db.import_master(iter(rows), {"1234567": ("CESSNA", "172S")}) == 1
    p = FaaProvider(db)
    r = p.lookup("a835af")
    assert r.status == "found" and r.info["registration"] == "N628TS" and r.info["type"] == "172S"
    assert p.applies("A835AF") and not p.applies("4840D6")
    assert p.lookup("A00001").status == "not_found"
