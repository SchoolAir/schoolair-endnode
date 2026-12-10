"""tests/test_prepare_image.py

What prepare_image.sh leaves out of a golden image. The script works on the
unit's real paths (with sudo), so these tests read it rather than run it.
Each image is published (GitHub release) and written to every new card: what
belongs to the unit it was made from must not ship.
"""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = (ROOT / "prepare_image.sh").read_text()


def removed(path: str) -> bool:
    """True if an `rm -f` line in the script names this path."""
    return any(path in line for line in SCRIPT.splitlines()
               if re.search(r"\brm -f\b", line) and not line.lstrip().startswith("#"))


def test_the_script_parses():
    subprocess.run(["bash", "-n", str(ROOT / "prepare_image.sh")], check=True)


def test_the_broker_login_never_ships():
    assert removed("config/mqtt-server.json")


def test_clones_start_on_the_stable_channel():
    assert removed("/etc/schoolair-channel")


def test_each_clone_checks_its_own_sensor():
    assert removed("/etc/schoolair-unit-type")


def test_the_flower_calibration_goes_back_to_the_standard_build():
    assert 'cp "${SCHOOLAIR_DIR}/flower/calibration.example.json" "${FLOWER_DIR}/calibration.json"' in SCRIPT
    example = (ROOT / "flower/calibration.example.json").read_text()
    assert '"position_state": "unknown"' in example                 # a new flower homes first


def test_services_that_rewrite_the_cleaned_files_are_stopped_first():
    stop = SCRIPT[SCRIPT.index('step "Stopping services"'):SCRIPT.index("done", SCRIPT.index('step "Stopping services"'))]
    for svc in ("schoolair-flower", "schoolair-mqtt", "schoolair-dev-update.timer", " schoolair "):
        assert svc in stop, svc
    assert SCRIPT.index('step "Stopping services"') < SCRIPT.index("config/mqtt-server.json")


def test_pigpio_is_required_before_anything_is_wiped():
    """A shipped flower has no Wi-Fi: the motor driver must already be on the image."""
    check = SCRIPT.index("command -v pigpiod")
    assert check < SCRIPT.index('step "Stopping services"')
    assert "/var/lib/schoolair-pigpio-installed" in SCRIPT[check:check + 200]
    assert "ALLOW_NO_PIGPIO" in SCRIPT
    assert not removed("/var/lib/schoolair-pigpio-installed")


def test_identity_and_secrets_still_go():
    for path in (".device_token", "queue.db", "config/settings.json", "/etc/ssh/ssh_host_",
                 "/etc/schoolair-flower-fitted", "/var/lib/schoolair/hardware.json"):
        assert removed(path), path


def test_the_microphone_experiment_never_ships():
    assert "rm -rf /etc/systemd/system/schoolair-sound.service" in SCRIPT
    assert 'rm -rf "${ADMIN_HOME}/sound"' in SCRIPT


def test_no_way_in_over_ssh_on_the_public_image():
    """Martin 2026-12-03, option b: no key, no crackable password, no password logins."""
    assert ': > "${ADMIN_HOME}/.ssh/authorized_keys"' in SCRIPT
    assert 'passwd -l "${ADMIN_USER}"' in SCRIPT
    assert "PasswordAuthentication no" in SCRIPT and "00-schoolair.conf" in SCRIPT
    assert "systemctl disable ssh.service ssh.socket" in SCRIPT
    assert removed("/boot/firmware/ssh")


def test_clones_start_without_this_units_update_history():
    for path in ("/var/lib/schoolair/update-due.json", "/var/lib/schoolair/update-pending.json",
                 "/var/lib/schoolair/dev-update-rolled-back", "/etc/schoolair-timezone"):
        assert path in SCRIPT, path


def test_the_setup_page_tls_key_never_ships():
    """Every clone of a public image would share one private key (2.3.45)."""
    assert removed("registration_wizard/key.pem") and removed("registration_wizard/cert.pem")


def test_the_data_server_registration_never_ships():
    """creds 2: the device id in .env and the applied config version."""
    assert "-e '/^DEVICE_ID=/d'" in SCRIPT
    assert removed(".config/schoolair/check-in.json")


def test_clones_grow_to_fill_their_card():
    """The initramfs grows the root partition only with " resize" in cmdline.txt,
    which the source card's own first boot removed (image-20261207b: 3.4 GB root)."""
    assert "sudo systemctl enable rpi-resize.service" in SCRIPT
    assert "CMDLINE=/boot/firmware/cmdline.txt" in SCRIPT
    assert "grep -qE '(^| )resize( |$)' \"$CMDLINE\" || sudo sed -i '1 s/[[:space:]]*$/ resize/' \"$CMDLINE\"" in SCRIPT


def test_the_source_units_bluetooth_pairings_never_ship():
    assert "sudo find /var/lib/bluetooth -mindepth 1 -delete" in SCRIPT


def test_macos_leftovers_leave_the_boot_partition():
    assert "find /boot/firmware -maxdepth 1 -name '._*' -delete" in SCRIPT


def test_clones_carry_no_remote_access_identity():
    """Each clone must join the team's network as itself (schoolair-remote)."""
    assert removed("01-schoolair-remote.conf") and removed("/var/lib/schoolair/remote-off")
    assert "tailscale logout" in SCRIPT and "rm -rf /var/lib/tailscale/*" in SCRIPT
    # Cleared detached and before Wi-Fi goes: it may be the link this script runs over.
    assert SCRIPT.index("schoolair-image-tailscale") < SCRIPT.index("Removing saved WiFi connections")
