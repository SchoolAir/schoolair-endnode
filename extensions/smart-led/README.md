# Smart status LED (extension, experimental)

Not part of the SchoolAir Flower release or the card image. Admins install it by hand
on a test unit. Listed for super users at schoolair.org/portal/extensions.html.

What it does: one WS2812-type smart LED shows the unit's status, by rhythm and colour:

| Status | Pattern | Colour |
|---|---|---|
| All fine | slow breathe (5 s) | green |
| Connecting / no reading yet | fast pulse (1.5 s) | blue |
| Waiting for set-up | double blink | blue |
| Error | one blink a second | red |
| Sensor failing | steady | amber |

It is drawn by the Pi's SPI hardware, not pigpio, so it runs beside the flower's motor.

Wiring: data (DIN) through 330 Ω to pin 19 (GPIO10); power to pin 4 (5 V); ground to
pin 20. Set the part in `smart_led.py` (`LED_PART`) or per unit in `/etc/schoolair-smart-led`.
Status (2026-12-05): the trial LED (Worldsemi WS2812D-F5) never lit on the test unit;
leg order and supply voltage are unconfirmed.

Install: copy this folder to the unit, `sudo ./install.sh`, then reboot once.
It adds `dtparam=spi=on` and `core_freq=250` to config.txt.
Remove: `sudo ./uninstall.sh`, then reboot once.
