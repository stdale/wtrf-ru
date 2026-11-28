"""Keyboard input from evdev, without the python-evdev package.

Logical keys produced: up, down, left, right, enter, back, tab, help, shot, quit, plus single letters/digits.
On the Cardputer Zero (TCA8418 matrix) plain F/Z/X/C are the arrow keys, Fn+arrows send real arrow codes,
and holding Esc for 1.5 s quits back to the launcher, matching the other Cardputer Zero apps.
"""

from __future__ import annotations

import glob
import logging
import os
import select
import struct
import time

log = logging.getLogger(__name__)

EVENT = struct.Struct("llHHi")  # struct input_event (timeval, type, code, value); 24 bytes on 64-bit
EV_KEY = 1
QUIT_HOLD_S = 1.5

# linux/input-event-codes.h
KEY_ESC, KEY_BACKSPACE, KEY_TAB, KEY_ENTER, KEY_SPACE = 1, 14, 15, 28, 57
KEY_UP, KEY_LEFT, KEY_RIGHT, KEY_DOWN = 103, 105, 106, 108
KEY_HELP, KEY_F12, KEY_KPENTER, KEY_HOME = 138, 88, 96, 102
KEY_MINUS, KEY_EQUAL, KEY_KP7, KEY_KP8, KEY_KPMINUS, KEY_KPPLUS = 12, 13, 71, 72, 74, 78
LETTERS = {16: "q", 17: "w", 18: "e", 19: "r", 20: "t", 21: "y", 22: "u", 23: "i", 24: "o", 25: "p",
           30: "a", 31: "s", 32: "d", 33: "f", 34: "g", 35: "h", 36: "j", 37: "k", 38: "l",
           44: "z", 45: "x", 46: "c", 47: "v", 48: "b", 49: "n", 50: "m"}
DIGITS = {2: "1", 3: "2", 4: "3", 5: "4", 6: "5", 7: "6", 8: "7", 9: "8", 10: "9", 11: "0"}

# Cardputer Zero: F/Z/X/C are arrows without Fn.
CARDPUTER_ARROWS = {33: "up", 44: "left", 45: "down", 46: "right"}
CARDPUTER_DEVICES = ["/dev/input/cardputer-zero-internal", "/dev/input/by-path/platform-3f804000.i2c-event"]


def translate(code: int, cardputer: bool) -> str | None:
    if cardputer and code in CARDPUTER_ARROWS:
        return CARDPUTER_ARROWS[code]
    return {
        KEY_UP: "up", KEY_DOWN: "down", KEY_LEFT: "left", KEY_RIGHT: "right",
        KEY_ENTER: "enter", KEY_KPENTER: "enter", KEY_SPACE: "enter",
        KEY_ESC: "back", KEY_BACKSPACE: "back", KEY_HOME: "back",
        KEY_TAB: "tab", KEY_HELP: "help", KEY_F12: "shot",
        KEY_MINUS: "-", KEY_KPMINUS: "-", KEY_KP7: "-", KEY_EQUAL: "+", KEY_KPPLUS: "+", KEY_KP8: "+",
    }.get(code) or LETTERS.get(code) or DIGITS.get(code)


class Keyboard:
    def __init__(self, path: str) -> None:
        self.path = path
        self.fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        self.device_name = _device_name(path)
        self.cardputer = "tca8418" in self.device_name.lower() or path in CARDPUTER_DEVICES
        self._esc_down: float | None = None
        self._buf = b""

    def read(self, timeout: float) -> list[str]:
        """Wait up to ``timeout`` seconds and return the logical keys pressed (auto-repeat included)."""
        out: list[str] = []
        if self._esc_down is not None:
            timeout = min(timeout, 0.1)
        try:
            ready, _, _ = select.select([self.fd], [], [], timeout)
        except (OSError, ValueError):
            return out
        data = b""
        if ready:
            try:
                data = os.read(self.fd, EVENT.size * 64)
            except BlockingIOError:
                pass
            except OSError as exc:  # unplugged
                log.warning("keyboard %s: %s", self.path, exc)
                time.sleep(timeout)
        return self.feed(data)

    def feed(self, data: bytes) -> list[str]:
        """Decode raw input_event bytes into logical keys (also reports a completed Esc hold)."""
        out: list[str] = []
        self._buf += data
        n = len(self._buf) // EVENT.size * EVENT.size
        for i in range(0, n, EVENT.size):
            _s, _us, etype, code, value = EVENT.unpack_from(self._buf, i)
            if etype != EV_KEY:
                continue
            if code == KEY_ESC:
                if value == 1:
                    self._esc_down = time.monotonic()
                elif value == 0:
                    if self._esc_down is not None:
                        out.append("back")
                    self._esc_down = None
                continue
            if value in (1, 2):
                k = translate(code, self.cardputer)
                if k:
                    out.append(k)
        self._buf = self._buf[n:]
        if self._esc_down is not None and time.monotonic() - self._esc_down >= QUIT_HOLD_S:
            self._esc_down = None
            out.append("quit")
        return out

    def close(self) -> None:
        try:
            os.close(self.fd)
        except OSError:
            pass


class NoKeyboard:
    path = device_name = "none"
    cardputer = False

    def read(self, timeout: float) -> list[str]:
        time.sleep(timeout)
        return []

    def close(self) -> None:
        pass


def _device_name(path: str) -> str:
    ev = os.path.basename(os.path.realpath(path))
    try:
        with open(f"/sys/class/input/{ev}/device/name", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def find_keyboard() -> str | None:
    for p in CARDPUTER_DEVICES:
        if os.path.exists(p):
            return p
    events = sorted(glob.glob("/dev/input/event*"), key=lambda p: int(p.rsplit("event", 1)[1] or 0))
    for p in events:
        if "tca8418" in _device_name(p).lower():
            return p
    for p in sorted(glob.glob("/dev/input/by-path/*-kbd")) + sorted(glob.glob("/dev/input/by-id/*-kbd")):
        return p
    return None


def open_keyboard(spec: str | None = "auto"):
    if spec in (None, "", "none", "off"):
        return NoKeyboard()
    path = find_keyboard() if spec == "auto" else spec
    if not path:
        log.warning("no keyboard found; the screen will update but keys do nothing")
        return NoKeyboard()
    try:
        kb = Keyboard(path)
    except OSError as exc:
        log.warning("cannot open keyboard %s: %s (is the user in the 'input' group?)", path, exc)
        return NoKeyboard()
    log.info("keyboard %s (%s)%s", path, kb.device_name or "?", " [Cardputer Zero keymap]" if kb.cardputer else "")
    return kb
