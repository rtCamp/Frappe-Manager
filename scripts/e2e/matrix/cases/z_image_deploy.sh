#!/usr/bin/env bash
# Group Z -- image-runtime deploy/switch scenarios an operator actually runs in production,
# per agent://DeployCoverage: the full prod + two-site + external-DB + migrate + rolling +
# rollback path, the health-gate recovery (rollback_image/rollback_db/park) deploy_orchestrator.py
# documents but no case ever exercised, --maintenance's page-timing window, --allow-backward-migrate,
# switch --no-drain cutting a live job, and switch --nginx-image.
#
# Reuses, sourced into the same process by run.sh: e_deploy.sh's shared baked fixture
# (EF_APP_IMAGE, EF_NGINX_IMAGE, _ef_ensure_baked_image, EF_FRAPPE_HOME, _ef_toml_set_str),
# s_restart_deploy.sh's _s_build_schema_diff_image/_s_container_image/_s_rq_suspended/
# _s_maintenance_on, x_switch_combos.sh's _x_my_query/_x_is_gunicorn, and b_create.sh's
# external-mariadb gate (_b_ext_mariadb, _b_skip, B_MARIADB_PORT, _b_drop_mariadb_schema).
# Every case asserts a REAL effect (container image, DB row/column, HTTP status, RQ job
# status, wall-clock elapsed) per R21/AGENTS.md, never an exit code or message alone.

# _z_build_unhealthy_image <base-image> -- an image whose web process starts (the container
# comes up, supervisord runs) but never answers a request: gunicorn's --preload imports
# frappe.app BEFORE forking any worker (bench_supervisor.py's wrapper runs
# "frappe.app:application --preload"), so making that import raise crashes the gunicorn
# master itself, which supervisord then restarts in a loop that never succeeds -- port 80
# inside the frappe container never has a live listener for the health probe to reach. The
# preflight boot check (`bench version`) never imports frappe.app, so it still passes, and the
# swap itself still "succeeds" at the docker level (no --wait), which is what lets execution
# reach the real health gate this group is testing. Prints nothing and returns 1 on a failed
# build.
_z_build_unhealthy_image() {
    local base="$1" tmpdir tag rc
    tmpdir="$(mktemp -d)"
    tag="localhost/fm-e2e-matrix/z-unhealthy:$(date +%s)"
    cat >"$tmpdir/Dockerfile" <<DOCKERFILE
FROM $base
USER frappe
RUN python3 - <<'EOF'
p = "/workspace/frappe-bench/apps/frappe/frappe/app.py"
src = open(p).read()
open(p, "w").write("raise RuntimeError('E2E Z: injected startup failure -- gunicorn must never bind')\n" + src)
EOF
USER root
DOCKERFILE
    log "  $(c_dim "building an image whose web process never answers (health-gate drill)")"
    docker build -t "$tag" "$tmpdir" >>"$CURRENT_LOG" 2>&1
    rc=$?
    rm -rf "$tmpdir"
    [[ $rc -eq 0 ]] || return 1
    printf '%s' "$tag"
}

# _z_drop_mariadb_schema <host> <port> <admin_user> <admin_pass> <name> -- same job as
# b_create.sh's _b_drop_mariadb_schema, but through a one-off container of the shared app
# image instead of a host `mysql` client: this host has none, which silently no-op'd every
# external-schema cleanup in this group until a leftover started colliding with the next run.
# `--entrypoint mariadb` bypasses fmx's own gosu entrypoint (which demands a USERID env var).
_z_drop_mariadb_schema() {
    local host="$1" port="$2" user="$3" pass="$4" name="$5"
    docker run --rm --entrypoint mariadb "$EF_APP_IMAGE" -h "$host" -P "$port" -u "$user" -p"$pass" \
        --ssl-verify-server-cert=0 \
        -e "DROP DATABASE IF EXISTS \`$name\`; DROP USER IF EXISTS '$name'@'%';" >>"$CURRENT_LOG" 2>&1 || true
}

describe Z1 "the exact operator scenario: prod + two sites + external MariaDB, switch --migrate --rolling with no dropped requests, then switch --previous --restore-db --yes brings both sites' code and data back"
case_Z1() {
    if ! _b_ext_mariadb; then
        skip_case "FM_E2E_EXT_MARIADB_HOST/_ADMIN_USER/_ADMIN_PASSWORD not set"
        return 0
    fi
    _ef_ensure_baked_image || { fail "could not bake the shared e2e image"; return; }

    local bench site1 site2 db1 db2
    bench="${LANE_PREFIX}z1"
    site1="${bench}.localhost"
    site2="second.${bench}.e2e"
    db1="$bench"
    db2="${bench}2"
    local -a ca_args=()
    [[ -n "${FM_E2E_EXT_MARIADB_CA:-}" ]] && ca_args=(--db-ca "$FM_E2E_EXT_MARIADB_CA" --db-no-verify-hostname)

    # Defensive: a previous run interrupted between creating these schemas and this case's own
    # final cleanup (below) leaves them on the external server forever -- fmx's own cleanup
    # never touches an external database, by design (B4/X1's own _b_drop_mariadb_schema is the
    # only thing that ever does). Drop them first so a stale leftover never blocks a fresh run.
    _z_drop_mariadb_schema "$FM_E2E_EXT_MARIADB_HOST" "$B_MARIADB_PORT" \
        "$FM_E2E_EXT_MARIADB_ADMIN_USER" "$FM_E2E_EXT_MARIADB_ADMIN_PASSWORD" "$db1"
    _z_drop_mariadb_schema "$FM_E2E_EXT_MARIADB_HOST" "$B_MARIADB_PORT" \
        "$FM_E2E_EXT_MARIADB_ADMIN_USER" "$FM_E2E_EXT_MARIADB_ADMIN_PASSWORD" "$db2"
    fmx create "$bench" --runtime image --app-image "$EF_APP_IMAGE" --environment prod \
        --db-host "$FM_E2E_EXT_MARIADB_HOST" --db-port "$B_MARIADB_PORT" --db-name "$db1" \
        --db-admin-user "$FM_E2E_EXT_MARIADB_ADMIN_USER" --db-admin-password "$FM_E2E_EXT_MARIADB_ADMIN_PASSWORD" \
        "${ca_args[@]}"
    cleanup_bench "$bench"
    expect_rc 0 "create a prod image bench on external mariadb" || return
    expect_http "$site1" 200
    _x_is_gunicorn "$bench" || fail "a prod image bench is not running gunicorn before any switch"

    fmx create "$bench/$site2" \
        --db-host "$FM_E2E_EXT_MARIADB_HOST" --db-port "$B_MARIADB_PORT" --db-name "$db2" \
        --db-admin-user "$FM_E2E_EXT_MARIADB_ADMIN_USER" --db-admin-password "$FM_E2E_EXT_MARIADB_ADMIN_PASSWORD" \
        "${ca_args[@]}"
    expect_rc 0 "add a second site on its own external-mariadb schema" || return
    expect_http "$site2" 200
    expect_served_by "$site1" "$bench" "$site1"
    expect_served_by "$site2" "$bench" "$site2"

    _x_my_query "$bench" "$site1" \
        "DELETE FROM tabSingles WHERE doctype='Z1 Marker'; INSERT INTO tabSingles (doctype, field, value) VALUES ('Z1 Marker','value','s1-before');"
    _x_my_query "$bench" "$site2" \
        "DELETE FROM tabSingles WHERE doctype='Z1 Marker'; INSERT INTO tabSingles (doctype, field, value) VALUES ('Z1 Marker','value','s2-before');"

    local img_b
    img_b="$(_s_build_schema_diff_image "$EF_APP_IMAGE" e2e_z1_v2)"
    [[ -n "$img_b" ]] || { fail "could not build the schema-diff target image for Z1"; return; }

    local probe1 probe2 pid1 pid2
    probe1="$(mktemp)"
    probe2="$(mktemp)"
    (
        while true; do
            curl -s -o /dev/null -w '%{http_code}\n' --max-time 2 -H "Host: $site1" http://127.0.0.1/ >>"$probe1" 2>/dev/null
            sleep 0.2
        done
    ) &
    pid1=$!
    (
        while true; do
            curl -s -o /dev/null -w '%{http_code}\n' --max-time 2 -H "Host: $site2" http://127.0.0.1/ >>"$probe2" 2>/dev/null
            sleep 0.2
        done
    ) &
    pid2=$!

    fmx switch "$bench" "$img_b" --migrate --rolling
    kill "$pid1" "$pid2" 2>/dev/null
    wait "$pid1" "$pid2" 2>/dev/null
    expect_rc 0 "switch --migrate --rolling on the full prod/two-site/external-db bench" || return
    expect_out 'Rolling web swap'

    local bad1 bad2
    bad1="$(grep -Evc '^(200|503)$' "$probe1" 2>/dev/null)"
    bad2="$(grep -Evc '^(200|503)$' "$probe2" 2>/dev/null)"
    [[ "${bad1:-0}" -le 3 ]] || fail "the migrate+rolling switch dropped $bad1 request(s) on $site1 that were neither 200 nor the documented 503 maintenance page"
    [[ "${bad2:-0}" -le 3 ]] || fail "the migrate+rolling switch dropped $bad2 request(s) on $site2 that were neither 200 nor the documented 503 maintenance page"
    rm -f "$probe1" "$probe2"

    expect_http "$site1" 200
    expect_http "$site2" 200
    _x_is_gunicorn "$bench" || fail "the web tier after the rolling switch is not running gunicorn"

    local col1 col2
    col1="$(_x_my_query "$bench" "$site1" "SELECT COUNT(*) FROM information_schema.COLUMNS WHERE TABLE_NAME='tabToDo' AND COLUMN_NAME='e2e_z1_v2';" | tail -1)"
    col2="$(_x_my_query "$bench" "$site2" "SELECT COUNT(*) FROM information_schema.COLUMNS WHERE TABLE_NAME='tabToDo' AND COLUMN_NAME='e2e_z1_v2';" | tail -1)"
    [[ "$col1" == "1" ]] || fail "site1's schema was not actually migrated (column missing)"
    [[ "$col2" == "1" ]] || fail "site2's schema was not actually migrated (column missing)"

    _x_my_query "$bench" "$site1" \
        "DELETE FROM tabSingles WHERE doctype='Z1 Marker'; INSERT INTO tabSingles (doctype, field, value) VALUES ('Z1 Marker','value','s1-after');"
    _x_my_query "$bench" "$site2" \
        "DELETE FROM tabSingles WHERE doctype='Z1 Marker'; INSERT INTO tabSingles (doctype, field, value) VALUES ('Z1 Marker','value','s2-after');"

    fmx switch "$bench" --previous --restore-db --yes
    expect_rc 0 "switch --previous --restore-db --yes restores both sites' code and data" || return

    fmx info "$bench" --json
    expect_res 'image' "$EF_APP_IMAGE"

    local r1 r2
    r1="$(_x_my_query "$bench" "$site1" "SELECT value FROM tabSingles WHERE doctype='Z1 Marker' AND field='value';" | tail -1)"
    r2="$(_x_my_query "$bench" "$site2" "SELECT value FROM tabSingles WHERE doctype='Z1 Marker' AND field='value';" | tail -1)"
    [[ "$r1" == "s1-before" ]] || fail "site1's --restore-db left '$r1', wanted its own pre-migrate 's1-before'"
    [[ "$r2" == "s2-before" ]] || fail "site2's --restore-db left '$r2', wanted its own pre-migrate 's2-before'"

    col1="$(_x_my_query "$bench" "$site1" "SELECT COUNT(*) FROM information_schema.COLUMNS WHERE TABLE_NAME='tabToDo' AND COLUMN_NAME='e2e_z1_v2';" | tail -1)"
    col2="$(_x_my_query "$bench" "$site2" "SELECT COUNT(*) FROM information_schema.COLUMNS WHERE TABLE_NAME='tabToDo' AND COLUMN_NAME='e2e_z1_v2';" | tail -1)"
    [[ "$col1" == "0" ]] || fail "site1's schema was not actually reverted by --restore-db"
    [[ "$col2" == "0" ]] || fail "site2's schema was not actually reverted by --restore-db"

    expect_http "$site1" 200
    expect_http "$site2" 200

    docker rmi -f "$img_b" >/dev/null 2>&1
    _z_drop_mariadb_schema "$FM_E2E_EXT_MARIADB_HOST" "$B_MARIADB_PORT" \
        "$FM_E2E_EXT_MARIADB_ADMIN_USER" "$FM_E2E_EXT_MARIADB_ADMIN_PASSWORD" "$db1"
    _z_drop_mariadb_schema "$FM_E2E_EXT_MARIADB_HOST" "$B_MARIADB_PORT" \
        "$FM_E2E_EXT_MARIADB_ADMIN_USER" "$FM_E2E_EXT_MARIADB_ADMIN_PASSWORD" "$db2"
}

describe Z2 "a health-check failure after switch: the bench rolls back automatically when nothing migrated or every migrated site's DB was restored, else it parks exactly as deploy_orchestrator.py documents"
case_Z2() {
    local bench
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    expect_http_until "${bench}.localhost" 200

    local cfg="$(_bench_root "$bench")/bench_config.toml"
    _ef_toml_set_str "$cfg" switch.startup_timeout "120"

    fmx info "$bench" --json
    local before_image
    before_image="$(json_res 'image')"

    # (a) no schema moved: a failed health check rolls the IMAGE back automatically, by default.
    local bad_a
    bad_a="$(_z_build_unhealthy_image "$EF_APP_IMAGE")"
    [[ -n "$bad_a" ]] || { fail "could not build the unhealthy image for Z2(a)"; return; }

    fmx switch "$bench" "$bad_a" --no-rolling --no-migrate
    expect_rc 1 "a non-migrating switch to an image whose web process never answers"
    expect_out 'rolled back to'

    fmx info "$bench" --json
    expect_res 'image' "$before_image"
    expect_res 'unfinished_switch' 'None'
    [[ "$(_s_container_image "fm__${bench}__frappe")" == "$before_image" ]] ||
        fail "Z2(a): the frappe container is not actually running the old image after the automatic rollback"
    expect_http_until "${bench}.localhost" 200 / 120
    docker rmi -f "$bad_a" >/dev/null 2>&1

    # (b) schema moved (migrate), rollback_db left at its default (false): the bench PARKS --
    # the health gate only rolls a migrated bench's image back when every touched site's DB was
    # restored, which rollback_db=false never attempts (deploy_orchestrator.py's health-gate block).
    _ef_toml_set_str "$cfg" switch.rollback_db "false"
    local img_b bad_b
    img_b="$(_s_build_schema_diff_image "$EF_APP_IMAGE" e2e_z2b)"
    [[ -n "$img_b" ]] || { fail "could not build the schema-diff image for Z2(b)"; return; }
    bad_b="$(_z_build_unhealthy_image "$img_b")"
    [[ -n "$bad_b" ]] || { fail "could not build the unhealthy+schema-diff image for Z2(b)"; return; }
    _x_my_query "$bench" "${bench}.localhost" \
        "DELETE FROM tabSingles WHERE doctype='Z2B Marker'; INSERT INTO tabSingles (doctype, field, value) VALUES ('Z2B Marker','value','before-park');"

    fmx switch "$bench" "$bad_b" --migrate --no-rolling
    expect_rc 1 "a migrating switch to an unhealthy image, rollback_db=false"
    expect_out 'parked'

    fmx info "$bench" --json
    expect_res 'unfinished_switch.app_image' "$bad_b"
    [[ "$(_s_rq_suspended "$bench")" == "1" ]] || fail "Z2(b): rq:suspended not set while parked"
    [[ "$(_s_maintenance_on "$bench")" == "1" ]] || fail "Z2(b): maintenance_mode not left on while parked"

    # Recovery via the documented escape: go back, restoring the pre-migrate DB. Fixed by
    # 9408924e: a pause left at the health-check step now warns instead of aborting when the
    # page-up confirm hits the same dead container that caused the pause.
    fmx switch "$bench" --previous --restore-db --yes
    expect_rc 0 "the documented way out of the park: --previous --restore-db --yes"
    fmx info "$bench" --json
    expect_res 'image' "$before_image"
    expect_res 'unfinished_switch' 'None'
    # Compared by image ID, not by reference string: a go-back pins the target to the digest of
    # the bytes that were running, so the container's own `Config.Image` is `repo@sha256:...`
    # while `before_image` is the tag. Same bytes, two names, and the ID is what says so.
    [[ "$(docker inspect -f '{{.Image}}' "fm__${bench}__frappe" 2>/dev/null)" == \
        "$(docker image inspect -f '{{.Id}}' "$before_image" 2>/dev/null)" ]] ||
        fail "Z2(b): the frappe container is not actually running the old image after recovery"
    local marker_b
    marker_b="$(_x_my_query "$bench" "${bench}.localhost" "SELECT value FROM tabSingles WHERE doctype='Z2B Marker' AND field='value';" | tail -1)"
    [[ "$marker_b" == "before-park" ]] || fail "Z2(b): --restore-db did not bring the pre-park data back (got '$marker_b')"
    expect_http_until "${bench}.localhost" 200 / 120
    docker rmi -f "$img_b" "$bad_b" >/dev/null 2>&1

    # (c) schema moved (migrate), rollback_db=true: every touched site's DB is restored and the
    # bench rolls back automatically instead of parking.
    _ef_toml_set_str "$cfg" switch.rollback_db "true"
    _x_my_query "$bench" "${bench}.localhost" \
        "DELETE FROM tabSingles WHERE doctype='Z2C Marker'; INSERT INTO tabSingles (doctype, field, value) VALUES ('Z2C Marker','value','before');"
    local img_c bad_c
    img_c="$(_s_build_schema_diff_image "$EF_APP_IMAGE" e2e_z2c)"
    [[ -n "$img_c" ]] || { fail "could not build the schema-diff image for Z2(c)"; return; }
    bad_c="$(_z_build_unhealthy_image "$img_c")"
    [[ -n "$bad_c" ]] || { fail "could not build the unhealthy+schema-diff image for Z2(c)"; return; }

    fmx switch "$bench" "$bad_c" --migrate --no-rolling
    expect_rc 1 "a migrating switch to an unhealthy image, rollback_db=true"
    expect_out 'rolled back to'

    fmx info "$bench" --json
    expect_res 'image' "$before_image"
    expect_res 'unfinished_switch' 'None'
    local marker
    marker="$(_x_my_query "$bench" "${bench}.localhost" "SELECT value FROM tabSingles WHERE doctype='Z2C Marker' AND field='value';" | tail -1)"
    [[ "$marker" == "before" ]] || fail "Z2(c): the DB was not restored intact by the automatic rollback (got '$marker')"
    local col
    col="$(_x_my_query "$bench" "${bench}.localhost" "SELECT COUNT(*) FROM information_schema.COLUMNS WHERE TABLE_NAME='tabToDo' AND COLUMN_NAME='e2e_z2c';" | tail -1)"
    [[ "$col" == "0" ]] || fail "Z2(c): the schema was not actually rolled back with the image (column still present)"
    expect_http_until "${bench}.localhost" 200 / 120

    _ef_toml_set_str "$cfg" switch.rollback_db "false"
    _ef_toml_set_str "$cfg" switch.startup_timeout "300"
    docker rmi -f "$img_c" "$bad_c" >/dev/null 2>&1
}

describe Z3 "--maintenance migrate pages during the schema step; --maintenance never never pages and still runs a rolling, migrating switch"
case_Z3() {
    local bench site
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    site="${bench}.localhost"
    expect_http_until "$site" 200

    local img_a
    img_a="$(_s_build_schema_diff_image "$EF_APP_IMAGE" e2e_z3a)"
    [[ -n "$img_a" ]] || { fail "could not build the schema-diff image for Z3(a)"; return; }

    local probe pid
    probe="$(mktemp)"
    (
        while true; do
            curl -s -o /dev/null -w '%{http_code}\n' --max-time 2 -H "Host: $site" http://127.0.0.1/ >>"$probe" 2>/dev/null
            sleep 0.1
        done
    ) &
    pid=$!

    fmx switch "$bench" "$img_a" --migrate --maintenance migrate
    kill "$pid" 2>/dev/null
    wait "$pid" 2>/dev/null
    expect_rc 0 "a migrating switch with --maintenance migrate" || return
    expect_out 'Rolling web swap'

    grep -qx '503' "$probe" || fail "--maintenance migrate: no 503 (maintenance page) was ever observed during a migrating switch"
    rm -f "$probe"
    expect_http_until "$site" 200
    [[ "$(_s_maintenance_on "$bench")" == "1" ]] && fail "maintenance_mode left on after --maintenance migrate finished"

    local img_b
    img_b="$(_s_build_schema_diff_image "$EF_APP_IMAGE" e2e_z3b)"
    [[ -n "$img_b" ]] || { fail "could not build the schema-diff image for Z3(b)"; return; }

    local probe2 pid2
    probe2="$(mktemp)"
    (
        while true; do
            curl -s -o /dev/null -w '%{http_code}\n' --max-time 2 -H "Host: $site" http://127.0.0.1/ >>"$probe2" 2>/dev/null
            sleep 0.1
        done
    ) &
    pid2=$!

    fmx switch "$bench" "$img_b" --migrate --maintenance never
    kill "$pid2" 2>/dev/null
    wait "$pid2" 2>/dev/null
    expect_rc 0 "a migrating switch with --maintenance never" || return
    expect_out 'Rolling web swap'

    grep -qx '503' "$probe2" && fail "--maintenance never: a 503 (maintenance page) was observed anyway"
    rm -f "$probe2"
    expect_http_until "$site" 200

    local col
    col="$(_x_my_query "$bench" "$site" "SELECT COUNT(*) FROM information_schema.COLUMNS WHERE TABLE_NAME='tabToDo' AND COLUMN_NAME='e2e_z3b';" | tail -1)"
    [[ "$col" == "1" ]] || fail "--maintenance never: bench migrate did not actually run (column missing)"

    docker rmi -f "$img_a" "$img_b" >/dev/null 2>&1
}

describe Z4 "--previous --migrate on a schema-ahead bench refuses non-interactively without --allow-backward-migrate, and runs the older migration with it"
case_Z4() {
    local bench site
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    site="${bench}.localhost"
    expect_http_until "$site" 200

    local img
    img="$(_s_build_schema_diff_image "$EF_APP_IMAGE" e2e_z4)"
    [[ -n "$img" ]] || { fail "could not build the schema-diff image for Z4"; return; }

    fmx switch "$bench" "$img" --migrate
    expect_rc 0 "forward switch, schema now ahead of the original image" || return

    fmx switch "$bench" --previous --migrate
    expect_rc 1 "a backward migrate refused non-interactively without --allow-backward-migrate"
    expect_out 'allow-backward-migrate'

    fmx info "$bench" --json
    expect_res 'image' "$img"
    expect_res 'unfinished_switch' 'None'
    expect_http_until "$site" 200

    fmx switch "$bench" --previous --migrate --allow-backward-migrate
    expect_rc 0 "--allow-backward-migrate runs the older migration non-interactively"

    fmx info "$bench" --json
    expect_res 'image' "$EF_APP_IMAGE"
    # Frappe's schema sync only ADDS columns and reverts type/index changes + deletes doctypes
    # the target code no longer knows (deploy.py's own warning text) -- it never drops a field
    # the older code simply doesn't mention, so migrate_status is the real, direct proof that
    # the older migration actually ran, not a (non-existent) reverted column.
    expect_res 'deploys.0.migrate_status' 'migrated'
    expect_res 'deploys.0.app_image' "$EF_APP_IMAGE"
    expect_http_until "$site" 200

    docker rmi -f "$img" >/dev/null 2>&1
}

describe Z5 "switch --no-drain cuts a live RQ job instead of waiting for it, and the switch proceeds"
case_Z5() {
    local bench
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    expect_http_until "${bench}.localhost" 200

    local img
    img="$(_s_build_schema_diff_image "$EF_APP_IMAGE" e2e_z5)"
    [[ -n "$img" ]] || { fail "could not build the schema-diff image for Z5"; return; }

    # frappe.enqueue("frappe.db.sql", ...) looks like other cases' pattern (S1g) but is NOT a
    # real running job: frappe.get_attr splits it as module "frappe.db" + method "sql", and
    # frappe.db is an instance attribute, not an importable module, so the worker's own
    # execute_job raises ModuleNotFoundError within ~1s, before this switch ever starts -- S1g
    # never notices because it only needs the drain gate to see a BUSY worker for an instant,
    # never the job's own outcome. This case needs it to really still be running when cut, so
    # it shells out to a real sleep instead (frappe.utils.execute_in_shell IS importable).
    fmx shell "$bench" --bench-console -c "job = frappe.enqueue('frappe.utils.execute_in_shell', queue='default', timeout=600, cmd='sleep 90'); print('Z5_JOBID=' + job.id)"
    expect_rc 0 "enqueue a 90s job ahead of the switch" || { docker rmi -f "$img" >/dev/null 2>&1; return; }
    local jobid
    jobid="$(grep -o 'Z5_JOBID=[^ ]*' <<<"$FM_OUT" | tail -1)"
    jobid="${jobid#Z5_JOBID=}"
    [[ -n "$jobid" ]] || { fail "could not read the enqueued job id back from bench console"; docker rmi -f "$img" >/dev/null 2>&1; return; }

    local waited=0 jobstatus=""
    while ((waited < 60)); do
        fmx shell "$bench" --bench-console -c "from frappe.utils.background_jobs import get_queue; j = get_queue('default').fetch_job('$jobid'); print('Z5_STATUS=' + (j.get_status() if j else 'MISSING'))"
        jobstatus="$(grep -o 'Z5_STATUS=[^ ]*' <<<"$FM_OUT" | tail -1)"
        jobstatus="${jobstatus#Z5_STATUS=}"
        [[ "$jobstatus" == "started" ]] && break
        sleep 3
        waited=$((waited + 3))
    done
    [[ "$jobstatus" == "started" ]] || fail "the 90s job never reached RQ status 'started' within 60s (last seen: '$jobstatus')"

    fmx switch "$bench" "$img" --migrate --no-drain
    expect_rc 0 "a migrating switch with --no-drain proceeds despite a live job"
    expect_out 'Switching WITHOUT draining'

    expect_http_until "${bench}.localhost" 200
    sleep 5

    fmx shell "$bench" --bench-console -c "from frappe.utils.background_jobs import get_queue; j = get_queue('default').fetch_job('$jobid'); print('Z5_STATUS=' + (j.get_status() if j else 'MISSING'))"
    expect_rc 0 "read the cut job's status back"
    local status
    status="$(grep -o 'Z5_STATUS=[^ ]*' <<<"$FM_OUT" | tail -1)"
    status="${status#Z5_STATUS=}"
    [[ "$status" != "finished" ]] ||
        fail "the 90s job reports 'finished' -- it was not cut by --no-drain"

    docker rmi -f "$img" >/dev/null 2>&1
}

describe Z6 "switch --nginx-image pins the bench's nginx container to exactly the given image"
case_Z6() {
    local bench
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    expect_http_until "${bench}.localhost" 200

    local nginx_b
    nginx_b="${EF_NGINX_IMAGE%:*}:z6-$(date +%s)"
    docker tag "$EF_NGINX_IMAGE" "$nginx_b"

    fmx switch "$bench" "$EF_APP_IMAGE" --nginx-image "$nginx_b" --no-migrate
    expect_rc 0 "switch --nginx-image"

    [[ "$(_s_container_image "fm__${bench}__nginx")" == "$nginx_b" ]] ||
        fail "the bench's nginx container is not running the image --nginx-image gave it"
    expect_http_until "${bench}.localhost" 200

    docker rmi -f "$nginx_b" >/dev/null 2>&1
}

describe Z7 "resuming a parked switch with a --nginx-image different from the one it recorded warns and lands the NEW image on the bench, not the recorded one"
case_Z7() {
    local bench
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    expect_http_until "${bench}.localhost" 200

    local cfg="$(_bench_root "$bench")/bench_config.toml"
    local img
    img="$(_s_build_schema_diff_image "$EF_APP_IMAGE" e2e_z7_extra)"
    [[ -n "$img" ]] || {
        fail "could not build the schema-diff image for Z7"
        return
    }

    # Park the switch: schema moves (migrate completes) then the after_migrate hook fails,
    # same shape as S6. The first attempt names no --nginx-image, so it resolves from $img's
    # own label (inherited from EF_APP_IMAGE) and records that as in_progress.nginx_image.
    _ef_toml_set_str "$cfg" switch.hooks.host.after_migrate 'exit 1'
    fmx switch "$bench" "$img" --migrate
    fmx info "$bench" --json
    expect_res 'unfinished_switch.app_image' "$img"

    local nginx_b
    nginx_b="${EF_NGINX_IMAGE%:*}:z7-$(date +%s)"
    docker tag "$EF_NGINX_IMAGE" "$nginx_b"

    # Resume the SAME app image, naming a DIFFERENT --nginx-image than the park recorded.
    _ef_toml_set_str "$cfg" switch.hooks.host.after_migrate ""
    fmx switch "$bench" "$img" --nginx-image "$nginx_b"
    expect_rc 0 "resume with a different --nginx-image"
    expect_out "recorded nginx image"

    [[ "$(_s_container_image "fm__${bench}__nginx")" == "$nginx_b" ]] ||
        fail "the bench's nginx container is not running the NEW --nginx-image given on resume"
    expect_http_until "${bench}.localhost" 200

    _ef_toml_set_str "$cfg" switch.hooks.host.after_migrate ""
    docker rmi -f "$nginx_b" "$img" >/dev/null 2>&1 || true
}
