#!/usr/bin/env bash
# Keeps several sessions off each other's toes on a shared test host.
#
# A LANE is a lease (a file), not a held lock: every agent command arrives as its own ssh, so a
# lock holder tied to the claiming shell would free the lane the instant `claim` returned.
# Leases end at `release` or `reap`. flock is used only where something really is held for the
# duration of a command: shared while a lane runs, exclusive for the whole host, counted for builds.
# matrix/lib.sh sources this file (for acquire_build_slot/release_build_slot/capped/
# build_slot_held, so its fmx() wrapper and a few backgrounded $FM_BIN calls take the exact
# slot `lane.sh run` does, not a second lock). A sourced copy must never hand its OWN set -e
# to the sourcing script -- that would turn every failing assertion in a matrix case into an
# instant script exit -- so only apply it when this file is actually executed.
if ! (return 0 2>/dev/null); then
    set -euo pipefail
fi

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

# A scratch claim is for free-hand poking that is not a lane run at all -- no venv, no
# benches-ledger, no `run.sh` -- just a namespace so whatever gets made (containers, bench
# directories, images built by hand) has a name `scratch release` can find again. Its own
# numbering (sN, file `s<N>.lease`) so it never collides with a lane number sharing the same
# $LANE_ROOT directory.
SCRATCH_MAX="${SCRATCH_MAX:-32}"

cmd_scratch() {
    case "${1:-}" in
        claim) shift; _scratch_claim "$@" ;;
        release) shift; _scratch_release "$@" ;;
        *) die "scratch takes claim|release" ;;
    esac
}

_scratch_claim() {
    local purpose="${1:-}" n
    [[ -n "$purpose" ]] || die "scratch claim needs 'owner: purpose': lane.sh on HOST scratch claim 'alice: poking at X'"
    [[ ! -f "$LANE_ROOT/exclusive" ]] ||
        die "the host is held: $(cat "$LANE_ROOT/exclusive") (lane.sh status)"
    for (( n = 1; n <= SCRATCH_MAX; n++ )); do
        if (set -o noclobber; : >"$LANE_ROOT/s$n.lease") 2>/dev/null; then
            {
                echo "owner=${LANE_OWNER:-$(whoami)@$(hostname -s)}"
                echo "purpose=$purpose"
                echo "claimed=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
                echo "epoch=$(date +%s)"
            } >"$LANE_ROOT/s$n.lease"
            echo "export SCRATCH_PREFIX=s${n}-"
            return 0
        fi
    done
    die "all $SCRATCH_MAX scratch slots are claimed (lane.sh status; lane.sh reap for stale ones)"
}

_scratch_release() {
    local n="${1:-}" prefix fm cand b
    [[ -n "$n" ]] || die "scratch release needs a scratch number"
    [[ -f "$LANE_ROOT/s$n.lease" ]] || die "scratch $n is not claimed"
    prefix="s${n}-"
    echo "scratch: removing every container/volume/network/image named or tagged ${prefix}*" >&2
    # Containers first: a volume or network still attached to one refuses removal.
    # `|| true` on each: set -e would otherwise abort the whole function the moment ONE
    # category has nothing matching (grep's own "no lines selected" exit 1, fatal under
    # pipefail) -- the common case for a scratch claim that never made all four kinds.
    docker ps -a --format '{{.Names}}' 2>/dev/null | grep -E "^${prefix}" |
        xargs -r docker rm -f >/dev/null 2>&1 || true
    docker volume ls -q 2>/dev/null | grep -E "^${prefix}" |
        xargs -r docker volume rm -f >/dev/null 2>&1 || true
    docker network ls --format '{{.Name}}' 2>/dev/null | grep -E "^${prefix}" |
        xargs -r docker network rm >/dev/null 2>&1 || true
    docker images --format '{{.Repository}}:{{.Tag}}' 2>/dev/null | grep -E "(^|/)${prefix}" |
        xargs -r docker rmi -f >/dev/null 2>&1 || true
    # fmx benches named sN-*, through fmx delete (not a raw rm -rf): whichever lane's venv is
    # built first is fine, they all talk to the same host.
    fm=""
    for cand in "$HOME/fm-src"/.venv/bin/fmx "$HOME"/fm-src-l*/.venv/bin/fmx; do
        [[ -x "$cand" ]] && { fm="$cand"; break; }
    done
    [[ -n "$fm" ]] || fm="$(command -v fmx || true)"
    if [[ -n "$fm" && -x "$fm" ]]; then
        while read -r b; do
            [[ "$b" == "$prefix"* ]] || continue
            "$fm" --non-interactive delete "$b" --yes --all-sites --delete-fm-managed-db ||
                echo "scratch: could not delete bench $b -- left for you" >&2
        done < <("$fm" --non-interactive list 2>/dev/null | awk '{print $1}')
    else
        echo "scratch: no fmx binary found on this host -- any sN-* benches were left for you" >&2
    fi
    rm -f "$LANE_ROOT/s$n.lease"
    echo "scratch $n released" >&2
}

require_lane() {
    [[ -n "${LANE:-}" ]] || die "no lane: eval \"\$(lane.sh claim '<purpose>')\" first"
    [[ -f "$LANE_ROOT/$LANE.lease" ]] || die "lane $LANE has no lease any more (released or reaped)"
}

# One lane, one runner: two `lane.sh run`/`snapshot` calls sharing a lane race the SAME bench
# names and the SAME snapshot archive -- the stray D1 failure that first surfaced this was
# exactly that, a second `./run.sh D1` landing on a lane a manual snapshot cycle was using at
# the same time. A lease only says WHO owns a lane, not whether something is using it RIGHT
# NOW. Re-entrant: a case's own `lane.sh snapshot restore`, spawned as a fresh process by
# `lib.sh`'s `snapshot_bench` from inside `lane.sh run ./run.sh`, inherits the holder's
# exported marker and must pass straight through instead of deadlocking on the lock its own
# ancestor holds; a SEPARATE process for the same lane finds no such marker and is refused.
lane_run_lock() {
    local n="$1" cmd="$2" lock info holder_pid holder_cmd
    [[ "${LANE_RUN_HELD:-}" == "$n" ]] && return 0
    lock="$LANE_ROOT/$n.run.lock"
    info="$LANE_ROOT/$n.run.info"
    exec 7<>"$lock"
    if ! flock -n 7; then
        holder_pid="$(sed -n 1p "$info" 2>/dev/null)"
        holder_cmd="$(sed -n 2p "$info" 2>/dev/null)"
        die "lane $n is busy: pid ${holder_pid:-?} is running \"${holder_cmd:-?}\"; wait for it or claim another lane"
    fi
    printf '%s\n%s\n' "$$" "$cmd" >"$info"
    export LANE_RUN_HELD="$n"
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
    lane_run_lock "$LANE" "run $*"
    _lane_enforce_prefix "$LANE" "$LANE_PREFIX" "$@"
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

# Free-hand only: a bench name typed straight after `lane.sh run fmx ...` (or pasted from a
# failed case to poke at by hand) is the actual collision risk a lease does nothing about --
# the matrix runner is exempt because its cases keep their own fixed e2e* names, isolated by
# lib.sh's own same-bench-different-lane check instead (those names predate lanes and renaming
# every case is a bigger, separate change). Only the FLAT bench-taking subcommands are checked
# -- the grouped ones (apps, tools, auth, maintenance, jobs, telemetry, ngrok, ssl, domain)
# take the bench after their OWN subcommand (`apps add BENCH`, not `apps BENCH`), which this
# single positional check cannot see safely, so it leaves those alone rather than guess wrong.
_lane_enforce_prefix() {
    local n="$1" prefix="$2" prog sub bencharg bench
    shift 2
    prog="${1:-}"
    case "$(basename -- "$prog")" in
        run.sh) return 0 ;;
    esac
    case "$prog" in
        fmx | */fmx) ;;
        *) [[ "$prog" == "$LANE_FM_BIN" ]] || return 0 ;;
    esac
    shift
    while [[ "${1:-}" == -* ]]; do shift; done
    sub="${1:-}"
    case "$sub" in
        start | stop | code | logs | compose | info | restart | migrate | bake | switch | prune | \
        create | delete | shell | update | reset) ;;
        *) return 0 ;;
    esac
    shift
    while [[ "${1:-}" == -* ]]; do shift; done
    bencharg="${1:-}"
    [[ -n "$bencharg" ]] || return 0
    bench="${bencharg%%/*}"
    [[ "$bench" == "$prefix"* ]] ||
        { echo "lane: lane $n creates only ${prefix}* benches; use $prefix<name>" >&2; exit 2; }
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

# A cap heavier than the host itself throttles nothing -- the kernel's own OOM killer still
# gets there first, before MemoryHigh ever would. Reserve 1 GB for everything that is NOT
# this one build (dockerd, the shared mariadb, the host's own init) and never offer more than
# that, even when LANE_GB_PER_BUILD asks for more than the host actually has: the 3 GB test
# host's default 4G cap was exactly this, measured 2 December.
default_cap_gb() {
    local host_gb cap
    host_gb=$(( $(host_mem_kb) / 1048576 ))
    cap=$(( host_gb - 1 ))
    (( cap > LANE_GB_PER_BUILD )) && cap=$LANE_GB_PER_BUILD
    (( cap < 1 )) && cap=1
    printf '%s' "$cap"
}

# A slot is a count; the cap is what makes the count true. Without it the kernel's OOM killer
# picks a victim anywhere on the host when a build overruns -- that is how H3 and H7 died
# looking like fmx failures. MemoryHigh throttles the overrunning build instead of killing it,
# and the pressure lands in its own scope, so a failure names itself.
capped() {
    local size="${LANE_CAP:-$(default_cap_gb)G}"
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

# True once THIS shell -- or an ancestor that exported the marker, including a separate
# process a case spawns (or a plain `lane.sh run fmx create` already wrapping the one calling
# in) -- already holds a build slot. Taking a second one on the single slot a 3 GB host
# actually has would wait forever: the holder it is waiting on is itself.
build_slot_held() { [[ -n "${LANE_BUILD_SLOT_HELD:-}" ]]; }

# acquire_build_slot: blocks until a free build slot's flock is held open on fd 8 in THIS
# shell, unless build_slot_held already says one is. Sourced by matrix/lib.sh so its fmx()
# wrapper, and the handful of places a case backgrounds $FM_BIN directly, take the exact lock
# `lane.sh run`'s own with_build_slot does -- not a second one that would let two lanes build
# at once (measured: B18 and a mount-prod create both Killed by the OOM killer together).
acquire_build_slot() {
    build_slot_held && return 0
    local slots i
    slots=$(build_slots)
    while :; do
        for (( i = 1; i <= slots; i++ )); do
            exec 8<>"$BUILD_DIR/$i.lock"
            if flock -n 8; then
                export LANE_BUILD_SLOT_HELD=1
                return 0
            fi
            exec 8<&-
        done
        sleep 5
    done
}

# release_build_slot: drops fd 8 (and with it the flock) and clears the marker. Only the call
# that actually opened fd 8 should reach this -- a nested acquire_build_slot that returned at
# once because build_slot_held was already true must leave fd 8 and the marker alone; they
# belong to whichever call opened them.
release_build_slot() {
    exec 8<&- 2>/dev/null || true
    unset LANE_BUILD_SLOT_HELD
}

with_build_slot() {
    local held=0
    build_slot_held && held=1
    acquire_build_slot
    capped "$@"
    local rc=$?
    (( held )) || release_build_slot
    return "$rc"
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
    for lease in "$LANE_ROOT"/[0-9]*.lease; do
        any=1
        n=$(basename "$lease" .lease)
        age=$(( ($(date +%s) - $(lease_field "$n" epoch || echo 0)) / 60 ))
        printf 'lane %s  %s  %s  (%s min, prefix l%s-)\n' \
            "$n" "$(lease_field "$n" owner)" "$(lease_field "$n" purpose)" "$age" "$n"
    done
    (( any )) || echo "no lanes leased"
    local sany=0 sn
    for lease in "$LANE_ROOT"/s[0-9]*.lease; do
        sany=1
        sn=$(basename "$lease" .lease)
        age=$(( ($(date +%s) - $(lease_field "$sn" epoch || echo 0)) / 60 ))
        printf 'scratch %s  %s  %s  (%s min, prefix %s-)\n' \
            "${sn#s}" "$(lease_field "$sn" owner)" "$(lease_field "$sn" purpose)" "$age" "$sn"
    done
    (( sany )) || echo "no scratch claims"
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
    # Outside the bench-deletion guard on purpose: a lane released with no fmx built yet (a
    # claim nobody ever synced into) still made a snapshots dir the moment its first
    # `snapshot save` ran, and that must go too, not survive as an orphan under $LANE_RUN.
    rm -rf "$LANE_RUN/snapshots"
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
    for lease in "$LANE_ROOT"/[0-9]*.lease; do
        n=$(basename "$lease" .lease)
        age=$(( now - $(lease_field "$n" epoch || echo "$now") ))
        if (( age > cutoff )); then
            echo "lane: reaping $n, leased $(( age / 3600 ))h ago by $(lease_field "$n" owner)" >&2
            cmd_release "$n"
        fi
    done
    local sn
    for lease in "$LANE_ROOT"/s[0-9]*.lease; do
        sn=$(basename "$lease" .lease)
        age=$(( now - $(lease_field "$sn" epoch || echo "$now") ))
        if (( age > cutoff )); then
            echo "lane: reaping scratch ${sn#s}, claimed $(( age / 3600 ))h ago by $(lease_field "$sn" owner)" >&2
            cmd_scratch release "${sn#s}"
        fi
    done
}

# A bench snapshot keeps its directory, DB dump and non-bench-dir volumes under one name in
# $LANE_RUN/snapshots/<NAME>, so `release` deletes them with everything else the lane made.
# fmx has no rename: a restore must land on the SAME bench name it was saved from, or the
# compose project/site config baked into the archive would disagree with its own directory.
FM_HOME="$HOME/frappe"
DB_ROOT_PW_FILE="$FM_HOME/services/secrets/db_root_password.txt"
SNAP_VOLUMES=(fm-sockets redis-queue-data redis-cache-data mailpit-data)

_snap_dir() { printf '%s/snapshots/%s' "$LANE_RUN" "$1"; }

# Exits 2 for "no such snapshot" specifically, so lib.sh's snapshot_bench can tell that apart
# from a real restore failure instead of papering over one with a fresh create.
_snap_require() {
    local dir; dir="$(_snap_dir "$1")"
    [[ -f "$dir/bench.name" ]] || { echo "lane: no snapshot '$1'" >&2; exit 2; }
    printf '%s' "$dir"
}

_snap_root_pw() {
    [[ -f "$DB_ROOT_PW_FILE" ]] || die "no mariadb root secret at $DB_ROOT_PW_FILE -- is the shared mariadb up?"
    cat "$DB_ROOT_PW_FILE"
}

_snap_db_query() { docker exec -i fm_mariadb mariadb -uroot -p"$(_snap_root_pw)" -N "$@"; }
_snap_db_feed() { docker exec -i fm_mariadb mariadb -uroot -p"$(_snap_root_pw)" "$@"; }
_snap_dump() { docker exec -i fm_mariadb mariadb-dump -uroot -p"$(_snap_root_pw)" --add-drop-database "$@"; }

# Every site a bench actually serves: anything with its own site_config.json, never the
# shared assets/apps.txt/common_site_config.json siblings in the same sites/ directory.
_snap_sites() {
    local d
    shopt -s nullglob
    for d in "$FM_HOME/sites/$1/workspace/frappe-bench/sites"/*/; do
        [[ -f "${d}site_config.json" ]] && basename "$d"
    done
}

_snap_site_db() {
    python3 -c '
import json, sys
try:
    doc = json.load(open(sys.argv[1]))
except Exception:
    sys.exit(0)
print(doc.get("db_name", ""))
' "$1"
}

# The schema a site's data lives in is not necessarily the account it logs in as -- Frappe
# usually makes them match, but site_config.json's own db_user is the one actually granted,
# and the one a WHERE clause over mysql.user must match against.
_snap_site_dbuser() {
    python3 -c '
import json, sys
try:
    doc = json.load(open(sys.argv[1]))
except Exception:
    sys.exit(0)
print(doc.get("db_user", ""))
' "$1"
}

cmd_snapshot() {
    require_lane
    lane_vars "$LANE"
    lane_run_lock "$LANE" "snapshot $*"
    case "${1:-}" in
        save) shift; _snap_save "$@" ;;
        restore) shift; _snap_restore "$@" ;;
        rollback) shift; _snap_rollback "$@" ;;
        list) shift; _snap_list "$@" ;;
        drop) shift; _snap_drop "$@" ;;
        *) die "snapshot takes save|restore|rollback|list|drop NAME [BENCH]" ;;
    esac
}

_snap_save() {
    local name="${1:-}" bench="${2:-}"
    [[ -n "$name" && -n "$bench" ]] || die "snapshot save needs NAME and BENCH"
    [[ -d "$FM_HOME/sites/$bench" ]] || die "no bench directory at $FM_HOME/sites/$bench to save"
    local dir; dir="$(_snap_dir "$name")"
    mkdir -p "$dir/db" "$dir/volumes"

    echo "lane: stopping $bench to save '$name'" >&2
    "$LANE_FM_BIN" --non-interactive stop "$bench" >/dev/null 2>&1 || true

    : >"$dir/db/dump.sql"
    : >"$dir/db/grants.sql"
    local site db_name db_user who
    while IFS= read -r site; do
        db_name="$(_snap_site_db "$FM_HOME/sites/$bench/workspace/frappe-bench/sites/$site/site_config.json")"
        db_user="$(_snap_site_dbuser "$FM_HOME/sites/$bench/workspace/frappe-bench/sites/$site/site_config.json")"
        [[ -n "$db_name" ]] || continue
        _snap_dump --databases "$db_name" >>"$dir/db/dump.sql" || die "mariadb-dump of $db_name failed"
        while IFS= read -r who; do
            # DROP first: a bench whose own delete already dropped its user must not refuse the
            # CREATE on replay, and one that didn't must not collide with a stale grant. Split
            # CREATE USER / GRANT, never the combined GRANT ... IDENTIFIED BY PASSWORD MariaDB
            # 11.8 removed.
            {
                echo "DROP USER IF EXISTS $who;"
                _snap_db_query -e "SHOW CREATE USER $who"; echo ';'
                # SHOW GRANTS can still emit a legacy `... IDENTIFIED BY PASSWORD 'hash'`
                # clause on its first (account-definition) line for compatibility display;
                # GRANT's own IDENTIFIED BY PASSWORD clause is gone in current MariaDB and
                # CREATE USER above already set the password, so strip it. Each returned
                # line is its own statement -- give each its own `;` instead of one shared
                # terminator after however many GRANT lines came back.
                _snap_db_query -e "SHOW GRANTS FOR $who" |
                    sed -E "s/ IDENTIFIED BY PASSWORD '[^']*'//; s/\$/;/"
            } >>"$dir/db/grants.sql"
        done < <(_snap_db_query -e "SELECT CONCAT(QUOTE(User),'@',QUOTE(Host)) FROM mysql.user WHERE User='${db_user:-$db_name}'")
    done < <(_snap_sites "$bench")

    echo "lane: archiving $bench" >&2
    tar -I 'zstd -T0' -cf "$dir/bench.tar.zst" -C "$FM_HOME/sites" "$bench" ||
        die "archiving $FM_HOME/sites/$bench failed"

    # Rollback never touches code/venv, so it replays only common_site_config.json and each
    # site's own directory -- the ~20KB a live bench's config costs, not the full bench dir.
    local -a site_paths=()
    while IFS= read -r site; do site_paths+=("workspace/frappe-bench/sites/$site"); done < <(_snap_sites "$bench")
    if [[ -f "$FM_HOME/sites/$bench/workspace/frappe-bench/sites/common_site_config.json" ]]; then
        tar -I 'zstd -T0' -cf "$dir/sitefiles.tar.zst" -C "$FM_HOME/sites/$bench" \
            workspace/frappe-bench/sites/common_site_config.json "${site_paths[@]}" ||
            die "archiving site files for $bench failed"
    fi

    local vol vname
    for vol in "${SNAP_VOLUMES[@]}"; do
        vname="fm__${bench}__${vol}"
        docker volume inspect "$vname" >/dev/null 2>&1 || continue
        docker run --rm -v "$vname:/vol:ro" -v "$dir/volumes:/backup" busybox \
            tar czf "/backup/$vol.tar.gz" -C /vol . || die "archiving volume $vname failed"
    done

    printf '%s' "$bench" >"$dir/bench.name"
    date -u +%Y-%m-%dT%H:%M:%SZ >"$dir/saved"
    "$LANE_FM_BIN" --non-interactive start "$bench" >/dev/null 2>&1 ||
        die "snapshot '$name' saved but $bench would not start back up"
    echo "lane: saved snapshot '$name' from $bench" >&2
}

_snap_restore_volumes() {
    local dir="$1" bench="$2" vol tarball vname
    for vol in "${SNAP_VOLUMES[@]}"; do
        tarball="$dir/volumes/$vol.tar.gz"
        [[ -f "$tarball" ]] || continue
        vname="fm__${bench}__${vol}"
        docker volume create "$vname" >/dev/null
        # fm-sockets holds only live unix sockets a running bench recreates itself -- tar
        # cannot archive a socket (same reason the bench-dir archive logs "socket ignored"),
        # so this step never actually restores fm-sockets' CONTENTS; it is recreated empty
        # either way. What it fixes is the volume's NAME and ownership: recreating it here
        # means the next `fmx switch`'s supervisor reload finds a volume docker already owns,
        # instead of a fresh one `compose up` would otherwise create differently -- that race
        # is the leftover-containers drift the prototype hit. The other three volumes in
        # SNAP_VOLUMES (redis/mailpit data) DO hold real persistent content, and this same
        # step restores it for real.
        docker run --rm -v "$vname:/vol" -v "$dir/volumes:/backup:ro" busybox \
            tar xzf "/backup/$vol.tar.gz" -C /vol || die "restoring volume $vname failed"
    done
}

_snap_restore_db() {
    local dir="$1"
    [[ -s "$dir/db/dump.sql" ]] || return 0
    # restore just deleted the bench that may have been the last one on the host, and fmx
    # stops (removes) the shared mariadb once nothing needs it -- before fmx start (which
    # would bring it back) runs again later in the sequence. Feeding SQL straight through
    # `docker exec` needs it up NOW, so the compose service is brought up directly rather than
    # through `fmx services start mariadb` and its own entrypoint checks mid-restore.
    docker compose -f "$FM_HOME/services/docker-compose.yml" up -d mariadb >/dev/null 2>&1 ||
        die "could not start fmx's mariadb to replay $dir/db"
    # `up -d` returns the moment the container starts, not when mariadbd has finished
    # initializing its socket -- feeding SQL immediately raced that and got "Can't connect
    # ... through socket '/run/mysqld/mysqld.sock'". Poll until it actually answers.
    local waited=0
    until docker exec fm_mariadb mariadb -uroot -p"$(_snap_root_pw)" -e 'SELECT 1' >/dev/null 2>&1; do
        (( waited >= 30 )) && die "fmx's mariadb never came up to replay $dir/db"
        sleep 1
        waited=$(( waited + 1 ))
    done
    if [[ -s "$dir/db/grants.sql" ]]; then
        _snap_db_feed <"$dir/db/grants.sql" || die "replaying $dir/db/grants.sql failed"
    fi
    _snap_db_feed <"$dir/db/dump.sql" || die "replaying $dir/db/dump.sql failed"
}

_snap_verify() {
    local bench="$1" label="$2" info_json mismatched site code bad=0
    # `fmx info` prose never says "leftovers:" (the card section header is bare "leftovers")
    # or "do not match compose file" (the fact reads "do not match THEIR compose file") --
    # grepping prose drifts out from under its own wording. Read the structured answer
    # instead: result.leftovers.mismatched_containers is the exact drift list this check
    # cares about (the other leftover facts are runtime job/maintenance state, not restore
    # correctness).
    # --json's contract is clean stdout, spinner/progress on stderr (same split lib.sh's own
    # fmx wrapper relies on) -- merging them here is what made this unreadable on a bench
    # that was perfectly fine.
    info_json="$("$LANE_FM_BIN" --non-interactive info "$bench" --json 2>/dev/null)"
    mismatched="$(python3 -c '
import json, sys
try:
    doc = json.loads(sys.argv[1])
    lo = (doc.get("result") or {}).get("leftovers") or {}
    print(len(lo.get("mismatched_containers") or []))
except Exception:
    print("unreadable")
' "$info_json" 2>/dev/null)"
    if [[ "$mismatched" != "0" ]]; then
        echo "lane: $label of $bench failed -- fmx info shows container drift ($mismatched, or unreadable JSON):" >&2
        echo "$info_json" >&2
        die "$label produced a bad bench -- not handing $bench to a case"
    fi
    while IFS= read -r site; do
        code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 -H "Host: $site" http://127.0.0.1/)"
        [[ "$code" == 200 ]] || { echo "lane: $label of $bench failed -- $site answered $code, wanted 200" >&2; bad=1; }
    done < <(_snap_sites "$bench")
    (( bad == 0 )) || die "$label produced a bad bench -- not handing $bench to a case"
}

_snap_restore() {
    local name="${1:-}" bench="${2:-}"
    [[ -n "$name" && -n "$bench" ]] || die "snapshot restore needs NAME and BENCH"
    local dir; dir="$(_snap_require "$name")" || exit $?
    local saved_as; saved_as="$(cat "$dir/bench.name")"
    [[ "$saved_as" == "$bench" ]] ||
        die "snapshot '$name' was saved from '$saved_as' -- fmx has no rename, restore must use that name"

    if [[ -d "$FM_HOME/sites/$bench" ]]; then
        echo "lane: deleting the live $bench before restore" >&2
        "$LANE_FM_BIN" --non-interactive delete "$bench" --yes --all-sites --delete-fm-managed-db \
            >/dev/null 2>&1 || echo "lane: delete refused or partial -- forcing cleanup" >&2
    fi
    rm -rf "$FM_HOME/sites/$bench"
    local vol vname
    for vol in "${SNAP_VOLUMES[@]}"; do
        vname="fm__${bench}__${vol}"
        docker volume rm -f "$vname" >/dev/null 2>&1
        # A volume that survives `rm -f` is still attached to a container fmx's own delete
        # left behind; extracting the snapshot's volume archive over it would silently keep
        # that stale data instead of the snapshot's, exactly the switch-drift bug this
        # whole scheme exists to avoid.
        docker volume inspect "$vname" >/dev/null 2>&1 &&
            die "volume $vname survived removal -- something still holds it; not restoring over stale data"
    done

    tar -I zstd -xf "$dir/bench.tar.zst" -C "$FM_HOME/sites" || die "extracting $dir/bench.tar.zst failed"
    _snap_restore_volumes "$dir" "$bench"
    _snap_restore_db "$dir"

    "$LANE_FM_BIN" --non-interactive start "$bench" >/dev/null 2>&1 || die "fmx start $bench failed after restore"
    _snap_verify "$bench" restore
    echo "lane: restored '$name' onto $bench" >&2
}

_snap_rollback() {
    local name="${1:-}" bench="${2:-}"
    [[ -n "$name" && -n "$bench" ]] || die "snapshot rollback needs NAME and BENCH"
    local dir; dir="$(_snap_require "$name")" || exit $?
    local saved_as; saved_as="$(cat "$dir/bench.name")"
    [[ "$saved_as" == "$bench" ]] ||
        die "snapshot '$name' was saved from '$saved_as' -- fmx has no rename, rollback must use that name"
    [[ -d "$FM_HOME/sites/$bench" ]] || die "no live bench at $FM_HOME/sites/$bench to roll back"
    [[ -f "$dir/sitefiles.tar.zst" ]] || die "snapshot '$name' has no site-files archive to roll back to"

    _snap_restore_db "$dir"
    tar -I zstd -xf "$dir/sitefiles.tar.zst" -C "$FM_HOME/sites/$bench" ||
        die "extracting $dir/sitefiles.tar.zst failed"
    _snap_verify "$bench" rollback
    echo "lane: rolled $bench back to '$name'" >&2
}

_snap_list() {
    shopt -s nullglob
    local d name any=0
    for d in "$LANE_RUN"/snapshots/*/; do
        any=1
        name="$(basename "$d")"
        printf '%s  bench=%s  size=%s  saved=%s\n' "$name" \
            "$(cat "$d/bench.name" 2>/dev/null || echo '?')" \
            "$(du -sh "$d" 2>/dev/null | cut -f1)" "$(cat "$d/saved" 2>/dev/null || echo '?')"
    done
    (( any )) || echo "no snapshots"
}

_snap_drop() {
    local name="${1:-}"
    [[ -n "$name" ]] || die "snapshot drop needs a NAME"
    local dir; dir="$(_snap_dir "$name")"
    [[ -d "$dir" ]] || die "snapshot '$name' does not exist"
    rm -rf "$dir"
    echo "lane: dropped snapshot '$name'" >&2
}

# `on <host> <subcommand...>`: the same script, piped over ssh, so a box needs nothing installed
# and nobody hand-edits a file on it.
cmd_on() {
    local host="${1:-}" self="${BASH_SOURCE[0]:-}" h
    [[ -n "$host" ]] || die "on needs a host: lane.sh on <host> slots 6"
    shift
    [[ $# -gt 0 ]] || die "on needs a subcommand: claim, status, slots, reap, release or scratch"
    [[ -f "$self" ]] || die "on must be run from the script file, not a pipe"
    case "$1" in
        claim | status | slots | reap | release | scratch) ;;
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

main() {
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
    snapshot) shift; cmd_snapshot "$@" ;;
    scratch) shift; cmd_scratch "$@" ;;
    *)
        cat >&2 <<USAGE
lane.sh claim <purpose>      lease a lane; eval its output to enter it
lane.sh snapshot save NAME BENCH     archive BENCH's dir+DB+volumes under NAME in this lane's run dir
lane.sh snapshot restore NAME BENCH  delete+replace BENCH from NAME, start, verify (BENCH must match the save)
lane.sh snapshot rollback NAME BENCH reimport NAME's DB+site-files onto a live BENCH; bench stays up
lane.sh snapshot list                snapshots this lane holds
lane.sh snapshot drop NAME            delete one snapshot
lane.sh run [--cap 8G|none] <cmd...>  run inside the lane; builds get a slot and a host-bounded cap
lane.sh status               who holds what
lane.sh release [n]          delete the lane's benches and drop its lease
lane.sh slots [n|auto]       show, pin or un-pin this host's build slots
lane.sh hosts                every host in \$FM_TEST_HOSTS and what it is carrying
lane.sh on <host> <verb>     run status/slots/reap/release on another box over ssh
lane.sh reap                 release leases older than ${LANE_STALE_HOURS}h, and clear an exclusive hold whose holder died
lane.sh on <host> scratch claim 'owner: purpose'  claim a free-hand namespace (prefix sN-)
lane.sh on <host> scratch release N               remove everything named/tagged sN-*, drop the claim
USAGE
        exit 2
        ;;
esac
}

# Only run the CLI when this file is actually executed; matrix/lib.sh sources it purely for
# its build-slot functions and must not also trigger the dispatch above (which would read
# lib.sh's own "${1:-}" and print the usage block into every matrix run).
if ! (return 0 2>/dev/null); then
    main "$@"
fi
