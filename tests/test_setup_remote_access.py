"""schoolair_setup.sh: remote access is installed on every update, never fatally."""
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SETUP = (ROOT / "schoolair_setup.sh").read_text()


def test_the_helper_is_installed_root_owned_and_allowed_with_sudo():
    assert 'install_with_backup "${SCHOOLAIR_DIR}/schoolair-remote" /usr/local/bin/schoolair-remote' in SETUP
    assert "chown root:root /usr/local/bin/schoolair-remote" in SETUP
    assert "NOPASSWD: /usr/local/bin/schoolair-remote" in SETUP


def test_tailscale_comes_from_its_signed_source_with_the_shipped_key():
    key = ROOT / "deploy" / "tailscale-archive-keyring.gpg"
    assert key.stat().st_size > 1000
    assert "signed-by=${keyring}] https://pkgs.tailscale.com/stable/raspbian" in SETUP
    body = SETUP[SETUP.index("_install_tailscale() {"):SETUP.index("\n}\n", SETUP.index("_install_tailscale() {"))]
    assert "curl" not in body and "wget" not in body          # no key fetched at install time


def test_the_install_step_only_warns():
    body = SETUP[SETUP.index("_install_tailscale() {"):SETUP.index("\n}\n", SETUP.index("_install_tailscale() {"))]
    assert "die " not in body and "exit" not in body
    assert body.count("return 0") >= 3


def test_team_keys_are_public_keys_only():
    lines = [l for l in (ROOT / "deploy" / "remote_access_keys").read_text().splitlines()
             if l and not l.startswith("#")]
    assert lines and all(l.startswith("ssh-ed25519 ") for l in lines)
    assert "PRIVATE" not in (ROOT / "deploy" / "remote_access_keys").read_text()


def test_the_helper_parses():
    subprocess.run(["bash", "-n", str(ROOT / "schoolair-remote")], check=True)
