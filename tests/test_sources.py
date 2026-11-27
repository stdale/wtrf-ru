import threading

import pytest

from adsbflag.sources import FileSource, open_source
from adsbflag.sources.formats import BeastDecoder, Decoded, Frame, beast_encode, parse_sbs_line, parse_text_line

MSGS = ["8D4840D6202CC371C32CE0576098", "8D40621D58C382D690C8AC2863A7", "5D484FDEA248F5"]


def test_text_formats():
    assert parse_text_line("*8D4840D6202CC371C32CE0576098;") == Frame(MSGS[0])
    assert parse_text_line("@0123456789AB8D4840D6202CC371C32CE0576098;").hex == MSGS[0]
    f = parse_text_line("1764000000.5,8d4840d6202cc371c32ce0576098,-12.5")
    assert (f.hex, f.timestamp, f.rssi) == (MSGS[0], 1764000000.5, -12.5)
    assert parse_text_line("5D484FDEA248F5").hex == "5D484FDEA248F5"
    assert parse_text_line("# comment") is None
    assert parse_text_line("*ZZZ;") is None


def test_sbs():
    line = "MSG,3,1,1,4840D6,1,2024/01/01,12:00:00.000,2024/01/01,12:00:00.000,,38000,,,52.25720,3.91937,,,0,0,0,0"
    d = parse_sbs_line(line)
    assert isinstance(d, Decoded) and d.icao == "4840D6"
    assert d.fields["altitude"] == 38000 and d.fields["lat"] == pytest.approx(52.2572)
    assert d.fields["on_ground"] is False
    d = parse_sbs_line("MSG,1,1,1,4840D6,1,,,,,KLM1023 ,,,,,,,,,,,")
    assert d.fields["callsign"] == "KLM1023"
    d = parse_sbs_line("MSG,6,1,1,ABCDEF,1,,,,,,,,,,,,7700,0,1,0,0")
    assert d.fields["squawk"] == "7700" and d.fields["emergency"]


def test_beast_round_trip_with_escapes_and_split_reads():
    # Signal byte 0x1A and an MLAT timestamp containing 0x1A exercise escaping.
    stream = b"".join(beast_encode(m, signal=0x1A, mlat=0x1A1A00001A1A) for m in MSGS)
    stream = b"\x00garbage" + stream
    dec = BeastDecoder()
    out = []
    for i in range(0, len(stream), 5):  # feed in tiny chunks
        out += dec.feed(stream[i:i + 5])
    assert [f.hex for f in out] == MSGS
    assert out[0].rssi == pytest.approx(-19.8, abs=0.1)


def test_file_source_text_and_beast(tmp_path):
    p = tmp_path / "rec.csv"
    p.write_text("\n".join(f"{1764000000 + i},{m}," for i, m in enumerate(MSGS)))
    got = []
    FileSource(str(p)).run(got.append, threading.Event())
    assert [g.hex for g in got] == MSGS and got[0].timestamp == 1764000000

    b = tmp_path / "rec.beast"
    b.write_bytes(b"".join(beast_encode(m) for m in MSGS))
    got = []
    FileSource(str(b)).run(got.append, threading.Event())
    assert [g.hex for g in got] == MSGS


def test_open_source_uris(tmp_path):
    assert open_source("beast://10.0.0.5").port == 30005
    assert open_source("sbs://pi.local:1234").port == 1234
    assert open_source("raw://").host == "localhost"
    assert open_source("rtl_adsb:1").cmd[:3] == ["rtl_adsb", "-d", "1"]
    assert open_source("sdr:0").index == 0
    with pytest.raises(ValueError):
        open_source("nonsense")


def test_demodulator_on_synthetic_iq(tmp_path):
    np = pytest.importorskip("numpy")
    from adsbflag.sources.demod import Demodulator, modulate

    msgs = MSGS * 5
    iq = modulate(msgs, noise=4.0)
    # Feed in uneven chunks to exercise block boundaries.
    dem = Demodulator()
    got = []
    data = iq.tobytes()
    for i in range(0, len(data), 7777 * 2):
        got += [h for h, _, _ in dem.feed_iq_bytes(data[i:i + 7777 * 2])]
    got += [h for h, _, _ in dem.feed_iq_bytes(np.full(4000, 127, dtype=np.uint8).tobytes())]
    assert got == msgs

    # Same data from an .iq file through FileSource
    f = tmp_path / "capture.cu8"
    f.write_bytes(data)
    out = []
    FileSource(str(f)).run(out.append, threading.Event())
    assert [o.hex for o in out][: len(msgs) - 1] == msgs[: len(msgs) - 1]


def test_demodulator_ignores_noise():
    np = pytest.importorskip("numpy")
    from adsbflag.sources.demod import Demodulator

    rng = np.random.default_rng(3)
    noise = np.clip(rng.normal(127.5, 8, 2_000_000), 0, 255).astype(np.uint8)
    dem = Demodulator()
    out = dem.feed_iq_bytes(noise.tobytes())
    assert all(h[:2] not in ("8D", "8C") for h, _, _ in out)  # no false DF17


def test_rtl_tcp_source_against_fake_server():
    pytest.importorskip("numpy")
    import socket

    from adsbflag.sources import RtlTcpSource
    from adsbflag.sources.demod import modulate

    iq = modulate(MSGS * 3).tobytes()
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    commands = []

    def serve():
        conn, _ = srv.accept()
        conn.sendall(b"RTL0" + (5).to_bytes(4, "big") + (29).to_bytes(4, "big"))
        conn.settimeout(0.5)
        try:
            while len(commands) < 25:
                c = conn.recv(5)
                if not c:
                    break
                commands.append(c)
                if len(b"".join(commands)) >= 25:
                    break
        except OSError:
            pass
        for i in range(0, len(iq), 3001):  # odd chunk size splits I/Q pairs
            conn.sendall(iq[i:i + 3001])
        conn.sendall(bytes([127]) * 4000)
        conn.close()

    threading.Thread(target=serve, daemon=True).start()
    got = []
    stop = threading.Event()

    def emit(f):
        got.append(f.hex)
        if len(got) == len(MSGS) * 3:
            stop.set()

    src = RtlTcpSource("127.0.0.1", port)
    th = threading.Thread(target=src.run, args=(emit, stop), daemon=True)
    th.start()
    th.join(timeout=8)
    stop.set()
    srv.close()
    assert got == MSGS * 3
    cmds = b"".join(commands)
    assert cmds[:5] == b"\x02" + (2_000_000).to_bytes(4, "big")
    assert cmds[5:10] == b"\x01" + (1_090_000_000).to_bytes(4, "big")
