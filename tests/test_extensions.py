"""tests/test_extensions.py — extensions/ stay out of the release and the image.

Martin, 2026-12-05: the smart LED and the sound commands are extensions,
installed by hand by admins (schoolair.org/portal/extensions.html links these
folders), never by setup and never in a card image. The repo is public: no
addresses or secrets in them.
"""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXTENSIONS = ("smart-led", "sound")


def test_each_extension_has_its_own_install_and_uninstall():
    for ext in EXTENSIONS:
        folder = ROOT / "extensions" / ext
        assert (folder / "README.md").exists(), ext
        for name in ("install.sh", "uninstall.sh"):
            subprocess.run(["bash", "-n", str(folder / name)], check=True)


def test_setup_never_installs_an_extension():
    code = "\n".join(line for line in (ROOT / "schoolair_setup.sh").read_text().splitlines()
                     if not line.lstrip().startswith("#"))
    for name in ("schoolair-sound", "sound_listener", "extensions/"):
        assert name not in code, name


def test_the_image_leaves_out_both():
    script = (ROOT / "prepare_image.sh").read_text()
    assert 'rm -rf "${ADMIN_HOME}/sound"' in script and 'rm -rf "${ADMIN_HOME}/smart-led"' in script


def test_no_private_addresses_in_the_public_repo():
    private = re.compile(r"\b(?:192\.168|10)\.\d{1,3}\.\d{1,3}(?:\.\d{1,3})?\b")
    for path in (ROOT / "extensions").rglob("*"):
        if path.is_file() and "__pycache__" not in path.parts:
            assert not private.search(path.read_text()), path
