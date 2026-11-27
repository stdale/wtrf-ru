"""Small-screen UI (Cardputer Zero): rendering, pixel packing, keyboard decoding, framebuffer writes."""

import os
import struct
import sys
import threading
import time

import pytest

PIL = pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

from adsbflag.app import App, Config  # noqa: E402
from adsbflag.lcd import display as disp_mod  # noqa: E402
from adsbflag.lcd import keys as keys_mod  # noqa: E402
from adsbflag.lcd.display import FramebufferDisplay, PngDisplay, rgb565_bytes  # noqa: E402
from adsbflag.lcd.keys import NoKeyboard  # noqa: E402
from adsbflag.lcd.ui import PAGES, LcdUI  # noqa: E402
from adsbflag.lookup import DEMO_RECORDS, StaticProvider  # noqa: E402
from adsbflag.sources import ReadsbSource, open_source  # noqa: E402

SAMPLE = os.path.join(os.path.dirname(__file__), "..", "samples", "synthetic_sfo.csv")


def test_rgb565_packing():
    img = Image.new("RGB", (3, 1))
    img.putdata([(255, 0, 0), (0, 255, 0), (0, 0, 255)])
    assert struct.unpack("<3H", rgb565_bytes(img)) == (0xF800, 0x07E0, 0x001F)


def test_rgb565_without_numpy_matches(monkeypatch):
    import builtins

    img = Image.effect_noise((40, 20), 80).convert("RGB")
    with_np = rgb565_bytes(img)
    real_import = builtins.__import__

    def no_numpy(name, *a, **k):
        if name == "numpy":
            raise ImportError
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", no_numpy)
    assert rgb565_bytes(img) == with_np


def test_framebuffer_write(tmp_path):
    fb = tmp_path / "fb"
    fb.write_bytes(b"\0" * 320 * 170 * 2)
    d = FramebufferDisplay(str(fb))  # no sysfs entry: defaults to 320x170 RGB565
    assert (d.width, d.height, d.bpp) == (320, 170, 16)
    d.show(Image.new("RGB", (320, 170), (255, 0, 0)))
    d.close()
    data = fb.read_bytes()
    assert len(data) == 320 * 170 * 2 and data[:2] == b"\x00\xf8"


def _ev(code, value, etype=1):
    return keys_mod.EVENT.pack(0, 0, etype, code, value)


def _kb():
    kb = keys_mod.Keyboard.__new__(keys_mod.Keyboard)
    kb.path, kb.fd, kb.device_name, kb.cardputer = "test", -1, "tca8418", True
    kb._esc_down, kb._buf = None, b""
    return kb


def test_keyboard_cardputer_map_and_esc_hold(monkeypatch):
    kb = _kb()
    data = (_ev(33, 1) + _ev(33, 0) + _ev(45, 1) + _ev(46, 2) + _ev(0, 0, etype=0) + _ev(28, 1)
            + _ev(15, 1) + _ev(1, 1) + _ev(1, 0))
    assert kb.feed(data[:30]) == ["up"]  # partial events are buffered until complete
    assert kb.feed(data[30:]) == ["down", "right", "enter", "tab", "back"]
    assert kb.feed(_ev(1, 1)) == []
    monkeypatch.setattr(keys_mod, "QUIT_HOLD_S", 0.05)
    time.sleep(0.08)
    assert kb.feed(b"") == ["quit"]


@pytest.mark.skipif(sys.platform == "win32", reason="evdev devices and select() on pipes are POSIX-only")
def test_keyboard_reads_device():
    r, w = os.pipe()
    kb = _kb()
    kb.fd = r
    os.write(w, _ev(46, 1) + _ev(28, 1))
    assert kb.read(0.5) == ["right", "enter"]
    os.close(w)
    kb.close()


def test_keyboard_plain_pc_letters():
    assert keys_mod.translate(33, cardputer=False) == "f"
    assert keys_mod.translate(33, cardputer=True) == "up"
    assert keys_mod.translate(103, cardputer=False) == "up"


@pytest.fixture
def replay_app(tmp_path):
    cfg = Config(source="file:" + SAMPLE, data_dir=str(tmp_path), lat=37.6213, lon=-122.379, web=None,
                 quiet=True)
    app = App(cfg, providers=[StaticProvider(DEMO_RECORDS, "demo")])
    t = threading.Thread(target=app.run, daemon=True)
    t.start()
    t.join(60)
    app.drain()
    return app


def test_ui_pages_render_and_navigate(replay_app, tmp_path):
    app = replay_app
    assert app.counts["unknown"] > 0
    ui = LcdUI(app, PngDisplay(str(tmp_path / "lcd.png")), NoKeyboard())
    for i in range(len(PAGES)):
        assert ui.page == i
        img = ui.render()
        assert img.size == (320, 170)
        ui.handle_key("tab")
    assert ui.page == 0
    ui.render()
    assert ui._rows["FLAGS"], "flagged aircraft (live or from history) should be listed"
    ui.handle_key("enter")
    assert ui.detail == ui._rows["FLAGS"][0]["icao"]
    ui.render()
    ui.handle_key("back")
    assert ui.detail is None
    ui.handle_key("h")
    assert ui.help
    ui.render()
    ui.handle_key("back")
    path = ui.screenshot()
    assert path and os.path.exists(path)
    ui.handle_key("quit")
    assert app.stop_event.is_set()


def test_ui_loop_draws_to_display(replay_app, tmp_path):
    replay_app.stop_event.clear()
    d = PngDisplay(str(tmp_path / "lcd.png"))
    ui = LcdUI(replay_app, d, NoKeyboard())
    ui.start()
    time.sleep(0.6)
    ui.stop()
    assert d.frames >= 1 and os.path.exists(tmp_path / "lcd.png")


def test_find_framebuffer_prefers_lcd(monkeypatch, tmp_path):
    procfb = tmp_path / "fb"
    procfb.write_text("0 vc4drmfb\n1 fb_st7789v\n")
    real_open = open
    monkeypatch.setattr(disp_mod, "FB_CANDIDATES", [])
    monkeypatch.setattr(disp_mod.os.path, "exists", lambda p: p in ("/dev/fb0", "/dev/fb1"))
    monkeypatch.setattr("builtins.open", lambda p, *a, **k: real_open(procfb if p == "/proc/fb" else p, *a, **k))
    assert disp_mod.find_framebuffer() == "/dev/fb1"


def test_readsb_source_command_and_existing_feed():
    src = open_source("readsb:1", gain="max", ppm=3)
    assert isinstance(src, ReadsbSource)
    cmd = src.command("/usr/bin/readsb")
    assert cmd[:5] == ["/usr/bin/readsb", "--device-type", "rtlsdr", "--device", "1"]
    assert "--net-bo-port" in cmd and cmd[cmd.index("--ppm") + 1] == "3"
    assert cmd[cmd.index("--gain") + 1] == "49.6"


def test_readsb_source_uses_running_decoder(monkeypatch):
    """If something already serves Beast on the port it must be used, not a second readsb."""
    import socket

    from adsbflag.sources.formats import Frame

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(2)
    port = srv.getsockname()[1]
    frame = bytes.fromhex("8D4840D6202CC371C32CE0576098")
    beast = b"\x1a\x33" + b"\0" * 6 + b"\x80" + frame

    def serve():
        for _ in range(2):  # probe connection, then the real one
            c, _ = srv.accept()
            try:
                c.sendall(beast)
                time.sleep(0.3)
            finally:
                c.close()

    threading.Thread(target=serve, daemon=True).start()
    src = ReadsbSource(port=port, exe="/nonexistent/readsb")
    got, stop = [], threading.Event()

    def emit(item):
        got.append(item)
        stop.set()

    t = threading.Thread(target=src.run, args=(emit, stop), daemon=True)
    t.start()
    t.join(5)
    srv.close()
    assert got and isinstance(got[0], Frame) and got[0].hex.upper().startswith("8D4840D6")
