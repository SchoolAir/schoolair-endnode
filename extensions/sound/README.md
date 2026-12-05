# Sound commands (extension, experimental)

Not part of the SchoolAir Flower release or the card image. Admins install it by hand
on a test unit. Listed for super users at schoolair.org/portal/extensions.html.

What it does (plain Python, no audio is stored):
- **Three whistles at the same pitch** (within 1.5 s of each other) toggle a Shelly switch
  (`SOUND_LIGHTS`) and can play a clip through NR Horn (`SOUND_CLIP`).
- **Two-tone whistle**: rising restarts the flower service, falling stops it and lowers the
  flower. Room noise has twice been taken for a falling two-tone, so set
  `SOUND_ACTIONS=0` on a unit where that matters.
- Claps and knocks are only logged.

Hardware: a USB microphone (found by name, `plughw:CARD=Device,DEV=0`; change with `SOUND_DEVICE`).

Install: copy this folder to the unit, then `sudo ./install.sh`. Settings:
`/etc/systemd/system/schoolair-sound.service.d/settings.conf` (see `settings.conf.example`).
Remove: `sudo ./uninstall.sh`.
