#!/usr/bin/env bash
# Group M, disk-tier gate -- see cases/m_migrate.sh for the shared M helpers these two cases
# reuse (_m_allowed, _m_source, _m_old_bin, _m_migrate_tiers, _m_inject_failure, _m_ledger).
#
# migrate_1_0_0._choose_disk_tier picks one of three tiers for the pre-upgrade MariaDB datadir
# backup by comparing free space at the backup SESSION directory (under CLI_DIR, i.e. fmx's
# home) against the datadir's own size: room for a full copy, room only for a gzip archive, or
# neither. Every other M case runs on a host with tens of GB free, so all seven only ever take
# the full-copy tier -- the archive and refuse tiers, and an archive-tier rollback, have never
# run. The only honest way to take them is a genuinely small filesystem under the datadir and
# the session directory both, since both live under fmx's home (CLI_DIR, ~/frappe unless
# FRAPPE_MANAGER_HOME is set) -- not a flag, since fmx has no knob that picks a tier directly.
#
# Measured on user@test-host-2 against this repo's own fixture ("prod" environment, one
# bench, one site, built by the 0.20.0 fmx `_m_source` restores from) -- the numbers below are
# what the GATE ITSELF reported in a real refusal (M9's log), not an estimate taken separately:
#   datadir (global-db's /var/lib/mysql bind mount) ........  258.8 MB  (271,331,469 B)
#   gate's own 64 MiB-sample archive estimate ...............   20.2 MB  (~21,200,000 B -- a
#                                                                  full offline gzip of the same
#                                                                  datadir measured smaller,
#                                                                  ~7.4 MB; the sample is not a
#                                                                  uniform slice of the file, so
#                                                                  trust the gate's own number)
#   DISK_SAFETY_FLOOR_BYTES (migrate_1_0_0.py) ..............  512 MB  (536,870,912 B)
#   whole ~/frappe tree once the pristine bench is restored
#     onto a real (non-sparse-preserving) filesystem ......... ~7.2 GB (7,733,141,504 B on
#                                                                  alok; 6,934,826,001 B measured
#                                                                  earlier on the test host --
#                                                                  the gap is `_m_snapshot`'s tar
#                                                                  carrying no --sparse, so a
#                                                                  restore materializes whatever
#                                                                  holes the ORIGINAL datadir
#                                                                  files had; sized per-host, not
#                                                                  assumed)
#
# From those: copy needs free >= 258.8 MB + 512 MB ~= 808 MB (no reflink -- ext4 refuses it,
# measured); archive needs free >= 20.2 MB + 512 MB ~= 544 MB. M8's filesystem is sized so that,
# once the pristine bench tree is the only thing on it, free space lands inside that band:
#   M8  ~1,500,000,000 B free -> archive tier (confirmed: gate chose archive, not copy or
#                                   refuse -- sized for room a bench needs just to START, not
#                                   for the archive band itself; see disk_tier_host.sh's own
#                                   note on "Failed to start admin tools")
# M9 cannot be built the same way: landing a host directly in the refuse band at mount time
# left no room to start a bench at all, failing on the fixture instead of the gate ("the old
# fmx could not start"). So M9's host is built with the SAME generous room as M8, starts and
# proves the bench serving, THEN squeezes free space down into the refuse band itself with a
# ballast file -- sized from the gate's own `_estimate_archive_bytes` + `DISK_SAFETY_FLOOR_BYTES`
# computed against the fixture's actual datadir at run time, not the one-host figures above.
# See case_M9 for that arithmetic.
# The loopback is built and measured EMPTY first (ext4 metadata and the `-m 0` no-reserved-
# blocks mkfs both shift nominal size away from `df`-visible free space by a fixed amount at a
# given size), then corrected once from that measurement, so the free space fmx actually sees
# is within single-digit MB of the target rather than a guess from nominal loopback size.
#
# The mount/unmount is root's job (see the orchestration script that runs these two IDs), not
# this file's: a case here assumes fmx's home already IS the small filesystem, exactly as a
# real operator's host would be, and asserts only on what fmx does with it.

describe M8 "a host with room for an archive but not a full copy takes the compressed tier: migration succeeds, the archive lands in the session directory, and a rollback drill restores from it"
# The dry-run assertion below was red for the whole of this cycle and is now the point of the
# case: the plan builds its `database` block from the engine step's own declaration, which runs
# the SAME `_choose_disk_tier` gate the real write uses, so the tier named here is the tier the
# run takes. If the two ever disagree, this assertion is the one that catches it.
# Both IDs here assert what fmx does when the disk is too small, so they are meaningless on a
# host whose fmx home sits on a normal disk: the gate simply succeeds and every assertion
# reads as a product failure. A plain `run.sh M` does NOT build the loopback -- that is the
# root-run orchestration script's job -- so the guard below skips rather than judges. Measured
# the hard way: a pass on a 241 GB disk reported both cases red for disk behaviour that could
# not occur.
# 5 GB was a round number standing in for "too small to copy", and a runner with 4.1 GB free
# slipped under it while still having ample room for the copy tier: the gate chose copy, no
# archive was written, and the archive assertion fired on an empty path. The guard asks the
# question `_choose_disk_tier` actually asks -- is there room for the datadir PLUS the 512 MB
# safety floor -- so it skips exactly when the tier under test cannot be reached.
_m_small_fs() {
    local free datadir used need
    free="$(df -B1 --output=avail "$HOME/frappe" 2>/dev/null | tail -1 | tr -dc '0-9')"
    datadir="$HOME/frappe/services/mariadb/data"
    used="$(du -sb "$datadir" 2>/dev/null | cut -f1)"
    # No datadir yet (the fixture has not created the old stack): fall back to the round number,
    # which is all that can be said before the thing being sized exists.
    need=$(( ${used:-0} + 512 * 1024 * 1024 ))
    [[ -n "$used" ]] || need=5000000000
    # Under disk_tier_host.sh the host was sized FOR these cases, and the sizing is deliberate
    # in ways this guard cannot see: M8's datadir grows by E2E_DATADIR_FILLER_BYTES before the
    # gate reads the disk, and M9 squeezes its own host with a ballast file once its bench is
    # up. Judging either host as it stands at this moment skips both every time -- measured,
    # "4495806464 B free, 808340513 B needed" on a loopback built precisely so the post-filler
    # host lands in the archive band. The guard is for an ad-hoc `./run.sh M8` on a real
    # workstation, which is what it was written for.
    if [[ -n "${E2E_DISK_TIER_HOST:-}" ]]; then return 0; fi
    if [[ -z "$free" || "$free" -gt "$need" ]]; then
        skip_case "fmx's home has room for the copy tier ($free B free, $need B needed); these cases need a filesystem too small for it -- run them through the root orchestration script that mounts the loopback"
        return 1
    fi
}

# Grows the datadir so the disk gate has a host that can reach the ARCHIVE tier, and proves it
# did. Called after EVERY `_m_source`, because that restore puts the pristine 259 MB datadir
# back: M8's rollback half rebuilds the fixture a second time, and without a second fill that
# half silently ran on a copy-tier host and failed asserting an archive nothing had written.
#
# Not baked into a snapshot: a derived snapshot under a private $M_STATE is discarded the
# moment _m_old_bin finds the old fmx there unusable (a venv is not relocatable, so a symlinked
# one never is) and rebuilds the fixture over it.
#
# Repetitive rather than random: a real InnoDB datadir compressed 39:1 when measured, and
# incompressible filler would push the archive estimate up to the datadir itself, leaving no
# free-space band in which the archive tier is the cheaper answer.
_m8_fill_datadir() {
    local datadir wrote
    [[ -n "${E2E_DATADIR_FILLER_BYTES:-}" && "${E2E_DATADIR_FILLER_BYTES}" -gt 0 ]] || return 0
    datadir="$HOME/frappe/services/mariadb/data"
    [[ -d "$datadir" ]] || { setup_error "no datadir at $datadir to size the disk gate against"; return 1; }
    # `yes` catches SIGPIPE when `head -c` stops reading at the limit, and under pipefail that
    # is the pipeline's status even though head succeeded -- which would end the case silently.
    (set +o pipefail; yes 'fm disk tier filler row 0123456789abcdef' |
        head -c "$E2E_DATADIR_FILLER_BYTES" >"$datadir/fm-e2e-filler.dat")
    sync
    # Verified, not assumed: a short or absent filler leaves the gate measuring the pristine
    # datadir and choosing copy, which this case would then report as fmx picking the wrong tier.
    wrote="$(stat -c %s "$datadir/fm-e2e-filler.dat" 2>/dev/null || echo 0)"
    if [[ "$wrote" -lt "$E2E_DATADIR_FILLER_BYTES" ]]; then
        setup_error "the datadir filler is $wrote B, wanted $E2E_DATADIR_FILLER_BYTES B: the disk gate would read a datadir this case never built"
        return 1
    fi
}


case_M8() {
    _m_allowed || return 0
    _m_small_fs || return 0
    local bench old archive marker

    _m_source prod || return 1
    bench="$M_SOURCE_BENCH"
    _m_old_bin || return 1
    old="$M_OLD_BIN"
    _m_old_start_bench "$old" "$bench" || { setup_error "the old fmx could not start $bench"; return 1; }
    expect_http_until "$bench" 200

    _m8_fill_datadir || return 1

    fmx services migrate --dry-run
    expect_rc 0 "fmx services migrate --dry-run"
    expect_out 'database'
    # fmx's own plan is the only reliable statement of which tier THIS host takes: the guard
    # above cannot measure the datadir before the old stack has built one, so on a host with
    # 4.1 GB free it fell back to a round number and let the case run against a gate that had
    # chosen copy. Asked here, after the plan exists, a copy-tier host SKIPS rather than failing
    # an archive assertion that could never pass on it.
    # Both copy phrasings: `_choose_disk_tier` says "a fast copy, not an extraction" normally
    # and "near-instant (reflink copy)" on a filesystem that can reflink.
    if grep -Eqi 'a fast copy, not an extraction|reflink copy' <<<"$FM_OUT"; then
        skip_case "this host's disk gate chose the copy tier, so the archive tier under test cannot be reached here; run it through the root orchestration script that mounts a smaller loopback"
        return 1
    fi
    if ! grep -Eqi 'archive|extraction|compress' <<<"$FM_OUT"; then
        fail "the plan does not name the archive tier this host will take, nor what a rollback \
from it costs: an operator cannot learn either before committing to the run"
    fi

    _m_migrate_tiers
    archive="$(find "$HOME/frappe/backups" -name 'mariadb-datadir.tar.gz' 2>/dev/null | head -1)"
    expect_file "$archive"
    [[ -n "$archive" ]] && [[ -s "$archive" ]] || fail "the archive at $archive is empty"
    # The copy-tier artifact must NOT exist -- its presence would mean the gate chose the
    # wrong tier on this filesystem and the sizing comment above is wrong.
    if find "$HOME/frappe/backups" -maxdepth 5 -type d -name mariadb-datadir 2>/dev/null | grep -q .; then
        fail "a copy-tier mariadb-datadir directory also exists -- the gate chose copy here, not archive"
    fi

    fmx start "$bench"
    expect_rc 0 "fmx start after an archive-tier services migration"
    expect_http_until "$bench" 200
    _assert_host_healthy "$bench"

    # Rollback drill: a fresh pristine install (the loopback is wiped and re-extracted to the
    # same size by _m_source), the same always-failing migration M3/M7 inject, forcing THIS
    # run's pre-upgrade backup through the archive tier again and its on-failure rollback to
    # restore from an archive rather than the copy every other M case's rollback has ever used.
    #
    # Measured on both the test host and test-host-2: the restored archive starts the old
    # engine, but `_engine_state_snapshot` disagrees with the pre-upgrade record, so the ladder
    # falls to its deepest rung -- loading the whole-engine SQL dump into a fresh datadir
    # (migrate_1_0_0.py's `_rollback_datadir_bind_mount` -> `_restore_dump_into_server`). A
    # quoting bug there (a doubled `-e` sent to mariadb) was fixed upstream of this file and is
    # NOT what fails now -- confirmed by re-running after the fix. What fails now, found by
    # this same drill with the fix applied: `_restore_dump_into_server` passes
    # `exec_timeout=None` (deliberately -- a legitimate dump load can run for hours) and has no
    # disk-space watch, unlike the pre-upgrade backup write's `_run_with_disk_watch`. Reloading
    # the dump on THIS filesystem (sized for the archive tier, not for a second full copy of
    # the data) drives it to 0 bytes free partway through, and MariaDB does not error on that --
    # it wedges, server and client both idle in `poll_schedule_timeout` (confirmed via
    # `docker exec ... ps`), because InnoDB retries a redo/undo-log write under ENOSPC rather
    # than failing it. Nothing bounds that wait. Measured: 36+ minutes of zero log progress and
    # zero bytes free before this case's run was killed by hand; `fmx_t` below is what makes
    # that bound automatic instead of requiring someone watching. "Legitimately long" and
    # "never returning" look identical from inside the rung; a size-aware refusal, or at least a
    # disk floor like the write side already has, is the fix -- not a clock, since this host's
    # rollback legitimately could take minutes on a slower disk.
    _m_source prod || return 1
    bench="$M_SOURCE_BENCH"
    _m_old_start_bench "$old" "$bench" || { setup_error "the old fmx could not start $bench (second build)"; return 1; }
    expect_http_until "$bench" 200

    # _m_source above restored the pristine datadir over the first fill: without this the
    # rollback half runs on a copy-tier host and fails asserting an archive nothing wrote.
    _m8_fill_datadir || return 1

    marker="$(mktemp)"
    local injected
    _m_inject_failure || return 1
    injected="$M_INJECTED"
    fmx_t 300 services migrate --yes --on-failure rollback
    [[ $FM_RC -ne 0 ]] || fail "services migrate succeeded with a failing migration injected"
    archive="$(find "$HOME/frappe/backups" -name 'mariadb-datadir.tar.gz' -newer "$marker" 2>/dev/null | head -1)"
    expect_file "$archive"
    rm -f "$marker"
    # Same read as M3/M7: the ledger is still behind, which is what an actually-rewound
    # install looks like from the outside. Bounded too: a `fmx_t 300` timeout above can leave
    # mariadb still wedged on the killed attempt, and this is the next command that would talk
    # to it.
    fmx_t 60 migrate all --yes
    expect_rc 1 "fmx migrate after a rolled-back archive-tier services migration"
    expect_out "services migrate"
    expect_http_until "$bench" 200 / 240

    rm -f "$injected"
}

describe M9 "a host with room for neither tier refuses before touching anything: names the sizes, the free space and --skip-db-backup, exits non-zero, engine and data untouched"
case_M9() {
    _m_allowed || return 0
    _m_small_fs || return 0
    local bench old marker before_compose datadir refuse_floor current_free target_free ballast

    _m_source prod || return 1
    bench="$M_SOURCE_BENCH"
    _m_old_bin || return 1
    old="$M_OLD_BIN"
    _m_old_start_bench "$old" "$bench" || { setup_error "the old fmx could not start $bench"; return 1; }
    expect_http_until "$bench" 200

    # The refuse band is reached by SQUEEZING this already-serving host, not by building one
    # directly inside it: that used to leave no room for the bench to even start ("the old fmx
    # could not start"), failing the case on its fixture instead of the gate under test.
    datadir="$HOME/frappe/services/mariadb/data"
    # The gate's own estimator, called the same way `_choose_disk_tier` calls it, so the floor
    # below is THIS fixture's real number, not a constant borrowed from a different host/run.
    refuse_floor="$(_m_py - "$datadir" <<'PY'
import sys
from pathlib import Path
from frappe_manager.migration_manager.migrations.migrate_1_0_0 import MigrationV100, DISK_SAFETY_FLOOR_BYTES
from frappe_manager.utils.prune import dir_size

datadir = Path(sys.argv[1])
total = dir_size(datadir)
archive = MigrationV100._estimate_archive_bytes(datadir, total)
print(archive + DISK_SAFETY_FLOOR_BYTES)
PY
)"
    [[ "$refuse_floor" =~ ^[0-9]+$ ]] ||
        { fail "could not compute the disk-tier refuse floor from the gate's own estimator (got: $refuse_floor)"; return 1; }

    current_free="$(df -B1 --output=avail "$HOME/frappe" | tail -1 | tr -dc '0-9')"
    # 20% under the gate's own floor: deep enough that the few bytes an ALREADY-RUNNING bench
    # writes during the squeeze (logs, mariadb housekeeping) cannot land it back in the archive
    # tier, but nowhere near empty -- a bench starved of all free space falls over for a
    # different reason than the refusal this case proves.
    target_free=$((refuse_floor * 8 / 10))
    [[ "$current_free" -gt "$target_free" ]] ||
        { fail "only $current_free bytes free before squeezing, at or below the $target_free target -- disk_tier_host.sh's room-for-a-serving-bench sizing is too tight for this fixture"; return 1; }
    log "  $(c_dim "disk-tier squeeze: refuse floor $(numfmt --to=iec "$refuse_floor"), $(numfmt --to=iec "$current_free") free -> targeting $(numfmt --to=iec "$target_free")")"

    ballast="$HOME/frappe/.e2e-m9-ballast.dat"
    # fallocate, NOT truncate -- truncate -s makes a SPARSE file that consumes no real blocks,
    # so df-visible free space does not move and the gate still sees the pre-squeeze host.
    # Measured: a truncate-only ballast left the migrate succeeding (copy tier) every time.
    fallocate -l "$((current_free - target_free))" "$ballast"

    before_compose="$(cat "$HOME/frappe/services/docker-compose.yml" 2>/dev/null)"
    marker="$(mktemp)"
    sleep 1 # guarantee the marker's mtime predates anything the refused run might still write

    # halt, NOT rollback: when the gate refuses this early, no datadir copy was ever taken
    # (`state.datadir_backup` stays None), so rollback's own ladder falls straight to its
    # deepest rung -- parking the still-pristine datadir aside and reloading the whole-engine
    # SQL dump into a fresh one. That rung's own disk floor (~512 MB + a dump-sized sliver) and
    # this gate's refuse floor (~512 MB + the archive estimate) sit a few MB apart on this
    # fixture: not a band any ballast size can land in reliably. Measured: with rollback, the
    # rung's own refusal left the datadir PARKED AWAY and the engine down. halt is designed for
    # exactly this -- "nothing was rolled back, the state is exactly as the failure left it" --
    # so the datadir is never touched at all, and restarting it below is the real recovery.
    fmx services migrate --yes --on-failure halt
    expect_rc 1 "fmx services migrate with room for neither tier"
    expect_out "Not enough disk space"
    expect_out "datadir is"
    expect_out "free"
    expect_out "skip-db-backup"

    [[ "$(cat "$HOME/frappe/services/docker-compose.yml" 2>/dev/null)" == "$before_compose" ]] ||
        fail "the services compose file changed despite the refusal (engine not untouched)"
    if find "$HOME/frappe/services/mariadb/data" -newer "$marker" 2>/dev/null | grep -q .; then
        fail "a file under the global-db datadir was written despite the refusal"
    fi
    rm -f "$marker"

    # Release the space BEFORE the final serving check below: a refusal that only looks safe
    # while the host stays starved is not the thing this case is proving.
    rm -f "$ballast"

    # halt stopped global-db for the attempt and left it stopped -- confirmed genuinely
    # untouched above, so simply starting the stack back up IS the recovery, not a product
    # operation this case is standing in for.
    (cd "$HOME/frappe/services" && docker compose up -d) >>"$CURRENT_LOG" 2>&1 ||
        fail "the services stack would not start back up after the halted refusal"

    # NOT _m_ledger before/after equality: m_migrate.sh's own note on _m_ledger applies even
    # harder here than it looks -- merely DISCOVERING a bench needs migrating rewrites
    # fm_config.toml's key spelling (0.20.0's bare `version` -> `[schema].version`) on nothing
    # more than a read, so a refused `services migrate` always "moves" the ledger's spelling
    # whether or not anything was actually migrated (measured: it does, every time). The
    # semantic proof instead: re-asking for the plan afterward must still show the SAME
    # v0.20.0 starting point, not an intermediate version a partial run would have stamped.
    fmx services migrate --dry-run
    expect_rc 0 "fmx services migrate --dry-run after the refusal"
    expect_out "v0\.20\.0"
    expect_out "v1\.0\.0"

    # Not `fmx start`: the old fmx already has it running, and asking the NEW CLI to start a
    # bench whose services are (correctly, still) behind is a different question with its own
    # documented refusal ("Most bench commands refuse to run against a bench that is behind") --
    # answering it is not what "site still serving" means here. Same invariant M3/M7 read while
    # legitimately behind the new CLI: a plain probe, not a command the CLI itself would refuse.
    expect_http_until "$bench" 200
}
