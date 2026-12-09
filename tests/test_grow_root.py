"""tests/test_grow_root.py — grow_root.sh grows a card's root partition and
filesystem to fill the card (cards from images up to image-20261207b stayed at
~3.4 GB: their cmdline.txt had lost " resize").

Runs the real script against a stand-in card: a fake /sys and stub sfdisk,
partx, tune2fs, resize2fs and findmnt that keep the partition table, the
kernel's view and the filesystem size in small files.
"""

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MB = 2048                      # 512-byte sectors per MB
CARD = 15_000 * MB             # a "16 GB" card
P1 = (8192, 1024 * MB)         # boot partition (start, size)
P2_START = 8192 + 1024 * MB

STUBS = {
    "findmnt": """case "$*" in *SOURCE*) echo /dev/mmcblk0p2;; *FSTYPE*) cat "$STATE/fstype";; esac""",
    "flock": "exit 0",
    "sfdisk": r"""
echo "sfdisk $*" >> "$STATE/calls"
if [ "$1" = -d ]; then
  cat "$STATE/label"
  echo "/dev/mmcblk0p1 : start=        8192, size=     2097152, type=c"
  echo "/dev/mmcblk0p2 : start=     $(cat "$STATE/start"), size=     $(cat "$STATE/size"), type=83"
  exit 0
fi
in=$(cat)
case "$*" in
  *-N*) case "$in" in *", +"*)
          [ -f "$STATE/move_start" ] && echo 999999 > "$STATE/start"
          echo $(( $(cat "$STATE/card") - $(cat "$STATE/start") )) > "$STATE/size";; esac;;
  *) echo restore >> "$STATE/calls"
     echo "$in" | grep '^/dev/mmcblk0p2' | sed -E 's/.*start= *([0-9]+).*/\1/' > "$STATE/start"
     echo "$in" | grep '^/dev/mmcblk0p2' | sed -E 's/.*size= *([0-9]+).*/\1/' > "$STATE/size";;
esac""",
    "partx": """echo "partx $*" >> "$STATE/calls"; cp "$STATE/size" "$SYS/devices/mmc/mmcblk0/mmcblk0p2/size" """,
    "tune2fs": """echo "Block count:              $(cat "$STATE/fsblocks")"; echo "Block size:               4096" """,
    "resize2fs": r"""echo "resize2fs $*" >> "$STATE/calls"
echo $(( $(cat "$SYS/devices/mmc/mmcblk0/mmcblk0p2/size") * 512 / 4096 )) > "$STATE/fsblocks" """,
}


def card(tmp_path, p2_mb=3400, fs_mb=None, label="label: dos", fstype="ext4", extra_partition=False):
    """A stand-in card: p2 of p2_mb on a 15 GB card, its filesystem fs_mb."""
    sys_ = tmp_path / "sys"
    dev = sys_ / "devices" / "mmc" / "mmcblk0"
    parts = [("mmcblk0p1", 1, *P1), ("mmcblk0p2", 2, P2_START, p2_mb * MB)]
    if extra_partition:
        parts.append(("mmcblk0p3", 3, P2_START + p2_mb * MB, 100 * MB))
    for name, nr, start, size in parts:
        d = dev / name
        d.mkdir(parents=True)
        (d / "partition").write_text(f"{nr}\n")
        (d / "start").write_text(f"{start}\n")
        (d / "size").write_text(f"{size}\n")
    (dev / "size").write_text(f"{CARD}\n")
    (sys_ / "block").mkdir()
    (sys_ / "block" / "mmcblk0").symlink_to(dev)
    (sys_ / "class" / "block").mkdir(parents=True)
    for name, *_ in parts:
        (sys_ / "class" / "block" / name).symlink_to(dev / name)

    state = tmp_path / "state"
    state.mkdir()
    for k, v in {"label": label, "fstype": fstype, "card": CARD, "start": P2_START,
                 "size": p2_mb * MB, "fsblocks": (fs_mb or p2_mb) * 256}.items():
        (state / k).write_text(f"{v}\n")
    (state / "calls").write_text("")

    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name, body in STUBS.items():
        f = stubs / name
        f.write_text("#!/bin/bash\n" + body + "\n")
        f.chmod(0o755)
    return sys_, state, stubs


def run(tmp_path, sys_, state, stubs):
    env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}", "STATE": str(state), "SYS": str(sys_),
           "SCHOOLAIR_SYSFS": str(sys_), "SCHOOLAIR_BACKUP_DIR": str(tmp_path / "backups"),
           "SCHOOLAIR_GROW_LOCK": str(tmp_path / "lock")}
    r = subprocess.run(["bash", str(ROOT / "grow_root.sh")], env=env, capture_output=True, text=True, timeout=60)
    return r, (state / "calls").read_text()


def p2_size(sys_):
    return int((sys_ / "devices/mmc/mmcblk0/mmcblk0p2/size").read_text())


def test_a_card_from_image_20261207b_grows_to_fill_itself(tmp_path):
    sys_, state, stubs = card(tmp_path)
    r, calls = run(tmp_path, sys_, state, stubs)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "sfdisk --no-reread --no-tell-kernel -N 2 /dev/mmcblk0" in calls
    assert "partx -u --nr 2 /dev/mmcblk0" in calls
    assert "resize2fs /dev/mmcblk0p2" in calls
    assert p2_size(sys_) == CARD - P2_START                     # to the end of the card
    assert int((state / "start").read_text()) == P2_START       # same start: same filesystem
    backups = list((tmp_path / "backups").iterdir())
    assert len(backups) == 1 and f"size=     {3400 * MB}" in backups[0].read_text()


def test_a_card_that_fills_itself_is_left_alone(tmp_path):
    sys_, state, stubs = card(tmp_path, p2_mb=(CARD - P2_START) // MB)
    r, calls = run(tmp_path, sys_, state, stubs)
    assert r.returncode == 0 and calls == ""
    assert "nothing to do" in r.stdout


def test_a_full_partition_with_a_small_filesystem_only_grows_the_filesystem(tmp_path):
    # rpi-resize.service skipped: partition grown by the initramfs, filesystem not.
    sys_, state, stubs = card(tmp_path, p2_mb=(CARD - P2_START) // MB, fs_mb=3400)
    r, calls = run(tmp_path, sys_, state, stubs)
    assert r.returncode == 0
    assert "sfdisk" not in calls and "resize2fs /dev/mmcblk0p2" in calls


def test_running_it_twice_does_nothing_the_second_time(tmp_path):
    sys_, state, stubs = card(tmp_path)
    run(tmp_path, sys_, state, stubs)
    (state / "calls").write_text("")
    r, calls = run(tmp_path, sys_, state, stubs)
    assert r.returncode == 0 and calls == ""


def test_not_mbr_not_last_or_not_ext4_leaves_the_partition_alone(tmp_path):
    for kw in ({"label": "label: gpt"}, {"extra_partition": True}):
        t = tmp_path / str(len(list(tmp_path.iterdir())))
        t.mkdir()
        sys_, state, stubs = card(t, **kw)
        r, calls = run(t, sys_, state, stubs)
        assert r.returncode == 0, r.stderr
        assert "-N" not in calls and "partx" not in calls and p2_size(sys_) == 3400 * MB
    t = tmp_path / "btrfs"
    t.mkdir()
    sys_, state, stubs = card(t, fstype="btrfs")
    r, calls = run(t, sys_, state, stubs)
    assert r.returncode == 0 and calls == ""


def test_a_moved_start_puts_the_old_table_back(tmp_path):
    sys_, state, stubs = card(tmp_path)
    (state / "move_start").write_text("")
    r, calls = run(tmp_path, sys_, state, stubs)
    assert r.returncode == 1
    assert "restore" in calls and "partx" not in calls and "resize2fs" not in calls
    assert int((state / "start").read_text()) == P2_START
    assert int((state / "size").read_text()) == 3400 * MB


def test_missing_tools_do_nothing(tmp_path):
    sys_, state, stubs = card(tmp_path)
    (stubs / "sfdisk").unlink()
    env_path = f"{stubs}:/usr/bin:/bin"   # no sfdisk anywhere on a Mac
    r = subprocess.run(["bash", str(ROOT / "grow_root.sh")], capture_output=True, text=True,
                       env={"PATH": env_path, "STATE": str(state), "SCHOOLAIR_SYSFS": str(sys_),
                            "SCHOOLAIR_GROW_LOCK": str(tmp_path / "lock")})
    assert r.returncode == 0 and "no sfdisk" in r.stdout
