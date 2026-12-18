#!/usr/bin/env bash
# Group Y -- lifecycle combinations E2eComboGaps never ran: external-DB schema fate past create,
# config writes on an image bench, a kill mid second-site create, ssl on image/prod, refuse-vs-
# autostart on a stopped bench, external-postgres past create, mount-prod's own lifecycle, and a
# delete-then-recreate after an interrupted create. Reuses b_create.sh's external-DB helpers/env
# convention, u_update_restart.sh's proc helpers, and g_ssl.sh's SSL dirs/probe -- every case file
# is sourced into one process, so these names are already shared.

# _y_mariadb_schema_exists <name> -- true when NAME is a real schema on the external mariadb
# server named by FM_E2E_EXT_MARIADB_*, queried directly rather than trusted from fmx's own
# records. Callers gate on `_b_ext_mariadb` and a present `mysql` client first.
_y_mariadb_schema_exists() {
    local name="$1"
    mysql -h "$FM_E2E_EXT_MARIADB_HOST" -P "$B_MARIADB_PORT" \
        -u "$FM_E2E_EXT_MARIADB_ADMIN_USER" -p"$FM_E2E_EXT_MARIADB_ADMIN_PASSWORD" \
        -N -e "SHOW DATABASES LIKE '$name'" 2>/dev/null | grep -qF "$name"
}

# _y_bench_resources <prefix> -- every container, volume and network docker still holds under
# PREFIX (fm__<bench>), one per line, blank when none. The same prefix `_sweep_leftover_volumes`
# (site.py) and the compose templates (fm__SITE_NAME_PREFIX__*) use for this bench's own names.
_y_bench_resources() {
    local prefix="$1"
    {
        docker ps -a --filter "name=${prefix}__" --format '{{.Names}}'
        docker volume ls --filter "name=${prefix}__" --format '{{.Name}}'
        docker network ls --filter "name=${prefix}__" --format '{{.Name}}'
    } 2>/dev/null
}

describe Y1 "schema fate on an external-mariadb bench: a real (non-dry-run) delete never drops it, --delete-fm-managed-db or not"
case_Y1() {
    if ! _b_ext_mariadb; then
        skip_case "FM_E2E_EXT_MARIADB_HOST/_ADMIN_USER/_ADMIN_PASSWORD not set"
        return 0
    fi
    if ! command -v mysql >/dev/null 2>&1; then
        skip_case "no mysql client; cannot verify schema fate on $FM_E2E_EXT_MARIADB_HOST"
        return 0
    fi

    # a real (non-dry-run) delete of a WORKING external-mariadb bench never drops its schema,
    # --delete-fm-managed-db or not: that flag names fm's OWN server only (delete.py).
    #
    # Dropped from this case: --drop-provisioned-db/--keep-provisioned-db on create's OWN
    # rollback offer (_offer_to_drop_provisioned_schema). The only cheap, deterministic refusal
    # available to a CLI caller (an incompatible --python/--node) fires in phase 2
    # (provisioner.py's clone-then-check), BEFORE phase 4 ever provisions the schema -- confirmed
    # live: both the --drop-provisioned-db and --keep-provisioned-db runs failed with NO schema
    # ever created, so the flag had nothing to act on. A fault that fires AFTER phase 4 exists
    # (any real exception between `_phase4_create_site` and the end of `_run_creation`'s try
    # block), but every cheap way found to force one races the live schema/login this very test
    # needs to read afterward, which would make the result indistinguishable from the race
    # itself. Needs either a slower, chaos-style external-server fault or direct access to
    # `_offer_to_drop_provisioned_schema`, neither available here.
    fmx create e2ey1work \
        --db-host "$FM_E2E_EXT_MARIADB_HOST" --db-port "$B_MARIADB_PORT" --db-name e2ey1work \
        --db-admin-user "$FM_E2E_EXT_MARIADB_ADMIN_USER" --db-admin-password "$FM_E2E_EXT_MARIADB_ADMIN_PASSWORD"
    expect_rc 0 "create e2ey1work"
    cleanup_bench e2ey1work
    expect_http e2ey1work.localhost 200
    _y_mariadb_schema_exists e2ey1work || fail "schema e2ey1work missing right after create provisioned it"

    fmx delete e2ey1work --delete-fm-managed-db --yes
    expect_rc 0 "real delete of e2ey1work"
    expect_absent "$HOME/frappe/benches/e2ey1work"
    _y_mariadb_schema_exists e2ey1work ||
        fail "a real delete dropped schema e2ey1work on a server fmx does not own"
    _b_drop_mariadb_schema "$FM_E2E_EXT_MARIADB_HOST" "$B_MARIADB_PORT" \
        "$FM_E2E_EXT_MARIADB_ADMIN_USER" "$FM_E2E_EXT_MARIADB_ADMIN_PASSWORD" e2ey1work
}

describe Y2 "update --reconfigure-workers and --reconfigure-common-site-config really take effect on an image-runtime bench, not only on mount (B48: every config write on image used to fail)"
case_Y2() {
    local bench common_config
    snapshot_bench image-dev || return
    bench="$SNAPSHOT_BENCH"
    common_config="$(_b_workspace "$bench")/sites/common_site_config.json"
    expect_file "$common_config"

    docker inspect "fm__${bench}__y2queue-worker" >/dev/null 2>&1 &&
        fail "y2queue-worker container exists before --reconfigure-workers ever ran"

    COMMON_CONFIG_PATH="$common_config" python3 - <<'PYEOF'
import json, os
path = os.environ["COMMON_CONFIG_PATH"]
with open(path) as fh:
    data = json.load(fh)
data["workers"] = {"y2queue": {"timeout": 60, "background_workers": 2}}
with open(path, "w") as fh:
    json.dump(data, fh)
PYEOF
    fmx update "$bench" --reconfigure-workers --yes
    expect_rc 0 "update --reconfigure-workers on an image bench"
    expect_container_running "fm__${bench}__y2queue-worker"
    grep -q 'y2queue-worker' "$(_b_bench_root "$bench")/docker-compose.workers.yml" ||
        fail "docker-compose.workers.yml does not define y2queue-worker on an image bench"

    # The image runtime's entrypoint chowns the whole baked workspace before supervisord ever
    # starts (O(image contents)), and bench_supervisor.py's OWN readiness check budgets up to
    # 600s for exactly this on image runtime ("refused connection, not 'not running'") -- a
    # single immediate supervisorctl call races that same window.
    local sv_deadline=$((SECONDS + 600)) sv_ready=""
    while ((SECONDS < sv_deadline)); do
        fmx shell "$bench" --service y2queue-worker -c 'supervisorctl -c /opt/user/supervisord.conf status'
        # Answering is not enough: a just-started program reads STARTING until its startsecs pass.
        [[ $FM_RC -eq 0 ]] && ! grep -q 'STARTING' <<<"$FM_OUT" && { sv_ready=1; break; }
        sleep 5
    done
    [[ -n "$sv_ready" ]] || fail "supervisorctl status inside the new worker container never answered within 600s"
    local running
    running="$(grep -c 'RUNNING' <<<"$FM_OUT")"
    [[ "$running" -eq 2 ]] ||
        fail "background_workers=2 should run 2 supervisor processes on an image bench, counted $running"

    local correct_redis
    correct_redis="$(json_get redis_cache <"$common_config")"
    [[ -n "$correct_redis" && "$correct_redis" != '<missing>' ]] ||
        fail "could not read $bench's own redis_cache before drifting it"
    COMMON_CONFIG_PATH="$common_config" python3 - <<'PYEOF'
import json, os
path = os.environ["COMMON_CONFIG_PATH"]
with open(path) as fh:
    data = json.load(fh)
data["redis_cache"] = "redis://127.0.0.1:1/9"
with open(path, "w") as fh:
    json.dump(data, fh)
PYEOF
    fmx update "$bench" --reconfigure-common-site-config --yes
    expect_rc 0 "update --reconfigure-common-site-config on an image bench"
    local redis_after
    redis_after="$(json_get redis_cache <"$common_config")"
    [[ "$redis_after" == "$correct_redis" ]] ||
        fail "redis_cache not restored on disk on an image bench: got $redis_after"
    fmx shell "$bench" --bench-console -c 'print(frappe.conf.redis_cache)'
    expect_rc 0 "read the live config back through a real frappe.conf on an image bench"
    grep -qF "$correct_redis" <<<"$FM_OUT" ||
        fail "the running frappe process on the image bench still answers with the drifted redis_cache"
}

describe Y3 "fmx killed mid second-site create leaves the first site serving; a plain retry refuses instead of colliding, and delete BENCH/SITE is the way out, leaving a clean site behind"
case_Y3() {
    local bench site2
    snapshot_bench mount-dev || return
    bench="$SNAPSHOT_BENCH"
    expect_http_until "${bench}.localhost" 200
    site2="second.${bench}.e2e"

    local out err slotmark
    out="$(mktemp)"
    err="$(mktemp)"
    slotmark="$(mktemp -u)"
    log "  $(c_dim "\$ fmx create $bench/$site2  (backgrounded, killed mid 'bench new-site')")"
    ( acquire_build_slot; : >"$slotmark"; COLUMNS=500 exec setsid "$FM_BIN" --non-interactive create "$bench/$site2" ) \
        >"$out" 2>"$err" &
    local pid=$!
    bg_slot_wait_ready "$slotmark"
    rm -f "$slotmark"

    local deadline=$((SECONDS + 90)) seen=""
    while ((SECONDS < deadline)); do
        [[ "$(_u_proc_count "$bench" frappe "new-site")" -gt 0 ]] && { seen=1; break; }
        sleep 1
    done
    if [[ -z "$seen" ]]; then
        fail "bench new-site never started inside fm__${bench}__frappe within 90s"
        kill -9 "$pid" 2>/dev/null
        wait "$pid" 2>/dev/null
        rm -f "$out" "$err"
        return
    fi

    kill -9 "$pid"
    wait "$pid" 2>/dev/null
    cat "$out" "$err" >>"$CURRENT_LOG"
    rm -f "$out" "$err"

    # new-site's own exec process is orphaned inside the still-running frappe container (same
    # shape as S7's migrate one-shot); give it a bounded window to exit before anything below
    # races it.
    local waited=0
    while ((waited < 60)) && [[ "$(_u_proc_count "$bench" frappe "new-site")" -gt 0 ]]; do
        sleep 2
        waited=$((waited + 2))
    done

    # Real effect 1: the bench's FIRST site kept serving the whole time.
    expect_http "${bench}.localhost" 200

    # Real effect 2: a plain retry of the identical create does not silently collide -- it fails
    # (Frappe's own new-site refuses a site directory that already half exists), leaving the
    # first site untouched.
    fmx create "$bench/$site2"
    [[ $FM_RC -ne 0 ]] || fail "retrying the identical create over a half-made site should have failed, exited 0"
    expect_http "${bench}.localhost" 200

    # Real effect 3: delete BENCH/SITE is the documented way out (create.py's own warning), and it
    # actually removes the half-made site's files.
    fmx delete "$bench/$site2" --delete-fm-managed-db --yes
    expect_rc 0 "delete $bench/$site2 to clear the half-made site"
    expect_absent "$(_b_workspace "$bench")/sites/$site2"
    expect_http "${bench}.localhost" 200

    # Real effect 4: creating the same site again now succeeds cleanly.
    fmx create "$bench/$site2"
    expect_rc 0 "recreate $bench/$site2 after deleting the half-made one"
    expect_http "$site2" 200

    fmx delete "$bench/$site2" --delete-fm-managed-db --yes
    expect_rc 0 "clean up $site2"
}

describe Y4 "ssl add --dev issues and renews a certificate nginx actually serves, on an image-runtime bench and on a prod bench, not only on mount-dev"
case_Y4() {
    local kind bench ca
    ca="$G_CA_DIR/rootCA.pem"
    for kind in image-dev mount-prod; do
        snapshot_bench "$kind" || continue
        bench="$SNAPSHOT_BENCH"
        expect_http_until "${bench}.localhost" 200

        fmx_t 30 ssl add "$bench/$bench.localhost" --dev
        expect_rc 0 "ssl add --dev on a $kind bench"
        expect_file "$G_SSL_DIR/dev/$bench.localhost/fullchain.pem"
        expect_file "$G_SSL_DIR/dev/$bench.localhost/key.pem"

        fmx ssl list "$bench" --json
        expect_rc 0 "ssl list on a $kind bench"
        expect_jv 'result.0.domain' "$bench.localhost"
        expect_jv 'result.0.status' 'issued'

        expect_file "$ca"
        _https_probe "$bench.localhost" "200" "$kind" --cacert "$ca"

        fmx_t 30 ssl renew "$bench/$bench.localhost" --force
        expect_rc 0 "ssl renew --force on a $kind bench"
        _https_probe "$bench.localhost" "200" "$kind after renew" --cacert "$ca"

        fmx ssl remove "$bench/$bench.localhost" --yes
        expect_rc 0 "ssl remove on a $kind bench"
        expect_absent "$G_SSL_DIR/dev/$bench.localhost"
        expect_http_until "$bench.localhost" 200
    done
}

describe Y5 "update, apps add and restart on a stopped bench all refuse cleanly instead of crashing or silently no-opping; fmx start brings it back so a real --reconfigure change can then land (B25)"
case_Y5() {
    local bench
    snapshot_bench mount-dev || return
    bench="$SNAPSHOT_BENCH"
    expect_http_until "${bench}.localhost" 200

    fmx stop "$bench"
    expect_rc 0 "stop $bench"
    _b_not_running "fm__${bench}__frappe"

    local apps_txt apps_before apps_after
    apps_txt="$(_b_workspace "$bench")/sites/apps.txt"
    apps_before="$(cat "$apps_txt" 2>/dev/null)"

    fmx apps add "$bench" wiki
    { [[ $FM_RC -ne 0 ]] && [[ $FM_RC -lt 128 ]]; } ||
        fail "apps add on a stopped bench should refuse cleanly (non-zero, not a crash/signal), got rc=$FM_RC"
    apps_after="$(cat "$apps_txt" 2>/dev/null)"
    [[ "$apps_before" == "$apps_after" ]] || fail "apps add on a stopped bench changed apps.txt anyway"
    _b_not_running "fm__${bench}__frappe"

    fmx restart "$bench"
    [[ $FM_RC -ne 0 ]] || fail "restart on a stopped bench should refuse (fmx start's job), exited 0"
    _b_not_running "fm__${bench}__frappe"

    # update ALSO refuses on a stopped bench: plan_update's own precondition (update_plan.py,
    # "every container action below needs a running bench, so a plan for a stopped one could
    # never be executed") rejects it before anything is touched -- the same shape as apps add
    # and restart above, not a silent bring-up.
    fmx update "$bench" --reconfigure-common-site-config --yes
    [[ $FM_RC -ne 0 ]] || fail "update on a stopped bench should refuse (not bring it back), exited 0"
    _b_not_running "fm__${bench}__frappe"

    # fmx start is the documented way back; once the bench is running again, the SAME
    # --reconfigure-common-site-config does take real effect.
    fmx start "$bench"
    expect_rc 0 "start $bench back up"
    expect_container_running "fm__${bench}__frappe"
    expect_http_until "${bench}.localhost" 200

    fmx update "$bench" --reconfigure-common-site-config --yes
    expect_rc 0 "update --reconfigure-common-site-config after starting the bench back up"
    expect_container_running "fm__${bench}__frappe"
    expect_http_until "${bench}.localhost" 200
}

describe Y6 "update, restart and a real delete all work past create on an external-postgres bench, and the schema stays on the server fmx does not own"
case_Y6() {
    if ! _b_ext_postgres; then
        skip_case "FM_E2E_EXT_POSTGRES_HOST/_ADMIN_USER/_ADMIN_PASSWORD not set"
        return 0
    fi
    local bench
    snapshot_bench mount-ext-postgres || return
    bench="$SNAPSHOT_BENCH"
    expect_http_until "${bench}.localhost" 200

    local sched_before
    # A plain `fmx restart` (no --recreate) bounces the supervised processes inside the frappe
    # container, not the container itself (restart.py's own docstring + U1's identical check):
    # the container's StartedAt is NOT expected to move. The web program's own command line is
    # gunicorn only in prod (U1/U3's own comment: a dev bench's web tier is the baked-in
    # werkzeug dev server instead, so 'frappe.app:application' never appears there) -- this
    # bench is a plain (dev) one, so schedule's PID is the environment-agnostic evidence
    # (supervisor.conf.tmpl runs it identically either way): a changed oldest PID for the
    # matched command across the restart is the real evidence the process actually got replaced.
    sched_before="$(_u_oldest_pid "$bench" schedule 'schedule')"
    fmx restart "$bench"
    expect_rc 0 "restart on an external-postgres bench"
    [[ "$(_u_oldest_pid "$bench" schedule 'schedule')" != "$sched_before" ]] ||
        fail "restart did not replace the schedule process on an external-postgres bench"
    expect_http_until "${bench}.localhost" 200

    local common_config correct_redis
    common_config="$(_b_workspace "$bench")/sites/common_site_config.json"
    expect_file "$common_config"
    correct_redis="$(json_get redis_cache <"$common_config")"
    [[ -n "$correct_redis" && "$correct_redis" != '<missing>' ]] ||
        fail "could not read $bench's own redis_cache before drifting it"
    COMMON_CONFIG_PATH="$common_config" python3 - <<'PYEOF'
import json, os
path = os.environ["COMMON_CONFIG_PATH"]
with open(path) as fh:
    data = json.load(fh)
data["redis_cache"] = "redis://127.0.0.1:1/9"
with open(path, "w") as fh:
    json.dump(data, fh)
PYEOF
    fmx update "$bench" --reconfigure-common-site-config --yes
    expect_rc 0 "update --reconfigure-common-site-config on an external-postgres bench"
    local redis_after
    redis_after="$(json_get redis_cache <"$common_config")"
    [[ "$redis_after" == "$correct_redis" ]] || fail "redis_cache not restored on disk: got $redis_after"
    fmx shell "$bench" --bench-console -c 'print(frappe.conf.redis_cache)'
    expect_rc 0 "read the live config back through a real frappe.conf on postgres"
    grep -qF "$correct_redis" <<<"$FM_OUT" || fail "the running frappe process still answers with the drifted redis_cache"

    # Learn the schema this bench owns BEFORE deleting it (same technique J6 uses), so the
    # post-delete check queries the real name rather than guessing fmx's own naming.
    fmx delete "$bench" --dry-run --delete-fm-managed-db --json
    expect_rc 0 "learn the schema this bench owns before deleting it"
    expect_json
    local schema_name engine_name
    schema_name="$(json_res database.0.schema)"
    engine_name="$(json_res database.0.engine)"
    [[ -n "$schema_name" && "$schema_name" != '<missing>' ]] ||
        fail "could not read the external-postgres bench's own schema name off --dry-run --json"

    fmx delete "$bench" --delete-fm-managed-db --yes
    expect_rc 0 "real delete of the external-postgres bench"
    expect_absent "$HOME/frappe/benches/$bench"

    if _b_ext_postgres && command -v psql >/dev/null 2>&1; then
        local still
        still="$(PGPASSWORD="$FM_E2E_EXT_POSTGRES_ADMIN_PASSWORD" psql -h "$FM_E2E_EXT_POSTGRES_HOST" \
            -p "$B_POSTGRES_PORT" -U "$FM_E2E_EXT_POSTGRES_ADMIN_USER" -d postgres -tAc \
            "SELECT 1 FROM pg_database WHERE datname = '$schema_name'" 2>/dev/null)"
        [[ "$still" == "1" ]] ||
            fail "a real delete removed schema $schema_name ($engine_name) on a server fmx does not own"
        _b_drop_postgres_schema "$FM_E2E_EXT_POSTGRES_HOST" "$B_POSTGRES_PORT" \
            "$FM_E2E_EXT_POSTGRES_ADMIN_USER" "$FM_E2E_EXT_POSTGRES_ADMIN_PASSWORD" "$schema_name"
    else
        _b_skip "no psql client or FM_E2E_EXT_POSTGRES_* unset; could not verify the schema survived the delete"
    fi
}

describe Y7 "restart --recreate, update --reconfigure-common-site-config and maintenance enable/disable all take real effect on a running prod bench, not only on dev (B33: prod's reload path differs)"
case_Y7() {
    local bench
    snapshot_bench mount-prod || return
    bench="$SNAPSHOT_BENCH"
    expect_http_until "${bench}.localhost" 200

    local frappe="fm__${bench}__frappe" before_id after_id
    before_id="$(docker inspect -f '{{.Id}}' "$frappe" 2>/dev/null)"
    fmx restart "$bench" --recreate
    expect_rc 0 "restart --recreate on a prod bench"
    after_id="$(docker inspect -f '{{.Id}}' "$frappe" 2>/dev/null)"
    [[ -n "$after_id" && "$after_id" != "$before_id" ]] ||
        fail "restart --recreate left the prod frappe container's id unchanged"
    expect_http_until "${bench}.localhost" 200

    local common_config correct_redis
    common_config="$(_b_workspace "$bench")/sites/common_site_config.json"
    expect_file "$common_config"
    correct_redis="$(json_get redis_cache <"$common_config")"
    [[ -n "$correct_redis" && "$correct_redis" != '<missing>' ]] ||
        fail "could not read $bench's own redis_cache before drifting it"
    COMMON_CONFIG_PATH="$common_config" python3 - <<'PYEOF'
import json, os
path = os.environ["COMMON_CONFIG_PATH"]
with open(path) as fh:
    data = json.load(fh)
data["redis_cache"] = "redis://127.0.0.1:1/9"
with open(path, "w") as fh:
    json.dump(data, fh)
PYEOF
    fmx update "$bench" --reconfigure-common-site-config --yes
    expect_rc 0 "update --reconfigure-common-site-config on a prod bench"
    local redis_after
    redis_after="$(json_get redis_cache <"$common_config")"
    [[ "$redis_after" == "$correct_redis" ]] || fail "redis_cache not restored on disk on a prod bench"
    fmx shell "$bench" --bench-console -c 'print(frappe.conf.redis_cache)'
    expect_rc 0 "read the live config back through gunicorn's own frappe.conf"
    grep -qF "$correct_redis" <<<"$FM_OUT" ||
        fail "the running (gunicorn) frappe process still answers with the drifted redis_cache"

    fmx maintenance enable "$bench" --yes
    expect_rc 0 "maintenance enable on a prod bench"
    expect_http_until "${bench}.localhost" 503
    fmx maintenance disable "$bench"
    expect_rc 0 "maintenance disable on a prod bench"
    expect_http_until "${bench}.localhost" 200
}

describe Y8 "a create killed once its containers exist leaves real leftovers (container/volume/network); delete removes every one of them, and a fresh create under the same name then succeeds (B108/B166)"
case_Y8() {
    _ef_ensure_baked_image || return 1
    local bench="e2ey8interrupted" prefix
    prefix="fm__${bench}"
    cleanup_bench "$bench"

    local out err slotmark
    out="$(mktemp)"
    err="$(mktemp)"
    slotmark="$(mktemp -u)"
    log "  $(c_dim "\$ fmx create $bench --runtime image  (backgrounded, killed once its containers exist)")"
    ( acquire_build_slot; : >"$slotmark"; COLUMNS=500 exec "$FM_BIN" --non-interactive create "$bench" \
        --runtime image --app-image "$EF_APP_IMAGE" ) >"$out" 2>"$err" &
    local pid=$!
    bg_slot_wait_ready "$slotmark"
    rm -f "$slotmark"

    local deadline=$((SECONDS + 180)) seen=""
    while ((SECONDS < deadline)); do
        docker inspect "${prefix}__frappe" >/dev/null 2>&1 && { seen=1; break; }
        sleep 1
    done
    if [[ -z "$seen" ]]; then
        fail "the frappe container never appeared within 180s"
        kill -9 "$pid" 2>/dev/null
        wait "$pid" 2>/dev/null
        rm -f "$out" "$err"
        return
    fi

    kill -9 "$pid"
    wait "$pid" 2>/dev/null
    cat "$out" "$err" >>"$CURRENT_LOG"
    rm -f "$out" "$err"

    # Real effect 1: the kill really left something behind -- the leak B108/B166 measured.
    local left
    left="$(_y_bench_resources "$prefix")"
    [[ -n "$left" ]] ||
        fail "the kill left no trace at all (container/volume/network) -- nothing here to recover from"

    cleanup_bench "$bench"
    fmx delete "$bench" --delete-fm-managed-db --yes
    expect_rc 0 "delete the interrupted bench"

    left="$(_y_bench_resources "$prefix")"
    [[ -z "$left" ]] || fail "delete left resource(s) behind: $left"
    expect_absent "$HOME/frappe/benches/$bench"

    # Real effect 2: a fresh create under the SAME name now succeeds -- no stale network pool, no
    # leftover volume/container name collision.
    fmx create "$bench" --runtime image --app-image "$EF_APP_IMAGE"
    expect_rc 0 "recreate $bench after the interrupted attempt was deleted"
    cleanup_bench "$bench"
    expect_http "${bench}.localhost" 200
}
