#!/usr/bin/env bash
# Group X -- switch and restart --rolling crossed with the runtime/environment/database/site
# axes they have never met in e2e (agent://E2eComboGaps rows 1, 2, 3, 4, 7, 11, 13-switch).
# Every case here asserts a REAL effect only (process, container, file-in-mount, live redis
# key, the site answering, run-twice-changes-nothing) -- never an exit code, a message, or a
# JSON shape on its own, which is unit-test territory (AGENTS.md "Unit test the decision, e2e
# test the effect"). `expect_rc 0 ... || return` below is scaffolding (bail out of a case
# whose setup failed), not the assertion the case exists to make.
#
# Reuses e_deploy.sh/s_restart_deploy.sh's shared fixture (EF_APP_IMAGE, _ef_ensure_baked_image),
# b_create.sh's external-db skip gate (_b_ext_mariadb/_b_ext_postgres, _b_drop_postgres_schema,
# B_POSTGRES_PORT) and s_restart_deploy.sh's _s_rq_suspended, all sourced into the same process.

# _x_db_conf <bench> <site> <key> -- a site_config.json scalar, read from INSIDE the bench's own
# frappe container (never the host): the only way to reach db_host/db_port/db_name/db_password
# that works identically for fmx's own mariadb/postgres, an external server, and a TLS one, since
# the container already carries whatever MYSQL_HOME/PGSSLMODE material the site needs.
_x_db_conf() {
    docker exec "fm__${1}__frappe" python3 -c \
        "import json; c=json.load(open('/workspace/frappe-bench/sites/${2}/site_config.json')); print(c.get('${3}',''))" \
        2>/dev/null
}

# _x_my_query / _x_pg_query <bench> <site> <sql> -- runs one statement (or several, `;`-joined)
# against that site's own database, from inside its own frappe container, using the exact
# credentials and host fmx itself connects with. Prints query output, '' on any failure.
_x_my_query() {
    local bench="$1" site="$2" sql="$3" host port name pass
    host="$(_x_db_conf "$bench" "$site" db_host)"
    port="$(_x_db_conf "$bench" "$site" db_port)"
    name="$(_x_db_conf "$bench" "$site" db_name)"
    pass="$(_x_db_conf "$bench" "$site" db_password)"
    docker exec "fm__${bench}__frappe" mariadb -h "$host" -P "${port:-3306}" -u "$name" -p"$pass" -N "$name" -e "$sql" 2>/dev/null
}

_x_pg_query() {
    local bench="$1" site="$2" sql="$3" host port name pass
    host="$(_x_db_conf "$bench" "$site" db_host)"
    port="$(_x_db_conf "$bench" "$site" db_port)"
    name="$(_x_db_conf "$bench" "$site" db_name)"
    pass="$(_x_db_conf "$bench" "$site" db_password)"
    docker exec -e PGPASSWORD="$pass" "fm__${bench}__frappe" psql -h "$host" -p "${port:-5432}" -U "$name" -d "$name" -t -A -c "$sql" 2>/dev/null
}

# _x_is_gunicorn <bench> -- true when the web tier's own process is gunicorn (prod), false when
# it is `bench serve` (dev) or absent. The bench image ships no procps, so it walks /proc, same
# technique as s_restart_deploy.sh's _s_signal_gunicorn, read-only here.
_x_is_gunicorn() {
    docker exec "fm__${1}__frappe" sh -c \
        'for p in /proc/[0-9]*; do grep -qaE "gunicorn" "$p/cmdline" 2>/dev/null && exit 0; done; exit 1'
}

describe X1 "switch's pre-migrate dump lands as a real file on an external-mariadb image bench even where LOCK TABLES is denied, and --restore-db really overwrites current data with it"
case_X1() {
    if ! _b_ext_mariadb; then
        skip_case "FM_E2E_EXT_MARIADB_HOST/_ADMIN_USER/_ADMIN_PASSWORD not set"
        return 0
    fi
    local bench site second=""
    snapshot_bench image-ext-mariadb || return
    bench="$SNAPSHOT_BENCH"
    site="${bench}.localhost"
    expect_http "$site" 200

    # tabSingles is Frappe's own generic key/value table on every site; an unregistered
    # doctype name is a harmless row in it, not a real doctype -- a clean, dependency-free canary.
    _x_my_query "$bench" "$site" \
        "DELETE FROM tabSingles WHERE doctype='X1 Marker'; INSERT INTO tabSingles (doctype, field, value) VALUES ('X1 Marker','value','before-dump');"

    second="${EF_APP_IMAGE%:*}:x1-$(date +%s)"
    docker tag "$EF_APP_IMAGE" "$second"
    fmx switch "$bench" "$second"
    expect_rc 0 "switch on an external-mariadb image bench" || return

    local dumps=("$HOME"/frappe/benches/"$bench"/backups/deploy-*/db-*.sql)
    [[ -f "${dumps[0]:-}" ]] || fail "no pre-migrate dump file landed under backups/ after switch"
    [[ -s "${dumps[0]:-}" ]] || fail "the pre-migrate dump file is empty"
    grep -q 'X1 Marker' "${dumps[0]}" 2>/dev/null || fail "the dump has no row for the marker written before the switch"

    _x_my_query "$bench" "$site" \
        "DELETE FROM tabSingles WHERE doctype='X1 Marker'; INSERT INTO tabSingles (doctype, field, value) VALUES ('X1 Marker','value','after-dump');"

    fmx switch "$bench" --previous --restore-db --yes
    expect_rc 0 "switch --previous --restore-db --yes" || return

    local restored
    restored="$(_x_my_query "$bench" "$site" "SELECT value FROM tabSingles WHERE doctype='X1 Marker' AND field='value';" | tail -1)"
    [[ "$restored" == "before-dump" ]] ||
        fail "--restore-db left the marker at '$restored', wanted the dumped value 'before-dump'"

    expect_http "$site" 200
    [[ -n "$second" ]] && docker rmi -f "$second" >/dev/null 2>&1
}

describe X2 "switch --rolling and restart --rolling minimise the drop on a PROD image bench the same way they do on dev, and the web tier that comes back is really gunicorn"
case_X2() {
    local bench second=""
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    expect_http "${bench}.localhost" 200
    _x_is_gunicorn "$bench" || fail "the web tier on a prod image bench is not running gunicorn before any swap"

    second="${EF_APP_IMAGE%:*}:x2-$(date +%s)"
    docker tag "$EF_APP_IMAGE" "$second"

    local probe pid
    probe="$(mktemp)"
    (
        while true; do
            curl -s -o /dev/null -w '%{http_code}\n' --max-time 2 -H "Host: ${bench}.localhost" http://127.0.0.1/ >>"$probe" 2>/dev/null
            sleep 0.2
        done
    ) &
    pid=$!

    fmx switch "$bench" "$second" --rolling --no-migrate
    expect_rc 0 "rolling switch on a prod image bench" || return

    kill "$pid" 2>/dev/null
    wait "$pid" 2>/dev/null
    local bad
    bad="$(grep -vc '^200$' "$probe" 2>/dev/null)"
    [[ "${bad:-0}" -le 3 ]] || fail "rolling switch on prod dropped $bad non-200 probe(s): $(sort -u "$probe" | tr '\n' ' ')"
    rm -f "$probe"
    expect_http "${bench}.localhost" 200
    _x_is_gunicorn "$bench" || fail "the web tier the rolling switch swapped in is not running gunicorn"

    local pollfile pid2
    pollfile="$(mktemp)"
    "$FM_BIN" --non-interactive restart "$bench" --rolling --no-workers >>"$CURRENT_LOG" 2>&1 &
    pid2=$!
    while kill -0 "$pid2" 2>/dev/null; do
        curl -s -o /dev/null -w '%{http_code}\n' --max-time 2 -H "Host: ${bench}.localhost" http://127.0.0.1/ >>"$pollfile"
        sleep 0.2
    done
    wait "$pid2"
    local rolling_rc=$?
    [[ $rolling_rc -eq 0 ]] || fail "restart --rolling on a prod image bench exited $rolling_rc"
    local bad2
    bad2="$(grep -vc '^200$' "$pollfile" 2>/dev/null)"
    [[ "${bad2:-0}" -le 3 ]] || fail "restart --rolling on prod dropped $bad2 non-200 probe(s): $(sort -u "$pollfile" | tr '\n' ' ')"
    rm -f "$pollfile"
    expect_http "${bench}.localhost" 200
    _x_is_gunicorn "$bench" || fail "the web tier after restart --rolling on a prod image bench is not running gunicorn"

    [[ -n "$second" ]] && docker rmi -f "$second" >/dev/null 2>&1
}

describe X3 "start, restart and stop survive a cycle on fmx's own postgres bench with the data intact; switch (image runtime only -- E4) on a one-off image+postgres bench leaves its postgres data intact too"
case_X3() {
    local bench site
    snapshot_bench mount-postgres || return
    bench="$SNAPSHOT_BENCH"
    site="${bench}.localhost"
    expect_http "$site" 200
    expect_container_running fm_postgres

    _x_pg_query "$bench" "$site" "CREATE TABLE IF NOT EXISTS x3_marker(v text); DELETE FROM x3_marker; INSERT INTO x3_marker VALUES ('kept');"

    fmx stop "$bench"
    expect_rc 0 "stop" || return
    [[ "$(docker inspect -f '{{.State.Running}}' "fm__${bench}__frappe" 2>/dev/null)" == "false" ]] ||
        fail "frappe container still running after stop"

    fmx start "$bench"
    expect_rc 0 "start" || return
    expect_http "$site" 200

    fmx restart "$bench"
    expect_rc 0 "restart" || return
    expect_http "$site" 200
    expect_container_running fm_postgres

    local kept
    kept="$(_x_pg_query "$bench" "$site" "SELECT v FROM x3_marker;" | tr -d '[:space:]')"
    [[ "$kept" == "kept" ]] || fail "postgres data did not survive stop/start/restart, read '$kept'"

    # switch refuses a mount-runtime bench by design (E4); there is no image+postgres fixture
    # kind today, so this builds the one-off bench inline instead of asking for a new shared one.
    _ef_ensure_baked_image || return
    local img_bench="e2ex3img" img_site="e2ex3img.localhost"
    cleanup_bench "$img_bench"
    fmx create "$img_bench" --runtime image --app-image "$EF_APP_IMAGE" --db-type postgres
    expect_rc 0 "create image+postgres bench" || return
    expect_http "$img_site" 200
    expect_container_running fm_postgres

    _x_pg_query "$img_bench" "$img_site" "CREATE TABLE IF NOT EXISTS x3_marker(v text); DELETE FROM x3_marker; INSERT INTO x3_marker VALUES ('kept-image');"

    local second
    second="${EF_APP_IMAGE%:*}:x3-$(date +%s)"
    docker tag "$EF_APP_IMAGE" "$second"
    fmx switch "$img_bench" "$second"
    expect_rc 0 "switch on an image+postgres bench" || return
    expect_http "$img_site" 200

    kept="$(_x_pg_query "$img_bench" "$img_site" "SELECT v FROM x3_marker;" | tr -d '[:space:]')"
    [[ "$kept" == "kept-image" ]] || fail "postgres data did not survive switch, read '$kept'"

    [[ -n "$second" ]] && docker rmi -f "$second" >/dev/null 2>&1
}

describe X4 "switch, switch --rolling and switch --previous --restore-db each carry BOTH sites on a two-site image bench -- neither is dropped, and a restore reverts both schemas on their own dumps"
case_X4() {
    local bench site1 site2
    snapshot_bench image-two-site || return
    bench="$SNAPSHOT_BENCH"
    site1="${bench}.localhost"
    site2="$SNAPSHOT_SITE2"
    expect_http "$site1" 200
    expect_http "$site2" 200
    expect_served_by "$site1" "$bench" "$site1"
    expect_served_by "$site2" "$bench" "$site2"

    _x_my_query "$bench" "$site1" \
        "DELETE FROM tabSingles WHERE doctype='X4 Marker'; INSERT INTO tabSingles (doctype, field, value) VALUES ('X4 Marker','value','s1-before');"
    _x_my_query "$bench" "$site2" \
        "DELETE FROM tabSingles WHERE doctype='X4 Marker'; INSERT INTO tabSingles (doctype, field, value) VALUES ('X4 Marker','value','s2-before');"

    local img_b img_c
    img_b="${EF_APP_IMAGE%:*}:x4b-$(date +%s)"
    docker tag "$EF_APP_IMAGE" "$img_b"
    fmx switch "$bench" "$img_b"
    expect_rc 0 "switch carries both sites" || return
    expect_http "$site1" 200
    expect_http "$site2" 200
    expect_served_by "$site1" "$bench" "$site1"
    expect_served_by "$site2" "$bench" "$site2"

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

    img_c="${EF_APP_IMAGE%:*}:x4c-$(date +%s)"
    docker tag "$EF_APP_IMAGE" "$img_c"
    fmx switch "$bench" "$img_c" --rolling --no-migrate
    expect_rc 0 "rolling switch carries both sites" || return

    kill "$pid1" "$pid2" 2>/dev/null
    wait "$pid1" "$pid2" 2>/dev/null
    local bad1 bad2
    bad1="$(grep -vc '^200$' "$probe1" 2>/dev/null)"
    bad2="$(grep -vc '^200$' "$probe2" 2>/dev/null)"
    [[ "${bad1:-0}" -le 3 ]] || fail "rolling switch dropped $bad1 non-200 probe(s) on $site1"
    [[ "${bad2:-0}" -le 3 ]] || fail "rolling switch dropped $bad2 non-200 probe(s) on $site2"
    rm -f "$probe1" "$probe2"
    expect_http "$site1" 200
    expect_http "$site2" 200

    _x_my_query "$bench" "$site1" \
        "DELETE FROM tabSingles WHERE doctype='X4 Marker'; INSERT INTO tabSingles (doctype, field, value) VALUES ('X4 Marker','value','s1-after');"
    _x_my_query "$bench" "$site2" \
        "DELETE FROM tabSingles WHERE doctype='X4 Marker'; INSERT INTO tabSingles (doctype, field, value) VALUES ('X4 Marker','value','s2-after');"

    fmx switch "$bench" --previous --restore-db --yes
    expect_rc 0 "switch --previous --restore-db --yes restores both sites" || return

    local r1 r2
    r1="$(_x_my_query "$bench" "$site1" "SELECT value FROM tabSingles WHERE doctype='X4 Marker' AND field='value';" | tail -1)"
    r2="$(_x_my_query "$bench" "$site2" "SELECT value FROM tabSingles WHERE doctype='X4 Marker' AND field='value';" | tail -1)"
    [[ "$r1" == "s1-before" ]] || fail "site1's --restore-db left '$r1', wanted its own dumped 's1-before'"
    [[ "$r2" == "s2-before" ]] || fail "site2's --restore-db left '$r2', wanted its own dumped 's2-before'"

    expect_http "$site1" 200
    expect_http "$site2" 200
    [[ -n "$img_b" ]] && docker rmi -f "$img_b" >/dev/null 2>&1
    [[ -n "$img_c" ]] && docker rmi -f "$img_c" >/dev/null 2>&1
}

describe X5 "fmx jobs pause survives a restart and a switch untouched (B113); only fmx jobs resume lifts it"
case_X5() {
    local bench second=""
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    expect_http "${bench}.localhost" 200

    fmx jobs pause "$bench"
    expect_rc 0 "jobs pause" || return
    [[ "$(_s_rq_suspended "$bench")" == "1" ]] || fail "rq:suspended not set after jobs pause"

    fmx restart "$bench"
    expect_rc 0 "restart while paused" || return
    [[ "$(_s_rq_suspended "$bench")" == "1" ]] ||
        fail "restart lifted an operator-set jobs pause (rq:suspended cleared)"
    expect_http "${bench}.localhost" 200

    second="${EF_APP_IMAGE%:*}:x5-$(date +%s)"
    docker tag "$EF_APP_IMAGE" "$second"
    fmx switch "$bench" "$second" --no-migrate
    expect_rc 0 "switch while paused" || return
    [[ "$(_s_rq_suspended "$bench")" == "1" ]] ||
        fail "switch lifted an operator-set jobs pause (rq:suspended cleared)"
    expect_http "${bench}.localhost" 200

    # --rolling defaults to automatic here (no --rolling/--no-rolling given, --no-migrate makes
    # it eligible): a rolling swap's survivor keeps the ROLLING render's config-hash label, and
    # the false "do not match their compose file" warning this guards against only ever showed up
    # on an image bench's relative bind mounts (B109's follow-on fix) -- assert the guard still
    # holds, not just that the swap succeeded.
    fmx info "$bench" --json
    expect_res 'leftovers.mismatched_containers' '[]'

    fmx jobs resume "$bench"
    expect_rc 0 "jobs resume" || return
    [[ "$(_s_rq_suspended "$bench")" != "1" ]] || fail "rq:suspended still set after jobs resume"

    [[ -n "$second" ]] && docker rmi -f "$second" >/dev/null 2>&1
}

describe X6 "restart --rolling on a mount bench leaves it completely untouched -- mount restarts its web tier through supervisor instead, never through an image swap"
case_X6() {
    local bench before_id after_id
    snapshot_bench mount-prod || return
    bench="$SNAPSHOT_BENCH"
    expect_http "${bench}.localhost" 200

    before_id="$(docker inspect -f '{{.Id}}' "fm__${bench}__frappe" 2>/dev/null)"

    "$FM_BIN" --non-interactive restart "$bench" --rolling >>"$CURRENT_LOG" 2>&1

    after_id="$(docker inspect -f '{{.Id}}' "fm__${bench}__frappe" 2>/dev/null)"
    [[ "$after_id" == "$before_id" ]] ||
        fail "the frappe container was recreated by restart --rolling on a mount bench, wanted it left untouched"
    expect_container_running "fm__${bench}__frappe"
    expect_http "${bench}.localhost" 200

    # The refusal must leave no drift behind either: nothing rendered the compose file, so the
    # guard (_rolling_config_hash) never even runs, but a mount bench carries the same
    # mismatched_containers field and it must read clean.
    fmx info "$bench" --json
    expect_res 'leftovers.mismatched_containers' '[]'
}

describe X7 "switch on an external-postgres image bench leaves the external server's data exactly as its dump captured it"
case_X7() {
    if ! _b_ext_postgres; then
        skip_case "FM_E2E_EXT_POSTGRES_HOST/_ADMIN_USER/_ADMIN_PASSWORD not set"
        return 0
    fi
    _ef_ensure_baked_image || return
    local bench="e2ex7" site="e2ex7.localhost" second=""
    cleanup_bench "$bench"
    fmx create "$bench" --runtime image --app-image "$EF_APP_IMAGE" --db-type postgres --environment prod \
        --db-host "$FM_E2E_EXT_POSTGRES_HOST" --db-port "$B_POSTGRES_PORT" --db-name "$bench" \
        --db-admin-user "$FM_E2E_EXT_POSTGRES_ADMIN_USER" --db-admin-password "$FM_E2E_EXT_POSTGRES_ADMIN_PASSWORD"
    expect_rc 0 "create image+external-postgres bench" || return
    expect_http "$site" 200

    _x_pg_query "$bench" "$site" "CREATE TABLE IF NOT EXISTS x7_marker(v text); DELETE FROM x7_marker; INSERT INTO x7_marker VALUES ('kept');"

    second="${EF_APP_IMAGE%:*}:x7-$(date +%s)"
    docker tag "$EF_APP_IMAGE" "$second"
    fmx switch "$bench" "$second"
    expect_rc 0 "switch on an external-postgres image bench" || return
    expect_http "$site" 200

    local kept
    kept="$(_x_pg_query "$bench" "$site" "SELECT v FROM x7_marker;" | tr -d '[:space:]')"
    [[ "$kept" == "kept" ]] || fail "external postgres data did not survive switch, read '$kept'"

    _b_drop_postgres_schema "$FM_E2E_EXT_POSTGRES_HOST" "$B_POSTGRES_PORT" \
        "$FM_E2E_EXT_POSTGRES_ADMIN_USER" "$FM_E2E_EXT_POSTGRES_ADMIN_PASSWORD" "$bench"
    [[ -n "$second" ]] && docker rmi -f "$second" >/dev/null 2>&1
}
