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
#
# PYTHONUNBUFFERED=1: Python fully buffers stdout once it is not a tty, so a marker grep over
# a redirected log is blind until the OS flushes it -- and on a fast run that flush can arrive
# bundled with the process's own exit (measured: FAIL at 332s vs PASS at 341s/343s).
#
# `set -m` / `set +m` around the fork: without job control, bash sets SIGINT (and SIGQUIT) to
# SIG_IGN in every `&` child before it execs -- unconditionally, independent of any trap in this
# script -- and that disposition survives the exec into fmx. CPython's own startup only installs
# its KeyboardInterrupt-raising handler for SIGINT when it inherits SIG_DFL; inheriting SIG_IGN
# (exactly this case) makes Python leave it ignored, so a later `kill -INT` was being discarded
# by the kernel before fmx ever saw it -- not a race, a guaranteed miss (measured: a forward run
# completed with no "Operation cancelled by user" and no rollback trace of either shape after
# the signal). Job control changes what the fork sets SIGINT to, so toggling it on just for the
# fork -- off again right after, so it doesn't change job-table/notification behavior for the
# rest of this script -- is enough; no change to fmx itself, which must keep honoring an
# inherited ignore from a real caller (e.g. `nohup fmx ... &`).
_mr_fmx_bg() {
    local logfile="$1"
    shift
    log "  $(c_dim "\$ fmx $* &")"
    # COLUMNS=500, matching lib.sh's own `_fmx_capture`: Rich wraps a long line at the
    # terminal width even when writing to a file, which otherwise splits a path like
    # "Pre-upgrade datadir backup kept at /long/path" across two lines and breaks any
    # single-line grep for it.
    set -m
    COLUMNS=500 PYTHONUNBUFFERED=1 "$FM_BIN" --non-interactive "$@" >"$logfile" 2>&1 &
    _MR_PID=$!
    set +m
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

# _mr_pid_alive <pid> -- true only while <pid> is still doing real work. A backgrounded job
# stays visible to `kill -0` as a zombie from the moment it exits until this shell's `wait`
# reaps it, so `kill -0` alone can't tell "still running" from "already finished, a signal now
# is a no-op" -- ps's own state field can (Z = zombie).
_mr_pid_alive() {
    local state
    state="$(ps -o state= -p "$1" 2>/dev/null)"
    [[ -n "$state" && "$state" != *Z* ]]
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

describe M10 "the rollback ladder's second rung: a corrupted datadir backup fails over to the pre-upgrade dump, and the recovered host is proven to serve again"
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
# A later run (5 December) reached the dump rung cleanly and restored every database: the
# watchdog and the exec_timeout check below still bound the first two failure modes in case
# either regresses, but the normal path -- the one most live runs now take -- is asserted in
# depth below, including that the recovered host actually serves again, not just that the
# engine answers.
case_M10() {
    _m_allowed || return 0
    local bench old injected logfile pid backup_path session_dir root_pass container record_file missing

    _m_source prod || return 1
    bench="$M_SOURCE_BENCH"
    _m_old_bin || return 1
    old="$M_OLD_BIN"
    _m_old_start_bench "$old" "$bench" || { setup_error "the old fmx could not start $bench"; return 1; }
    expect_http_until "$bench" 200

    # At the current version: every real migration (including the engine upgrade) has already
    # run by the time this one's up() raises, so the rollback reaches the engine datadir ladder
    # rather than stopping at an earlier, untouched migration.
    _m_inject_failure || return 1
    injected="$M_INJECTED"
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

        # Same claim M3 and M7 pin for their own rollback: restoring the global engine must
        # leave the BENCH it was protecting actually serving, not merely restored on disk.
        # "Rollback incomplete: BENCH (not answering)" (migration_base.py) is exactly the
        # per-bench failure this would otherwise pass over silently.
        expect_http_until "$bench" 200 / 240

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
        _m_expect_no_drift "$bench"
        _assert_host_healthy "$bench"
    fi
}

describe M11 "--skip-db-backup: the plan says the engine upgrade becomes unrecoverable, no db backup lands in the session directory, and a failed run does not claim a rollback it could not perform"
# Both halves were red when this case was written (3 December, alok) and are now fixed: the plan
# reads the skip flags, and a run that admits "It is NOT rolled back" no longer prints "Rollback
# complete" underneath it. The case stays as the regression guard for that pair.
case_M11() {
    _m_allowed || return 0
    local bench injected marker session_dirs leftover

    _m_source prod || return 1
    bench="$M_SOURCE_BENCH"

    fmx services migrate --dry-run --skip-db-backup --yes
    expect_rc 0 "fmx services migrate --dry-run --skip-db-backup"
    expect_out "skip-db-backup|unrecoverable|no route back|not.*rolled back|cannot.*undo"

    _m_inject_failure || return 1
    injected="$M_INJECTED"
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

    # The claim left unproven above: the compose the rollback refused to touch (the "NOT
    # rolled back" / "It is NOT rolled back" wording) DOES describe a bootable engine, not a
    # stale pre-upgrade compose paired with the already one-way-upgraded datadir -- the
    # "Unsupported redo log format" shape M3's own docstring measured once, which would read
    # identically to every assertion above and still be broken.
    local pw ping_out i
    pw="$(cat "$HOME/frappe/services/secrets/db_root_password.txt" 2>/dev/null)"
    if [[ -z "$pw" ]]; then
        fail "no mariadb root secret to verify the engine the rollback left behind"
    else
        (cd "$HOME/frappe/services" && docker compose up -d global-db) >>"$CURRENT_LOG" 2>&1
        for ((i = 0; i < 60; i++)); do
            ping_out="$(cd "$HOME/frappe/services" && docker compose exec -T global-db mariadb-admin -uroot -p"$pw" ping 2>&1)" && break
            sleep 2
        done
        [[ "$ping_out" == *"alive"* ]] ||
            fail "the global-db engine on the compose the rollback left behind never answered: $ping_out"
    fi
}

describe M12 "SIGINT right as the engine upgrade begins (before the datadir is touched) exits 130 and rolls back cleanly"
# M19's twin: nothing is mutated yet at this signal point (`_engine_rollback_state.new_image_started`
# is still false), so a red M12 means plain interrupt handling itself is broken, while M19 alone
# covers the window where a rollback must actually restore a datadir. Each twin must PROVE it
# landed in its own window rather than assume it from timing: a run that drifts into the other
# twin's window is this case failing to test its own subject, not a product bug, and reports
# the new ERROR verdict instead of a false PASS.
case_M12() {
    _m_allowed || return 0
    local bench old logfile pid

    _m_source prod || return 1
    bench="$M_SOURCE_BENCH"
    _m_old_bin || return 1
    old="$M_OLD_BIN"
    _m_old_start_bench "$old" "$bench" || { setup_error "the old fmx could not start $bench"; return 1; }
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
    # A fast run can finish the WHOLE remaining migration before this shell ever gets to
    # deliver the signal -- measured live on M19 (FAIL at 332s vs PASS at 341s/343s): the
    # backgrounded fmx had already exited by the time SIGINT was sent, so `kill -INT` landed
    # on nothing. Checking aliveness first turns that silent loss into the ERROR verdict
    # instead of a FAIL that blames fmx for a race the harness itself lost.
    if ! _mr_pid_alive "$pid"; then
        wait "$pid" 2>/dev/null
        setup_error "fmx finished the whole migration before the interrupt could be delivered -- the race this case depends on was lost, not anything about fmx (see $logfile)"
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

    # Proof, not assumption, that this landed in M12's OWN window: `_rollback_engine_datadir`
    # prints this exact sentence (migrate_1_0_0.py:4125-4133) only when `new_image_started`
    # was still false at signal time; the post-boot window prints "Rolled back the global
    # database engine" instead (migrate_1_0_0.py:4341,4433 -- M19's own proof string). Landing
    # in the other window is this case failing to test its subject, not a product bug -- the
    # ERROR verdict, not a FAIL, exactly what a stale version of this comment once mislabeled
    # as M12's own cleanly-landed window. A third shape needs its own message, not this one:
    # neither proof string present but FM_RC still 130 (or 0) can also mean the interrupt left
    # no trace at all -- nothing rolled back because nothing in fmx ever caught it, which
    # points at signal delivery itself (see `_mr_fmx_bg`), not at which window it landed in.
    if grep -q 'was stopped for the upgrade but never started on the new image' "$logfile" 2>/dev/null; then
        : # M12's own window; fall through to the recovery below.
    elif grep -q 'Rolled back the global database engine' "$logfile" 2>/dev/null; then
        setup_error "the interrupt landed after the new engine had already started (M19's window), not before it (M12's own) -- see $logfile"
        return 1
    else
        setup_error "the run completed with no interrupt trace -- no rollback of either shape, exit $FM_RC: the signal never reached fmx, not a landing in the wrong window -- see $logfile"
        return 1
    fi

    fmx start "$bench"
    expect_not_out "Traceback \(most recent call last\)"
    expect_out "parked mid-rollback|datadir is parked|services & configuration need migration|needs migration"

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
    _m_expect_no_drift "$bench"
    _assert_host_healthy "$bench"
}

describe M19 "SIGINT after the new engine has booted exits 130 and the rollback actually restores the pre-upgrade datadir"
# M12's twin: `_mr_wait_for` here holds off for `self.output.effect(f"Global database engine
# is now {target_image}")` (migrate_1_0_0.py), printed once the new image actually answers --
# but `_engine_rollback_state.new_image_started` already flipped true a step earlier, the
# moment the compose file was rewritten onto it, so this marker sits strictly INSIDE, not at
# the start of, the window `_rollback_datadir_bind_mount` needs. Each twin must PROVE it landed
# in its own window rather than assume it from timing: drifting into the other twin's window
# is this case failing to test its own subject, and reports the new ERROR verdict, not a FAIL.
# Before `_mr_fmx_bg` forced job control around the fork (see its own comment), this case's
# pass was narrower evidence than it looked: fm installs no process-wide SIGINT handler
# (worker_drain.py's `_signal_scoped` is the only one, and it is SCOPED to one rq-drain call),
# so a `kill -INT` landing anywhere else was silently discarded by the kernel (bash's own
# SIG_IGN on the backgrounded child, inherited into fmx). M19 passed because its signal
# happened to land inside that one scoped window, which sits close to where this case's own
# marker fires -- not because interrupt handling worked in general. Job control fixed the
# delivery itself, so this case's pass is now real evidence about the window it names, not
# about one unrelated handler's scope.
case_M19() {
    _m_allowed || return 0
    local bench old logfile pid

    _m_source prod || return 1
    bench="$M_SOURCE_BENCH"
    _m_old_bin || return 1
    old="$M_OLD_BIN"
    _m_old_start_bench "$old" "$bench" || { setup_error "the old fmx could not start $bench"; return 1; }
    expect_http_until "$bench" 200

    logfile="$E2E_RUN_DIR/logs/M19-services-migrate.log"
    _mr_fmx_bg "$logfile" services migrate --yes --on-failure rollback
    pid="$_MR_PID"

    if ! _mr_wait_for "$logfile" 'Global database engine is now' 240; then
        kill -9 "$pid" 2>/dev/null
        wait "$pid" 2>/dev/null
        fail "fmx never reported the new engine as up; nothing to interrupt past its boot"
        log "  $(c_dim "--- $logfile so far ---")"
        log "$(cat "$logfile" 2>/dev/null)"
        return 1
    fi
    # Same lost-race check as M12's: a fast run can finish before this shell delivers the
    # signal, and by now the remaining work is everything the forward run still has to do
    # after the engine answers -- proxy, benches, retagging, the datadir backup compress.
    if ! _mr_pid_alive "$pid"; then
        wait "$pid" 2>/dev/null
        setup_error "fmx finished the whole migration before the interrupt could be delivered -- the race this case depends on was lost, not anything about fmx (see $logfile)"
        return 1
    fi
    kill -INT "$pid" 2>/dev/null

    _mr_fmx_collect "$pid" "$logfile"

    log "  $(c_dim "--- M19 output after SIGINT ---")"
    log "$FM_OUT"
    log "  $(c_dim "--- end M19 output ---")"

    if grep -q "unexpected keyword argument 'exec_timeout'" "$logfile" 2>/dev/null; then
        fail "SIGINT crashed the rollback with TypeError: got an unexpected keyword argument 'exec_timeout', and exited $FM_RC instead of 130 (see $logfile)"
        return 1
    fi

    expect_rc 130 "fmx services migrate interrupted after the new engine booted"
    expect_not_out "Traceback \(most recent call last\)"

    # Proof, not assumption, this landed in M19's OWN window: `_rollback_datadir_bind_mount`
    # prints this exact phrase on both its outcomes (migrate_1_0_0.py:4341 verified restore,
    # :4433 dump-rung fallback) -- M12's pre-boot branch never does, so finding it here is
    # what tells the two twins apart, not exit 130 alone, which both share.
    expect_out "Rolled back the global database engine"

    # Unconditional, like M12's own post-interrupt check: this window has something real to
    # undo, so the host MUST come back on exactly the pre-upgrade services version -- not one
    # of two legitimate shapes, the only one a correct restore can leave behind.
    fmx start "$bench"
    expect_rc 1 "fmx start on a host whose rollback restored the pre-upgrade engine after the interrupt"
    expect_out "services & configuration need migration"
    expect_out "fmx services migrate"

    _m_migrate_tiers
    fmx start "$bench"
    expect_rc 0 "fmx start after the retried migration"
    expect_http_until "$bench" 200 / 240
    _m_expect_no_drift "$bench"
    _assert_host_healthy "$bench"
}
