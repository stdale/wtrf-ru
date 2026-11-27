# Hardware setup

## What to plug in

1. **USB hub.** Use a powered hub if you can. An RTL-SDR draws about 300 mA, and some dongles brown out on unpowered hubs.
2. **Nooelec NESDR (RTL2832U + R820T2/R860).** Plug it into the hub and connect the antenna. The stock telescopic antenna or a 1090 MHz antenna works. A quarter-wave whip for 1090 MHz is about **6.9 cm**. Put it as high as you can, near a window, with a clear view of the sky.
3. **USB GPS dongle** (typically u-blox 7/8 based). It needs sky view to get a fix. The first fix can take 1 to 15 minutes. Indoors it may never get one, so also pass `--lat/--lon` as a fallback.

## macOS (MacBook Pro, Apple Silicon)

No drivers are needed.

```bash
brew install librtlsdr          # provides librtlsdr.dylib plus rtl_test / rtl_adsb
cd wtrf-ru && source .venv/bin/activate
pip install -e '.[all]'

adsbflag devices
#   RTL-SDR devices:
#     sdr:0  Generic RTL2832U OEM        <- the Nooelec
#   GPS serial ports:
#     /dev/cu.usbmodem1101               <- the GPS (name varies)

rtl_test -t                      # optional: tuner check
rtl_adsb | head                  # optional: should print *8D....; lines within seconds

adsbflag run --source sdr --gps auto --lat <your lat> --lon <your lon>
# open http://127.0.0.1:8080
```

If no frames arrive:

* Check the antenna, and try `--gain 40` or `--gain auto`. Strong nearby signals can overload the tuner at max gain.
* Try `--source rtl_adsb`. If that works and `sdr` doesn't, send me a recording: run with `--record recordings/test.csv`, or capture I/Q with `rtl_sdr -f 1090000000 -s 2000000 -n 20000000 capture.cu8`.
* If the GPS is not detected, check `ls /dev/cu.*` and pass it explicitly: `--gps /dev/cu.usbmodem1101@9600`.

## Windows (including a Windows Lenovo tablet)

1. Install Python 3.11+ from python.org, then run `pip install -e ".[all]"`.
2. Run **Zadig**, choose the "Bulk-In, Interface (Interface 0)" device, and install **WinUSB**.
3. Download the osmocom rtl-sdr Windows release. Put `rtlsdr.dll` (and `libusb-1.0.dll`) next to `python.exe`, on your `PATH`, or point `ADSBFLAG_LIBRTLSDR` at it.
4. The GPS appears as `COMn` (see Device Manager): `adsbflag run --gps COM4`.

## Linux / Raspberry Pi

```bash
sudo apt install rtl-sdr python3-venv
echo 'blacklist dvb_usb_rtl28xxu' | sudo tee /etc/modprobe.d/rtlsdr.conf && sudo rmmod dvb_usb_rtl28xxu
# optional GPS daemon: sudo apt install gpsd  ->  --gps gpsd://localhost:2947
```

If dump1090-fa or readsb already runs on the machine, point at it instead of opening the dongle: `--source beast://localhost:30005`.

## Android tablet

The app needs a Python runtime. Two routes:

* **Termux**: `pkg install python` and run adsbflag there. Install the "RTL-SDR driver" app (by Martin Marinov). It owns the USB dongle and serves `rtl_tcp` on port 1234, so use `--source rtltcp://127.0.0.1:1234`. GPS can come from Android location via `termux-location`, which is not wired up yet, or from the `--lat/--lon` fallback. Open the dashboard in the tablet's browser.
* **Remote receiver**: run adsbflag on a small computer (Raspberry Pi or Mac) with the dongle, start it with `--web 0.0.0.0:8080`, and view the dashboard from the tablet.
