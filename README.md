# adsbflag: find aircraft with no public record

`adsbflag` receives ADS-B / Mode S transmissions at 1090 MHz from an RTL-SDR dongle (Nooelec NESDR and similar). It looks up each aircraft's 24-bit ICAO address in public databases. Aircraft with a public record are ignored. Aircraft that **no public source knows about** are flagged and logged with when they were seen, callsign, squawk, altitude, and **range and bearing from your position**. Your position comes from a USB GPS or a fixed location you enter.

* Runs anywhere Python 3.11+ runs: macOS (Apple Silicon or Intel), Windows, Linux, x86 and ARM (Raspberry Pi included). The core uses only the standard library. `numpy` is needed only for the built-in SDR demodulator, and `pyserial` only for a serial GPS.
* Includes its own Mode S decoder (CRC, CPR global and local position, altitude, velocity, callsign, squawk), tested against the published vectors from *The 1090 MHz Riddle*.
* Accepts many inputs: direct RTL-SDR, `rtl_adsb`, `rtl_tcp`, dump1090/readsb feeds (Beast, AVR raw, SBS), recordings, and a built-in simulator.
* Public lookups use [adsbdb](https://www.adsbdb.com), [hexdb.io](https://hexdb.io), optionally OpenSky, and an optional offline copy of the FAA registry. Lookups are cached in SQLite and rate-limited per provider, with back-off on errors and HTTP 429 responses.
* Network errors never cause a flag. An aircraft is flagged only when every provider that answered said "not found". Retries happen at 30 s, 2 min, 10 min and 30 min.
* Output goes to a SQLite database, a JSON-lines event log, a CSV export, a live web dashboard (table plus range/bearing radar), and an optional shell hook on each new flag.

## Handheld: M5Stack Cardputer Zero

`adsbflag run --lcd auto` draws the results on a small Linux framebuffer screen and reads its keyboard. It is
built for the Cardputer Zero (320x170 LCD) with an RTL-SDR in its USB-A port. See
[docs/CARDPUTER_ZERO.md](docs/CARDPUTER_ZERO.md) for the one-command installer and the key map.

## Quick start (macOS, Apple Silicon)

```bash
brew install python@3.13 librtlsdr
git clone https://github.com/stdale/wtrf-ru && cd wtrf-ru
python3.13 -m venv .venv && source .venv/bin/activate
pip install -e '.[all]'

# No hardware needed: replay the bundled synthetic recording with demo lookups
adsbflag run -s file:samples/synthetic_sfo.csv --lat 37.6213 --lon -122.379 --providers demo

# Live simulated traffic, real public lookups, dashboard at http://127.0.0.1:8080
adsbflag run -s sim --lat 37.6213 --lon -122.379
```

With the hardware plugged in, see [docs/HARDWARE.md](docs/HARDWARE.md):

```bash
adsbflag devices                       # checks the SDR, librtlsdr, numpy and GPS ports
adsbflag run --source sdr --gps auto   # live
```

## Sources (`--source`)

| URI | What |
|---|---|
| `sdr[:N]` | Built-in demodulator on RTL-SDR #N (needs `numpy` and librtlsdr) |
| `rtl_adsb[:N]` | Runs librtlsdr's `rtl_adsb` and reads its output (no numpy needed) |
| `readsb[:N]` | Starts readsb on RTL-SDR #N (or uses one already on `localhost:30005`) and reads its Beast feed. Best choice on small ARM boards |
| `rtltcp://host[:1234]` | I/Q from an `rtl_tcp` server, for example a Raspberry Pi or the Android "RTL-SDR driver" app |
| `beast://host[:30005]` | dump1090 / readsb Beast binary |
| `raw://host[:30002]` | dump1090 / readsb AVR text |
| `sbs://host[:30003]` | dump1090 / readsb BaseStation CSV |
| `file:PATH` | Replay: `ts,hex,rssi` CSV, AVR `*...;`, SBS, Beast binary, or `.cu8/.iq/.bin` I/Q (2 MS/s) |
| `sim[:seed]` | Simulated traffic around `--lat/--lon` |

`--record recordings/today.csv` saves every received frame, and `file:` replays it later. That is useful for tuning and bug reports.

## Location, range and bearing

* `--gps auto` scans serial ports (`/dev/cu.usbmodem*`, `/dev/ttyACM*`, `COMn` and so on), detects the baud rate, and parses NMEA GGA/RMC.
* `--gps gpsd://localhost:2947` reads from gpsd (Linux).
* The observer position is the median of the last 30 good fixes (at least 4 satellites), so a stationary station doesn't jitter.
* `--lat/--lon/--alt` set a manual location. It is used until the GPS has a fix, or always if `--gps none`.
* The GPS UTC time is compared with the system clock, and the offset is shown in the dashboard. USB NMEA timing is only good to a few hundred ms. That is fine for logging, but not for multilateration.
* Range and bearing need the aircraft to broadcast its position (ADS-B). Mode S-only transponders with no position are still flagged, but have no range or bearing.

## What counts as "no public info"

1. An address must produce at least `min_messages` CRC-verified frames (DF11/17/18) before it is looked up. Address/parity replies (DF0/4/5/20/21) are only accepted for addresses already verified. This stops bit errors from creating phantom aircraft that would be flagged.
2. DF18 non-ICAO and TIS-B addresses are skipped, because they are not real airframe addresses.
3. Providers are queried in order (`faa` for US addresses if synced, then `adsbdb`, then `hexdb`, then `opensky`). The first record with a registration, type or owner marks the aircraft as known.
4. If every provider that answered said not-found, the aircraft is flagged. Flags include hints: the country of the ICAO block, and the algorithmic N-number for US addresses.

`adsbflag faa-sync` downloads the FAA releasable aircraft database (about 60 MB) for offline US lookups.

## Data

The data folder defaults to `~/Library/Application Support/adsbflag` on macOS, `%APPDATA%\adsbflag` on Windows, and `~/.local/share/adsbflag` on Linux. Change it with `--data-dir`.

* `adsbflag.sqlite3`: tables `flagged`, `track` (position history of flagged aircraft) and `lookup_cache`
* `flagged_events.jsonl`: one line per flag or loss event
* `adsbflag export flagged.csv`: CSV of all flagged aircraft

## Configuration

Copy `adsbflag.example.toml` to `adsbflag.toml` and edit it. Command line options override the file.

## Development

```bash
pip install -e '.[dev]'
pytest -q
```

CI runs the tests on Linux x86 and ARM, macOS and Windows.
