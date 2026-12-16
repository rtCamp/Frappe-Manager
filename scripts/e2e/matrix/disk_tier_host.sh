#!/usr/bin/env bash
# Mounts fmx's home on a loopback filesystem of a chosen size, runs one disk-tier case against
# it, then puts the host back. M8 and M9 assert what fmx does when the disk is too small, which
# no amount of mocking can produce: the gate measures a real filesystem.
#
# Run as root, which is what the mount needs:
#   sudo scripts/e2e/matrix/disk_tier_host.sh M8
#
# Sizing is MEASURED, not computed. ext4 metadata and `-m 0` both shift df-visible free space
# away from the nominal image size by an amount that varies with size, so the image is built,
# measured empty, and rebuilt once corrected by the difference. Guessing from nominal size lands
# tens of MB out, which is the difference between the archive tier and the refusal.
set -euo pipefail

CASE="${1:?usage: disk_tier_host.sh <M8|M9>}"
RUN_USER="${SUDO_USER:-frappe}"
HOME_DIR="$(getent passwd "$RUN_USER" | cut -d: -f6)"
FM_HOME="$HOME_DIR/frappe"
IMG="$HOME_DIR/.fm-disk-tier.img"
REPO="$(cd "${BASH_SOURCE[0]%/*}/../../.." && pwd)"

# The tier boundaries scale with the DATADIR, and the fixture's is 258.8 MB -- which puts the
# archive band at roughly 544-808 MB free, less room than simply STARTING a bench needs (admin
# tools, mailpit and their volumes). Measured: the old fmx failed with "Failed to start admin
# tools" on a host sized into that band, and the SAME failure hit M9 when it was sized straight
# into the refuse band for the same reason. M8 grows the datadir and sizes around the larger
# band that makes; M9 keeps the fixture's own small datadir and instead gives it this same
# room-for-a-bench TARGET_FREE too -- its case starts the bench here, THEN squeezes the host
# itself, with a ballast file sized from the gate's own numbers, into the refuse band it needs
# (see m_limits.sh's case_M9). TARGET_FREE below is therefore the PRE-squeeze figure for M9,
# not the free space the gate will see when it finally runs.
case "$CASE" in
    M8) DATADIR_FILLER_BYTES=3000000000; TARGET_FREE=1500000000 ;;
    M9) DATADIR_FILLER_BYTES=0; TARGET_FREE=1500000000 ;;
    *) echo "unknown case: $CASE (M8 or M9)" >&2; exit 2 ;;
esac

[[ $EUID -eq 0 ]] || { echo "needs root: the mount is root's job" >&2; exit 2; }

cleanup() {
    cd /
    unmount_home
    rm -f "$IMG"
}
trap cleanup EXIT

unmount_home() {
    # A container bind-mounting a path inside the loopback keeps it busy, and docker holds those
    # mounts in its own namespace, so the lazy detach is what actually frees the mount point --
    # but a lazily detached mount keeps its loop device until the last reference goes, and the
    # next `mount -o loop` then silently picks a stale one. `losetup -D` is what makes a rebuild
    # reliable rather than occasionally mounting nothing at all.
    mountpoint -q "$FM_HOME" || return 0
    docker ps -aq | xargs -r docker rm -f >/dev/null 2>&1 || true
    umount "$FM_HOME" 2>/dev/null || umount -l "$FM_HOME"
    losetup -D 2>/dev/null || true
}

build() {
    local bytes="$1" previous="$IMG"
    unmount_home
    # A fresh path per build: a lazily detached mount keeps its loop device bound to the OLD
    # inode, and writing a new filesystem at the same path then hands mkfs a device reporting
    # zero size. Measured -- "Device size reported to be zero" on the second rebuild.
    IMG="$HOME_DIR/.fm-disk-tier-$$-$RANDOM.img"
    truncate -s "$bytes" "$IMG"
    mkfs.ext4 -q -m 0 -F "$IMG"
    mkdir -p "$FM_HOME"
    mount -o loop "$IMG" "$FM_HOME"
    # Measured the hard way: a failed mount left the case running against the host's own 220 GB
    # disk while reporting a small filesystem, so it tested nothing and said it had.
    mountpoint -q "$FM_HOME" || { echo "the loopback did not mount at $FM_HOME" >&2; exit 2; }
    chown "$RUN_USER:$RUN_USER" "$FM_HOME"
    [[ "$previous" == "$IMG" ]] || rm -f "$previous"
}

free_now() { df -B1 --output=avail "$FM_HOME" | tail -1 | tr -dc '0-9'; }
used_now() { df -B1 --output=used "$FM_HOME" | tail -1 | tr -dc '0-9'; }

# TARGET_FREE is what must be left once the FIXTURE IS ALREADY IN PLACE -- the gate measures a
# host carrying a 0.20 install, not an empty disk. Sizing the filesystem to the target directly
# leaves no room for the install itself and the case dies restoring it ("tar: write error: No
# space left on device"), testing nothing. So: build generously, restore the fixture, measure
# what it actually occupies, then rebuild at that plus the target and restore once more. The
# fixture is restored twice, which costs a minute and removes the guess. For M9 this is the
# free space the CASE starts with, not the free space the gate under test will see: case_M9
# squeezes further, on purpose, once its own bench is up.
SNAP="$(ls -d "$HOME_DIR"/fm-migsnap/snap-*0.20.0*prod 2>/dev/null | head -1)"
[[ -n "$SNAP" && -f "$SNAP/home.tgz" ]] || { echo "no 0.20 fixture snapshot under $HOME_DIR/fm-migsnap" >&2; exit 2; }

# The filler is NOT baked into a snapshot here: a derived snapshot under a private $M_STATE is
# discarded the moment _m_old_bin decides the old fmx there will not run -- a venv is not
# relocatable, so a symlinked one never is -- and the rebuild that follows writes a pristine
# fixture over it. Measured: a 3 GB filler vanished and the case took the copy tier it was
# built to avoid, on a host this script had sized for the archive band. The case writes it
# instead, after its own restore, and this script only says how big (passed in the run below).

restore_fixture() {
    sudo -u "$RUN_USER" tar -xzf "$SNAP/home.tgz" -C "$FM_HOME"
    # The gate reads the datadir it finds; an empty home measures as a tiny one and picks a tier
    # for a host that does not exist.
    [[ -d "$FM_HOME/services/mariadb/data" ]] ||
        { echo "the fixture restored no services/mariadb/data under $FM_HOME" >&2; exit 2; }
}

# TARGET_FREE is what the CASE must find free, and the case writes DATADIR_FILLER_BYTES into the
# datadir itself before the gate reads the disk, so the filesystem has to carry both.
build $((12000000000 + DATADIR_FILLER_BYTES))
restore_fixture
fixture_bytes="$(used_now)"

size=$((fixture_bytes + DATADIR_FILLER_BYTES + TARGET_FREE + 40000000))
build "$size"
restore_fixture
overhead=$((TARGET_FREE + DATADIR_FILLER_BYTES - $(free_now)))
build $((size + overhead))
restore_fixture

printf 'fmx home is a %s filesystem carrying the fixture, %s bytes free, running %s\n' \
    "$(numfmt --to=iec "$(stat -f -c '%b*%S' "$FM_HOME" | bc)")" "$(free_now)" "$CASE" >&2

# The hold is taken HERE rather than left to the caller: this script has already replaced the
# operator's fmx home with a loopback filesystem, so anything else running on the box is
# already working against a host that is not the one it started on.
#
# The disk floor MUST come down with it. This script's whole point is a home with a few GB free,
# and the default 25 GB floor exists to stop an ordinary run reporting junk on a full host -- left
# at its default it aborts every disk-tier case before it starts, which is measured: "DISK 4G
# free, floor is 25G. Stopping before M8". The floor here tracks the tier being built.
sudo -u "$RUN_USER" env FM_E2E_DESTRUCTIVE=1 E2E_CI=1 E2E_MIN_FREE_GB=1 \
    E2E_DATADIR_FILLER_BYTES="$DATADIR_FILLER_BYTES" E2E_DISK_TIER_HOST=1 \
    ${FM_GIT_REV:+FM_GIT_REV="$FM_GIT_REV"} \
    "$REPO/scripts/e2e/lane.sh" exclusive "disk tier $CASE on a $(numfmt --to=iec "$TARGET_FREE")-free host" -- \
    "$REPO/scripts/e2e/matrix/run.sh" "$CASE"
