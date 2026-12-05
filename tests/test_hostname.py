"""tests/test_hostname.py

New units are named schoolair-<sticker ID> (2.3.41), e.g. schoolair-6hccr:
the same 5 characters as the sticker and the Bluetooth name, in lowercase.
set_hostname.sh computes it in bash (it runs before the firmware is
installed), so it is checked against device_identity.short_id here.
"""

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "registration_wizard"))
import device_identity  # noqa: E402
import card_config as cc  # noqa: E402

SERIALS = ["1234", "10000000abcdef01", " 10000000ABCDEF01 ", "00000000deadbeef",
           "000000003d1d1c36", "100000009e6a1c27", "0000000071d4c0f2"]


def bash_id(serial: str) -> str:
    out = subprocess.run(["bash", str(ROOT / "set_hostname.sh"), "--id", serial],
                         capture_output=True, text=True, check=True)
    return out.stdout.strip()


@pytest.mark.parametrize("serial", SERIALS)
def test_bash_and_python_give_the_same_sticker_id(serial):
    assert bash_id(serial) == device_identity.short_id(serial).lower()


def test_no_serial_gives_no_id():
    assert bash_id("") == "" and bash_id("unknown") == ""


# The condition in schoolair_setup.sh step 1, run on its own.
CONDITION = '[[ "$CURRENT_HN" == schoolair-[0-9]* || "$CURRENT_HN" =~ ^schoolair-[0-9a-hjkmnp-tv-z]{5}$ ]]'
SETUP_CHECK = 'CURRENT_HN="$1"; ' + CONDITION + ' && echo keep || echo rename'


@pytest.mark.parametrize("name, expected", [
    ("schoolair-26C03-02e4", "keep"),      # named before 2.3.41
    ("schoolair-6hccr", "keep"),
    ("schoolair-k3f9q", "keep"),           # starts with a letter: renamed every update before
    ("schoolair-template", "rename"),
    ("raspberrypi", "rename"),
    ("schoolair-k3f9", "rename"),
])
def test_setup_keeps_both_kinds_of_name(name, expected):
    assert CONDITION in (ROOT / "schoolair_setup.sh").read_text()
    out = subprocess.run(["bash", "-c", SETUP_CHECK, "_", name], capture_output=True, text=True)
    assert out.stdout.strip() == expected


@pytest.mark.parametrize("name", ["schoolair-26C03-02e4", "schoolair-6hccr", "schoolair-0ep6e"])
def test_a_card_may_carry_either_name(name):
    assert cc.validate({"version": 1, "hostname": name})["hostname"] == name


@pytest.mark.parametrize("name", ["schoolair-6HCCR", "schoolair-6hcci", "schoolair-6hcc", "schoolair-6hccrr"])
def test_a_card_name_outside_both_patterns_is_refused(name):
    with pytest.raises(cc.Invalid):
        cc.validate({"version": 1, "hostname": name})
