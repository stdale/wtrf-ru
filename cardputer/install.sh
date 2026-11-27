#!/bin/sh
# Install adsbflag on an M5Stack Cardputer Zero (Debian 13 arm64, user "pi").
# Run from the unpacked adsb-flagger folder:   sh cardputer/install.sh [--with-readsb]
set -eu
HERE="$(cd "$(dirname "$0")/.." && pwd)"
DATA="$HOME/.local/share/adsbflag"
VENV="$HOME/.local/share/adsbflag-venv"
WITH_READSB=0
[ "${1:-}" = "--with-readsb" ] && WITH_READSB=1

echo "== packages"
sudo apt-get update
sudo apt-get install -y python3-venv python3-pil python3-numpy python3-serial python3-setuptools rtl-sdr \
    fonts-dejavu-core

echo "== permissions (dongle, screen, keyboard)"
sudo usermod -aG plugdev,video,input "$USER"
echo 'blacklist dvb_usb_rtl28xxu' | sudo tee /etc/modprobe.d/rtlsdr-blacklist.conf >/dev/null
sudo rmmod dvb_usb_rtl28xxu 2>/dev/null || true

echo "== python environment"
python3 -m venv --system-site-packages "$VENV"
"$VENV/bin/pip" install --no-deps --no-build-isolation -e "$HERE"
mkdir -p "$DATA"
[ -f "$DATA/adsbflag.toml" ] || cp "$HERE/cardputer/adsbflag.cardputer.toml" "$DATA/adsbflag.toml"

if [ "$WITH_READSB" = 1 ] && ! readsb --help 2>&1 | grep -q rtlsdr; then
    echo "== building readsb with RTL-SDR support (Debian's package has none; ~10 min)"
    sudo apt-get install -y build-essential git libusb-1.0-0-dev librtlsdr-dev libncurses-dev zlib1g-dev \
        libzstd-dev pkg-config
    rm -rf /tmp/readsb-src
    git clone --depth 1 https://github.com/wiedehopf/readsb.git /tmp/readsb-src
    make -C /tmp/readsb-src -j"$(nproc)" RTLSDR=yes
    sudo install -m 755 /tmp/readsb-src/readsb /usr/local/bin/readsb
    sudo systemctl disable --now readsb.service 2>/dev/null || true
fi

echo "== launcher entry"
sudo install -d /usr/share/APPLaunch/bin /usr/share/APPLaunch/applications /usr/share/APPLaunch/share/images
sudo install -m 755 "$HERE/cardputer/run-adsbflag" /usr/share/APPLaunch/bin/run-adsbflag
sudo install -m 644 "$HERE/cardputer/adsbflag.desktop" /usr/share/APPLaunch/applications/adsbflag.desktop
sudo install -m 644 "$HERE/cardputer/adsbflag.png" /usr/share/APPLaunch/share/images/adsbflag.png
XDG_RUNTIME_DIR=/run/user/$(id -u) systemctl --user restart APPLaunch.service 2>/dev/null || true

if ! command -v readsb >/dev/null 2>&1; then
    sed -i 's/^source = "readsb"/source = "rtl_adsb"/' "$DATA/adsbflag.toml"
    echo "note: readsb not installed, so the source is set to rtl_adsb. For better range: sh cardputer/install.sh --with-readsb"
fi
echo
echo "Done. Log out and back in (or reboot) once for the new groups, then:"
echo "  1. edit $DATA/adsbflag.toml and set lat/lon (or plug in a USB GPS)"
echo "  2. plug the RTL-SDR into the USB-A port, open 'ADS-B Flag' from the launcher"
echo "  check hardware any time with: $VENV/bin/adsbflag devices"
