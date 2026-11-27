"""320x170 user interface: flagged list, radar, all-aircraft list, status, detail and help screens.

Keys (Cardputer Zero names in brackets):
  Tab / left / right [Z, C]   switch page
  up / down [F, X]            move the selection (radar: zoom)
  Enter                       open the selected aircraft (radar: next flagged aircraft)
  Esc                         close detail or help;  hold Esc 1.5 s to quit
  H [Fn+H]                    key help
  P [Fn+P]                    save a screenshot PNG in the data folder
  1-4                         jump to a page
"""

from __future__ import annotations

import glob
import logging
import math
import os
import socket
import threading
import time

from PIL import Image, ImageDraw, ImageFont

from .. import geo

log = logging.getLogger(__name__)

W, H = 320, 170
HEADER = 14
PAGES = ["FLAGS", "RADAR", "ALL", "STATUS"]
RANGES_KM = [15, 30, 60, 120, 240, 480]  # three rings each

BG = (0, 0, 0)
FG = (225, 228, 232)
DIM = (120, 126, 134)
HDR_BG = (18, 34, 64)
SEL_BG = (40, 62, 104)
RED = (255, 64, 64)
RED_BG = (150, 16, 16)
AMBER = (255, 190, 40)
GREEN = (90, 210, 110)
CYAN = (90, 200, 230)
GRID = (40, 70, 60)

STATUS_COLOR = {"unknown": RED, "pending": AMBER, "error": AMBER, "unchecked": AMBER, "known": GREEN,
                "skipped": DIM}
STATUS_ORDER = {"unknown": 0, "pending": 1, "error": 2, "unchecked": 2, "known": 3, "skipped": 4}

FONT_PATHS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    "/usr/share/fonts/TTF/DejaVuSansMono.ttf",
    "/usr/share/fonts/dejavu/DejaVuSansMono.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
    "/System/Library/Fonts/Menlo.ttc",
    "C:/Windows/Fonts/consola.ttf",
]
BOLD_PATHS = [p.replace("Mono.ttf", "Mono-Bold.ttf").replace("Mono-Regular", "Mono-Bold") for p in FONT_PATHS]


def load_font(size: int, bold: bool = False):
    for p in BOLD_PATHS if bold else FONT_PATHS:
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size)
    except TypeError:  # Pillow < 10.1
        return ImageFont.load_default()


def battery() -> tuple[int | None, bool]:
    for d in glob.glob("/sys/class/power_supply/*"):
        try:
            with open(f"{d}/capacity", encoding="ascii") as f:
                cap = int(f.read().strip())
        except (OSError, ValueError):
            continue
        charging = False
        try:
            with open(f"{d}/status", encoding="ascii") as f:
                charging = f.read().strip().lower() in ("charging", "full")
        except OSError:
            pass
        return cap, charging
    return None, False


def local_ip() -> str | None:
    """Address other devices can use to open the web dashboard (no packet is sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
            return None if ip.startswith("127.") else ip
    except OSError:
        return None


def fmt_alt(a) -> str:
    return "  ---" if a is None else f"{a:>5}"


def fmt_rng(m) -> str:
    if m is None:
        return "   -- "
    km = m / 1000.0
    return f"{km:5.1f}k" if km < 100 else f"{km:5.0f}k"


def fmt_age(sec: float) -> str:
    sec = max(0, sec)
    if sec < 60:
        return f"{sec:2.0f}s"
    if sec < 3600:
        return f"{sec / 60:2.0f}m"
    if sec < 86400:
        return f"{sec / 3600:2.0f}h"
    return f"{sec / 86400:2.0f}d"


class LcdUI:
    def __init__(self, app, display, keys, clock=time.time) -> None:
        self.app = app
        self.display = display
        self.keys = keys
        self.clock = clock
        self.font = load_font(11)
        self.bold = load_font(11, bold=True)
        self.big = load_font(16, bold=True)
        self.small = load_font(9)
        self.page = 0
        self.sel = {p: 0 for p in PAGES}
        self.scroll = {p: 0 for p in PAGES}
        self.detail: str | None = None  # icao shown in the detail screen
        self.help = False
        self.range_idx = 3
        self.radar_sel = 0
        self._rows: dict[str, list[dict]] = {}
        self._history: list[dict] = []
        self._history_at = 0.0
        self._last_flag_count = None
        self._alert: tuple[float, dict] | None = None
        self._rate = (0.0, 0, 0.0)  # (time, frames, frames/s)
        self._ip: tuple[float, str | None] = (0.0, None)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._dirty = True

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="lcd", daemon=True)
        self._thread.start()
        log.info("LCD UI on %s", self.display.name)

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)
        try:
            img, d = self._canvas()
            d.text((W // 2, H // 2), "adsbflag stopped", font=self.bold, fill=DIM, anchor="mm")
            self.display.show(img)
        except Exception:  # noqa: BLE001
            pass
        self.display.close()
        self.keys.close()

    def _loop(self) -> None:
        next_draw = 0.0
        while not self._stop.is_set() and not self.app.stop_event.is_set():
            for k in self.keys.read(0.1 if self._dirty else 0.25):
                self.handle_key(k)
            now = time.monotonic()
            if self._dirty or now >= next_draw:
                try:
                    self.display.show(self.render())
                except Exception as exc:  # noqa: BLE001 - never take the receiver down with the screen
                    log.exception("LCD draw failed: %s", exc)
                    time.sleep(1)
                self._dirty = False
                next_draw = now + 1.0

    # ------------------------------------------------------------------ input
    def handle_key(self, key: str) -> None:
        self._dirty = True
        if key == "quit":
            log.info("quit from keyboard")
            self.app.stop_event.set()
            return
        if key == "shot":
            self.screenshot()
            return
        if key == "help":
            self.help = not self.help
            return
        if key == "h" and not self.detail:
            self.help = not self.help
            return
        if self.help:
            if key in ("back", "enter", "h"):
                self.help = False
            return
        if self.detail:
            if key in ("back", "enter"):
                self.detail = None
            elif key in ("up", "down"):
                rows = self._rows.get(PAGES[self.page]) or []
                if rows:
                    p = PAGES[self.page]
                    self.sel[p] = (self.sel[p] + (1 if key == "down" else -1)) % len(rows)
                    self.detail = rows[self.sel[p]]["icao"]
            return
        page = PAGES[self.page]
        if key in ("tab", "right"):
            self.page = (self.page + 1) % len(PAGES)
        elif key == "left":
            self.page = (self.page - 1) % len(PAGES)
        elif key in ("1", "2", "3", "4"):
            self.page = int(key) - 1
        elif page == "RADAR":
            if key in ("up", "+"):
                self.range_idx = max(0, self.range_idx - 1)
            elif key in ("down", "-"):
                self.range_idx = min(len(RANGES_KM) - 1, self.range_idx + 1)
            elif key == "enter":
                self.radar_sel += 1
        elif key in ("up", "down"):
            n = len(self._rows.get(page) or [])
            if n:
                self.sel[page] = max(0, min(n - 1, self.sel[page] + (1 if key == "down" else -1)))
        elif key == "enter":
            rows = self._rows.get(page) or []
            if rows:
                self.detail = rows[min(self.sel[page], len(rows) - 1)]["icao"]

    def screenshot(self) -> str | None:
        folder = os.path.join(getattr(self.app.cfg, "data_dir", "") or ".", "screenshots")
        try:
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, time.strftime("adsbflag_%Y%m%d_%H%M%S.png"))
            self.render().save(path)
            log.info("screenshot saved to %s", path)
            self._alert = (self.clock(), {"text": "screenshot saved"})
            return path
        except OSError as exc:
            log.warning("screenshot failed: %s", exc)
            return None

    # ------------------------------------------------------------------ data
    def _gather(self) -> tuple[list[dict], dict]:
        app = self.app
        aircraft = app.tracker.snapshot()
        now = self.clock()
        if app.tracker.data_clock and app.tracker.latest_ts:
            now = app.tracker.latest_ts
        for a in aircraft:
            a["_age"] = now - a["last_seen"]
        stats = {**app.tracker.stats, **app.counts, "lookup_pending": app.worker.pending(),
                 **{f"lookup_{k}": v for k, v in app.lookups.stats.items()}}
        # new-flag alert
        flagged_total = app.counts.get("unknown", 0)
        if self._last_flag_count is not None and flagged_total > self._last_flag_count and app.recent_flags:
            self._alert = (self.clock(), {"text": "NEW UNKNOWN", **app.recent_flags[0]})
        self._last_flag_count = flagged_total
        # frames/s
        t0, f0, rate = self._rate
        t1 = time.monotonic()
        if t1 - t0 >= 2.0:
            rate = (stats["frames"] - f0) / (t1 - t0) if t0 else 0.0
            self._rate = (t1, stats["frames"], rate)
        stats["rate"] = self._rate[2]
        stats["now"] = now
        return aircraft, stats

    def _flag_rows(self, aircraft: list[dict], now: float) -> list[dict]:
        live = [a for a in aircraft if a.get("flagged")]
        live.sort(key=lambda a: (a["range_m"] is None, a["range_m"] or 0))
        for a in live:
            a["_live"] = True
        seen = {a["icao"] for a in live}
        if time.monotonic() - self._history_at > 5:
            try:
                self._history = self.app.store.flagged_rows()
            except Exception:  # noqa: BLE001
                self._history = []
            self._history_at = time.monotonic()
        hist = []
        for r in self._history:
            if r["icao"] in seen:
                continue
            hist.append({
                "icao": r["icao"], "_live": False, "callsign": (r.get("callsigns") or "").split(",")[0] or None,
                "altitude": r.get("max_alt"), "range_m": r.get("min_range_m"), "bearing": r.get("min_range_bearing"),
                "_age": now - (r.get("last_seen") or now), "squawk": (r.get("squawks") or "").split(",")[0] or None,
                "lookup_status": "unknown", "flagged": True, "_history": r,
            })
        return live + hist

    # ------------------------------------------------------------------ drawing
    def _canvas(self):
        img = Image.new("RGB", (W, H), BG)
        return img, ImageDraw.Draw(img)

    def render(self):
        aircraft, stats = self._gather()
        now = stats["now"]
        self._rows["FLAGS"] = self._flag_rows(aircraft, now)
        self._rows["ALL"] = sorted(aircraft, key=lambda a: (STATUS_ORDER.get(a["lookup_status"], 5),
                                                            a["range_m"] is None, a["range_m"] or 0, a["icao"]))
        img, d = self._canvas()
        self._header(d, aircraft, stats)
        if self.help:
            self._draw_help(d)
        elif self.detail:
            self._draw_detail(d, aircraft, now)
        else:
            getattr(self, "_draw_" + PAGES[self.page].lower())(d, aircraft, stats)
        self._draw_alert(d)
        if img.size != (self.display.width, self.display.height):
            img = img.resize((self.display.width, self.display.height))
        return img

    def _header(self, d, aircraft, stats) -> None:
        live_flags = sum(1 for a in aircraft if a.get("flagged"))
        alert = self._alert is not None and self.clock() - self._alert[0] < 8 and "icao" in self._alert[1]
        d.rectangle((0, 0, W, HEADER - 1), fill=RED_BG if alert and int(self.clock() * 2) % 2 else HDR_BG)
        title = "DETAIL" if self.detail else ("HELP" if self.help else PAGES[self.page])
        d.text((3, 1), title, font=self.bold, fill=FG)
        x = 62
        d.text((x, 1), f"ac {len(aircraft)}", font=self.font, fill=FG)
        x += 42
        d.text((x, 1), f"unk {live_flags}", font=self.bold if live_flags else self.font,
               fill=RED if live_flags else DIM)
        x += 46
        pend = stats.get("lookup_pending", 0)
        d.text((x, 1), f"q {pend}", font=self.font, fill=AMBER if pend else DIM)
        # right side: location, net, battery, clock
        right = time.strftime("%H:%M")
        cap, charging = battery()
        if cap is not None:
            right = f"{cap}%{'+' if charging else ''} " + right
        d.text((W - 3, 1), right, font=self.font, fill=FG, anchor="ra")
        rw = d.textlength(right, font=self.font)
        obs = self.app.tracker.observer
        gps = self.app.gps
        if gps and obs and obs.source == "gps":
            loc, col = "GPS", GREEN
        elif obs:
            loc, col = "LOC", CYAN
        else:
            loc, col = "LOC", RED
        d.text((W - 8 - rw, 1), loc, font=self.font, fill=col, anchor="ra")
        net_bad = stats.get("lookup_errors", 0) and not stats.get("lookup_http", 0)
        lw = d.textlength(loc, font=self.font)
        d.text((W - 13 - rw - lw, 1), "NET", font=self.font, fill=RED if net_bad else GREEN, anchor="ra")

    def _row_bg(self, d, y, selected: bool) -> None:
        if selected:
            d.rectangle((0, y - 1, W, y + 11), fill=SEL_BG)

    def _list(self, d, page: str, rows: list[dict], line, empty: list[str]) -> None:
        top = HEADER + 13
        d.text((3, HEADER + 1), line(None), font=self.small, fill=DIM)
        if not rows:
            for i, t in enumerate(empty):
                d.text((W // 2, 70 + i * 15), t, font=self.font if i else self.bold, fill=DIM if i else FG,
                       anchor="mm")
            return
        per = (H - top) // 13
        sel = self.sel[page] = min(self.sel[page], len(rows) - 1)
        sc = self.scroll[page]
        if sel < sc:
            sc = sel
        elif sel >= sc + per:
            sc = sel - per + 1
        self.scroll[page] = sc
        for i, a in enumerate(rows[sc:sc + per]):
            y = top + i * 13
            self._row_bg(d, y, sc + i == sel)
            text, color = line(a)
            d.text((3, y), text, font=self.font, fill=color)
        if len(rows) > per:  # scroll bar
            bar_h = max(6, (H - top) * per // len(rows))
            by = top + (H - top - bar_h) * sc // max(1, len(rows) - per)
            d.rectangle((W - 3, by, W - 1, by + bar_h), fill=DIM)

    def _draw_flags(self, d, aircraft, stats) -> None:
        def line(a):
            if a is None:
                return "ICAO   CALLSIGN   ALT   RANGE BRG  AGE   red=now grey=past"
            comp = geo.compass_point(a["bearing"]) if a.get("bearing") is not None else "--"
            sq = a.get("squawk") or ""
            emerg = sq in ("7500", "7600", "7700")
            text = (f"{a['icao']:6} {(a.get('callsign') or ''):8} {fmt_alt(a.get('altitude'))} "
                    f"{fmt_rng(a.get('range_m'))} {comp:3} {fmt_age(a['_age'])}{' ' + sq if emerg else ''}")
            return text, (RED if a["_live"] else DIM)

        self._list(d, "FLAGS", self._rows["FLAGS"], line, [
            "No unknown aircraft", f"{len(aircraft)} tracked, {stats.get('known', 0)} known, "
                                   f"{stats.get('lookup_pending', 0)} being looked up",
            "Tab: radar / all aircraft / status"])

    def _draw_all(self, d, aircraft, stats) -> None:
        def line(a):
            if a is None:
                return "ICAO   CALLSIGN   ALT   RANGE BRG  STATUS", None
            comp = geo.compass_point(a["bearing"]) if a.get("bearing") is not None else "--"
            st = a["lookup_status"]
            label = {"unknown": "UNKNOWN", "known": (a.get("lookup_info") or {}).get("registration") or "known"}.get(
                st, st)
            text = (f"{a['icao']:6} {(a.get('callsign') or ''):8} {fmt_alt(a.get('altitude'))} "
                    f"{fmt_rng(a.get('range_m'))} {comp:3} {label[:9]}")
            return text, STATUS_COLOR.get(st, FG)

        self._list(d, "ALL", self._rows["ALL"], lambda a: line(a) if a else line(a)[0],
                   ["No aircraft yet", f"{stats['frames']} frames received", "Check the antenna and the source"])

    def _draw_radar(self, d, aircraft, stats) -> None:
        cx, cy, r = 78, HEADER + 1 + 77, 76
        rng_km = RANGES_KM[self.range_idx]
        obs = self.app.tracker.observer
        for frac in (1 / 3, 2 / 3, 1.0):
            rr = r * frac
            d.ellipse((cx - rr, cy - rr, cx + rr, cy + rr), outline=GRID)
        d.line((cx, cy - r, cx, cy + r), fill=GRID)
        d.line((cx - r, cy, cx + r, cy), fill=GRID)
        d.text((cx, cy - r + 1), "N", font=self.small, fill=DIM, anchor="mt")
        d.text((2, H - 2), f"{rng_km // 3} km/ring", font=self.small, fill=DIM, anchor="ld")
        flagged = [a for a in aircraft if a.get("flagged")]
        flagged.sort(key=lambda a: (a["range_m"] is None, a["range_m"] or 0))
        sel = flagged[self.radar_sel % len(flagged)] if flagged else None
        if obs is None:
            d.text((cx, cy), "no location\nset --lat/--lon\nor --gps", font=self.small, fill=RED, anchor="mm",
                   align="center")
        else:
            d.rectangle((cx - 1, cy - 1, cx + 1, cy + 1), fill=CYAN)
            order = sorted(aircraft, key=lambda a: bool(a.get("flagged")))  # flagged drawn last (on top)
            for a in order:
                if a.get("range_m") is None or a.get("bearing") is None:
                    continue
                dist = a["range_m"] / 1000.0 / rng_km
                if dist > 1.0:
                    continue
                b = math.radians(a["bearing"])
                x, y = cx + r * dist * math.sin(b), cy - r * dist * math.cos(b)
                col = STATUS_COLOR.get(a["lookup_status"], FG)
                if a.get("flagged"):
                    s = 4
                    d.polygon([(x, y - s), (x + s, y + s), (x - s, y + s)], fill=RED)
                    if a is sel:
                        d.ellipse((x - 7, y - 7, x + 7, y + 7), outline=FG)
                    d.text((x + 6, y - 6), a["icao"], font=self.small, fill=RED)
                else:
                    d.rectangle((x - 1, y - 1, x + 1, y + 1), fill=col)
                if a.get("heading") is not None and a.get("speed"):
                    h = math.radians(a["heading"])
                    d.line((x, y, x + 6 * math.sin(h), y - 6 * math.cos(h)), fill=col)
        # side panel
        px = 162
        d.line((px - 4, HEADER + 2, px - 4, H - 2), fill=GRID)
        y = HEADER + 3
        if sel is None:
            off = sum(1 for a in aircraft if a.get("flagged") and a.get("range_m") is None)
            lines = [("No unknown aircraft", FG), ("on screen.", FG), ("", FG),
                     (f"{len(aircraft)} aircraft tracked", DIM),
                     (f"{sum(1 for a in aircraft if a.get('lat') is not None)} with position", DIM)]
            if off:
                lines.append((f"{off} unknown w/o position", RED))
        else:
            comp = geo.compass_point(sel["bearing"]) if sel.get("bearing") is not None else "--"
            hint = (sel.get("lookup_info") or {})
            lines = [
                (f"UNKNOWN {self.radar_sel % len(flagged) + 1}/{len(flagged)}", RED),
                (f"{sel['icao']}  {sel.get('callsign') or ''}", FG),
                (f"alt  {sel.get('altitude') or '---'} ft", FG),
                (f"rng  {fmt_rng(sel.get('range_m')).strip()} {comp}"
                 + (f" {sel['bearing']:.0f}°" if sel.get("bearing") is not None else ""), FG),
                (f"spd  {sel['speed']:.0f} kt" if sel.get("speed") else "spd  --", FG),
                (f"hdg  {sel['heading']:.0f}°" if sel.get("heading") is not None else "hdg  --", FG),
                (f"sqk  {sel.get('squawk') or '--'}", RED if sel.get("emergency") else FG),
                (f"{(hint.get('country_hint') or '').split(' (')[0][:20]}", DIM),
            ]
            if hint.get("n_number_hint"):
                lines.append((f"N# {hint['n_number_hint']}", DIM))
        for text, col in lines:
            d.text((px, y), text, font=self.font, fill=col)
            y += 13
        d.text((W - 3, H - 2), "up/dn zoom  Enter next", font=self.small, fill=DIM, anchor="rd")

    def _draw_status(self, d, aircraft, stats) -> None:
        app = self.app
        cfg = app.cfg
        obs = app.tracker.observer
        gps = app.gps
        now = time.time()
        if time.monotonic() - self._ip[0] > 15:
            self._ip = (time.monotonic(), local_ip())
        ip = self._ip[1]
        web = cfg.web or "off"
        if cfg.web and ip and (cfg.web.startswith("0.0.0.0") or cfg.web.startswith(":")):
            web = f"http://{ip}:{cfg.web.rsplit(':', 1)[1]}"
        up = now - app.started
        lines = [
            ("source", str(getattr(cfg, "source", "?"))[:34], FG),
            ("frames", f"{stats['frames']}  ({stats['rate']:.0f}/s)", GREEN if stats["rate"] > 0 else AMBER),
            ("aircraft", f"{len(aircraft)} now: {stats.get('known', 0)} known, {stats.get('unknown', 0)} unknown", FG),
            ("lookups", f"{stats.get('lookup_http', 0)} web, {stats.get('lookup_cache_hits', 0)} cache, "
                        f"{stats.get('lookup_errors', 0)} err, {stats.get('lookup_pending', 0)} queued",
             RED if stats.get("lookup_errors") and not stats.get("lookup_http") else FG),
            ("providers", ",".join(p.name for p in app.providers) or "NONE", FG if app.providers else RED),
            ("location", f"{obs.lat:.4f},{obs.lon:.4f} {obs.source}" if obs else "not set", FG if obs else RED),
            ("gps", (f"{gps.status}" + (f", {app.last_fix.satellites} sats" if app.last_fix and
                                         app.last_fix.satellites is not None else "")) if gps else "off", FG),
            ("wifi ip", ip or "not connected", FG if ip else AMBER),
            ("dashboard", web, FG),
            ("uptime", f"{int(up // 3600)}h{int(up % 3600 // 60):02d}m", FG),
        ]
        y = HEADER + 2
        for k, v, col in lines:
            d.text((3, y), k, font=self.small, fill=DIM)
            d.text((64, y - 1), v[:36], font=self.font, fill=col)
            y += 15 if y < H - 30 else 14

    def _draw_detail(self, d, aircraft, now) -> None:
        a = next((x for x in aircraft if x["icao"] == self.detail), None)
        if a is None:  # from history
            a = next((x for x in self._rows.get("FLAGS", []) if x["icao"] == self.detail), None)
        if a is None:
            d.text((W // 2, H // 2), f"{self.detail} no longer tracked", font=self.font, fill=DIM, anchor="mm")
            return
        st = a.get("lookup_status", "?")
        col = STATUS_COLOR.get(st, FG)
        y = HEADER + 2
        d.text((3, y), a["icao"], font=self.big, fill=col)
        d.text((70, y + 1), a.get("callsign") or "", font=self.big, fill=FG)
        label = {"unknown": "NO PUBLIC RECORD", "known": "KNOWN", "pending": "LOOKING UP"}.get(st, st.upper())
        d.text((W - 3, y + 3), label, font=self.bold, fill=col, anchor="ra")
        y += 21
        info = a.get("lookup_info") or {}
        hist = a.get("_history")
        comp = geo.compass_point(a["bearing"]) if a.get("bearing") is not None else "--"

        def v(x, unit=""):
            return "--" if x is None else f"{x:.0f}{unit}" if isinstance(x, float) else f"{x}{unit}"

        left = [
            ("alt", v(a.get("altitude"), " ft")),
            ("spd", v(a.get("speed"), " kt")),
            ("hdg", v(a.get("heading"), "°")),
            ("v/s", v(a.get("vertical_rate"), " fpm")),
            ("sqk", v(a.get("squawk"))),
            ("msgs", v(a.get("messages") or (hist or {}).get("messages"))),
            ("rssi", "--" if a.get("rssi") is None else f"{a['rssi']:.1f} dB"),
        ]
        rng = a.get("range_m")
        right = [
            ("range", f"{rng / 1000:.1f} km {comp}" if rng is not None else "--"),
            ("brg", v(a.get("bearing"), "°")),
            ("closest", f"{a['min_range_m'] / 1000:.1f} km" if a.get("min_range_m") is not None else "--"),
            ("pos", f"{a['lat']:.3f},{a['lon']:.3f}" if a.get("lat") is not None else "none"),
            ("seen", f"{fmt_age(a.get('_age', 0)).strip()} ago"),
            ("first", time.strftime("%H:%M:%S", time.localtime(a["first_seen"])) if a.get("first_seen") else
             (time.strftime("%m-%d %H:%M", time.localtime(hist["first_seen"])) if hist and hist.get("first_seen")
              else "--")),
        ]
        for i, (k, val) in enumerate(left):
            d.text((3, y + i * 13), k, font=self.small, fill=DIM)
            d.text((32, y + i * 13 - 1), val, font=self.font, fill=RED if k == "sqk" and a.get("emergency") else FG)
        for i, (k, val) in enumerate(right):
            d.text((140, y + i * 13), k, font=self.small, fill=DIM)
            d.text((186, y + i * 13 - 1), val[:19], font=self.font, fill=FG)
        y = H - 27
        if st == "known":
            desc = " ".join(str(info[k]) for k in ("registration", "type", "manufacturer", "owner", "icao_type")
                            if info.get(k))
            d.text((3, y), desc[:45], font=self.font, fill=GREEN)
            d.text((3, y + 13), f"source: {info.get('source', '?')}", font=self.small, fill=DIM)
        else:
            hint = info.get("country_hint") or (hist or {}).get("country_hint")
            nn = info.get("n_number_hint") or (hist or {}).get("n_number_hint")
            d.text((3, y), (f"block: {hint or '?'}" + (f"   N#: {nn}" if nn else ""))[:56], font=self.small,
                   fill=AMBER)
            d.text((3, y + 13), "Esc back   up/dn next aircraft", font=self.small, fill=DIM)

    def _draw_help(self, d) -> None:
        rows = [
            ("Tab  Z / C", "switch page (1-4 jump)"),
            ("F / X", "move selection; radar: zoom"),
            ("Enter", "open aircraft; radar: next"),
            ("Esc", "back"),
            ("hold Esc", "quit to launcher"),
            ("Fn+P", "screenshot to data folder"),
            ("H", "this help"),
        ]
        y = HEADER + 4
        for k, v in rows:
            d.text((6, y), k, font=self.bold, fill=CYAN)
            d.text((96, y), v, font=self.font, fill=FG)
            y += 14
        d.text((6, y + 4), "red = no public record   amber = lookup pending", font=self.small, fill=DIM)
        d.text((6, y + 15), "green = known   grey = history / skipped", font=self.small, fill=DIM)

    def _draw_alert(self, d) -> None:
        if not self._alert:
            return
        t, info = self._alert
        if self.clock() - t > 8:
            self._alert = None
            return
        if "icao" in info:
            where = (f"{info['range_km']:.1f} km {info.get('compass') or ''}" if info.get("range_km") is not None
                     else "no position")
            text = f"NEW UNKNOWN {info['icao']} {info.get('callsign') or ''} {where}"
            fill, fg = RED_BG, FG
        else:
            text, fill, fg = info["text"], SEL_BG, FG
        tw = d.textlength(text, font=self.bold)
        x0 = max(2, (W - tw) / 2 - 6)
        d.rectangle((x0, H - 20, W - x0, H - 3), fill=fill, outline=fg)
        d.text((W / 2, H - 12), text, font=self.bold, fill=fg, anchor="mm")
