#!/usr/bin/env bash
# Group M, recovery paths -- the rollback ladder's second rung, the flag that disables it on
# purpose, and an interrupt mid-migration. All three exist in code and had never run live.
#
# M10 and M12 need to act WHILE `fmx services migrate` is still running (corrupt a backup the
# instant it lands, or signal the process once a specific line appears), which the blocking
# `fmx` wrapper in lib.sh cannot do. These three helpers give the same FM_RC/FM_OUT/FM_STDOUT
# contract back once the background run ends, so every assertion in lib.sh still works unchanged.

# _mr_fmx_bg <logfile> <fmx args...> -- start fmx in the background, stdout+stderr merged into
# <logfile> (mirroring what a human watching a terminal sees, same as FM_OUT). Sets _MR_PID.
# MUST be called as a plain statement, never `pid="$(_mr_fmx_bg ...)"`: a command substitution
# runs the whole function in a SUBSHELL, so the `&` job backgrounds as a child of THAT subshell
# -- which exits the instant `_mr_fmx_bg` returns, reparenting the job away from the case
# function entirely. A later `wait "$pid"` from the case function then finds no such child and
# returns 127, which is exactly the exit code the very first live run of this file reported,
# for a migration that was still running, correctly, with nobody waiting for it any more.
_mr_fmx_bg() {
    local logfile="$1"
    shift
    log "  $(c_dim "\$ fmx $* &")"
    # COLUMNS=500, matching lib.sh's own `_fmx_capture`: Rich wraps a long line at the
    # terminal width even when writing to a file, which otherwise splits a path like
    # "Pre-upgrade datadir backup kept at /long/path" across two lines and breaks any
    # single-line grep for it.
    COLUMNS=500 "$FM_BIN" --non-interactive "$@" >"$logfile" 2>&1 &
    _MR_PID=$!
}

# _mr_wait_for <logfile> <pattern> [deadline-seconds] -- blocks until <pattern> appears in
# <logfile>, or returns 1 after the deadline. Polls rather than `tail -f`: the matrix has no
# guarantee inotify-backed tools exist on every throwaway host this runs on.
_mr_wait_for() {
    local logfile="$1" pattern="$2" deadline="${3:-180}" waited=0
    while ((waited < deadline)); do
        grep -Eq -- "$pattern" "$logfile" 2>/dev/null && return 0
        sleep 1
        waited=$((waited + 1))
    done
    return 1
}

# _mr_fmx_collect <pid> <logfile> [deadline-seconds] -- waits up to <deadline> (default 480s)
# for the backgrounded fmx to exit and fills FM_RC/FM_OUT/FM_STDOUT the way _fmx_capture does.
# Past the deadline it kills every fm-prefixed container and then the process itself, and
# reports FM_RC=124 -- a hung one-off `docker compose run --entrypoint mariadb-admin ... ping`
# against a crash-looping container has no timeout of its own: measured live, restoring a
# deliberately corrupted datadir backup climbed nowhere for 40+ minutes and had to be killed
# from outside, which is exactly the shared-host freeze this guards every later case against.
_mr_fmx_collect() {
    local pid="$1" logfile="$2" deadline="${3:-480}" waited=0 timed_out=0
    while kill -0 "$pid" 2>/dev/null; do
        if ((waited >= deadline)); then
            timed_out=1
            log "  $(c_red 'TIMEOUT') fmx (pid $pid) has not exited after ${deadline}s; killing its docker containers, then it"
            docker ps -aq --filter 'name=^fm' | xargs -r docker kill >/dev/null 2>&1
            kill -9 "$pid" 2>/dev/null
            sleep 2
            kill -9 "$pid" 2>/dev/null
            break
        fi
        sleep 3
        waited=$((waited + 3))
    done
    wait "$pid" 2>/dev/null
    FM_RC=$?
    ((timed_out)) && FM_RC=124
    FM_OUT="$(cat "$logfile" 2>/dev/null)"
    FM_STDOUT="$FM_OUT"
    FM_STDERR=""
    printf '%s\n' "$FM_OUT" >>"$CURRENT_LOG"
}

describe M10 "the rollback ladder's second rung: a corrupted datadir backup should fail over to the pre-upgrade dump (KNOWN DEFECT: never reaches it, reproduced 3x live)"
# Measured live on 3 December, three times, across two different fmx builds:
#   - Pre-846320dd: once the datadir copy is corrupted and the restored old engine will not
#     boot, `MariaDBManager.wait_till_db_start()` is supposed to give up within its own
#     interval*timeout budget (~150s) and fall through to the dump. Instead the underlying
#     `docker compose run --rm --entrypoint mariadb-admin ... ping` call blocked indefinitely
#     against the crash-looping container (36+ minutes, climbing nowhere) -- reported upstream
#     and fixed in 846320dd.
#   - Post-846320dd: the hang is gone, but the SAME fix regressed something else -- the forward
#     migration now dies with "got an unexpected keyword argument 'exec_timeout'" before the
#     injected failure is even reached (migrate_1_0_0.py:3406-3408 passes `exec_timeout=...` to
#     `compose.stop()`, whose signature the fix never extended to accept it -- only `exec()`/
#     `run()` got the new parameter). See M12 for the same crash, reached a different way.
# Either way the dump rung has never been observed to run. The watchdog below bounds the first
# failure mode; the assertions below report whichever of the two actually happens.
case_M10() {
    _m_allowed || return 0
    local bench old injected logfile pid backup_path session_dir root_pass container record_file missing

    bench="$(_m_source prod)" || return 1
    old="$(_m_old_bin)" || return 1
    _m_old_run "$old" start "$bench" || fail "the old fmx could not start $bench"
    expect_http_until "$bench" 200

    # At the current version: every real migration (including the engine upgrade) has already
    # run by the time this one's up() raises, so the rollback reaches the engine datadir ladder
    # rather than stopping at an earlier, untouched migration.
    injected="$(_m_inject_failure)" || return 1
    logfile="$E2E_RUN_DIR/logs/M10-services-migrate.log"
    _mr_fmx_bg "$logfile" services migrate --yes --on-failure rollback
    pid="$_MR_PID"

    if ! _mr_wait_for "$logfile" 'Pre-upgrade datadir backup kept at' 240; then
        kill -9 "$pid" 2>/dev/null
        wait "$pid" 2>/dev/null
        rm -f "$injected"
        fail "fmx never reported a pre-upgrade datadir backup; nothing to corrupt"
        log "  $(c_dim "--- $logfile so far ---")"
        log "$(cat "$logfile" 2>/dev/null)"
        return 1
    fi
    backup_path="$(grep -oE 'Pre-upgrade datadir backup kept at .*' "$logfile" | tail -1 |
        sed -E 's/^Pre-upgrade datadir backup kept at //')"
    session_dir="$(dirname "$backup_path")"
    [[ -e "$backup_path" ]] || fail "the reported backup path $backup_path does not exist"
    # Zero every file in place rather than delete: a MISSING backup is a different, already-
    # tested shape (BackupManager.restore's own "backup is missing" warning); this is a backup
    # that is THERE and bad, which is what actually corrupts on a real disk.
    find "$backup_path" -type f -exec truncate -s 0 {} + 2>/dev/null

    _mr_fmx_collect "$pid" "$logfile" 480
    rm -f "$injected"

    if [[ $FM_RC -eq 124 ]]; then
        fail "fmx did not reach the dump rung within 480s of restoring the corrupted datadir backup -- services migrate produced no further output after starting the previous engine, and the case's watchdog killed it before any dump/rollback could be observed (see $logfile)"
    elif grep -q "unexpected keyword argument 'exec_timeout'" "$logfile" 2>/dev/null; then
        fail "fmx crashed with TypeError: got an unexpected keyword argument 'exec_timeout' before the dump rung could even be reached -- migrate_1_0_0.py's compose.stop(..., exec_timeout=...) calls a stop() whose signature was never extended to accept it (see $logfile)"
    else
        expect_rc 1 "services migrate with a corrupted datadir backup"
        expect_not_out "verified against the pre-upgrade record"
        expect_out "by loading the pre-upgrade dump into a fresh datadir"

        root_pass="$(cat "$HOME/frappe/services/secrets/db_root_password.txt" 2>/dev/null)"
        container="$(docker ps --format '{{.Names}}' | grep -E 'mariadb$|global-db$' | head -1)"
        if [[ -z "$container" || -z "$root_pass" ]]; then
            fail "could not locate the restored mariadb container or its root password to verify databases"
        else
            record_file="$(ls -t "$session_dir"/pre-upgrade-db-state-*.json 2>/dev/null | head -1)"
            expect_file "$record_file"
            missing="$(python3 -c '
import json, subprocess, sys
record = json.load(open(sys.argv[1]))
want = set(record.get("databases", []))
have = set(subprocess.run(
    ["docker", "exec", sys.argv[2], "mysql", f"-uroot", f"-p{sys.argv[3]}", "-N", "-e", "show databases"],
    capture_output=True, text=True,
).stdout.split())
print(" ".join(sorted(want - have)))
' "$record_file" "$container" "$root_pass")"
            [[ -z "$missing" ]] || fail "the dump-restored engine is missing databases from the pre-upgrade record: $missing"
        fi

        # A rollback that falls through to the dump rung restores fm's global services &
        # configuration to the pre-upgrade version (v0.20.0): this is what makes the host
        # RECOVERABLE, not what makes it instantly usable again. `fmx start` must refuse
        # here exactly as it would on any other unmigrated host and name the command that
        # unblocks it; running that command (plus the bench tier) must then bring the
        # bench back up and serving.
        fmx start "$bench"
        expect_rc 1 "fmx start on a host whose rollback restored the pre-upgrade services version"
        expect_out "services & configuration need migration"
        expect_out "fmx services migrate"

        _m_migrate_tiers
        fmx start "$bench"
        expect_rc 0 "fmx start once the recovered host is re-migrated through both tiers"
        expect_http_until "$bench" 200 / 240
    fi
}

describe M11 "--skip-db-backup: the plan should say the engine upgrade becomes unrecoverable, no db backup lands in the session directory, and a failed run must not claim a rollback it could not perform (KNOWN DEFECT x2: reproduced live)"
# Two reds, both confirmed live (3 December, alok): the dry-run plan never mentions
# --skip-db-backup at all (reading migration_executor.py's `_build_plan` -- it takes no skip
# flags; measured: the plan's output carries no such word), and a failed run's own log prints
# "...It is NOT rolled back." immediately followed by "v1.0.0 rollback successful" / "Rollback
# complete" -- `_rollback_all`'s unconditional summary, said over the exact thing it just
# admitted it could not do. Both are pinned here rather than worked around.
case_M11() {
    _m_allowed || return 0
    local bench injected marker session_dirs leftover

    bench="$(_m_source prod)" || return 1

    fmx services migrate --dry-run --skip-db-backup --yes
    expect_rc 0 "fmx services migrate --dry-run --skip-db-backup"
    expect_out "skip-db-backup|unrecoverable|no route back|not.*rolled back|cannot.*undo"

    injected="$(_m_inject_failure)" || return 1
    marker="$(mktemp)"
    sleep 1 # coarse mtime filesystems need a visible gap before the "new" backup dir below
    fmx services migrate --yes --skip-db-backup --on-failure rollback
    expect_rc 1 "services migrate --skip-db-backup with an injected failure"

    expect_out "NOT rolled back"
    expect_not_out "Rollback complete"

    session_dirs="$(find "$HOME/frappe/backups" -maxdepth 4 -type d -newer "$marker" 2>/dev/null)"
    rm -f "$marker" "$injected"
    if [[ -z "$session_dirs" ]]; then
        fail "could not locate this run's session directory under ~/frappe/backups to check for a leaked db backup"
    else
        leftover="$(find $session_dirs -maxdepth 1 \( -name 'mariadb-datadir*' -o -name 'global-db-all-databases*' \) 2>/dev/null)"
        [[ -z "$leftover" ]] || fail "a database backup landed in the session directory despite --skip-db-backup: $leftover"
    fi
}

describe M12 "SIGINT during the engine upgrade step exits 130 and rolls back cleanly"
case_M12() {
    _m_allowed || return 0
    local bench old logfile pid

    bench="$(_m_source prod)" || return 1
    old="$(_m_old_bin)" || return 1
    _m_old_run "$old" start "$bench" || fail "the old fmx could not start $bench"
    expect_http_until "$bench" 200

    logfile="$E2E_RUN_DIR/logs/M12-services-migrate.log"
    _mr_fmx_bg "$logfile" services migrate --yes --on-failure rollback
    pid="$_MR_PID"

    # The code's own `self.output.info("Upgrading global database engine: ...")` never reaches
    # the console (measured: a full live run completed with that string absent from the log) --
    # "Stopping global-db for the engine upgrade" is the first line a human actually sees, right
    # as the mutation begins.
    if ! _mr_wait_for "$logfile" 'Stopping global-db for the engine upgrade' 240; then
        kill -9 "$pid" 2>/dev/null
        wait "$pid" 2>/dev/null
        fail "fmx never reported starting the engine upgrade; nothing to interrupt"
        log "  $(c_dim "--- $logfile so far ---")"
        log "$(cat "$logfile" 2>/dev/null)"
        return 1
    fi
    kill -INT "$pid" 2>/dev/null

    _mr_fmx_collect "$pid" "$logfile"

    # What the interrupt actually leaves behind is the entire point of this case: logged
    # verbatim so the report names it even when every assertion below passes.
    log "  $(c_dim "--- M12 output after SIGINT ---")"
    log "$FM_OUT"
    log "  $(c_dim "--- end M12 output ---")"

    if grep -q "unexpected keyword argument 'exec_timeout'" "$logfile" 2>/dev/null; then
        # Measured live twice (3 December, alok, post-846320dd): interrupting right as the new
        # engine starts makes the rollback's OWN cleanup call
        # `compose.stop(services=["global-db"], timeout=120, exec_timeout=...)`
        # (migrate_1_0_0.py:3406-3408) -- a kwarg `stop()`'s signature was never extended to
        # accept, unlike `exec()`/`run()` in the same fix. The TypeError surfaces as
        # "Unexpected Error" and the command exits 1, not 130: an interrupt can make fmx
        # misreport its own exit status, exactly the contract this case exists to pin.
        fail "SIGINT crashed the rollback with TypeError: got an unexpected keyword argument 'exec_timeout', and exited $FM_RC instead of 130 (see $logfile)"
        return 1
    fi

    expect_rc 130 "fmx services migrate interrupted mid-engine-upgrade"

    # Measured live (3 December, alok): the interrupted run's OWN rollback restores and
    # VERIFIES the datadir cleanly here (nothing corrupted this time), clears the parked
    # marker itself, and prints "Rollback complete" honestly. The one side effect is the
    # bench's own frappe container ending up stopped -- reported as a warning
    # ("Could not resume RQ workers (continuing): ... service 'frappe' is not running"),
    # never silently. So the host describes itself through the ORDINARY services-behind
    # gate (the same one M1 exercises), not a parked-datadir refusal -- there is nothing
    # parked to refuse on. Both are legitimate "describes itself" outcomes; a bare
    # traceback is the only shape that would actually fail this.
    fmx start "$bench"
    if [[ $FM_RC -ne 0 ]]; then
        expect_not_out "Traceback \(most recent call last\)"
        expect_out "parked mid-rollback|datadir is parked|services & configuration need migration|needs migration"
    fi

    # The retry: both tiers, same order a full upgrade always uses (_m_migrate_tiers), then
    # start. Measured live: `fmx services migrate` alone completes, but the bench tier still
    # refuses `fmx start` with "Bench ... needs migration" until `fmx migrate` also runs --
    # exactly M1's own gate, working as designed, not a side effect of the interrupt.
    fmx services migrate --yes --on-failure rollback
    expect_rc 0 "fmx services migrate on retry after the interrupt"
    fmx migrate "$bench" --yes --on-failure rollback
    expect_rc 0 "fmx migrate $bench on retry after the interrupt"
    fmx start "$bench"
    expect_rc 0 "fmx start after the retried migration"
    expect_http_until "$bench" 200 / 240
}
