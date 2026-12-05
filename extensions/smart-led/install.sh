#!/bin/bash
# Install the smart LED extension (experimental) on a SchoolAir Flower unit.
# Not part of the release or the card image. Takes effect after one reboot.
#   sudo ./install.sh
set -euo pipefail
cd "$(dirname "$0")"
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
CFG=/boot/firmware/config.txt; [ -f "$CFG" ] || CFG=/boot/config.txt
install -d -o admin -g admin /home/admin/smart-led
install -o admin -g admin -m 644 smart_led.py /home/admin/smart-led/
install -m 644 schoolair-smart-led.service /etc/systemd/system/
# SPI on GPIO10, and a steady core clock so the SPI clock (and the LED's pulses) hold.
grep -q '^dtparam=spi=on' "$CFG"  || printf '%s\n' "# SchoolAir smart LED: SPI on GPIO10" "dtparam=spi=on" >> "$CFG"
grep -q '^core_freq=' "$CFG"      || printf '%s\n' "# SchoolAir smart LED: steady SPI clock" "core_freq=250" >> "$CFG"
systemctl daemon-reload
systemctl enable schoolair-smart-led
echo "installed; reboot once to turn SPI on (sudo reboot)"
