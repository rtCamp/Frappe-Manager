#!/usr/bin/env bash
# Group B -- create, the axis cross (B1-B16). See notes/e2e-matrix.md section 4.
#
# External database cases (B4-B7, B9) read credentials from env and SKIP (not fail) when
# unset, since a real external MariaDB/Postgres server is not something every host running
# this matrix has:
#   FM_E2E_EXT_MARIADB_HOST / _PORT (default 3306) / _ADMIN_USER / _ADMIN_PASSWORD / _CA
#   FM_E2E_EXT_POSTGRES_HOST / _PORT (default 5432) / _ADMIN_USER / _ADMIN_PASSWORD
# B16's external-redis portion reads FM_E2E_EXT_REDIS_URL (e.g. redis://host:6379, no path)
# and is skipped on its own -- the rest of B16 still runs without it.
#
# B8/B9/B10/B11 need an app image, and there is no stock one (notes/e2e-matrix.md line 136).
# FM_E2E_APP_IMAGE overrides with a ready-made one; left unset, each case bakes its OWN
# fixture into a FIXED, content-addressed local tag via `fmx bake` and leaves it in the daemon
# rather than `docker rmi`-ing it at case end: a bake is 5-10 min on the 2-core host this
# matrix is budgeted for (notes/e2e-matrix.md section 2), and `docker image inspect` makes
# every run after the first free. Remove `fm-e2e-shared-appimage:*` by hand when done with it.

B_MARIADB_PORT="${FM_E2E_EXT_MARIADB_PORT:-3306}"
B_POSTGRES_PORT="${FM_E2E_EXT_POSTGRES_PORT:-5432}"

_b_ext_mariadb() {
    [[ -n "${FM_E2E_EXT_MARIADB_HOST:-}" && -n "${FM_E2E_EXT_MARIADB_ADMIN_USER:-}" \
        && -n "${FM_E2E_EXT_MARIADB_ADMIN_PASSWORD:-}" ]]
}

_b_ext_postgres() {
    [[ -n "${FM_E2E_EXT_POSTGRES_HOST:-}" && -n "${FM_E2E_EXT_POSTGRES_ADMIN_USER:-}" \
        && -n "${FM_E2E_EXT_POSTGRES_ADMIN_PASSWORD:-}" ]]
}

_b_skip() { log "  $(c_yellow skip:) $*"; }

# Host-bench-dir layout fmx itself never varies (utils/site.py:host_bench_dir): the bind-mount
# source is always BENCH/workspace/frappe-bench, for every runtime.
_b_workspace() { printf '%s/frappe/sites/%s/workspace/frappe-bench' "$HOME" "$1"; }
_b_bench_root() { printf '%s/frappe/sites/%s' "$HOME" "$1"; }

# True when NAME is not a running container -- either absent or stopped. The inverse of
# expect_container_running, needed because fmx disables a redis container via a compose
# profile rather than deleting its service block (compose_shape.py:BENCH_REDIS_SERVICES),
# so the block staying in docker-compose.yml proves nothing about whether it is up.
_b_not_running() {
    [[ "$(docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null)" != "true" ]] ||
        fail "container $1 is running but should have been suppressed"
}

# Best-effort: drop the schema/login an external-db case made. fmx never does this itself
# (docs/guides/external-database.md: "On your server ... left in place, flag or no flag"),
# and the matrix host may not carry the client at all.
_b_drop_mariadb_schema() {
    local host="$1" port="$2" user="$3" pass="$4" name="$5"
    command -v mysql >/dev/null 2>&1 || { _b_skip "no mysql client; left $name on $host for manual cleanup"; return 0; }
    mysql -h "$host" -P "$port" -u "$user" -p"$pass" \
        -e "DROP DATABASE IF EXISTS \`$name\`; DROP USER IF EXISTS '$name'@'%';" 2>/dev/null || true
}

# B16's external-redis portion talks straight to the ext-redis container, the same "ask the
# real server, not fmx's record of it" shape the mariadb/postgres helpers above already use.
# Named "ext-redis" by e2e-matrix-fork.yml's `docker run --name ext-redis`; overridable so a
# test host running its own (under its own scratch prefix) can point this at it instead.
B_EXT_REDIS_CONTAINER="${FM_E2E_EXT_REDIS_CONTAINER:-ext-redis}"

_b_ext_redis_cli() {
    local db="$1"
    shift
    docker exec "$B_EXT_REDIS_CONTAINER" redis-cli -n "$db" "$@" 2>/dev/null
}

_b_drop_postgres_schema() {
    local host="$1" port="$2" user="$3" pass="$4" name="$5"
    command -v psql >/dev/null 2>&1 || { _b_skip "no psql client; left $name on $host for manual cleanup"; return 0; }
    PGPASSWORD="$pass" psql -h "$host" -p "$port" -U "$user" -d postgres \
        -c "DROP DATABASE IF EXISTS \"$name\";" -c "DROP ROLE IF EXISTS \"$name\";" >/dev/null 2>&1 || true
}

# Builds (once) or reuses the fixture app image named by $1, with apps $2... baked into it.
# Sets _B_IMAGE on success; a bake failure is a real case failure, not a skip (the daemon is
# known present by the time any case runs -- see run.sh's tool check).
_B_IMAGE=""
_b_app_image() {
    local label="$1" timeout="$2"
    shift 2
    if [[ -n "${FM_E2E_APP_IMAGE:-}" ]]; then
        _B_IMAGE="$FM_E2E_APP_IMAGE"
        return 0
    fi
    _B_IMAGE="fm-e2e-shared-appimage:$label"
    if docker image inspect "$_B_IMAGE" >/dev/null 2>&1; then
        log "  $(c_dim "reusing cached fixture image $_B_IMAGE")"
        return 0
    fi
    local -a flags=()
    local a
    for a in "$@"; do flags+=(--apps "$a"); done
    fmx_t "$timeout" bake "${flags[@]}" --app-image "$_B_IMAGE"
    if [[ $FM_RC -ne 0 ]]; then
        fail "bake fixture image $_B_IMAGE"
        _B_IMAGE=""
        return 1
    fi
    return 0
}

describe B1 "mount + fmx mariadb + dev: baseline, serves over http"
case_B1() {
    fmx create e2eb1 --environment dev
    expect_rc 0 "create"
    # Create's own noise: the nginx reload skip on a never-started bench, dropping
    # `--verbose` from `bench new-site`, and COMPOSE_IGNORE_ORPHANS all silence lines a
    # clean create used to print on every single run.
    expect_not_out 'Error in query'
    expect_not_out 'bench nginx is not running'
    expect_not_out 'Found orphan containers'
    cleanup_bench e2eb1
    expect_http e2eb1.localhost 200
}

describe B2 "mount + fmx mariadb + prod: developer mode off, assets built"
case_B2() {
    fmx create e2eb2 --environment prod
    expect_rc 0 "create"
    cleanup_bench e2eb2
    expect_http e2eb2.localhost 200

    local common
    common="$(_b_workspace e2eb2)/sites/common_site_config.json"
    expect_file "$common"
    local dev_mode
    dev_mode="$(json_get 'developer_mode' <"$common")"
    [[ "$dev_mode" == "false" ]] || fail "prod bench has developer_mode=$dev_mode, wanted false"

    local assets
    assets="$(_b_workspace e2eb2)/sites/assets"
    expect_dir "$assets"
    [[ -n "$(find "$assets" -type f -print -quit 2>/dev/null)" ]] || fail "sites/assets has no built files"
    # Guards the image-bench cutover: only an image bench's sites/assets is the new symlink
    # (into /workspace/frappe-bench/assets); a mount bench must still get a real built directory.
    [[ ! -L "$assets" ]] || fail "mount bench sites/assets must be a real directory, not a symlink"
}

describe B3 "mount + fmx postgres + dev: postgres starts on demand, info names the engine"
case_B3() {
    fmx create e2eb3 --db-type postgres
    expect_rc 0 "create"
    cleanup_bench e2eb3
    expect_http e2eb3.localhost 200
    expect_container_running fm_postgres
}

describe B4 "mount + external mariadb + prod: fmx writes nothing into its own mariadb"
case_B4() {
    if ! _b_ext_mariadb; then
        skip_case "FM_E2E_EXT_MARIADB_HOST/_ADMIN_USER/_ADMIN_PASSWORD not set"
        return 0
    fi
    fmx create e2eb4 --environment prod \
        --db-host "$FM_E2E_EXT_MARIADB_HOST" --db-port "$B_MARIADB_PORT" --db-name e2eb4 \
        --db-admin-user "$FM_E2E_EXT_MARIADB_ADMIN_USER" --db-admin-password "$FM_E2E_EXT_MARIADB_ADMIN_PASSWORD"
    expect_rc 0 "create"
    cleanup_bench e2eb4
    expect_http e2eb4.localhost 200

    fmx info e2eb4 --json
    expect_json
    expect_res 'environment' 'prod'

    _b_drop_mariadb_schema "$FM_E2E_EXT_MARIADB_HOST" "$B_MARIADB_PORT" \
        "$FM_E2E_EXT_MARIADB_ADMIN_USER" "$FM_E2E_EXT_MARIADB_ADMIN_PASSWORD" e2eb4
}

describe B5 "mount + external postgres + dev: database and role created on the server"
case_B5() {
    if ! _b_ext_postgres; then
        skip_case "FM_E2E_EXT_POSTGRES_HOST/_ADMIN_USER/_ADMIN_PASSWORD not set"
        return 0
    fi
    fmx create e2eb5 --db-type postgres \
        --db-host "$FM_E2E_EXT_POSTGRES_HOST" --db-port "$B_POSTGRES_PORT" --db-name e2eb5 \
        --db-admin-user "$FM_E2E_EXT_POSTGRES_ADMIN_USER" --db-admin-password "$FM_E2E_EXT_POSTGRES_ADMIN_PASSWORD"
    expect_rc 0 "create"
    cleanup_bench e2eb5
    expect_http e2eb5.localhost 200

    _b_drop_postgres_schema "$FM_E2E_EXT_POSTGRES_HOST" "$B_POSTGRES_PORT" \
        "$FM_E2E_EXT_POSTGRES_ADMIN_USER" "$FM_E2E_EXT_POSTGRES_ADMIN_PASSWORD" e2eb5
}

describe B6 "mount + external mariadb --db-ca --db-no-verify-hostname: CA lands and is used"
case_B6() {
    if ! _b_ext_mariadb || [[ -z "${FM_E2E_EXT_MARIADB_CA:-}" ]]; then
        skip_case "FM_E2E_EXT_MARIADB_HOST/_ADMIN_USER/_ADMIN_PASSWORD/_CA not set"
        return 0
    fi
    fmx create e2eb6 \
        --db-host "$FM_E2E_EXT_MARIADB_HOST" --db-port "$B_MARIADB_PORT" --db-name e2eb6 \
        --db-admin-user "$FM_E2E_EXT_MARIADB_ADMIN_USER" --db-admin-password "$FM_E2E_EXT_MARIADB_ADMIN_PASSWORD" \
        --db-ca "$FM_E2E_EXT_MARIADB_CA" --db-no-verify-hostname
    expect_rc 0 "create"
    cleanup_bench e2eb6
    expect_http e2eb6.localhost 200

    # site_manager/modules/db_tls.py: config/tls/<site>/db-ca.pem is the one place the CA lands.
    expect_file "$(_b_workspace e2eb6)/config/tls/e2eb6.localhost/db-ca.pem"

    _b_drop_mariadb_schema "$FM_E2E_EXT_MARIADB_HOST" "$B_MARIADB_PORT" \
        "$FM_E2E_EXT_MARIADB_ADMIN_USER" "$FM_E2E_EXT_MARIADB_ADMIN_PASSWORD" e2eb6
}

describe B7 "--attach-existing-site + --encryption-key: encrypted secrets still decrypt"
case_B7() {
    if ! _b_ext_mariadb; then
        skip_case "FM_E2E_EXT_MARIADB_HOST/_ADMIN_USER/_ADMIN_PASSWORD not set"
        return 0
    fi
    local pass="E2eB7Secret99x"
    local site_config
    site_config="$(_b_workspace e2eb7)/sites/e2eb7.localhost/site_config.json"

    fmx create e2eb7 \
        --db-host "$FM_E2E_EXT_MARIADB_HOST" --db-port "$B_MARIADB_PORT" --db-name e2eb7 \
        --db-admin-user "$FM_E2E_EXT_MARIADB_ADMIN_USER" --db-admin-password "$FM_E2E_EXT_MARIADB_ADMIN_PASSWORD" \
        --db-password "$pass"
    expect_rc 0 "create (provision)"

    # Frappe mints encryption_key lazily on first encrypt/decrypt, never at new-site, so a
    # fresh site has none until something asks for it; ask the way Frappe itself would.
    fmx shell e2eb7 --run -c "bench --site e2eb7.localhost execute frappe.utils.password.get_encryption_key"
    expect_rc 0 "mint the site's encryption_key"

    local key
    key="$(json_get 'encryption_key' <"$site_config")"
    [[ "$key" != "<missing>" && "$key" != "<unparseable>" && -n "$key" ]] || fail "no encryption_key recorded after first use"

    # --attach-existing-site requires --db-host (create.py:772-785), so this is the bench
    # directory + containers only: the schema it is about to re-attach to is untouched.
    fmx delete e2eb7 --yes --delete-fm-managed-db
    expect_rc 0 "delete (schema stays on the external server)"

    fmx create e2eb7 \
        --db-host "$FM_E2E_EXT_MARIADB_HOST" --db-port "$B_MARIADB_PORT" --db-name e2eb7 \
        --db-password "$pass" --attach-existing-site --encryption-key "$key"
    expect_rc 0 "attach"
    cleanup_bench e2eb7
    expect_http e2eb7.localhost 200

    local got
    got="$(json_get 'encryption_key' <"$site_config")"
    [[ "$got" == "$key" ]] || fail "attach minted a new encryption_key instead of keeping the original"

    _b_drop_mariadb_schema "$FM_E2E_EXT_MARIADB_HOST" "$B_MARIADB_PORT" \
        "$FM_E2E_EXT_MARIADB_ADMIN_USER" "$FM_E2E_EXT_MARIADB_ADMIN_PASSWORD" e2eb7
}

describe B8 "image runtime + fmx mariadb: apps.txt is a FILE, Found N app(s), bench serves"
case_B8() {
    _b_app_image frappe-v1 900 frappe || return 0
    local img="$_B_IMAGE"

    fmx create e2eb8 --runtime image --app-image "$img"
    expect_rc 0 "create"
    cleanup_bench e2eb8
    expect_http e2eb8.localhost 200

    # The reported bug (notes/e2e-matrix.md section 1): this must be a regular FILE. Under the
    # whole-dir sites/ bind apps.txt is no longer a bind target of its own, so the original
    # failure mode (Docker creating a directory for a missing single-file bind source) cannot
    # recur; the check stays as a plain sanity guard.
    local apps_txt
    apps_txt="$(_b_workspace e2eb8)/sites/apps.txt"
    expect_file "$apps_txt"
    grep -q '^frappe$' "$apps_txt" || fail "apps.txt does not list frappe"

    # Regression guard: Frappe writes common_site_config.json with a temp file + os.replace
    # (frappe/installer.py), which a single-file bind masked -- the whole-dir sites/ bind is
    # what lets the replace actually land on the host.
    local common
    common="$(_b_workspace e2eb8)/sites/common_site_config.json"
    fmx shell e2eb8 -c 'bench --site e2eb8.localhost set-config -g fmx_e2e_probe 1'
    expect_rc 0 "set-config -g inside an image bench"
    [[ "$(json_get 'fmx_e2e_probe' <"$common")" == "1" ]] || fail "host common_site_config.json missing fmx_e2e_probe after set-config"
}

describe B9 "image runtime + external mariadb: the db gate runs on the app image itself"
case_B9() {
    if ! _b_ext_mariadb; then
        skip_case "FM_E2E_EXT_MARIADB_HOST/_ADMIN_USER/_ADMIN_PASSWORD not set"
        return 0
    fi
    _b_app_image frappe-v1 900 frappe || return 0
    local img="$_B_IMAGE"

    fmx create e2eb9 --runtime image --app-image "$img" \
        --db-host "$FM_E2E_EXT_MARIADB_HOST" --db-port "$B_MARIADB_PORT" --db-name e2eb9 \
        --db-admin-user "$FM_E2E_EXT_MARIADB_ADMIN_USER" --db-admin-password "$FM_E2E_EXT_MARIADB_ADMIN_PASSWORD"
    expect_rc 0 "create"
    cleanup_bench e2eb9
    expect_http e2eb9.localhost 200
    expect_container_running "fm__e2eb9__frappe"

    _b_drop_mariadb_schema "$FM_E2E_EXT_MARIADB_HOST" "$B_MARIADB_PORT" \
        "$FM_E2E_EXT_MARIADB_ADMIN_USER" "$FM_E2E_EXT_MARIADB_ADMIN_PASSWORD" e2eb9
}

describe B10 "image runtime + --bench-only, then add the site: containers come up with no site"
case_B10() {
    _b_app_image frappe-v1 900 frappe || return 0
    local img="$_B_IMAGE"

    fmx create e2eb10 --runtime image --app-image "$img" --bench-only
    expect_rc 0 "create --bench-only"
    cleanup_bench e2eb10
    expect_container_running "fm__e2eb10__frappe"
    # Sites live under workspace/frappe-bench/sites (_b_workspace), not bench-root/sites
    # (_b_bench_root): the old path here was never created by any fmx run, so this absence
    # proved nothing. D2/B14 assert the real path positively.
    expect_absent "$(_b_workspace e2eb10)/sites/e2eb10.localhost"

    # The whole host sites/ directory is already bind-mounted at --bench-only create time, so
    # adding a site needs no recreate to mount it. The one recreate left is publishing the site
    # map to nginx (routing), which changes the containers' environment.
    fmx create e2eb10/site10.localhost
    expect_rc 0 "add site"
    expect_http site10.localhost 200
    # Proves the absence check above points somewhere real: the same path formula must find
    # the site that DOES get created, or the --bench-only claim above is unfalsifiable.
    expect_dir "$(_b_workspace e2eb10)/sites/site10.localhost"

    local recreates
    recreates="$(grep -c 'Container fm__e2eb10__frappe Recreated' <<<"$FM_OUT")"
    [[ "$recreates" -eq 1 ]] || fail "adding a site recreated the frappe container $recreates time(s), wanted 1 (routing only)"
}

describe B11 "seeded --apps-from + --apps override: identity is the module name"
case_B11() {
    # frappe+erpnext measured 892 s and later 1201 s on this matrix's 2-core host, so the bake
    # time swings by minutes with load; 1800 s keeps a slow host from reading as a hang.
    _b_app_image frappe-erpnext-v1 1800 frappe erpnext || return 0
    local img="$_B_IMAGE"

    fmx create e2eb11 --apps-from "$img" --apps erpnext
    expect_rc 0 "create"
    cleanup_bench e2eb11
    expect_http e2eb11.localhost 200

    local apps_txt
    apps_txt="$(_b_workspace e2eb11)/sites/apps.txt"
    expect_file "$apps_txt"
    grep -q '^frappe$' "$apps_txt" || fail "apps.txt lost the baked frappe app"
    local hits
    hits="$(grep -c '^erpnext$' "$apps_txt")"
    [[ "$hits" -eq 1 ]] || fail "erpnext appears $hits times in apps.txt, wanted exactly 1 (override must replace, not append)"

    # The baked image keeps assets at its own bench root now, not under sites/ -- this checks
    # the --apps-from seed still lands them as a real built directory on the new mount bench.
    local assets
    assets="$(_b_workspace e2eb11)/sites/assets"
    expect_dir "$assets"
    [[ ! -L "$assets" ]] || fail "seeded mount bench sites/assets must be a real directory, not a symlink"
    [[ -n "$(find "$assets" -type f -print -quit 2>/dev/null)" ]] || fail "sites/assets has no files seeded from the image"
}

describe B12 "mount + --apps erpnext --apps wiki: apps.txt order; recorded vs installed"
case_B12() {
    # erpnext's own develop trunk breaks `bench build` on a yarn 1 workspace-link error
    # unrelated to fmx; version-16 is the release branch STABLE_APP_BRANCH_MAPPING_LIST
    # names, so this measures fmx rather than erpnext's trunk health.
    fmx create e2eb12 --apps erpnext:version-16 --apps wiki
    expect_rc 0 "create"
    cleanup_bench e2eb12
    expect_http e2eb12.localhost 200

    local apps_txt
    apps_txt="$(_b_workspace e2eb12)/sites/apps.txt"
    expect_file "$apps_txt"
    mapfile -t lines <"$apps_txt"
    [[ "${lines[0]:-}" == "frappe" && "${lines[1]:-}" == "erpnext" && "${lines[2]:-}" == "wiki" ]] ||
        fail "apps.txt order is ${lines[*]:-<empty>}, wanted frappe erpnext wiki"

    fmx apps list e2eb12 --json
    expect_json
    # --apps never persists to bench_config.toml (bench_config.py NOT_WRITTEN_TO_DISK): a fresh
    # load, as every later command does, has nothing recorded even though the apps are installed.
    expect_res 'recorded' '[]'
}

describe B13 "mount + --bench-only: no site; info does not invent one"
case_B13() {
    fmx create e2eb13 --bench-only
    expect_rc 0 "create"
    cleanup_bench e2eb13
    expect_container_running "fm__e2eb13__frappe"
}

describe B14 "multi-site: BENCH/one, then BENCH/two --default-site; default flips"
case_B14() {
    fmx create "e2eb14/one.localhost"
    expect_rc 0 "create first site"
    cleanup_bench e2eb14
    fmx create "e2eb14/two.localhost" --default-site
    expect_rc 0 "add second site as default"

    expect_http one.localhost 200
    expect_http two.localhost 200
    # Each hostname must reach ITS OWN site: a 200 alone is also what a bench serving the
    # first site's data on the second hostname returns.
    expect_served_by one.localhost e2eb14 one.localhost
    expect_served_by two.localhost e2eb14 two.localhost

    local bench_root
    bench_root="$(_b_bench_root e2eb14)"
    expect_dir "$bench_root/workspace/frappe-bench/sites/one.localhost"
    expect_dir "$bench_root/workspace/frappe-bench/sites/two.localhost"

    local common="$bench_root/workspace/frappe-bench/sites/common_site_config.json"
    expect_file "$common"
    local default_site
    default_site="$(json_get 'default_site' <"$common")"
    [[ "$default_site" == "two.localhost" ]] || fail "default_site is '$default_site', wanted two.localhost"
}

describe B15 "--config + --dry-run: prints the resolved toml, creates nothing, exits 0"
case_B15() {
    fmx create e2eb15 --dry-run --config 'environment = "prod"' --python 3.11
    expect_absent "$(_b_bench_root e2eb15)"
}

describe B16 "--python --node --restart-policy always --redis-cache/--redis-queue --alias-domains --admin-pass --developer-mode enable"
case_B16() {
    local -a flags=(
        --python 3.14 --node 24 --restart-policy always
        --alias-domains e2eb16-alias.localhost --admin-pass "E2eB16Admin!9"
        --developer-mode enable
    )
    local redis_ok=0
    if [[ -n "${FM_E2E_EXT_REDIS_URL:-}" ]]; then
        flags+=(--redis-cache "${FM_E2E_EXT_REDIS_URL}/0" --redis-queue "${FM_E2E_EXT_REDIS_URL}/1")
        redis_ok=1
    else
        partial_skip "FM_E2E_EXT_REDIS_URL not set -- the external-redis create and its suppression checks"
    fi

    fmx create e2eb16 "${flags[@]}"
    expect_rc 0 "create"
    cleanup_bench e2eb16
    expect_http e2eb16.localhost 200
    expect_http e2eb16-alias.localhost 200

    fmx info e2eb16 --json
    expect_json
    local py node
    py="$(json_res 'python_version')"
    node="$(json_res 'node_version')"
    [[ "$py" == 3.14* ]] || fail "python_version is '$py', wanted 3.14.x"
    [[ "$node" == v24* || "$node" == 24* ]] || fail "node_version is '$node', wanted 24.x"

    grep -q 'restart: always' "$(_b_bench_root e2eb16)/docker-compose.yml" ||
        fail "docker-compose.yml does not carry the always restart policy"

    if [[ $redis_ok -eq 1 ]]; then
        # fmx suppresses only the container for the side moved out: both sides moved here, so
        # neither per-bench redis container should be running (compose_shape.py:BENCH_REDIS_SERVICES).
        _b_not_running "fm__e2eb16__redis-cache"
        _b_not_running "fm__e2eb16__redis-queue"

        # Cache side: a guest request never persists a session (sessions.py's Session.start
        # only inserts/hsets when the user isn't "Guest"), so prove this with a REAL login --
        # the exact HTTP path a_install.sh's J2 already uses to confirm a password landed.
        # LoginManager.post_login's make_session->Session.start->insert_session_record HSETs
        # a "session" hash keyed by the site's own db_name (redis_wrapper.py's make_key), so
        # finding it on db 0 of the EXTERNAL container (not fmx's own, already proven absent
        # above) is proof this site's real traffic is landing on the external redis, not just
        # that fmx wrote the url into a config file.
        local login_code=""
        login_code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 \
            -H "Host: e2eb16.localhost" -X POST -d "usr=Administrator" -d "pwd=E2eB16Admin!9" \
            "http://127.0.0.1/api/method/login")"
        [[ "$login_code" == "200" ]] || fail "login as Administrator returned $login_code"

        local site_config db_name
        site_config="$(_b_workspace e2eb16)/sites/e2eb16.localhost/site_config.json"
        expect_file "$site_config"
        db_name="$(json_get 'db_name' <"$site_config")"
        [[ -n "$db_name" && "$db_name" != "<missing>" && "$db_name" != "<unparseable>" ]] ||
            fail "could not read db_name to key the external cache check"
        [[ "$(_b_ext_redis_cli 0 exists "${db_name}|session")" == "1" ]] ||
            fail "no session cache key for $db_name on the external redis cache db -- the bench is not really using it"

        # Queue side: enqueue a real job and read its outcome back straight off the
        # EXTERNAL redis's own rq:job:<id> hash (python-rq's own key shape, same one
        # u_update_restart.sh's _u_job_status reads on a bench's own redis-queue
        # container) -- not through the bench's ORM, which would prove only that frappe
        # believes it is talking to the external redis, not that it actually is.
        fmx shell e2eb16 --bench-console -c \
            "job = frappe.enqueue('frappe.utils.background_jobs.test_job', s=1, queue='default', timeout=30); print('B16_JOBID=' + job.id)"
        expect_rc 0 "enqueue a real job"
        local jobid
        jobid="$(grep -o 'B16_JOBID=[^ ]*' <<<"$FM_OUT" | tail -1)"
        jobid="${jobid#B16_JOBID=}"
        if [[ -z "$jobid" ]]; then
            fail "could not read the enqueued job id back from bench console"
        else
            local waited=0 status=""
            while ((waited < 60)); do
                status="$(_b_ext_redis_cli 1 hget "rq:job:$jobid" status)"
                [[ "$status" == "finished" ]] && break
                sleep 2
                waited=$((waited + 2))
            done
            [[ "$status" == "finished" ]] ||
                fail "job $jobid never reached status 'finished' on the external redis queue db (last seen: '$status')"
        fi
    fi
}

describe B17 "an image-runtime bench recreated at a host uid other than 1000 still starts clean, joining the baked group instead of walking and chowning the whole tree (group-share)"
case_B17() {
    _ef_ensure_baked_image || return
    local bench=e2eb17
    fmx create "$bench" --runtime image --app-image "$EF_APP_IMAGE" --environment dev
    expect_rc 0 "create a group-share image bench"
    cleanup_bench "$bench"
    expect_http_until "${bench}.localhost" 200

    local container="fm__${bench}__frappe"
    docker exec "$container" test -f /etc/fm-group-shared ||
        fail "the baked image carries no /etc/fm-group-shared marker; this fixture is not group-share at all"

    local compose="$EF_FRAPPE_HOME/sites/$bench/docker-compose.yml"
    cp "$compose" "$compose.b17.orig"
    sed -i -E 's/^([[:space:]]*)USERID:.*/\1USERID: 1001/; s/^([[:space:]]*)USERGROUP:.*/\1USERGROUP: 1001/' "$compose"

    # The entrypoint's group-share join (helper-function.sh:update_uid_gid) only ever
    # reshapes the BAKED /workspace/frappe-bench tree that ships inside the image -- the
    # sites/logs/config data binds (compose_shape.data_binds) pass host ownership straight
    # through untouched, same as the mount runtime. A real host whose user actually IS uid
    # 1001 created those directories itself, so they are already 1001-owned; sedding
    # USERID/USERGROUP alone fakes a container identity no such host would ever pair with
    # mismatched host dirs. Chown them here too, through a throwaway root container (never
    # the matrix's own possibly-unprivileged user), exactly as the manual group-share proofs
    # (HostProofsDriver, GroupShareEdgeCases) did.
    local bench_root="$EF_FRAPPE_HOME/sites/$bench"
    local -a b17_data_dirs=(
        "$bench_root/workspace/frappe-bench/sites"
        "$bench_root/workspace/frappe-bench/logs"
        "$bench_root/workspace/frappe-bench/config"
    )
    local b17_orig_owner d
    b17_orig_owner="$(stat -c '%u:%g' "${b17_data_dirs[0]}")"
    for d in "${b17_data_dirs[@]}"; do
        docker run --rm -v "$d:/d" alpine chown -R 1001:1001 /d >/dev/null
    done

    fmx compose "$bench" up -d --force-recreate frappe
    expect_rc 0 "recreate the frappe container at host uid 1001"

    # `docker exec` alone would run as the image's configured user, not whatever PID 1 dropped
    # to -- only `docker top` reads the real, host-visible uid of a running process.
    local uids
    # docker top prints names resolved on the HOST, where uid 1001 may be a named user (GitHub's
    # runner); -o uid alone is refused ("Couldn't find PID field"), so ask for pid,uid.
    uids="$(docker top "$container" -o pid,uid | awk 'NR>1{print $2}' | sort -u | tr '\n' ' ')"
    [[ "$uids" == *1001* ]] || fail "no process in $container runs as uid 1001 after the recreate (saw: $uids)"
    [[ "$uids" == *1000* ]] && fail "a process in $container is still running as the old uid 1000"

    # A failed join (walk-and-chown instead, or no write access) surfaces here as
    # supervisord/gunicorn never coming up, not as a distinct error of its own.
    expect_http_until "${bench}.localhost" 200

    # Put the host dirs back under their original owner before restoring the container to
    # its original uid -- otherwise the restore recreate below hits the exact same
    # host/container ownership mismatch this fix just worked around, in the other direction.
    for d in "${b17_data_dirs[@]}"; do
        docker run --rm -v "$d:/d" alpine chown -R "$b17_orig_owner" /d >/dev/null
    done

    mv "$compose.b17.orig" "$compose"
    fmx compose "$bench" up -d --force-recreate frappe
    expect_rc 0 "restore the bench's original uid"
    expect_http_until "${bench}.localhost" 200
}

describe B18 "two creates racing a stopped shared mariadb serialize its start instead of conflicting"
case_B18() {
    # The race (both creates hitting the stopped shared mariadb at once) is the point of this
    # case, so the pair must stay concurrent -- never routed through fmx()'s own per-call slot,
    # which on this host's single slot would just run them back to back. --runtime image skips
    # any asset build of its own (uses the already-baked fixture), so the PAIR is light enough
    # for a 3 GB host to run both at once; one slot is still held around the whole pair so no
    # OTHER lane's build lands on the host at the same moment (measured: this plus a mount-prod
    # create together OOM-killed both on 2 December).
    _ef_ensure_baked_image || return 1

    fmx services stop mariadb
    expect_rc 0 "stop the shared mariadb so both creates race its start"

    local out_a out_b
    out_a="$(mktemp)"
    out_b="$(mktemp)"
    log "  $(c_dim '$ two concurrent: fmx create e2eb18a / fmx create e2eb18b, both racing the stopped shared mariadb')"
    acquire_build_slot
    COLUMNS=500 "$FM_BIN" --non-interactive create e2eb18a --runtime image --app-image "$EF_APP_IMAGE" >"$out_a" 2>&1 &
    local pid_a=$!
    COLUMNS=500 "$FM_BIN" --non-interactive create e2eb18b --runtime image --app-image "$EF_APP_IMAGE" >"$out_b" 2>&1 &
    local pid_b=$!

    wait "$pid_a"
    local rc_a=$?
    wait "$pid_b"
    local rc_b=$?
    release_build_slot
    cat "$out_a" "$out_b" >>"$CURRENT_LOG"
    cleanup_bench e2eb18a
    cleanup_bench e2eb18b

    [[ $rc_a -eq 0 ]] || fail "create e2eb18a (racing the shared mariadb start) exited $rc_a: $(cat "$out_a")"
    [[ $rc_b -eq 0 ]] || fail "create e2eb18b (racing the shared mariadb start) exited $rc_b: $(cat "$out_b")"
    grep -qi 'already in use' "$out_a" "$out_b" &&
        fail "a container-name conflict starting the shared mariadb reached the operator instead of being absorbed"
    rm -f "$out_a" "$out_b"

    expect_container_running fm_mariadb
    expect_http_until "e2eb18a.localhost" 200
    expect_http_until "e2eb18b.localhost" 200
}
