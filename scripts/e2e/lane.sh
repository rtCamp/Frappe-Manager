#!/usr/bin/env bash
# Keeps several sessions off each other's toes on a shared test host.
#
# A LANE is a lease (a file), not a held lock: every agent command arrives as its own ssh, so a
# lock holder tied to the claiming shell would free the lane the instant `claim` returned.
# Leases end at `release` or `reap`. flock is used only where something really is held for the
# duration of a command: shared while a lane runs, exclusive for the whole host, counted for builds.
set -euo pipefail

LANE_ROOT="${LANE_ROOT:-$HOME/fm-lanes}"
LANE_MAX="${LANE_MAX:-8}"
LANE_SRC_BASE="${LANE_SRC_BASE:-$HOME/fm-src}"
LANE_RUN_BASE="${LANE_RUN_BASE:-$HOME/fm-e2e}"
LANE_GB_PER_BUILD="${LANE_GB_PER_BUILD:-4}"
LANE_NO_CAP="${LANE_NO_CAP:-}"
LANE_CAP=""
LANE_STALE_HOURS="${LANE_STALE_HOURS:-12}"

HOST_LOCK="$LANE_ROOT/host.lock"
BUILD_DIR="$LANE_ROOT/build"

mkdir -p "$LANE_ROOT" "$BUILD_DIR"
: >>"$HOST_LOCK"

die() { echo "lane: $*" >&2; exit 1; }

host_mem_kb() {
    if [[ -r /proc/meminfo ]]; then
        awk '/^MemTotal:/{print $2}' /proc/meminfo
    elif command -v sysctl >/dev/null 2>&1; then
        echo $(( $(sysctl -n hw.memsize 2>/dev/null || echo 0) / 1024 ))
    else
        echo 0
    fi
}

# One build slot per 4 GB, because four parallel asset builds OOM-killed a run on 30 November.
# A pinned count in $LANE_ROOT/slots wins: the ratio is a guess about how heavy a build is, and
# only the person watching that host knows whether its builds are lighter or fatter than that.
build_slots() {
    local slots
    if [[ -r "$LANE_ROOT/slots" ]]; then
        slots=$(cat "$LANE_ROOT/slots")
    else
        slots=$(( $(host_mem_kb) / (LANE_GB_PER_BUILD * 1048576) ))
    fi
    (( slots < 1 )) && slots=1
    printf '%s' "$slots"
}

cmd_slots() {
    local arg="${1:-}" gb
    gb=$(( $(host_mem_kb) / 1048576 ))
    case "$arg" in
        '')
            if [[ -r "$LANE_ROOT/slots" ]]; then
                echo "$(build_slots) build slots, pinned (this host has ${gb} GB; auto would give $(( gb / LANE_GB_PER_BUILD )))"
            else
                echo "$(build_slots) build slots, from ${gb} GB at ${LANE_GB_PER_BUILD} GB per build"
            fi
            ;;
        auto) rm -f "$LANE_ROOT/slots"; echo "back to automatic: $(build_slots) build slots" ;;
        *[!0-9]* | 0) die "slots takes a positive number, or 'auto'" ;;
        *)
            echo "$arg" >"$LANE_ROOT/slots"
            echo "pinned to $arg build slots (${gb} GB host, auto would give $(( gb / LANE_GB_PER_BUILD )))"
            # Lowering it does not evict a build already holding a slot; it applies to the next one.
            ;;
    esac
}

lease_field() { sed -n "s/^$2=//p" "$LANE_ROOT/$1.lease" 2>/dev/null; }

lane_vars() {
    local n="$1"
    LANE_N="$n"
    LANE_PREFIX="l${n}-"
    LANE_SRC="${LANE_SRC_BASE}-l${n}"
    LANE_RUN="${LANE_RUN_BASE}-l${n}"
    LANE_FM_BIN="$LANE_SRC/.venv/bin/fmx"
}

print_lane_env() {
    lane_vars "$1"
    cat <<ENV
export LANE=$LANE_N
export LANE_PREFIX=$LANE_PREFIX
export FM_BIN=$LANE_FM_BIN
export FM_SYNC_DIR=$(basename "$LANE_SRC")/
export E2E_RUN_DIR=$LANE_RUN
ENV
}

cmd_claim() {
    local purpose="${1:-}" n
    [[ -n "$purpose" ]] || die "claim needs a purpose: lane.sh claim 'S-group rerun'"
    # Only an exclusive holder blocks a claim; lanes merely running hold the same file shared.
    [[ ! -f "$LANE_ROOT/exclusive" ]] ||
        die "the host is held: $(cat "$LANE_ROOT/exclusive") (lane.sh status)"
    for (( n = 1; n <= LANE_MAX; n++ )); do
        if (set -o noclobber; : >"$LANE_ROOT/$n.lease") 2>/dev/null; then
            lane_vars "$n"
            {
                # No client address here: a lease line gets pasted into notes and docs.
                echo "owner=${LANE_OWNER:-$(whoami)@$(hostname -s)}"
                echo "purpose=$purpose"
                echo "claimed=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
                echo "epoch=$(date +%s)"
            } >"$LANE_ROOT/$n.lease"
            mkdir -p "$LANE_RUN"
            print_lane_env "$n"
            return 0
        fi
    done
    die "all $LANE_MAX lanes are leased (lane.sh status; lane.sh reap for stale ones)"
}

require_lane() {
    [[ -n "${LANE:-}" ]] || die "no lane: eval \"\$(lane.sh claim '<purpose>')\" first"
    [[ -f "$LANE_ROOT/$LANE.lease" ]] || die "lane $LANE has no lease any more (released or reaped)"
}

cmd_run() {
    require_lane
    # --cap names what THIS command may take; the 4 GB default is only a guess about builds,
    # and the caller usually knows better. `--cap none` opts out entirely.
    LANE_CAP=""
    while [[ "${1:-}" == --cap ]]; do
        LANE_CAP="${2:-}"
        [[ -n "$LANE_CAP" ]] || die "--cap needs a size: 8G, 512M, or none"
        [[ "$LANE_CAP" == none || "$LANE_CAP" =~ ^[0-9]+[KMGT]?$ ]] ||
            die "--cap takes a size like 8G or 512M, or none -- got '$LANE_CAP'"
        shift 2
    done
    [[ $# -gt 0 ]] || die "run needs a command"
    lane_vars "$LANE"
    [[ -z "${FRAPPE_MANAGER_HOME:-}" ]] ||
        die "FRAPPE_MANAGER_HOME is set. A home of its own does not isolate anything -- the shared database and proxy keep their fixed container names -- and bringing one up replaces them for every bench on this host."
    # A freshly synced copy has sources but no venv; building it is the one step nobody should
    # have to type a path for, since the lane already knows where it is.
    if [[ ! -x "$LANE_FM_BIN" ]]; then
        [[ -f "$LANE_SRC/pyproject.toml" ]] ||
            die "nothing synced to $LANE_SRC yet -- run 'just sync' in a shell that eval'd this lane's claim"
        local uv
        uv=$(command -v uv || echo "$HOME/.local/bin/uv")
        [[ -x "$uv" ]] || die "no uv on this host, so $LANE_SRC cannot be built"
        echo "lane: building $LANE_SRC/.venv (first run in this lane)" >&2
        (cd "$LANE_SRC" && "$uv" sync --frozen --quiet >/dev/null 2>&1) || die "uv sync failed in $LANE_SRC -- run it there to see why"
    fi

    export FM_BIN="$LANE_FM_BIN" LANE_PREFIX E2E_RUN_DIR="$LANE_RUN"
    # Shared: many lanes run at once, but `exclusive` waits for all of them to finish.
    exec 9<>"$HOST_LOCK"
    flock -s 9
    if build_heavy "$@"; then
        with_build_slot "$@"
    elif [[ -n "$LANE_CAP" ]]; then
        # A cap asked for by name applies to anything, build or not; a slot is only for builds.
        capped "$@"
    else
        "$@"
    fi
}

# create, switch and bake build assets; everything else is cheap enough to run unthrottled.
build_heavy() {
    local a
    for a in "$@"; do
        case "$a" in
            create | switch | bake | update) return 0 ;;
        esac
    done
    return 1
}

# A slot is a count; the cap is what makes the count true. Without it the kernel's OOM killer
# picks a victim anywhere on the host when a build overruns -- that is how H3 and H7 died
# looking like fmx failures. MemoryHigh throttles the overrunning build instead of killing it,
# and the pressure lands in its own scope, so a failure names itself.
capped() {
    local size="${LANE_CAP:-${LANE_GB_PER_BUILD}G}"
    if [[ -n "$LANE_NO_CAP" || "$size" == none ]] || ! command -v systemd-run >/dev/null 2>&1; then
        "$@"
    elif ! systemd-run --user --scope -q --collect \
        -p "MemoryHigh=$size" -p "MemorySwapMax=$size" \
        -- "$@" 2>/tmp/lane-cap.$$; then
        if grep -qiE 'failed to (connect|start)|dbus|not been booted' /tmp/lane-cap.$$ 2>/dev/null; then
            rm -f /tmp/lane-cap.$$
            echo "lane: no systemd user session here, running the build uncapped" >&2
            "$@"
        else
            cat /tmp/lane-cap.$$ >&2; rm -f /tmp/lane-cap.$$; return 1
        fi
    else
        rm -f /tmp/lane-cap.$$
    fi
}

with_build_slot() {
    local slots i
    slots=$(build_slots)
    while :; do
        for (( i = 1; i <= slots; i++ )); do
            exec 8<>"$BUILD_DIR/$i.lock"
            if flock -n 8; then
                capped "$@"
                return $?
            fi
            exec 8<&-
        done
        sleep 5
    done
}

cmd_exclusive() {
    local purpose="${1:-}"
    [[ -n "$purpose" ]] || die "exclusive needs a purpose"
    shift
    [[ $# -gt 0 ]] || die "exclusive needs a command: lane.sh exclusive 'S8' -- ./run.sh S8"
    [[ "${1:-}" == "--" ]] && shift
    echo "lane: waiting for every lane to go idle ($purpose)" >&2
    exec 9<>"$HOST_LOCK"
    flock -x 9
    # The marker is what `claim` and `status` read: a lock tells nobody why it is held. The pid
    # and epoch are what makes an ABANDONED hold distinguishable from a long one -- see cmd_reap,
    # which clears a marker only once its holder is gone, never on age alone: expiring a live
    # hold would hand the host to the next claimant mid-migration, which is the collision this
    # whole file exists to prevent.
    printf '%s by %s since %s\npid=%s\nepoch=%s\n' \
        "$purpose" "${LANE_OWNER:-$(whoami)}" "$(date -u +%H:%MZ)" "$$" "$(date +%s)" >"$LANE_ROOT/exclusive"
    trap 'rm -f "$LANE_ROOT/exclusive"' EXIT
    echo "lane: host held ($purpose)" >&2
    "$@"
}

cmd_status() {
    local n lease age slots held
    slots=$(build_slots)
    held=0
    for (( n = 1; n <= slots; n++ )); do
        flock -n -x "$BUILD_DIR/$n.lock" true 2>/dev/null || held=$(( held + 1 ))
    done
    if [[ -f "$LANE_ROOT/exclusive" ]]; then
        local xpid xepoch xage xstate
        xpid=$(sed -n 's/^pid=//p' "$LANE_ROOT/exclusive")
        xepoch=$(sed -n 's/^epoch=//p' "$LANE_ROOT/exclusive")
        xage=$(( ($(date +%s) - ${xepoch:-$(date +%s)}) / 60 ))
        if [[ -n "$xpid" ]] && kill -0 "$xpid" 2>/dev/null; then
            xstate="holder alive"
        else
            xstate="HOLDER GONE -- lane.sh reap clears it"
        fi
        echo "host: HELD -- $(head -1 "$LANE_ROOT/exclusive") (${xage} min, ${xstate})"
    elif flock -n -x "$HOST_LOCK" true 2>/dev/null; then
        echo "host: free"
    else
        echo "host: lanes running"
    fi
    echo "build slots: $held of $slots busy$([[ -r "$LANE_ROOT/slots" ]] && echo ' (pinned)' || echo " (${LANE_GB_PER_BUILD} GB each)")"
    shopt -s nullglob
    local any=0
    for lease in "$LANE_ROOT"/*.lease; do
        any=1
        n=$(basename "$lease" .lease)
        age=$(( ($(date +%s) - $(lease_field "$n" epoch || echo 0)) / 60 ))
        printf 'lane %s  %s  %s  (%s min, prefix l%s-)\n' \
            "$n" "$(lease_field "$n" owner)" "$(lease_field "$n" purpose)" "$age" "$n"
    done
    (( any )) || echo "no lanes leased"
}

cmd_release() {
    local n="${1:-${LANE:-}}"
    [[ -n "$n" ]] || die "release needs a lane number, or \$LANE set"
    [[ -f "$LANE_ROOT/$n.lease" ]] || die "lane $n is not leased"
    lane_vars "$n"
    if [[ -x "$LANE_FM_BIN" ]]; then
        local b owned=()
        # The matrix names its benches e2e*, not l1-*, so take the ledger it wrote as well.
        [[ -r "$LANE_RUN/benches" ]] && mapfile -t owned <"$LANE_RUN/benches"
        while read -r b; do
            # An empty name reaches `fmx delete` as no argument at all, which prompts (or refuses
            # under --non-interactive) instead of deleting nothing: `fmx list` prints a card, and
            # its borders and its no-benches sentence both survive the awk above.
            [[ -n "$b" ]] || continue
            [[ "$b" == "$LANE_PREFIX"* ]] ||
                { ((${#owned[@]})) && printf '%s\n' "${owned[@]}" | grep -qx "$b"; } ||
                continue
            echo "lane: deleting $b" >&2
            "$LANE_FM_BIN" --non-interactive delete "$b" --yes --all-sites --delete-fm-managed-db ||
                echo "lane: could not delete $b -- left for you" >&2
        done < <("$LANE_FM_BIN" --non-interactive list 2>/dev/null | awk '{print $1}')
        rm -f "$LANE_RUN/benches"
    fi
    rm -f "$LANE_ROOT/$n.lease"
    echo "lane $n released" >&2
}

cmd_reap() {
    local lease n age cutoff=$(( LANE_STALE_HOURS * 3600 )) now
    now=$(date +%s)
    # An exclusive hold is cleared on DEATH, never on age: the marker outliving its process means
    # the holder was killed with its trap unrun, while a hold that is merely old may be a long
    # migration, and handing the host to the next claimant mid-migration is the collision this
    # file exists to prevent.
    if [[ -f "$LANE_ROOT/exclusive" ]]; then
        local xpid
        xpid=$(sed -n 's/^pid=//p' "$LANE_ROOT/exclusive")
        if [[ -z "$xpid" ]] || ! kill -0 "$xpid" 2>/dev/null; then
            echo "lane: clearing an exclusive hold whose holder is gone -- $(head -1 "$LANE_ROOT/exclusive")" >&2
            rm -f "$LANE_ROOT/exclusive"
        else
            echo "lane: exclusive hold is alive (pid $xpid), leaving it" >&2
        fi
    fi
    shopt -s nullglob
    for lease in "$LANE_ROOT"/*.lease; do
        n=$(basename "$lease" .lease)
        age=$(( now - $(lease_field "$n" epoch || echo "$now") ))
        if (( age > cutoff )); then
            echo "lane: reaping $n, leased $(( age / 3600 ))h ago by $(lease_field "$n" owner)" >&2
            cmd_release "$n"
        fi
    done
}

# `on <host> <subcommand...>`: the same script, piped over ssh, so a box needs nothing installed
# and nobody hand-edits a file on it.
cmd_on() {
    local host="${1:-}" self="${BASH_SOURCE[0]:-}" h
    [[ -n "$host" ]] || die "on needs a host: lane.sh on <host> slots 6"
    shift
    [[ $# -gt 0 ]] || die "on needs a subcommand: claim, status, slots, reap or release"
    [[ -f "$self" ]] || die "on must be run from the script file, not a pipe"
    case "$1" in
        claim | status | slots | reap | release) ;;
        *) die "'$1' has to run where the work is -- only run belongs on the box itself" ;;
    esac
    # A fragment matches the full entry, so `lane.sh on alok slots` is enough.
    if [[ "$host" != *@* && -n "${FM_TEST_HOSTS:-}" ]]; then
        for h in $FM_TEST_HOSTS; do [[ "$h" == *"$host"* ]] && { host="$h"; break; }; done
    fi
    ssh -o ConnectTimeout=5 "$host" 'bash -s' "$@" <"$self"
    # The box cannot know how you address it, and a sync target without its host is how a tree
    # ends up on the wrong machine.
    [[ "$1" == claim ]] && echo "export FM_SYNC_SSH=$host"
    return 0
}

# Runs on your machine, not a test host: it pipes this same script to each box over ssh,
# so nothing has to be installed there first.
cmd_hosts() {
    local h self="${BASH_SOURCE[0]:-}"
    [[ -n "${FM_TEST_HOSTS:-}" ]] || die "FM_TEST_HOSTS is not set -- see .env.example"
    [[ -f "$self" ]] || die "hosts must be run from the script file, not a pipe"
    for h in $FM_TEST_HOSTS; do
        printf '== %s\n' "$h"
        if ! ssh -o ConnectTimeout=5 -o BatchMode=yes "$h" 'bash -s' status <"$self" 2>&1 | sed 's/^/   /'; then
            echo "   unreachable"
        fi
    done
}

case "${1:-}" in
    claim) shift; cmd_claim "$@" ;;
    run) shift; cmd_run "$@" ;;
    exclusive) shift; cmd_exclusive "$@" ;;
    status) shift; cmd_status "$@" ;;
    release) shift; cmd_release "$@" ;;
    hosts) shift; cmd_hosts "$@" ;;
    slots) shift; cmd_slots "$@" ;;
    on) shift; cmd_on "$@" ;;
    reap) shift; cmd_reap "$@" ;;
    *)
        cat >&2 <<USAGE
lane.sh claim <purpose>      lease a lane; eval its output to enter it
lane.sh run [--cap 8G|none] <cmd...>  run inside the lane; builds get a slot and a 4G cap
lane.sh status               who holds what
lane.sh release [n]          delete the lane's benches and drop its lease
lane.sh slots [n|auto]       show, pin or un-pin this host's build slots
lane.sh hosts                every host in \$FM_TEST_HOSTS and what it is carrying
lane.sh on <host> <verb>     run status/slots/reap/release on another box over ssh
lane.sh reap                 release leases older than ${LANE_STALE_HOURS}h, and clear an exclusive hold whose holder died
USAGE
        exit 2
        ;;
esac
