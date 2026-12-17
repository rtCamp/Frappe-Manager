#!/usr/bin/env bash
# Run the fmx end-to-end matrix.
#
#   ./run.sh                 every case, in declaration order
#   ./run.sh B               every case in group B
#   ./run.sh MS              group M's services-tier cases (needs lane.sh exclusive)
#   ./run.sh MB              group M's bench-tier cases (lane-safe; needs MS run first)
#   ./run.sh B8 C1 G2        those cases
#   ./run.sh --list          ids and descriptions, run nothing
#   ./run.sh --clean-images  delete the kept fixture images (~7 GB), run nothing
#   E2E_CI=1 ./run.sh ...    no lane claimed: for a throwaway CI runner, never a shared host
#
# Cases never stop the run. A failure is recorded and the next case starts, because the
# hour already spent getting to case 40 is the expensive part.

set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# E2E_CI=1: a GitHub Actions runner has no second tenant to protect against, so lane.sh's
# protections (a prefixed bench name, a host lock, one build slot) stand in for a real
# `lane.sh claim` -- just pointed at the runner's own temp disk instead of $HOME. lane.sh
# itself is untouched: a shared host still claims a lane exactly as before.
if [[ -n "${E2E_CI:-}" ]]; then
    export E2E_ALLOW_NO_LANE=1
    : "${LANE_ROOT:=${RUNNER_TEMP:-$HOME}/fm-lanes}"
    : "${E2E_RUN_DIR:=${RUNNER_TEMP:-$HOME}/fm-e2e}"
    export LANE_ROOT E2E_RUN_DIR
fi
# shellcheck source=lib.sh
source "$HERE/lib.sh"

# snapshot_bench (above) shells out to `lane.sh snapshot save/restore`, and THAT has no
# no-lane mode at all: cmd_snapshot calls require_lane unconditionally, with nothing like
# $E2E_ALLOW_NO_LANE to opt out. Lane 1 is always free on a fresh runner (LANE_ROOT is
# empty), so claim it directly rather than making every snapshot-using case refuse.
if [[ -n "${E2E_CI:-}" ]]; then
    export LANE=1
    mkdir -p "$LANE_ROOT"
    : >"$LANE_ROOT/1.lease"
    lane_vars 1
    # The snapshot subprocess re-derives $LANE_FM_BIN from $LANE_SRC fresh (a separate
    # process, inheriting only exported vars) -- point it at the fmx this job actually
    # built instead of the real lane layout's $HOME/fm-src-l1.
    ln -sfn "$(dirname "$(dirname "$(dirname "$FM_BIN")")")" "$LANE_SRC"
fi

for f in "$HERE"/cases/*.sh; do
    [[ -e "$f" ]] || continue
    # shellcheck disable=SC1090
    source "$f"
done

if [[ ${#CASE_IDS[@]} -eq 0 ]]; then
    echo "no cases found under $HERE/cases/" >&2
    exit 2
fi

if [[ "${1:-}" == "--list" ]]; then
    for id in "${CASE_IDS[@]}"; do printf '%-5s %s\n' "$id" "${CASE_DESC[$id]}"; done
    exit 0
fi

# Fixture images are kept on purpose: a bake costs 5-10 minutes on the host this runs on, so
# the second run is free. This is how you get the ~7 GB back.
if [[ "${1:-}" == "--clean-images" ]]; then
    mapfile -t stale < <(docker images --format '{{.Repository}}:{{.Tag}}' |
        grep -E '^(fm-e2e-shared-appimage|localhost/fm-e2e-matrix/|local/e2e)' || true)
    if [[ ${#stale[@]} -eq 0 ]]; then
        echo "no e2e fixture images present" >&2
        exit 0
    fi
    printf '%s\n' "${stale[@]}" >&2
    docker rmi -f "${stale[@]}"
    exit 0
fi

selected=()

# MS and MB are not letter-prefix groups like the rest (both share the M in their id), so
# their membership is this explicit list rather than a glob; M is kept as their union so a
# bare `run.sh M` or `run.sh M3` still means exactly what it always has.
# M20 runs FIRST: it seeds the dev fixture every MB dev case needs, and only a services-tier run
# has the old release on disk to build one.
MS_CASES=(M20 M1 M3 M5 M7 M8 M9 M10 M11 M12 M13 M14 M15 M18 M19)
MB_CASES=(M2 M4 M6 M16 M17)
# Named explicitly (an exact id, never a bare group letter or the MS/MB macros): a SKIP here
# is a request that tested nothing, unlike a skip picked up incidentally inside a group.
declare -A EXPLICIT_CASES=()
if [[ $# -eq 0 ]]; then
    selected=("${CASE_IDS[@]}")
else
    for want in "$@"; do
        case "$want" in
            MS) selected+=("${MS_CASES[@]}"); continue ;;
            MB) selected+=("${MB_CASES[@]}"); continue ;;
        esac
        for id in "${CASE_IDS[@]}"; do
            if [[ "$id" == "$want" ]]; then
                selected+=("$id")
                EXPLICIT_CASES["$id"]=1
            elif [[ ${#want} -eq 1 && "$id" == "$want"* ]]; then
                # A bare group letter selects the whole group; a skip inside it is routine.
                selected+=("$id")
            fi
        done
    done
    if [[ ${#selected[@]} -eq 0 ]]; then
        echo "no case matches: $*" >&2
        exit 2
    fi
fi

# Counts, for THIS invocation's own selected cases only, how many reach for each
# snapshot_bench kind -- a save only pays when a LATER case in the same run restores it;
# measured burning minutes on a whole-bench zstd archive (node_modules/venv/assets) for a
# kind exactly one case in the slice ever touches. No brace-depth tracking: every case body
# runs from its own `case_ID() {` header to the next one, with nothing but blank lines and
# comments between, so attributing a snapshot_bench call to whichever header came before it
# is exact for every case file as written, not an approximation.
if [[ -n "${E2E_CI:-}" ]]; then
    declare -gA SNAPSHOT_KIND_USES=()
    while IFS=$'\t' read -r cid kind; do
        [[ " ${selected[*]} " == *" $cid "* ]] || continue
        SNAPSHOT_KIND_USES["$kind"]=$(( ${SNAPSHOT_KIND_USES["$kind"]:-0} + 1 ))
    done < <(awk '
        /^case_[A-Za-z0-9]+\(\)/ {
            id = $0; sub(/^case_/, "", id); sub(/\(\).*/, "", id)
            next
        }
        id != "" && /snapshot_bench[ \t]+[A-Za-z0-9_-]+/ {
            match($0, /snapshot_bench[ \t]+[A-Za-z0-9_-]+/)
            tok = substr($0, RSTART, RLENGTH)
            sub(/^snapshot_bench[ \t]+/, "", tok)
            print id "\t" tok
        }
    ' "$HERE"/cases/*.sh)
fi

# A run outside a lane is how 1 December's false failures happened: the wrong fmx copy, a
# shared bench name, four uncapped builds at once. $E2E_ALLOW_NO_LANE opts a solo box out.
# Holding the host exclusively (`lane.sh exclusive`, how group M must run) is stronger than a
# lane, not weaker: nothing else is running at all.
if [[ -z "${LANE:-}" && -z "${E2E_ALLOW_NO_LANE:-}" && ! -f "${LANE_ROOT:-$HOME/fm-lanes}/exclusive" ]]; then
    echo "no lane: run  eval \"\$(scripts/e2e/lane.sh claim 'matrix')\"  first," >&2
    echo "or set E2E_ALLOW_NO_LANE=1 if this box is yours alone." >&2
    exit 2
fi
# E2E_CI claims lane 1 to satisfy lane.sh's own require_lane (see above) but deliberately
# keeps $E2E_RUN_DIR at this job's own checkout-relative path rather than the real lane
# layout's $HOME/fm-e2e-l1 -- this check is for a human who hand-set E2E_RUN_DIR after a
# real claim, not applicable here.
if [[ -z "${E2E_CI:-}" && -n "${LANE:-}" && "${E2E_RUN_DIR:-}" != *"-l${LANE}" ]]; then
    echo "lane $LANE but E2E_RUN_DIR is $E2E_RUN_DIR -- eval the claim's output, do not set it by hand" >&2
    exit 2
fi

if [[ ! -x "$FM_BIN" ]]; then
    echo "FM_BIN is not executable: $FM_BIN" >&2
    exit 2
fi

# A missing tool must stop the run here. Discovered the hard way: with no JSON reader the
# first case reported 41 failed assertions, all of them the harness rather than fmx.
#
# `docker` is required only when the selection needs a container. A hosted Mac has no Docker
# daemon at all (Apple exposes nested virtualisation to Linux guests only), and the handful of
# cases that run there -- the installer's own plan, consent and PATH idempotence, and the help
# walk -- never start one. Demanding it anyway refused the whole slice on the one platform
# whose bash and filesystem differences are why that slice exists.
# `flock` is not optional and not on a Mac by default: acquire_build_slot loops forever when it
# is absent, printing "flock: command not found" once per retry (measured: 15 minutes of it
# before the run was killed, with no case ever started). `brew install flock` provides it.
required=(python3 curl timeout flock)
[[ -n "${E2E_NO_DOCKER:-}" ]] || required+=(docker)
missing=()
for tool in "${required[@]}"; do
    command -v "$tool" >/dev/null || missing+=("$tool")
done
if [[ ${#missing[@]} -gt 0 ]]; then
    echo "missing required tools: ${missing[*]}" >&2
    exit 2
fi

mkdir -p "$E2E_RUN_DIR/logs"
: >"$E2E_REPORT"
touch "$E2E_HISTORY"
# report.tsv is rebuilt from history after every case (lib.sh's rebuild_report), from the point
# this run itself starts appending -- so an earlier run's rows in the same durable file are
# never mistaken for this one's.
E2E_HIST_START=$(wc -l <"$E2E_HISTORY")
started=$(date +%s)

printf '%s %s cases, fmx at %s\n  %s\n\n' "$(c_yellow '●')" "${#selected[@]}" \
    "$("$FM_BIN" --version 2>&1 | head -1)" "$(c_dim "$FM_BIN")" >&2

# A run has died here before with NOTHING printed -- no fail(), no case's own exit message,
# just the NEXT case's own ::group:: header never showing up (measured: run.sh exited 1
# right after Z20 PASSed, Z21-23 never even logged a header). Traced to a leaked `trap ...
# RETURN` reaching for a now-popped local under this script's own `set -u`; an ERR trap
# cannot see that at all (a nounset abort isn't a command returning non-zero, it bypasses
# ERR entirely), but EXIT fires on every way out, planned or not. Gated on
# _RUN_SH_CASE_LOOP_ACTIVE so a normal failed-tests exit (every case ran, some just failed)
# never prints this -- only a death mid-loop does.
_RUN_SH_CASE_LOOP_ACTIVE=0
if [[ -n "${E2E_CI:-}" ]]; then
    trap '
        rc=$?
        if [[ "$_RUN_SH_CASE_LOOP_ACTIVE" -eq 1 && $rc -ne 0 ]]; then
            printf "run.sh died at line %s (exit %d), last command: %s\n" "$LINENO" "$rc" "$BASH_COMMAND" >&2
        fi
    ' EXIT
fi
_RUN_SH_CASE_LOOP_ACTIVE=1
for id in "${selected[@]}"; do run_case "$id"; done
_RUN_SH_CASE_LOOP_ACTIVE=0

total=$(($(date +%s) - started))
# Counted from run_case's own in-memory tallies, not re-read from report.tsv: a run that
# wrote M8's PASS to history and then failed to write it to report.tsv (a disk that went full
# mid-case) used to summarize from the file that lost that race, turning the same PASS into
# "nothing passed". report.tsv is an artifact this run WRITES, never a source it reads back.
passed=$E2E_PASSED
failed=$E2E_FAILED
errored=$E2E_ERRORED
skipped=$E2E_SKIPPED

# A case named explicitly on the command line (not picked up by a bare group letter) that
# SKIPPED tested nothing it was asked to -- the same "ran nothing, read green" shape the
# nothing-passed rule below exists for, except here OTHER selected cases did pass, so that
# rule alone never fires (measured: CI run 47773736130, `run.sh M1 M20 <case>` reporting
# success on M1/M20 while <case> itself skipped its own headline assertion). Exempts
# SKIP_BY_DESIGN ids (lib.sh): a proof run naming e.g. "G6 H11" is not failed by the exact
# skip it expects -- those reasons are permanent, not a request that tested nothing.
explicit_skips=()
for id in "${selected[@]}"; do
    [[ -n "${EXPLICIT_CASES[$id]:-}" && "${CASE_STATUS[$id]:-}" == SKIP && -z "${SKIP_BY_DESIGN[$id]:-}" ]] &&
        explicit_skips+=("$id")
done

# designed_skips: this selection's own SKIPs that SKIP_BY_DESIGN (lib.sh) names -- unlike
# explicit_skips above, not gated on EXPLICIT_CASES: "success needs one PASS" below must not
# punish a dispatch naming ONLY a by-design skip (`cases="G6"` alone) -- that case tested
# exactly the designed gap it was asked to, the same as a sibling PASS would have proven.
designed_skips=()
for id in "${selected[@]}"; do
    [[ "${CASE_STATUS[$id]:-}" == SKIP && -n "${SKIP_BY_DESIGN[$id]:-}" ]] && designed_skips+=("$id")
done

printf '\n%s\n' "────────────────────────────────────────────" >&2
printf '%s passed, %s failed, %s errored, %s skipped, %ss total\n' \
    "$(c_green "$passed")" "$(c_red "$failed")" "$(c_yellow "$errored")" "$skipped" "$total" >&2
if [[ $failed -gt 0 ]]; then
    printf '\nfailed:\n' >&2
    for row in "${E2E_FAILED_LIST[@]}"; do
        IFS=$'\t' read -r fid fdesc <<<"$row"
        printf '  %-5s %s\n' "$fid" "$fdesc" >&2
    done
    printf '\nlogs: %s\n' "$E2E_RUN_DIR/logs" >&2
fi
# Distinct from `failed:` on purpose -- these never reached their own subject (the old
# release's own fixture scaffolding broke first), so they are not a verdict on fmx and must
# not be read as one.
if [[ $errored -gt 0 ]]; then
    printf '\nerrored (fixture setup only, not a verdict on fmx):\n' >&2
    for row in "${E2E_ERRORED_LIST[@]}"; do
        IFS=$'\t' read -r eid edesc <<<"$row"
        printf '  %-5s %s\n' "$eid" "$edesc" >&2
    done
    printf '\nlogs: %s\n' "$E2E_RUN_DIR/logs" >&2
fi
if [[ ${#explicit_skips[@]} -gt 0 ]]; then
    printf '\nskipped (named explicitly, not inside a group -- this tested nothing it was asked to):\n' >&2
    for id in "${explicit_skips[@]}"; do
        printf '  %-5s %s\n' "$id" "${CASE_DESC[$id]}" >&2
    done
    printf '\nlogs: %s\n' "$E2E_RUN_DIR/logs" >&2
fi
if [[ $failed -eq 0 && $errored -eq 0 && $passed -eq 0 && ${#designed_skips[@]} -eq 0 ]]; then
    # A run that skipped everything it was asked to do has not passed -- this is
    # the exact false green `run.sh M` produced with no lane held: 0 passed, 0 failed, 19
    # skipped, exit 0. Policy: success requires at least one PASS or at least one SKIP that
    # SKIP_BY_DESIGN names (that case tested its designed gap, not nothing). A lone
    # explicitly-named case that skips for an UNDOCUMENTED reason still reports non-zero if
    # run by itself -- an acceptable cost, since that invocation is a deliberate manual
    # check, not a CI gate, and the reason is printed either way.
    printf '\nnothing passed: every selected case failed, errored, or skipped.\n' >&2
fi
printf 'report: %s\n' "$E2E_REPORT" >&2
[[ $failed -eq 0 && ${#explicit_skips[@]} -eq 0 && ( $passed -gt 0 || ${#designed_skips[@]} -gt 0 ) ]]
