# Running adsbflag on the M5Stack Cardputer Zero

The Cardputer Zero is a full Linux handheld: a Raspberry Pi CM0 (quad Cortex-A53, 1 GHz, 512 MB RAM), Debian
13 arm64, a 1.9" 320x170 LCD, a 46-key keyboard, Wi-Fi, a USB-A host port and two USB-C ports, and a 1750 mAh
battery. An RTL-SDR plugs straight into its USB-A port, so the whole receiver fits in a pocket. adsbflag runs
on it unchanged. The `--lcd` front end puts the results on the built-in screen and keyboard.

![flags](img/lcd_flags.png) ![radar](img/lcd_radar.png)
![detail](img/lcd_detail.png) ![status](img/lcd_status.png)

## What you need

* Cardputer Zero with the stock OS, on Wi-Fi. Wi-Fi is needed for the public lookups.
* An RTL-SDR (Nooelec NESDR, RTL-SDR Blog V3/V4 and similar) in the **USB-A** port. If it sits too close to
  the case, use a short extension. The left-side USB switch must be on **Host**, because Slave mode turns off
  the USB-A port.
* A 1090 MHz antenna. A 6.9 cm quarter-wave whip works. Get it near a window or outdoors.
* Optional: a USB GPS. Two devices need a small powered hub, or the Cardputer's USB-C host port with an
  adapter. You can also type your lat/lon into the config.

## Install (about 5 minutes, plus 10 for readsb)

Copy `adsb-flagger.tar.gz` to the device (`scp adsb-flagger.tar.gz pi@<cardputer-ip>:`), then on the
Cardputer (over SSH or in its terminal):

```bash
tar xzf adsb-flagger.tar.gz && cd adsb-flagger
sh cardputer/install.sh --with-readsb     # leave off --with-readsb to use rtl_adsb (quicker, less range)
sudo reboot                               # picks up the plugdev/video/input groups
```

Then edit `~/.local/share/adsbflag/adsbflag.toml` and set `lat`/`lon`, unless you use a GPS. Open
**ADS-B Flag** from the launcher.

The installer:

* apt-installs `python3-pil`, `python3-numpy`, `python3-serial`, `rtl-sdr` and fonts. Pillow draws the screen.
* blacklists the DVB-T kernel driver so librtlsdr can open the dongle
* makes a venv in `~/.local/share/adsbflag-venv` and copies the Cardputer config to
  `~/.local/share/adsbflag/adsbflag.toml`
* with `--with-readsb`, builds readsb with RTL-SDR support. Debian's own `readsb` package is built without
  it. If you installed **zeroSDR** from the Cardputer AppStore, its readsb already has RTL-SDR support, and
  you can skip the flag.
* adds the APPLaunch entry (`/usr/share/APPLaunch/applications/adsbflag.desktop`) and its wrapper script

## Why readsb and not the built-in demodulator

The built-in Python demodulator (`--source sdr`) has to process 2 million samples a second. That is fine on a
laptop, but it would saturate the CM0. `--source readsb` starts readsb, a C decoder that uses about 20% of one
core and has the best sensitivity, and reads its Beast feed on `localhost:30005`. If a readsb or dump1090 is
already serving that port, adsbflag uses it instead of starting another. `rtl_adsb` comes with the
`rtl-sdr` package, so it needs no build, but it decodes fewer weak frames.

If you already have a receiver elsewhere on the network, the Cardputer can be a pocket display only, with no
dongle: `source = "beast://piaware.local:30005"`.

## Using it

| Key | What it does |
|---|---|
| `Tab`, or `Z` / `C` (left/right) | switch page: FLAGS, RADAR, ALL, STATUS (or press `1`-`4`) |
| `F` / `X` (up/down) | move the selection. On RADAR, zoom (15-480 km) |
| `Enter` | open the selected aircraft. On RADAR, step through the unknown aircraft |
| `Esc` | back. **Hold Esc 1.5 s to quit** to the launcher |
| `H` / `Fn+H` | key help |
| `Fn+P` | screenshot to `~/.local/share/adsbflag/screenshots/` |

* **FLAGS**: aircraft with no public record. Red ones are being received now. Grey ones are from earlier
  sessions, from the SQLite history.
* **RADAR**: north-up plot around you. Red triangles are unknown aircraft, green dots are known ones, and amber
  dots are still being looked up. The side panel shows the selected unknown aircraft.
* **ALL**: every aircraft, with its status or registration.
* **DETAIL**: altitude, speed, heading, squawk (red for 7500/7600/7700), range, bearing, closest approach,
  position, and for unknown aircraft the ICAO block's country and the algorithmic US N-number.
* **Header**: aircraft count, unknown count, lookup queue, `NET` (red when lookups are failing), `LOC`
  (green for GPS fix, cyan for manual position, red for none), battery and clock. It flashes red, with a banner,
  when a new unknown aircraft appears.
* **STATUS** shows the Wi-Fi IP. The full web dashboard is at `http://<that ip>:8080` from a phone or laptop on
  the same network. Set `web = "127.0.0.1:8080"` in the config to keep it private.

All data stays where it is on other platforms (`~/.local/share/adsbflag`): `adsbflag.sqlite3`,
`flagged_events.jsonl`, and `adsbflag export flagged.csv`. The app log is `adsbflag.log` in the same folder.

## Offline use

Without Wi-Fi the public lookups fail. By design, a failed lookup never produces a flag, so nothing is flagged
and the header shows `NET` in red. For US airspace, run `~/.local/share/adsbflag-venv/bin/adsbflag faa-sync`
once while online (about 60 MB). FAA lookups then work offline, and non-US addresses are retried when Wi-Fi
comes back.

## Battery

The dongle draws about 300 mA and the CM0 with readsb about 400 mA, so expect roughly 2 to 2.5 hours from the
internal battery. Use a USB-C power bank on the charge port for longer sessions.

## Troubleshooting

```bash
~/.local/share/adsbflag-venv/bin/adsbflag devices   # dongle, readsb, framebuffer, keyboard, GPS
tail -f ~/.local/share/adsbflag/adsbflag.log
rtl_test -t                                          # is the dongle visible?
```

* **Screen stays on the launcher, or "LCD UI not started"**: the user needs the `video` group (`groups`).
  The panel is `/dev/fb_lcd`. Pass `--lcd /dev/fbN` to override.
* **Keys do nothing**: the user needs the `input` group. The keyboard is
  `/dev/input/by-path/platform-3f804000.i2c-event`. Pass `--keyboard /dev/input/eventN` to override.
* **`readsb exited ... SDR type 'rtlsdr' not recognized`**: that is Debian's readsb. Rerun
  `sh cardputer/install.sh --with-readsb`, or set `source = "rtl_adsb"`.
* **`usb_claim_interface error -6`**: something else has the dongle, usually zeroSDR or a readsb service. Close
  it, or run `sudo systemctl disable --now readsb`.
* **No frames**: check the antenna, and try `gain = "auto"` or `40`.
* Run it in a terminal without the launcher with `adsbflag run --lcd auto`. Over SSH, `--lcd png:/tmp/lcd.png`
  renders the screen to a PNG you can copy off.
