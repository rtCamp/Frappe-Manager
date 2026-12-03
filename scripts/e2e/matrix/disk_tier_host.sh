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

# Free space each case needs, from the gate's own arithmetic on the fixture bench: a 258.8 MB
# datadir, a 20.2 MB estimated archive, and the 512 MB floor. Copy needs >=808 MB free, archive
# >=544 MB. These land either side of that: M8 inside the archive band, M9 below both.
case "$CASE" in
    M8) TARGET_FREE=669000000 ;;
    M9) TARGET_FREE=420000000 ;;
    *) echo "unknown case: $CASE (M8 or M9)" >&2; exit 2 ;;
esac

[[ $EUID -eq 0 ]] || { echo "needs root: the mount is root's job" >&2; exit 2; }

cleanup() {
    cd /
    mountpoint -q "$FM_HOME" && umount "$FM_HOME" || true
    rm -f "$IMG"
}
trap cleanup EXIT

build() {
    local bytes="$1"
    mountpoint -q "$FM_HOME" && umount "$FM_HOME"
    rm -f "$IMG"
    truncate -s "$bytes" "$IMG"
    mkfs.ext4 -q -m 0 -F "$IMG"
    mkdir -p "$FM_HOME"
    mount -o loop "$IMG" "$FM_HOME"
    chown "$RUN_USER:$RUN_USER" "$FM_HOME"
}

free_now() { df -B1 --output=avail "$FM_HOME" | tail -1 | tr -dc '0-9'; }

size=$((TARGET_FREE + 40000000))
build "$size"
overhead=$((size - $(free_now)))
build $((TARGET_FREE + overhead))

printf 'fmx home is a %s filesystem, %s bytes free, running %s\n' \
    "$(numfmt --to=iec "$(stat -f -c '%b*%S' "$FM_HOME" | bc)")" "$(free_now)" "$CASE" >&2

sudo -u "$RUN_USER" env \
    FM_E2E_DESTRUCTIVE=1 \
    E2E_ALLOW_NO_LANE="${E2E_ALLOW_NO_LANE:-}" \
    "$REPO/scripts/e2e/matrix/run.sh" "$CASE"
