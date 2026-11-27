"""Display targets: a Linux framebuffer (RGB565 or 32 bpp) or PNG files (for screenshots and tests)."""

from __future__ import annotations

import glob
import logging
import os

log = logging.getLogger(__name__)

# The Cardputer Zero image exposes its ST7789 panel as /dev/fb_lcd (a symlink to /dev/fbN); HDMI is another fb.
FB_CANDIDATES = ["/dev/fb_lcd"]
LCD_DRIVER_NAMES = ("st7789", "fb_st7789v", "mipi-dbi", "mipi_dbi", "panel-mipi-dbi", "ili9341", "fbtft")


def rgb565_bytes(img) -> bytes:
    """Pack an RGB Pillow image into little-endian RGB565 (what fbtft / mipi-dbi framebuffers expect)."""
    try:
        import numpy as np

        a = np.asarray(img, dtype=np.uint16)
        v = ((a[..., 0] & 0xF8) << 8) | ((a[..., 1] & 0xFC) << 3) | (a[..., 2] >> 3)
        return v.astype("<u2").tobytes()
    except ImportError:
        pass
    from PIL import Image, ImageMath

    r, g, b = img.split()
    if hasattr(ImageMath, "lambda_eval"):  # Pillow >= 10.3
        hi = ImageMath.lambda_eval(lambda a: (a["r"] & 0xF8) | (a["g"] >> 5), r=r, g=g).convert("L")
        lo = ImageMath.lambda_eval(lambda a: ((a["g"] & 0x1C) << 3) | (a["b"] >> 3), g=g, b=b).convert("L")
    else:  # older Pillow (Debian 12)
        hi = ImageMath.eval("(r & 0xF8) | (g >> 5)", r=r, g=g).convert("L")
        lo = ImageMath.eval("((g & 0x1C) << 3) | (b >> 3)", g=g, b=b).convert("L")
    return Image.merge("LA", (lo, hi)).tobytes()


class Display:
    width = 320
    height = 170
    name = "display"

    def show(self, img) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def close(self) -> None:
        pass


class PngDisplay(Display):
    """Writes each frame to a PNG (``png:/tmp/lcd.png``). Handy over SSH and for tests."""

    def __init__(self, path: str, width: int = 320, height: int = 170) -> None:
        self.path = os.path.expanduser(path)
        self.width, self.height = width, height
        self.name = f"png:{self.path}"
        self.frames = 0

    def show(self, img) -> None:
        tmp = self.path + ".tmp.png"
        img.save(tmp)
        os.replace(tmp, self.path)
        self.frames += 1


class FramebufferDisplay(Display):
    def __init__(self, path: str, rotate: int = 0) -> None:
        self.path = path
        real = os.path.realpath(path)
        fbname = os.path.basename(real)
        sysfs = f"/sys/class/graphics/{fbname}"
        w, h = _read_sysfs(f"{sysfs}/virtual_size", "320,170").split(",")[:2]
        self.fb_w, self.fb_h = int(w), int(h)
        self.bpp = int(_read_sysfs(f"{sysfs}/bits_per_pixel", "16"))
        self.stride = int(_read_sysfs(f"{sysfs}/stride", str(self.fb_w * self.bpp // 8)))
        self.rotate = rotate % 360
        if self.rotate == 0 and self.fb_h > self.fb_w:
            self.rotate = 90  # panel registered in portrait: draw landscape and rotate
        if self.rotate in (90, 270):
            self.width, self.height = self.fb_h, self.fb_w
        else:
            self.width, self.height = self.fb_w, self.fb_h
        if self.bpp not in (16, 24, 32):
            raise RuntimeError(f"{path}: unsupported {self.bpp} bits per pixel")
        self.fd = os.open(path, os.O_RDWR)
        self.name = f"{path} ({self.fb_w}x{self.fb_h} {self.bpp}bpp)"
        self._last: bytes | None = None

    def show(self, img) -> None:
        if self.rotate:
            img = img.rotate(-self.rotate, expand=True)
        if self.bpp == 16:
            data = rgb565_bytes(img)
        elif self.bpp == 24:
            data = img.tobytes("raw", "BGR")
        else:
            data = img.tobytes("raw", "BGRX")
        row = self.fb_w * self.bpp // 8
        if self.stride != row:
            pad = b"\0" * (self.stride - row)
            data = b"".join(data[i:i + row] + pad for i in range(0, len(data), row))
        if data == self._last:
            return
        self._last = data
        os.lseek(self.fd, 0, os.SEEK_SET)  # (os.pwrite is not available everywhere)
        os.write(self.fd, data)

    def close(self) -> None:
        try:
            os.close(self.fd)
        except OSError:
            pass


def _read_sysfs(path: str, default: str) -> str:
    try:
        with open(path, encoding="ascii") as f:
            return f.read().strip() or default
    except OSError:
        return default


def find_framebuffer() -> str | None:
    """Pick the small LCD rather than HDMI: /dev/fb_lcd, then a /proc/fb entry with an SPI-panel driver name."""
    for p in FB_CANDIDATES:
        if os.path.exists(p):
            return p
    try:
        with open("/proc/fb", encoding="ascii") as f:
            for line in f:
                num, _, name = line.strip().partition(" ")
                if any(k in name.lower() for k in LCD_DRIVER_NAMES) and os.path.exists(f"/dev/fb{num}"):
                    return f"/dev/fb{num}"
    except OSError:
        pass
    fbs = sorted(glob.glob("/dev/fb[0-9]*"))
    return fbs[0] if fbs else None


def open_display(spec: str = "auto", rotate: int = 0) -> Display:
    if spec.startswith("png:"):
        return PngDisplay(spec[4:])
    path = find_framebuffer() if spec in ("auto", "", "on", "fb") else spec
    if not path:
        raise RuntimeError("no framebuffer found (use --lcd /dev/fbN, or --lcd png:/tmp/lcd.png to test)")
    return FramebufferDisplay(path, rotate)
