#!/bin/bash
# Remove the sound commands extension. Leaves alsa-utils installed.
#   sudo ./uninstall.sh
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
systemctl disable --now schoolair-sound 2>/dev/null || true
rm -f /etc/systemd/system/schoolair-sound.service
rm -rf /etc/systemd/system/schoolair-sound.service.d /home/admin/sound
systemctl daemon-reload
echo "removed"
