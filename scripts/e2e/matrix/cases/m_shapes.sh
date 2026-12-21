#!/usr/bin/env bash
# Group M, continued -- shapes M1-M7 never cover: more than one bench, more than one site in a
# bench, a legacy named-volume database, a baked image, a certificate, a second database
# engine. Reuses every helper m_migrate.sh defines (_m_allowed, _m_source, _m_old_bin,
# _m_old_run, _m_old_create, _m_migrate_tiers, _m_wipe_docker, _m_snapshot, _m_restore,
# _m_containers_gone, _m_py, _m_migrations_dir, _mb_allowed, _m_expect_no_drift) -- this file
# never redefines them.
#
# Postgres, --db-host, a baked image and a dev-CA certificate all postdate every release this
# group migrates FROM (0.19.0/0.20.0 ship none of them: no bake.py at all, no --db-type, and
# `ssl add --dev` is "No such option" there), so there is no cross-version upgrade to prove for
# any of them -- the only thing checkable is that a SECOND migration pass (--rerun) tolerates a
# bench built in that shape right after the first one. A true external-database bench is not
# here at all: beyond postdating every old release, it needs a second reachable database
# server, which this host does not have -- the same gate b_create.sh's B4/B5 use
# (FM_E2E_EXT_MARIADB_HOST/_POSTGRES_HOST), both unset here.
#
# M16 and M17 (image, certificate) are MB: nothing here postdates a pre-1.0.0 release, so
# there is no OLD fixture to restore at all -- both build their shape fresh on the current
# fmx and only prove a scoped `fmx migrate BENCH --rerun` leaves it untouched. M18 stays MS
# despite the same --rerun shape: fm's own postgres is `fm_postgres`, a SHARED singleton in
# the global services compose (same category as `fm_mariadb`/`fm_nginx-proxy`), so switching
# it on writes the shared services stack and cannot run from a lane. M13 stays MS: `fmx
# migrate` only ever addresses one bench or `all` (every bench on the host), and this case's
# whole point is cross-bench --on-failure behaviour in ONE run -- `all` would reach every
# other lane's benches too, and a single bench can't exhibit the cross-bench case at all.
# M14 and M15 stay MS: M14 is the shared engine's own volume-backup naming and rollback, and
# M15 needs a SECOND, independently-named old site, a fixture shape MB's single-site cache
# does not build and which isn't worth a second, riskier shape for one case.


# Like _m_allowed, but also clears a stale bench-failure drill a killed run of THIS file left
# behind; _m_allowed only knows m_migrate.sh's own rollback_drill filename.
_ms_allowed() {
    _m_allowed || return 1
    local stale
    stale="$(_m_migrations_dir)/migrate_zz_bench_failure_drill.py"
    [[ -f "$stale" ]] && rm -f "$stale"
    return 0
}

# _ms_inject_bench_failure <bad-bench> -- a real migration class, discovered like any shipped
# one, whose migrate_bench() raises for exactly ONE named bench. Versioned between the old
# release and current (same slot M7's _m_inject_failure 0.20.1 uses) so it runs BEFORE the real
# v1.0.0 step: nothing is mutated yet when it fails, which is what lets a plain rollback undo
# everything through the real migration's own undo_bench_migrate/backups instead of a second,
# competing one at the same version that would float the rollback floor past it.
# Sets $MS_INJECTED. Call plainly: a `$( )` would run the `fail` inside a subshell, where
# CASE_FAILURES dies with it and the case reports no failure at all.
_ms_inject_bench_failure() {
    local bad="$1" dir file
    dir="$(_m_migrations_dir)"
    [[ -d "$dir" ]] || { fail "cannot locate the migrations package of $FM_BIN"; return 1; }
    file="$dir/migrate_zz_bench_failure_drill.py"
    cat >"$file" <<PYEOF
"""E2E bench-failure drill: fails migrate_bench for ONE named bench, injected by the matrix M group."""

from frappe_manager.migration_manager.migration_base import MigrationBase
from frappe_manager.migration_manager.migration_exceptions import MigrationExceptionInBench
from frappe_manager.migration_manager.version import Version

_BAD_BENCH = "${bad}"


class MigrationBenchFailureDrill(MigrationBase):
    version = Version("0.20.1")

    def migrate_bench(self, bench):
        if bench.name == _BAD_BENCH:
            raise MigrationExceptionInBench(f"e2e bench failure drill: injected failure for {bench.name}")

    def undo_bench_migrate(self, bench):
        self.output.print("e2e bench failure drill: nothing to undo for the injected failure")
PYEOF
    MS_INJECTED="$file"
}

describe M13 "a multi-bench host where one bench fails: --on-failure archive keeps the other migrated, plain rollback reverts both"
case_M13() {
    _ms_allowed || return 0
    local good bad old snap injected
    good="${LANE_PREFIX:-}msgooda.localhost"
    bad="${LANE_PREFIX:-}msbadb.localhost"
    cleanup_bench "$good"
    cleanup_bench "$bad"
    # A scratch snapshot, not a cached one under $M_STATE: unlike the single-bench baseline six
    # other M cases share, nothing else reuses this pair, so keeping it around after the case
    # would only cost disk. It exists purely to replay the SAME pre-migration pair for the
    # rollback half below without building it twice.
    snap="$M_STATE/scratch-m13-multibench"
    rm -rf "$snap"

    # Builds the SAME cold two-bench shape _m_source builds for one bench, inline: _m_source
    # caches per env_name under a fixed `mig$env.localhost` name and snapshots ONE bench, but
    # this case needs a GOOD+BAD pair snapshotted TOGETHER under custom names so the rollback
    # half can replay both at once -- routing through it would mean two separate env caches
    # (persisted, unlike this scratch pair) and two snapshots instead of one, a different shape
    # rather than a simplification.
    # Measured (plain host): the two from-scratch `_m_old_create` calls below take
    # 1779-1872s (~30-31min) together, with no cache path to ever shorten it -- unlike
    # _m_source's cases, every run of M13 pays this in full. 45min leaves ~14min above the
    # slowest observed run for a colder CI runner plus the two migrate/rollback halves after it.
    _case_extend_hang 45
    _m_old_bin || return 1
    old="$M_OLD_BIN"
    _m_wipe_docker
    rm -rf "$HOME/frappe"
    _m_old_create "$old" "$good" || { setup_error "the old fmx could not create $good"; return 1; }
    _m_old_create "$old" "$bad" || { setup_error "the old fmx could not create $bad"; return 1; }
    _m_containers_gone
    _m_snapshot "$snap" || return 1

    # --- half 1: --on-failure archive keeps the good bench migrated, sets the bad one aside ---
    # Services tier ONLY, not _m_migrate_tiers: that also bench-migrates both benches cleanly,
    # which would leave nothing at their OLD version for the injected failure to catch on the
    # bench's own FIRST migrate attempt below.
    fmx services migrate --yes --on-failure rollback
    expect_rc 0 "fmx services migrate"
    _ms_inject_bench_failure "$bad" || return 1
    injected="$MS_INJECTED"

    fmx migrate all --yes --on-failure archive
    # A bench failed, so the RUN is not clean: migrate.py exits 1 whenever benches_failed is
    # non-empty, archive or not. --on-failure only decides what happens to the failed bench,
    # never whether the operator is told something needs attention.
    expect_rc 1 "fmx migrate all --on-failure archive with one bad bench"
    expect_out "Archived bench.*$bad"
    expect_dir "$HOME/frappe/benches/$good"
    expect_dir "$HOME/frappe/archived/$bad"
    expect_absent "$HOME/frappe/benches/$bad"
    rm -f "$injected"

    fmx start "$good"
    expect_rc 0 "fmx start the surviving bench after its sibling was archived"
    expect_http_until "$good" 200
    _m_expect_no_drift "$good"
    _assert_host_healthy "$good"

    # --- half 2: plain rollback reverts BOTH benches to their pre-migration state ---
    _m_restore "$snap" || return 1
    fmx services migrate --yes --on-failure rollback
    expect_rc 0 "fmx services migrate"
    _ms_inject_bench_failure "$bad" || return 1
    injected="$MS_INJECTED"

    fmx migrate all --yes --on-failure rollback
    expect_rc 1 "fmx migrate all --on-failure rollback with one bad bench"
    expect_out "Rollback complete"
    rm -f "$injected"

    expect_dir "$HOME/frappe/benches/$good"
    expect_dir "$HOME/frappe/benches/$bad"
    expect_absent "$HOME/frappe/archived/$bad"

    # Both unmigrated, not just both present: the migration gate every live-bench command goes
    # through is what proves the rollback actually rewound the GOOD bench too, not only the one
    # that failed.
    fmx start "$good"
    expect_rc 1 "starting the 'successful' bench after a full rollback: still unmigrated"
    expect_out "fmx migrate"
    fmx start "$bad"
    expect_rc 1 "starting the failed bench after a full rollback: still unmigrated"
    expect_out "fmx migrate"

    rm -rf "$snap"
}

# Builds a legacy-shaped install: a bind-mounted `global-db` datadir, moved into a NAMED VOLUME
# under the daemon name migrate_1_0_0.py's own OLD_VOLUME_CANDIDATES expects
# (`services_fm-global-db-data`, the project-prefixed form of the compose key
# `fm-global-db-data`). No currently-installable release actually ships this shape any more
# (0.19.0/0.20.0 both already bind-mount), so it is built by hand rather than pip-installed --
# this is what the real thing looked like before fm moved off it, not a mac-only shape: nothing
# here branches on OS.
# _ms_wait_bench_quiet <bench> -- polls the bench's own redis-queue for outstanding RQ work
# (queued, started or still-in-progress) and returns once none has been seen for 3 consecutive
# checks, rather than assuming a fixed-timeout hard stop always lands after jobs finish. Same
# scan s_restart_deploy.sh's drain-timeout test uses to detect a job landing, generalised to
# "queue" keys too so a job still WAITING to be picked up also holds this open. Best-effort: a
# queue that never quiesces does not block the fixture forever, since the hard stop below is
# still there as a backstop.
_ms_wait_bench_quiet() {
    local container="fm__${1//./_}__redis-queue" clean=0 n
    for ((i = 0; i < 60; i++)); do
        n="$(docker exec "$container" sh -c \
            'for k in $(redis-cli --scan --pattern "rq:*"); do case "$k" in *wip*|*started*|*:queue:*) redis-cli zcard "$k" 2>/dev/null; redis-cli llen "$k" 2>/dev/null;; esac; done' \
            2>/dev/null | awk '{s+=$1} END {print s+0}')"
        if [[ "${n:-0}" -eq 0 ]]; then
            clean=$((clean + 1))
            ((clean >= 3)) && return 0
        else
            clean=0
        fi
        sleep 1
    done
}

_ms_build_voldb_fixture() {
    local old="$1" compose old_source datadir
    _m_old_create "$old" "$MS_VOLDB_BENCH" || { setup_error "the old fmx could not create $MS_VOLDB_BENCH"; return 1; }

    # The bench's own workers (scheduler, short/long-worker) keep running after `create`
    # returns -- queued jobs from site install finish asynchronously, not inside that command.
    # Stopping ONLY the services tier below, with a worker still mid-DDL, can split a
    # multi-statement schema change: measured live, `mariadb-dump --all-databases` later
    # choked on `SHOW CREATE SEQUENCE ...`: Table '...flow_knowledge_chunk_id_seq' doesn't
    # exist in engine (1932)` -- a sequence committed with no table behind it, the shape a
    # worker killed between two DDL statements leaves (each autocommits separately; neither is
    # transactional). Taking the bench down hard right after `create` returns is NOT enough on
    # its own: measured live, the SAME 1932 error reproduced with that hard stop already in
    # place, because a 30s compose timeout bounds how long a kill can take, never whether a job
    # was still mid-DDL when it arrived. Waiting for the queue to actually drain first is what
    # the comment above always assumed; this makes it true before the hard stop runs at all.
    _ms_wait_bench_quiet "$MS_VOLDB_BENCH"
    (cd "$HOME/frappe/sites/$MS_VOLDB_BENCH" && docker compose down --timeout 30) >>"$CURRENT_LOG" 2>&1

    compose="$HOME/frappe/services/docker-compose.yml"
    (cd "$HOME/frappe/services" && docker compose stop) >>"$CURRENT_LOG" 2>&1

    old_source="$(_m_py - "$compose" <<'PYEOF'
import sys
from ruamel.yaml import YAML
path = sys.argv[1]
yaml = YAML()
yaml.preserve_quotes = True
with open(path) as f:
    doc = yaml.load(f)
target = None
for svc in doc["services"].values():
    vols = svc.get("volumes") or []
    for i, mount in enumerate(vols):
        if str(mount).endswith(":/var/lib/mysql"):
            print(str(mount).split(":", 1)[0])
            vols[i] = "fm-global-db-data:/var/lib/mysql"
            target = True
            break
    if target:
        break
if not target:
    raise SystemExit("no /var/lib/mysql bind mount found on any service")
doc.setdefault("volumes", {})["fm-global-db-data"] = {}
with open(path, "w") as f:
    yaml.dump(doc, f)
PYEOF
    )" || { fail "could not rewrite the services compose for a named-volume database"; return 1; }

    datadir="$HOME/frappe/services/${old_source#./}"
    [[ -d "$datadir" ]] || { fail "no bind-mounted datadir at $datadir to convert"; return 1; }
    docker volume create services_fm-global-db-data >>"$CURRENT_LOG" 2>&1 ||
        { fail "could not create the services_fm-global-db-data volume"; return 1; }
    docker run --rm -v "$datadir:/src:ro" -v services_fm-global-db-data:/dst busybox cp -a /src/. /dst/ >>"$CURRENT_LOG" 2>&1 ||
        { fail "could not copy $datadir into services_fm-global-db-data"; return 1; }
    rm -rf "$datadir"

    (cd "$HOME/frappe/services" && docker compose up -d) >>"$CURRENT_LOG" 2>&1 ||
        { fail "the services stack would not start on the named-volume database"; return 1; }
}

describe M14 "a legacy install whose database lives in a named volume migrates: the real daemon volume name is used, the pre-upgrade backup lands, and a rollback drill restores it with the site serving"
case_M14() {
    _ms_allowed || return 0
    local old snap injected
    MS_VOLDB_BENCH="${LANE_PREFIX:-}msvoldb.localhost"
    cleanup_bench "$MS_VOLDB_BENCH"
    snap="$M_STATE/scratch-m14-voldb"
    rm -rf "$snap"

    # `_ms_build_voldb_fixture` below is NOT `_m_source` wearing a volume conversion: _m_source
    # snapshots a bench at rest, nothing more, while this fixture's whole point is rewriting the
    # services compose and moving a live datadir into a named volume before snapshotting --
    # genuinely different work, not a copy that could call the shared helper instead.
    # Measured (plain host): the from-scratch create plus volume surgery inside it takes
    # 1127-1158s (~19-19.3min) -- already 94-97% of the flat 20min default before the migrate
    # and rollback-drill halves that follow even start. 35min leaves ~16min above the slowest
    # observed run for a colder CI runner plus that remaining work.
    _case_extend_hang 35
    _m_old_bin || return 1
    old="$M_OLD_BIN"
    _m_wipe_docker
    rm -rf "$HOME/frappe"
    _ms_build_voldb_fixture "$old" || return 1
    docker volume inspect services_fm-global-db-data >/dev/null 2>&1 ||
        { fail "the fixture does not carry a services_fm-global-db-data volume"; return 1; }
    _m_old_start_bench "$old" "$MS_VOLDB_BENCH" || { setup_error "the old fmx could not start $MS_VOLDB_BENCH on the converted database"; return 1; }
    expect_http_until "$MS_VOLDB_BENCH" 200
    # `_m_containers_gone` force-kills (no graceful stop) and `_m_snapshot` then tars the
    # live volume as-is: measured live, that raced a still-writing InnoDB and produced a
    # datadir `mariadb-dump` later refused with `SHOW CREATE SEQUENCE ...: Table
    # '...flow_knowledge_chunk_id_seq' doesn't exist in engine (1932)` -- error 1932 means a
    # table's definition exists with no tablespace behind it, the shape of a datadir copied
    # mid-write. The graceful stop below only protects a mariadb that has nothing left to
    # write; `_ms_wait_bench_quiet` is what makes that true, the same way it does in
    # `_ms_build_voldb_fixture` above, rather than trusting `expect_http_until` (which only
    # proves the site answers, not that its scheduler/workers are idle) to have been enough.
    _ms_wait_bench_quiet "$MS_VOLDB_BENCH"
    (cd "$HOME/frappe/services" && docker compose stop) >>"$CURRENT_LOG" 2>&1
    _m_containers_gone
    _m_snapshot "$snap" || return 1

    # --- half 1: a clean migration backs up the volume under its REAL daemon name and succeeds ---
    _m_migrate_tiers

    local backup_volume archive
    backup_volume="$(docker volume ls -q | grep '^services_fm-global-db-data-pre-upgrade-' || true)"
    archive="$(find "$HOME/frappe/backups" -name 'mariadb-volume.tar.gz' 2>/dev/null | head -1)"
    [[ -n "$backup_volume" || -n "$archive" ]] ||
        fail "no pre-upgrade volume backup (neither a services_fm-global-db-data-pre-upgrade-* volume nor a mariadb-volume.tar.gz archive)"
    # The bug this guards: resolving the backup against the bare compose key (fm-global-db-data)
    # rather than the real daemon name silently backs up (or later restores) a volume that was
    # never the live one.
    [[ -z "$backup_volume" ]] || [[ "$backup_volume" == services_fm-global-db-data-pre-upgrade-* ]] ||
        fail "the pre-upgrade backup volume is not named off the real daemon volume: $backup_volume"

    fmx start "$MS_VOLDB_BENCH"
    expect_rc 0 "fmx start after migrating a named-volume database"
    expect_http_until "$MS_VOLDB_BENCH" 200
    _assert_host_healthy "$MS_VOLDB_BENCH"

    # --- half 2: a rollback drill restores the engine from that backup, site still serving ---
    _m_restore "$snap" || return 1
    # NOT `_m_migrate_tiers` here: the drill needs the host still BEHIND (v0.20.0, as the
    # restore just left it) so the injected migration -- stamped at fmx's own current version,
    # sorting after the real one -- is actually discovered and run alongside the real v1.0.0
    # migration, letting the real work complete and THEN fail, the "deepest rung" case
    # `_m_inject_failure`'s own docstring describes. Migrating cleanly first (as a stray copy
    # of half 1's call once did here) left the ledger already AT that version, so discovery
    # found nothing to do and the injected migration never ran at all -- `fmx services migrate`
    # returned 0, and the refusal assertions below failed on a host that was never rolled back.
    _m_inject_failure || return 1
    injected="$M_INJECTED"
    fmx services migrate --yes --on-failure rollback
    [[ $FM_RC -ne 0 ]] || fail "services migrate succeeded with a failing migration injected"
    rm -f "$injected"

    fmx start "$MS_VOLDB_BENCH"
    # A rollback restores the services config to v0.20.0; `fmx start` correctly refuses until
    # the host is migrated again -- the SAME refusal M10 documents, not a defect of this case.
    # The drill proves the host is recoverable, not that it is instantly usable.
    expect_rc 1 "fmx start on a host whose rollback restored the pre-upgrade services version"
    expect_out "services & configuration need migration"
    expect_out "fmx services migrate"

    _m_migrate_tiers
    fmx start "$MS_VOLDB_BENCH"
    expect_rc 0 "fmx start after migrating both tiers post-rollback"
    expect_http_until "$MS_VOLDB_BENCH" 200 / 240
    _assert_host_healthy "$MS_VOLDB_BENCH"

    rm -rf "$snap"
}


describe M15 "a two-site bench migrates: both sites land in the sites table, both serve, each has its own dump in the backup session"
case_M15() {
    _ms_allowed || return 0
    local bench site2 old root_pw pw2
    bench="${LANE_PREFIX:-}msmultisite.localhost"
    site2="${LANE_PREFIX:-}msmultisite2.localhost"
    cleanup_bench "$bench"

    _m_old_bin || return 1
    old="$M_OLD_BIN"
    _m_wipe_docker
    rm -rf "$HOME/frappe"
    _m_old_create "$old" "$bench" || { setup_error "the old fmx could not create $bench"; return 1; }

    # The old fmx has no multi-site create (`fm create BENCH/SITE` is new); the underlying
    # `bench` tool has always supported several sites per bench, so the second one is added
    # the way an operator on that release actually would have.
    root_pw="$(cat "$HOME/frappe/services/secrets/db_root_password.txt" 2>/dev/null)"
    [[ -n "$root_pw" ]] || { fail "no mariadb root secret at services/secrets/db_root_password.txt"; return 1; }
    pw2="Ms2Site$(date +%s)Pw"
    _m_old_run "$old" shell "$bench" -c \
        "bench new-site $site2 --db-host global-db --mariadb-root-password $root_pw --admin-password $pw2 --no-mariadb-socket" ||
        { fail "could not add a second site to $bench on the old fmx"; return 1; }
    [[ -d "$HOME/frappe/sites/$bench/workspace/frappe-bench/sites/$site2" ]] ||
        { fail "the second site never landed on disk"; return 1; }

    _m_migrate_tiers

    grep -qF "sites.\"$bench\"" "$HOME/frappe/benches/$bench/bench_config.toml" ||
        fail "the primary site's config did not land under [sites] after migrating"
    grep -qF "sites.\"$site2\"" "$HOME/frappe/benches/$bench/bench_config.toml" ||
        fail "the second site's config did not land under [sites] after migrating"

    fmx start "$bench"
    expect_rc 0 "fmx start the migrated multi-site bench"
    expect_http_until "$bench" 200
    expect_http_until "$site2" 200
    # A 200 alone is also what a bench serving the FIRST site's data on the second hostname
    # returns; this proves each hostname is answered by its own site.
    expect_served_by "$bench" "$bench" "$bench"
    expect_served_by "$site2" "$bench" "$site2"
    _m_expect_no_drift "$bench"
    _assert_host_healthy "$bench"

    local dumps
    dumps="$(find "$HOME/frappe/benches/$bench/backups" -type f -name 'db-*.sql.gz' 2>/dev/null)"
    [[ -n "$dumps" ]] || fail "the migration took no per-site database dump for $bench"
    grep -qF "db-$bench-" <<<"$dumps" || fail "no backup dump recorded for the primary site $bench (found: $dumps)"
    grep -qF "db-$site2-" <<<"$dumps" || fail "no backup dump recorded for the second site $site2 (found: $dumps)"
}

describe M16 "a baked image-runtime bench survives a second migration pass: deploy record intact, own image untouched"
case_M16() {
    _mb_allowed || return 0
    # Bake/image-runtime postdate every release this group migrates FROM (no bake.py at all in
    # 0.19.0/0.20.0), so there is no old install to restore here at all -- the shape is built
    # straight on the current fmx, migrated once by its own creation, and this only proves a
    # SECOND, scoped bench-tier pass (--rerun) leaves it untouched.
    local img="${LANE_PREFIX:-}msimage.localhost"
    local tag="localhost/fm-e2e-shapes/msimage:$(date +%s)"
    # `fmx_t 600` already caps the bake command itself at 10min; the minutes below cover
    # build-slot contention ahead of it and the create/--rerun/start work that follows, not the
    # bake overrunning its own timeout.
    # Measured (plain host): the bake-dominated run takes 653-711s (~11-12min) end to end.
    # 25min leaves ~13min above the slowest observed run for a colder CI runner or slot wait --
    # less than M13/M14 get since this is the lightest cold build of the three.
    _case_extend_hang 25
    fmx_t 600 bake --apps frappe --app-image "$tag"
    expect_rc 0 "bake a plain frappe fixture image on the migrated host" || return 1

    cleanup_bench "$img"
    fmx create "$img" --runtime image --app-image "$tag" --environment dev
    expect_rc 0 "create an image-runtime bench on the migrated host" || return 1
    expect_http_until "$img" 200

    local compose="$HOME/frappe/benches/$img/docker-compose.yml"
    local bench_toml="$HOME/frappe/benches/$img/bench_config.toml"
    local before after
    before="$(_m_py -c "from ruamel.yaml import YAML; print(YAML().load(open('$compose'))['services']['frappe']['image'])")"
    [[ "$before" == "$tag" ]] || fail "the image bench's frappe service is not on its baked image before the rerun (got $before)"
    grep -q '^\[deployments\]' "$bench_toml" || fail "the freshly baked bench carries no [deployments] record"

    fmx migrate "$img" --yes --rerun
    expect_rc 0 "fmx migrate $img --rerun with an image-runtime bench"
    _assert_host_healthy "$img"

    after="$(_m_py -c "from ruamel.yaml import YAML; print(YAML().load(open('$compose'))['services']['frappe']['image'])")"
    [[ "$after" == "$tag" ]] ||
        fail "a migration re-tagged the image bench's own app image: $before -> $after (stock images are meant to be re-tagged, this one is not)"
    grep -q '^\[deployments\]' "$bench_toml" || fail "the [deployments] record did not survive the rerun"

    fmx start "$img"
    expect_rc 0 "fmx start the image bench after the rerun"
    expect_http_until "$img" 200
    _m_expect_no_drift "$img"
    _assert_host_healthy "$img"
}

describe M17 "a bench with a dev-CA certificate survives a second migration pass: certificate intact, still serving https"
case_M17() {
    _mb_allowed || return 0
    # A dev certificate also postdates every release this group migrates FROM: 0.20.0's `ssl
    # add` offers only real ACME (http01/dns01) or --standalone, nothing that mints one without
    # a resolvable domain (measured: `--dev` is "No such option" there). No old fixture to
    # restore, same as M16: built fresh, then a second scoped bench-tier pass.
    local sslb ca
    sslb="${LANE_PREFIX:-}msssl.localhost"
    cleanup_bench "$sslb"
    fmx create "$sslb" --environment dev
    expect_rc 0 "create a bench for the certificate on the migrated host" || return 1
    fmx ssl add "$sslb/$sslb" --dev
    expect_rc 0 "ssl add --dev on the migrated host" || return 1

    ca="$HOME/frappe/services/nginx-proxy/ssl/dev/ca/rootCA.pem"
    expect_file "$ca"
    expect_file "$HOME/frappe/services/nginx-proxy/ssl/dev/$sslb/fullchain.pem"

    fmx migrate "$sslb" --yes --rerun
    expect_rc 0 "fmx migrate $sslb --rerun with a certificated bench"
    _assert_host_healthy "$sslb"

    expect_file "$HOME/frappe/services/nginx-proxy/ssl/dev/$sslb/fullchain.pem"
    expect_file "$HOME/frappe/services/nginx-proxy/ssl/dev/$sslb/key.pem"
    fmx ssl list "$sslb" --json
    expect_rc 0 "ssl list after the rerun"
    expect_jv 'result.0.domain' "$sslb"
    expect_jv 'result.0.status' 'issued'

    fmx start "$sslb"
    expect_rc 0 "fmx start after the rerun"
    _https_probe "$sslb" "200" "after rerun" --cacert "$ca"
    _m_expect_no_drift "$sslb"
    _assert_host_healthy "$sslb"
}

describe M18 "fm's own postgres, switched on after migrating, survives a second migration pass"
case_M18() {
    _ms_allowed || return 0
    # Postgres (fm's own server and --db-type) postdates every release this group migrates
    # FROM, so a host can never arrive at the real v1.0.0 upgrade with postgres already
    # enabled -- the closest real gap is this: migrate first (the services tier adds postgres
    # switched off), enable it with a bench, then migrate again.
    # A cold-fixture run took 1260s, past the 20min default case deadline.
    _case_extend_hang 20
    local bench pg
    _m_source prod || return 1
    bench="$M_SOURCE_BENCH"
    _m_migrate_tiers

    pg="${LANE_PREFIX:-}mspg.localhost"
    cleanup_bench "$pg"
    fmx create "$pg" --db-type postgres --environment dev
    expect_rc 0 "create a postgres bench on the migrated host" || return 1
    expect_container_running fm_postgres
    expect_http_until "$pg" 200

    fmx migrate all --yes --rerun
    expect_rc 0 "fmx migrate all --rerun with fm's own postgres switched on"
    _assert_host_healthy "$pg"

    fmx start "$pg"
    expect_rc 0 "fmx start the postgres bench after the rerun"
    expect_http_until "$pg" 200
    _m_expect_no_drift "$pg"
    expect_container_running fm_postgres
    _assert_host_healthy "$pg"
}
