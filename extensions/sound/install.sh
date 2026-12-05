#!/bin/bash
# Install the sound commands extension (experiment) on a SchoolAir Flower unit.
# Not part of the release or the card image. Needs a USB microphone.
#   sudo ./install.sh
set -euo pipefail
cd "$(dirname "$0")"
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
command -v arecord >/dev/null || apt-get install -y alsa-utils
install -d -o admin -g admin /home/admin/sound
install -o admin -g admin -m 644 sound_listener.py /home/admin/sound/
install -m 644 schoolair-sound.service /etc/systemd/system/
install -d /etc/systemd/system/schoolair-sound.service.d
[ -e /etc/systemd/system/schoolair-sound.service.d/settings.conf ] || [ -e /etc/systemd/system/schoolair-sound.service.d/lights.conf ] \
  || install -m 644 settings.conf.example /etc/systemd/system/schoolair-sound.service.d/settings.conf
systemctl daemon-reload
systemctl enable --now schoolair-sound
echo "installed; it only logs until you set SOUND_LIGHTS in /etc/systemd/system/schoolair-sound.service.d/settings.conf"
echo "watch it: journalctl -u schoolair-sound -f"
