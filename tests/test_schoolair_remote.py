"""schoolair-remote, run for real with fake tailscale, systemctl and sshd."""
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
KEY = "tskey-auth-kABC123CNTRL-0123456789abcdef"
TEAM = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITeamKeyForTests schoolair-team"


@pytest.fixture
def box(tmp_path):
    log = tmp_path / "log"
    state = tmp_path / "ts-state"           # "Running" once joined
    (tmp_path / "bin").mkdir()

    def tool(name, body):
        p = tmp_path / "bin" / name
        p.write_text(f'#!/bin/bash\necho "{name} $*" >> "{log}"\n{body}\n')
        p.chmod(0o755)
        return p

    tool("tailscale", f'''
case "$1" in
  status) echo "{{\\"BackendState\\": \\"$(cat "{state}" 2>/dev/null || echo NeedsLogin)\\"}}" ;;
  up) for a in "$@"; do case "$a" in --auth-key=file:*) f="${{a#--auth-key=file:}}";
        cp "$f" "{tmp_path}/key-seen"; echo -n "$f" > "{tmp_path}/key-path"; stat -c %a "$f" > "{tmp_path}/key-mode" 2>/dev/null || stat -f %Lp "$f" > "{tmp_path}/key-mode";; esac; done
      [ -f "{tmp_path}/up-fails" ] && exit 1; echo Running > "{state}" ;;
  logout) rm -f "{state}" ;;
esac''')
    tool("systemctl", f'[ "$1" = reload-or-restart ] && touch "{tmp_path}/ssh-up"; exit 0')
    tool("ss", f'[ -f "{tmp_path}/ssh-up" ] && echo "LISTEN 0 128 0.0.0.0:22 0.0.0.0:*"; exit 0')
    tool("sshd", f'[ -f "{tmp_path}/sshd-bad" ] && exit 1; exit 0')
    team = tmp_path / "team_keys"
    team.write_text("# comment\n" + TEAM + "\n")
    env = {**os.environ, "TAILSCALE": str(tmp_path / "bin" / "tailscale"),
           "SYSTEMCTL": str(tmp_path / "bin" / "systemctl"), "SSHD": str(tmp_path / "bin" / "sshd"),
           "SS": str(tmp_path / "bin" / "ss"),
           "STATE_DIR": str(tmp_path / "lib"), "SSHD_DROPIN": str(tmp_path / "sshd.d" / "01-schoolair-remote.conf"),
           "AUTH_KEYS": str(tmp_path / "home" / ".ssh" / "authorized_keys"), "TEAM_KEYS": str(team),
           "ADMIN_USER": os.environ.get("USER", "admin")}

    class Box:
        path = tmp_path

        def run(self, *args, stdin="", environ=None):
            r = subprocess.run(["bash", str(ROOT / "schoolair-remote"), *args], input=stdin,
                               env={**env, **(environ or {})}, capture_output=True, text=True, timeout=10)
            return r.returncode, r.stdout.strip()

        def log(self):
            return log.read_text().splitlines() if log.exists() else []

        def read(self, name):
            p = Path(env[name]) if name in env else tmp_path / name
            return p.read_text() if p.exists() else None

    return Box()


def test_status_follows_tailscale(box):
    assert box.run("status") == (0, "wanted")
    (box.path / "ts-state").write_text("Running")
    assert box.run("status") == (0, "joined")
    assert box.run("status", environ={"TAILSCALE": str(box.path / "nope")}) == (0, "missing")


def test_status_offline_when_logged_in_but_tailscale_unreachable(box):
    # 2026-12-11: GCW9T joined at the office, then at a school that blocks Tailscale it
    # sat in "Starting" and reported "wanted", so every check-in minted a new key.
    for st in ("Starting", "NoState"):
        (box.path / "ts-state").write_text(st)
        assert box.run("status") == (0, "offline")
    for st in ("NeedsLogin", "NeedsMachineAuth", "Stopped"):
        (box.path / "ts-state").write_text(st)
        assert box.run("status") == (0, "wanted")


def test_join_uses_the_key_once_and_locks_ssh_to_the_team_key(box):
    rc, out = box.run("join", "26A14ABCDE", stdin=KEY + "\n")
    assert rc == 0, out
    up = [l for l in box.log() if l.startswith("tailscale up")][0]
    assert "--hostname=flower-26a14abcde" in up and KEY not in up     # never on the command line
    assert box.read("key-seen") == KEY and box.read("key-mode").strip() == "600"
    assert not Path(box.read("key-path")).exists()                     # the key file is gone
    dropin = box.read("SSHD_DROPIN")
    assert "PasswordAuthentication no" in dropin and "100.64.0.0/10" in dropin
    assert box.read("AUTH_KEYS").splitlines() == [TEAM]
    assert box.run("status") == (0, "joined")


def test_keys_already_trusted_stay_and_the_team_key_is_added_once(box):
    auth = box.path / "home" / ".ssh" / "authorized_keys"
    auth.parent.mkdir(parents=True)
    auth.write_text("ssh-ed25519 AAAAother someone\n" + TEAM + "\n")
    assert box.run("join", "26A14ABCDE", stdin=KEY)[0] == 0
    assert auth.read_text().splitlines() == ["ssh-ed25519 AAAAother someone", TEAM]


@pytest.mark.parametrize("unit,key", [("", KEY), ("../x", KEY), ("26A14ABCDE", ""),
                                      ("26A14ABCDE", "tskey-auth-x; rm -rf /"), ("26A14ABCDE", "hello")])
def test_refuses_bad_input_and_touches_nothing(box, unit, key):
    rc, _ = box.run("join", unit, stdin=key)
    assert rc == 2 and not any(l.startswith("tailscale up") for l in box.log())
    assert box.read("SSHD_DROPIN") is None


def test_a_failed_join_leaves_ssh_alone(box):
    (box.path / "up-fails").touch()
    rc, _ = box.run("join", "26A14ABCDE", stdin=KEY)
    assert rc == 1 and box.read("SSHD_DROPIN") is None and box.read("AUTH_KEYS") is None


def test_settings_sshd_rejects_are_rolled_back(box):
    (box.path / "sshd-bad").touch()
    box.run("join", "26A14ABCDE", stdin=KEY)
    assert box.read("SSHD_DROPIN") is None
    assert not any("reload-or-restart ssh" in l for l in box.log())


def test_off_leaves_and_stays_off_until_on(box):
    box.run("join", "26A14ABCDE", stdin=KEY)
    assert box.run("off")[0] == 0
    assert "tailscale logout" in box.log() and "systemctl disable --now tailscaled" in box.log()
    assert box.run("status") == (0, "off")
    assert box.run("join", "26A14ABCDE", stdin=KEY)[0] == 3            # no joining while off
    box.run("on")
    assert box.run("status") == (0, "wanted")


def test_no_tailscale_no_join(box):
    rc, _ = box.run("join", "26A14ABCDE", stdin=KEY, environ={"TAILSCALE": str(box.path / "nope")})
    assert rc == 4


def test_unknown_command(box):
    assert box.run("frobnicate")[0] == 2


def test_a_testbed_can_keep_key_only_ssh_from_the_lan(box):
    (box.path / "lib").mkdir()
    (box.path / "lib" / "remote-keep-lan").touch()
    assert box.run("join", "26917ABCDE", stdin=KEY)[0] == 0
    dropin = box.read("SSHD_DROPIN")
    assert "PasswordAuthentication no" in dropin and "AllowUsers" not in dropin.replace("# LAN", "")


def test_install_uses_the_shipped_key_and_signed_source(box, tmp_path):
    apt = tmp_path / "bin" / "apt-get"
    apt.write_text(f'#!/bin/bash\necho "apt-get $*" >> "{tmp_path}/log"\n')
    apt.chmod(0o755)
    (tmp_path / "tailscale-archive-keyring.gpg").write_bytes(b"KEY")
    env = {"TAILSCALE": str(tmp_path / "nope"), "APT_GET": str(apt),
           "APT_LIST": str(tmp_path / "ts.list"), "APT_KEYRING": str(tmp_path / "ts.gpg"),
           "TEAM_KEYS": str(tmp_path / "remote_access_keys")}
    rc, out = box.run("install", environ=env)
    if not Path("/etc/os-release").exists():
        assert rc == 1                                        # macOS: no OS release, nothing done
        return
    assert rc == 0, out
    assert "pkgs.tailscale.com/stable/raspbian" in (tmp_path / "ts.list").read_text()
    assert (tmp_path / "ts.gpg").read_bytes() == b"KEY"
    assert any("install -y -qq tailscale" in l for l in box.log())


def test_install_does_nothing_when_tailscale_is_there(box):
    assert box.run("install") == (0, "[schoolair-remote] tailscale already installed")


def test_joined_with_ssh_down_brings_ssh_back_quietly(box):
    """ZYQMF, 2026-12-18: on the tailnet but ssh refused. The next status locks
    ssh to the team key and starts it; the output stays the one word ingest reads."""
    (box.path / "ts-state").write_text("Running")
    assert box.run("status") == (0, "joined")
    assert "PasswordAuthentication no" in box.read("SSHD_DROPIN")
    assert TEAM in box.read("AUTH_KEYS")
    assert any(l.startswith("systemctl reload-or-restart ssh") for l in box.log())


def test_joined_with_ssh_up_touches_nothing(box):
    (box.path / "ts-state").write_text("Running")
    (box.path / "ssh-up").write_text("")
    assert box.run("status") == (0, "joined")
    assert box.read("SSHD_DROPIN") is None
    assert not any(l.startswith("systemctl") for l in box.log())


def test_ssh_is_never_touched_before_joining(box):
    for st in ("NeedsLogin", "Starting"):
        (box.path / "ts-state").write_text(st)
        box.run("status")
    assert box.read("SSHD_DROPIN") is None


def test_settings_sshd_rejects_still_say_joined(box):
    (box.path / "ts-state").write_text("Running")
    (box.path / "sshd-bad").write_text("")
    assert box.run("status") == (0, "joined")
    assert box.read("SSHD_DROPIN") is None
