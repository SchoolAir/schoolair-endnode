"""tests/test_first_boot.py — first_boot.sh makes the setup page's TLS key on a
clone (prepare_image.sh removes it from the golden image, 2.3.45)."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")


def run_first_boot(tmp_path, wizard_dir):
    """Run first_boot.sh with stub systemctl/hostname/ssh-keygen: a unit that is
    not a fresh clone, so only the every-boot checks run."""
    stubs = tmp_path / "bin"
    stubs.mkdir(exist_ok=True)
    for name, body in {"systemctl": "echo yes", "hostname": "echo schoolair-x",
                       "ssh-keygen": "exit 0", "chown": "exit 0"}.items():
        f = stubs / name
        f.write_text(f"#!/bin/sh\n{body}\n")
        f.chmod(0o755)
    env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}",
           "SCHOOLAIR_WIZARD_DIR": str(wizard_dir)}
    return subprocess.run(["bash", str(ROOT / "first_boot.sh")], env=env,
                          capture_output=True, text=True, timeout=120)


def test_a_clone_gets_its_own_tls_key(tmp_path):
    wiz = tmp_path / "registration_wizard"
    wiz.mkdir()
    r = run_first_boot(tmp_path, wiz)
    assert r.returncode == 0, r.stderr
    key, cert = wiz / "key.pem", wiz / "cert.pem"
    assert key.exists() and cert.exists()
    assert oct(key.stat().st_mode & 0o777) == "0o640"
    assert "PRIVATE KEY" in key.read_text()
    subj = subprocess.run(["openssl", "x509", "-in", str(cert), "-noout", "-subject"],
                          capture_output=True, text=True).stdout
    assert "schoolair-setup" in subj


def test_an_existing_key_is_kept(tmp_path):
    wiz = tmp_path / "registration_wizard"
    wiz.mkdir()
    (wiz / "key.pem").write_text("mine")
    (wiz / "cert.pem").write_text("mine")
    assert run_first_boot(tmp_path, wiz).returncode == 0
    assert (wiz / "key.pem").read_text() == "mine"


def test_two_clones_get_different_keys(tmp_path):
    keys = []
    for n in ("a", "b"):
        wiz = tmp_path / n / "registration_wizard"
        wiz.mkdir(parents=True)
        assert run_first_boot(tmp_path, wiz).returncode == 0
        keys.append((wiz / "key.pem").read_text())
    assert keys[0] != keys[1]


def test_every_boot_starts_the_card_grow_check(tmp_path):
    """Cards from images up to image-20261207b never grew (grow_root.sh)."""
    wiz = tmp_path / "registration_wizard"
    wiz.mkdir()
    (wiz / "key.pem").write_text("k")
    (wiz / "cert.pem").write_text("c")
    grow = tmp_path / "grow_root.sh"
    grow.write_text("exit 0\n")
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "systemd-run").write_text(f'#!/bin/sh\necho "$@" > {tmp_path}/ran\n')
    (stubs / "systemd-run").chmod(0o755)
    os.environ["SCHOOLAIR_GROW_ROOT"] = str(grow)
    try:
        assert run_first_boot(tmp_path, wiz).returncode == 0
    finally:
        del os.environ["SCHOOLAIR_GROW_ROOT"]
    assert (tmp_path / "ran").read_text().split() == [
        "--no-block", "--collect", "--unit=schoolair-grow-root", "/bin/bash", str(grow)]
