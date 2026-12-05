#!/bin/bash
# Remove the smart LED extension and the config.txt lines install.sh added.
# Takes full effect after one reboot.
#   sudo ./uninstall.sh
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
CFG=/boot/firmware/config.txt; [ -f "$CFG" ] || CFG=/boot/config.txt
systemctl disable --now schoolair-smart-led 2>/dev/null || true
rm -f /etc/systemd/system/schoolair-smart-led.service /etc/schoolair-smart-led
rm -rf /home/admin/smart-led
sed -i -e '/^# SchoolAir smart LED: SPI on GPIO10$/,+1d' -e '/^# SchoolAir smart LED: steady SPI clock$/,+1d' "$CFG"
systemctl daemon-reload
echo "removed; reboot once to turn SPI off"
