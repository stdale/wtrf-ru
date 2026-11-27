"""Small-screen front end for handheld Linux devices (M5Stack Cardputer Zero: 320x170 LCD, TCA8418 keyboard).

Draws straight into the Linux framebuffer and reads the built-in keyboard through evdev, so it needs no
desktop, X11 or Wayland. Pillow is the only extra dependency (``pip install adsbflag[lcd]`` or
``apt install python3-pil``); numpy speeds up the pixel conversion when present but is optional.
"""

from __future__ import annotations

from .display import open_display
from .keys import open_keyboard
from .ui import LcdUI


def start_lcd(app, spec: str = "auto", keyboard: str | None = "auto", rotate: int = 0) -> LcdUI:
    display = open_display(spec, rotate=rotate)
    keys = open_keyboard(keyboard)
    ui = LcdUI(app, display, keys)
    ui.start()
    return ui


__all__ = ["start_lcd", "LcdUI", "open_display", "open_keyboard"]
