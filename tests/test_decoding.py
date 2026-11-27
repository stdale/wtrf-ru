"""Decoder tests using the published vectors from "The 1090 MHz Riddle" and pyModeS."""

import random

import pytest

from adsbflag import cpr, modes
from adsbflag.simulate import (encode_altitude12, encode_df11, encode_identification, encode_position,
                               encode_velocity)


def test_crc_valid_and_invalid():
    assert modes.crc_remainder(bytes.fromhex("8D4840D6202CC371C32CE0576098")) == 0
    assert modes.crc_remainder(bytes.fromhex("8D4840D6202CC371C32CE0576099")) != 0
    assert modes.decode("8D4840D6202CC371C32CE0576099") is None  # bad CRC rejected


def test_identification():
    m = modes.decode("8D4840D6202CC371C32CE0576098")
    assert (m.df, m.icao, m.tc, m.callsign) == (17, "4840D6", 4, "KLM1023")


def test_airborne_position_altitude():
    m = modes.decode("8D40621D58C382D690C8AC2863A7")
    assert m.icao == "40621D" and m.altitude == 38000 and m.cpr_odd == 0


def test_global_cpr():
    e = modes.decode("8D40621D58C382D690C8AC2863A7")
    o = modes.decode("8D40621D58C386435CC412692AD6")
    lat, lon = cpr.airborne_global(e.cpr_lat, e.cpr_lon, o.cpr_lat, o.cpr_lon, newest_is_odd=False)
    assert lat == pytest.approx(52.2572, abs=1e-4)
    assert lon == pytest.approx(3.91937, abs=1e-4)


def test_local_cpr_airborne_and_surface():
    e = modes.decode("8D40621D58C382D690C8AC2863A7")
    assert cpr.local(e.cpr_lat, e.cpr_lon, False, 52.258, 3.918) == pytest.approx((52.2572, 3.91937), abs=1e-4)
    s = modes.decode("8C4841753A9A153237AEF0F275BE")
    lat, lon = cpr.local(s.cpr_lat, s.cpr_lon, bool(s.cpr_odd), 51.990, 4.375, surface=True)
    assert (lat, lon) == pytest.approx((52.32061, 4.73573), abs=1e-4)
    assert s.speed == 17.0 and s.heading == pytest.approx(92.8, abs=0.1)


def test_velocity_ground_speed():
    m = modes.decode("8D485020994409940838175B284F")
    assert m.speed == pytest.approx(159.2, abs=0.1)
    assert m.heading == pytest.approx(182.88, abs=0.01)
    assert m.vertical_rate == -832 and m.speed_type == "GS"


def test_velocity_airspeed():
    m = modes.decode("8DA05F219B06B6AF189400CBC33F")
    assert m.speed == 375 and m.speed_type == "TAS"
    assert m.heading == pytest.approx(243.98, abs=0.01)
    assert m.vertical_rate == -2304


@pytest.mark.parametrize("msg,icao,alt,squawk", [
    ("A0001838CA3E51F0A8000047A36A", "EF614D", 38000, None),
    ("A02014B400000000000000F9D514", "7582F7", 32300, None),
    ("A800292DFFBBA9383FFCEB903D01", "D9938E", None, "1346"),
    ("28000A00307BE7", "7C7429", None, "3000"),
])
def test_address_parity_replies(msg, icao, alt, squawk):
    m = modes.decode(msg)
    assert m.icao == icao and m.crc_ok is False
    assert m.altitude == alt and m.squawk == squawk


def test_df11_and_bds20_callsign():
    m = modes.decode("5D484FDEA248F5")
    assert m.df == 11 and m.icao == "484FDE"
    assert modes.decode("A8281200200464B3CF7820CD194C").callsign == "AFR337"


def test_gillham_altitude():
    assert modes.decode_ac13(0) is None
    # 13-bit with Q=1 : n = 1440 -> 35000 ft
    n = (35000 + 1000) // 25
    ac13 = ((n & 0x7E0) << 2) | 0x10 | ((n & 0x10) << 1) | (n & 0xF)
    assert modes.decode_ac13(ac13) == 35000


def test_nl_known_values():
    assert cpr.nl(0) == 59
    assert cpr.nl(52.2572) == 36
    assert cpr.nl(87) == 2
    assert cpr.nl(88) == 1
    assert cpr.nl(-52.2572) == 36


def test_encoders_round_trip():
    rng = random.Random(4)
    for _ in range(300):
        lat, lon = rng.uniform(-80, 80), rng.uniform(-180, 180)
        alt = rng.randrange(-1000, 45000, 25)
        e = modes.decode(encode_position("ABC123", lat, lon, alt, False))
        o = modes.decode(encode_position("ABC123", lat, lon, alt, True))
        assert e.altitude == alt
        pos = cpr.airborne_global(e.cpr_lat, e.cpr_lon, o.cpr_lat, o.cpr_lon, True)
        if pos is None:
            continue  # zone boundary
        assert pos[0] == pytest.approx(lat, abs=1e-3)
        assert ((pos[1] - lon + 180) % 360) - 180 == pytest.approx(0, abs=1e-3)
    assert modes.decode(encode_identification("ABC123", "TEST12")).callsign == "TEST12"
    v = modes.decode(encode_velocity("ABC123", 300, 45, -1024))
    assert v.speed == pytest.approx(300, abs=1.5) and v.heading == pytest.approx(45, abs=0.5)
    assert v.vertical_rate == -1024
    d = modes.decode(encode_df11("ABC123"))
    assert d.df == 11 and d.icao == "ABC123" and d.crc_ok
    assert encode_altitude12(38000) == 0xC38


def test_against_pymodes_if_available():
    pms = pytest.importorskip("pyModeS")
    if not hasattr(pms, "adsb") or not hasattr(pms.common, "cprNL"):
        pytest.skip("pyModeS 2.x API required for this cross-check")
    rng = random.Random(1)
    for _ in range(200):
        icao = f"{rng.randrange(1 << 24):06X}"
        lat, lon = rng.uniform(-70, 70), rng.uniform(-180, 180)
        msg = encode_position(icao, lat, lon, 30000, rng.random() < 0.5)
        assert pms.icao(msg) == icao
        assert pms.adsb.altitude(msg) == modes.decode(msg).altitude
    for lat in [rng.uniform(-89, 89) for _ in range(2000)]:
        assert cpr.nl(lat) == pms.common.cprNL(lat)
