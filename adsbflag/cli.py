"""Command line interface: ``adsbflag run|devices|replay-sim|faa-sync|export|lookup``."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tomllib
from dataclasses import fields

from . import __version__
from .app import App, Config
from .store import Store, default_data_dir


def load_config(path: str | None) -> dict:
    candidates = [path] if path else [
        os.path.join(os.getcwd(), "adsbflag.toml"),
        os.path.join(default_data_dir(), "adsbflag.toml"),
    ]
    for p in candidates:
        if p and os.path.exists(p):
            with open(p, "rb") as f:
                data = tomllib.load(f)
            logging.getLogger(__name__).info("loaded config %s", p)
            return data
    if path:
        raise SystemExit(f"config file {path} not found")
    return {}


def build_config(args: argparse.Namespace) -> Config:
    data = load_config(args.config)
    flat: dict = {}
    for section in ("", "receiver", "location", "lookup", "output"):
        src = data if not section else data.get(section, {})
        for k, v in src.items():
            if not isinstance(v, dict):
                flat[k] = v
    valid = {f.name for f in fields(Config)}
    cfg = Config(**{k: v for k, v in flat.items() if k in valid})
    for k in valid:
        v = getattr(args, k, None)
        if v is not None:
            setattr(cfg, k, v)
    if isinstance(cfg.providers, str):
        cfg.providers = [p.strip() for p in cfg.providers.split(",") if p.strip()]
    cfg.data_dir = os.path.expanduser(cfg.data_dir or default_data_dir())
    for key in ("record",):
        if getattr(cfg, key):
            setattr(cfg, key, os.path.expanduser(getattr(cfg, key)))
    if cfg.web in ("", "off", "none"):
        cfg.web = None
    return cfg


def cmd_run(args) -> int:
    cfg = build_config(args)
    if cfg.lat is None and (not cfg.gps or cfg.gps == "none"):
        print("note: no --lat/--lon and no --gps: aircraft are still flagged, but range/bearing is unavailable",
              file=sys.stderr)
    app = App(cfg)
    import signal

    for sig in ("SIGTERM", "SIGHUP"):  # launcher / systemd stop: shut down cleanly (stops readsb, saves flags)
        if hasattr(signal, sig):
            try:
                signal.signal(getattr(signal, sig), lambda *_: app.stop_event.set())
            except (ValueError, OSError):
                pass
    app.run()
    return 0


def cmd_devices(args) -> int:
    ok = True
    print("RTL-SDR devices:")
    try:
        from .sources.rtlsdr import list_devices

        devs = list_devices()
        for i, d in enumerate(devs):
            print(f"  sdr:{i}  {d}")
        if not devs:
            print("  none found (plug in the Nooelec / RTL-SDR dongle)")
            ok = False
    except Exception as exc:  # noqa: BLE001
        print(f"  {exc}")
        ok = False
    try:
        import numpy  # noqa: F401

        print("numpy: ok")
    except ImportError:
        print("numpy: missing (pip install numpy) -> built-in demodulator unavailable, use rtl_adsb or dump1090")
    import shutil

    print("rtl_adsb:", shutil.which("rtl_adsb") or "not on PATH")
    print("readsb:", shutil.which("readsb") or "not on PATH")
    try:
        from .lcd.display import find_framebuffer
        from .lcd.keys import find_keyboard

        print("LCD framebuffer:", find_framebuffer() or "none")
        print("keyboard:", find_keyboard() or "none")
        import PIL

        print("Pillow:", PIL.__version__, "(LCD UI available)")
    except ImportError:
        print("Pillow: missing (apt install python3-pil) -> --lcd unavailable")
    print("GPS serial ports:")
    from .gps import candidate_serial_ports

    try:
        import serial  # noqa: F401
    except ImportError:
        print("  pyserial missing (pip install pyserial)")
    ports = candidate_serial_ports()
    for p in ports:
        print(f"  {p}")
    if not ports:
        print("  none found")
    return 0 if ok else 1


def cmd_simfile(args) -> int:
    from .simulate import write_recording

    kw = {}
    if args.lat is not None and args.lon is not None:
        kw = {"obs_lat": args.lat, "obs_lon": args.lon}
    n = write_recording(args.output, args.seconds, seed=args.seed, **kw)
    print(f"wrote {n} frames to {args.output}")
    return 0


def cmd_faa_sync(args) -> int:
    from .faa import sync

    data_dir = args.data_dir or default_data_dir()
    os.makedirs(data_dir, exist_ok=True)
    n = sync(os.path.join(data_dir, "faa.sqlite3"))
    print(f"indexed {n} FAA registrations")
    return 0


def cmd_export(args) -> int:
    store = Store(args.data_dir or default_data_dir())
    n = store.export_csv(args.output)
    print(f"exported {n} flagged aircraft to {args.output}")
    return 0


def cmd_lookup(args) -> int:
    cfg = build_config(args)
    from .app import build_providers
    from .lookup import LookupService

    svc = LookupService(build_providers(cfg), Store(cfg.data_dir))
    for icao in args.icao:
        print(json.dumps(svc.resolve(icao, use_cache=not args.no_cache).to_dict(), indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="adsbflag", description="Flag ADS-B / Mode S aircraft with no public record")
    ap.add_argument("--version", action="version", version=__version__)
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd")

    def common(p):
        p.add_argument("-c", "--config", help="TOML config file (default ./adsbflag.toml)")
        p.add_argument("--data-dir", dest="data_dir")
        p.add_argument("--lat", type=float)
        p.add_argument("--lon", type=float)
        p.add_argument("--providers", help="comma list: faa,adsbdb,hexdb,opensky")
        p.add_argument("--offline", action="store_true", default=None, help="no internet lookups")

    run = sub.add_parser("run", help="receive and flag (default)")
    common(run)
    run.add_argument("-s", "--source", help="sdr | rtl_adsb | readsb | beast://host:30005 | sbs://host:30003 | raw://host:30002 "
                                            "| file:PATH | sim")
    run.add_argument("--gain", help="tuner gain dB, 'max' (default) or 'auto'")
    run.add_argument("--ppm", type=int)
    run.add_argument("--speed", type=float, help="replay speed (1 = real time, 0 = as fast as possible)")
    run.add_argument("--alt", dest="alt_m", type=float, help="observer altitude, metres")
    run.add_argument("--gps", help="none | auto | /dev/cu.usbmodemXXXX[@9600] | COM3 | gpsd://localhost:2947")
    run.add_argument("--record", help="append every received frame to this CSV (replay later with file:PATH)")
    run.add_argument("--web", help="dashboard bind address (default 127.0.0.1:8080, 'off' to disable)")
    run.add_argument("--min-messages", dest="min_messages", type=int)
    run.add_argument("--on-flag-command", dest="on_flag_command",
                     help="command to run when an aircraft is flagged (event JSON in $ADSBFLAG_EVENT)")
    run.add_argument("--lcd", help="small-screen UI: auto (find the LCD framebuffer), /dev/fbN, png:PATH, off")
    run.add_argument("--keyboard", help="evdev keyboard for --lcd: auto, /dev/input/eventN, none")
    run.add_argument("--lcd-rotate", dest="lcd_rotate", type=int, help="rotate the LCD image 0/90/180/270")
    run.add_argument("-q", "--quiet", action="store_true", default=None)
    run.set_defaults(func=cmd_run)

    dev = sub.add_parser("devices", help="check SDR / GPS hardware and drivers")
    dev.set_defaults(func=cmd_devices)

    sim = sub.add_parser("make-sample", help="write a synthetic recording for testing")
    sim.add_argument("output")
    sim.add_argument("--seconds", type=float, default=120)
    sim.add_argument("--seed", type=int, default=1)
    sim.add_argument("--lat", type=float)
    sim.add_argument("--lon", type=float)
    sim.set_defaults(func=cmd_simfile)

    faa = sub.add_parser("faa-sync", help="download the FAA registry for offline US lookups")
    faa.add_argument("--data-dir", dest="data_dir")
    faa.set_defaults(func=cmd_faa_sync)

    exp = sub.add_parser("export", help="export flagged aircraft to CSV")
    exp.add_argument("output")
    exp.add_argument("--data-dir", dest="data_dir")
    exp.set_defaults(func=cmd_export)

    lk = sub.add_parser("lookup", help="look up ICAO addresses manually")
    common(lk)
    lk.add_argument("icao", nargs="+")
    lk.add_argument("--no-cache", action="store_true")
    lk.set_defaults(func=cmd_lookup)

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # e.g. Windows cp1252 consoles and the flag symbol
        except (AttributeError, ValueError):
            pass
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0].startswith("-") and argv[0] not in ("-h", "--help", "--version", "-v", "--verbose"):
        argv = ["run", *argv]
    args = ap.parse_args(argv)
    if args.cmd is None:
        args = ap.parse_args(["run", *argv])
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", datefmt="%H:%M:%S")
    return args.func(args) or 0


if __name__ == "__main__":
    sys.exit(main())
