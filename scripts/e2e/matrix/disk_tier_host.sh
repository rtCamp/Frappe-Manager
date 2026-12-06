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

# The filler goes into a SNAPSHOT OF ITS OWN, not into the prepared host: the case's first act
# is `_m_source`, which restores the pristine 0.20 snapshot over `~/frappe` and would erase
# anything this script had put there. Measured -- a 3 GB filler vanished and the case took the
# copy tier it was built to avoid. Writing it once into a derived snapshot makes every restore
# inside the case carry it.
FILLER_PATH="services/mariadb/data/fm-e2e-filler.dat"

prepare_snapshot() {
    [[ "$DATADIR_FILLER_BYTES" -eq 0 ]] && return 0
    # The case restores from `$M_STATE/snap-<key>`, so the filler has to live under a state
    # directory IT reads, and only for this run -- writing into the shared one would hand every
    # other M case a 3 GB datadir it never asked for. The old-fmx installs are linked rather
    # than copied so `_m_old_bin` does not rebuild them from scratch.
    M_STATE_DIR="$HOME_DIR/fm-migsnap-filler"
    local derived="$M_STATE_DIR/$(basename "$SNAP")"
    if [[ ! -f "$derived/home.tgz" ]]; then
        local staging="$HOME_DIR/.fm-filler-staging"
        rm -rf "$staging" "$derived"
        mkdir -p "$staging" "$derived" "$M_STATE_DIR"
        tar -xzf "$SNAP/home.tgz" -C "$staging"
        # Repetitive rather than random: a real InnoDB datadir compressed 39:1 when measured, and
        # incompressible filler would collapse the archive tier's economics -- the estimated
        # archive would approach the datadir and no host could land in that band.
        # `yes` catches SIGPIPE when `head -c` stops reading at the byte limit, and under
        # pipefail that is the pipeline's exit status even though `head` itself succeeded --
        # set -e then kills the whole script here, silently, before the tar below ever runs.
        # Measured: exit 141, no stderr, mid-prepare_snapshot. Scoped to a subshell so disabling
        # pipefail for this one pipe does not also hide a real failure anywhere else.
        (set +o pipefail; yes 'fm disk tier filler row 0123456789abcdef' | head -c "$DATADIR_FILLER_BYTES" > "$staging/$FILLER_PATH")
        tar -czf "$derived/home.tgz" -C "$staging" .
        cp "$SNAP"/vol-*.tgz "$derived/" 2>/dev/null || true
        rm -rf "$staging"
    fi
    local old
    for old in "$HOME_DIR"/fm-migsnap/old-*; do
        [[ -d "$old" ]] || continue
        ln -sfn "$old" "$M_STATE_DIR/$(basename "$old")"
    done
    chown -R "$RUN_USER:$RUN_USER" "$M_STATE_DIR"
    [[ -f "$derived/home.tgz" ]] ||
        { echo "the filler snapshot at $derived has no home.tgz" >&2; exit 2; }
    SNAP="$derived"
}

restore_fixture() {
    sudo -u "$RUN_USER" tar -xzf "$SNAP/home.tgz" -C "$FM_HOME"
    # The gate reads the datadir it finds; an empty home measures as a tiny one and picks a tier
    # for a host that does not exist.
    [[ -d "$FM_HOME/services/mariadb/data" ]] ||
        { echo "the fixture restored no services/mariadb/data under $FM_HOME" >&2; exit 2; }
}

prepare_snapshot
build $((12000000000 + DATADIR_FILLER_BYTES))
restore_fixture
fixture_bytes="$(used_now)"

size=$((fixture_bytes + TARGET_FREE + 40000000))
build "$size"
restore_fixture
overhead=$((TARGET_FREE - $(free_now)))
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
sudo -u "$RUN_USER" env FM_E2E_DESTRUCTIVE=1 E2E_CI=1 E2E_MIN_FREE_GB=1 ${M_STATE_DIR:+M_STATE="$M_STATE_DIR"} \
    ${FM_GIT_REV:+FM_GIT_REV="$FM_GIT_REV"} \
    "$REPO/scripts/e2e/lane.sh" exclusive "disk tier $CASE on a $(numfmt --to=iec "$TARGET_FREE")-free host" -- \
    "$REPO/scripts/e2e/matrix/run.sh" "$CASE"
