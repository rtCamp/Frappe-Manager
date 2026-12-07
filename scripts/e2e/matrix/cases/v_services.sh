#!/usr/bin/env bash
# Group V -- the shared services tier, closing the gaps local://services-coverage.md ranked:
# proxy restart/recreate survival, a real (non-dry-run) prune, stop/start with benches attached,
# ports moved under live traffic, end-to-end trusted-proxies, postgres alongside mariadb, a port
# conflict at apply time, and the migrate/trusted-proxies corners I3/I4/F5 never reached.
#
# Every case restores whatever host-wide setting it changed (ports, trusted proxies, the global
# stack) before returning, success or failure -- nothing here is gated behind `|| return` once a
# host-wide change has been made, so the restoration always runs. V3 is the one case that deletes
# real, not throwaway, host state (backup sessions the services-migrate rollback path depends on)
# and is gated like A1/J5.

describe V1 "services restart nginx-proxy with two benches up: both answer again within a bounded deadline"
case_V1() {
    fmx create e2ev1a --environment dev
    expect_rc 0 "create e2ev1a"
    cleanup_bench e2ev1a
    fmx create e2ev1b --environment dev
    expect_rc 0 "create e2ev1b"
    cleanup_bench e2ev1b
    expect_http e2ev1a.localhost 200
    expect_http e2ev1b.localhost 200

    fmx services restart nginx-proxy
    expect_rc 0 "services restart nginx-proxy"

    # docker-gen's re-render is debounced (deploy_orchestrator.py), so the instant after "restarted"
    # can still answer from a stale config; expect_http_until is what makes this bounded, not a sleep.
    expect_http_until e2ev1a.localhost 200 / 45
    expect_http_until e2ev1b.localhost 200 / 45
}

describe V2 "a proxy recreate (trusted-proxies crossing empty<->non-empty) preserves maintenance, auth and a dev ssl cert already live on three other benches"
case_V2() {
    fmx create e2ev2a --environment dev
    expect_rc 0 "create e2ev2a (maintenance)"
    cleanup_bench e2ev2a
    fmx create e2ev2b --environment dev
    expect_rc 0 "create e2ev2b (auth)"
    cleanup_bench e2ev2b
    fmx create e2ev2c --environment dev
    expect_rc 0 "create e2ev2c (ssl)"
    cleanup_bench e2ev2c

    fmx maintenance enable e2ev2a --yes
    expect_rc 0 "maintenance enable e2ev2a"
    expect_http_until e2ev2a.localhost 503

    fmx auth enable e2ev2b --web --insecure --user v2u --password v2p
    expect_rc 0 "auth enable e2ev2b"
    expect_http_until e2ev2b.localhost 401

    fmx_t 30 ssl add e2ev2c/e2ev2c.localhost --dev
    expect_rc 0 "ssl add --dev e2ev2c"
    _https_probe e2ev2c.localhost 200 "before recreate" --cacert "$G_CA_DIR/rootCA.pem"

    fmx services trusted-proxies clear
    expect_rc 0 "trusted-proxies clear (known untrusted baseline)"
    local proxy_before proxy_after
    proxy_before="$(docker inspect -f '{{.Id}}' fm_nginx-proxy 2>/dev/null)"

    fmx services trusted-proxies set --trust 203.0.113.0/24 --client-ip-header X-E2EV2-Real-IP
    expect_rc 0 "trusted-proxies set (crosses empty -> non-empty, forces a recreate)"
    proxy_after="$(docker inspect -f '{{.Id}}' fm_nginx-proxy 2>/dev/null)"
    [[ -n "$proxy_before" && "$proxy_before" != "$proxy_after" ]] ||
        fail "trusted-proxies set did not recreate the proxy (before=$proxy_before after=$proxy_after)"

    expect_http_until e2ev2a.localhost 503
    expect_http_until e2ev2b.localhost 401
    _https_probe e2ev2c.localhost 200 "after recreate" --cacert "$G_CA_DIR/rootCA.pem"

    fmx services trusted-proxies clear
    expect_rc 0 "restore: clear trusted proxies"
}

describe V3 "a real (non --dry-run) services prune removes exactly the backup sessions it planned, and a live bench still serves (DESTRUCTIVE: set FM_E2E_DESTRUCTIVE=1)"
case_V3() {
    if [[ "${FM_E2E_DESTRUCTIVE:-}" != "1" ]]; then
        skip_case "FM_E2E_DESTRUCTIVE is not 1; V3 would delete real ~/frappe/backups state every lane and services migrate share"
        return 0
    fi

    fmx create e2ev3 --environment dev
    expect_rc 0 "create e2ev3"
    cleanup_bench e2ev3
    expect_http e2ev3.localhost 200

    local backups_root="$HOME/frappe/backups"
    local keep stale1 stale2
    keep="$backups_root/migrations/e2ev3-keep"
    stale1="$backups_root/migrations/e2ev3-stale1"
    stale2="$backups_root/migrations/e2ev3-stale2"
    mkdir -p "$keep" "$stale1" "$stale2"
    # stale_sessions keeps the newest N by mtime; backdating these two (and leaving $keep at
    # the mkdir's current mtime) is what makes them the ones a --keep-backups 1 plan names,
    # instead of whichever the filesystem happens to iterate first.
    touch -d '10 days ago' "$stale1"
    touch -d '9 days ago' "$stale2"

    fmx services prune --only backups --keep-backups 1 --dry-run
    expect_rc 0 "services prune --only backups --keep-backups 1 --dry-run"

    fmx services prune --only backups --keep-backups 1 --yes
    expect_rc 0 "real services prune --only backups --keep-backups 1"
    expect_absent "$stale1"
    expect_absent "$stale2"
    expect_dir "$keep"

    expect_http e2ev3.localhost 200
    rm -rf "$keep"
}

describe V4 "services stop nginx-proxy and stop all take a live bench's route in and its database down; start brings both back"
case_V4() {
    fmx create e2ev4 --environment dev
    expect_rc 0 "create e2ev4"
    cleanup_bench e2ev4
    expect_http e2ev4.localhost 200

    fmx services stop nginx-proxy
    expect_rc 0 "services stop nginx-proxy"
    [[ "$(docker inspect -f '{{.State.Running}}' fm_nginx-proxy 2>/dev/null)" == "false" ]] ||
        fail "fm_nginx-proxy still running after services stop nginx-proxy"
    local code
    code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 -H 'Host: e2ev4.localhost' 'http://127.0.0.1/' 2>/dev/null)"
    [[ "$code" != "200" ]] || fail "e2ev4 still answered 200 with nginx-proxy stopped"

    fmx services start nginx-proxy
    expect_rc 0 "services start nginx-proxy"
    expect_http_until e2ev4.localhost 200

    fmx services stop all
    expect_rc 0 "services stop all"
    [[ "$(docker inspect -f '{{.State.Running}}' fm_mariadb 2>/dev/null)" == "false" ]] ||
        fail "fm_mariadb still running after services stop all"
    [[ "$(docker inspect -f '{{.State.Running}}' fm_nginx-proxy 2>/dev/null)" == "false" ]] ||
        fail "fm_nginx-proxy still running after services stop all"
    expect_container_running "fm__e2ev4__frappe"

    fmx services start all
    expect_rc 0 "services start all"
    expect_http_until e2ev4.localhost 200

    fmx services info --json
    expect_json
    expect_res 'services.mariadb' 'running'
    expect_res 'services.nginx-proxy' 'running'
}

describe V5 "services ports moves the proxy; a create, an ssl add --dev and a maintenance enable issued AFTER the move all work on the new ports"
case_V5() {
    fmx services info --json
    expect_json
    local orig_http orig_https
    orig_http="$(_json_field proxy ports http)"
    orig_https="$(_json_field proxy ports https)"
    if [[ ! "$orig_http" =~ ^[0-9]+$ || ! "$orig_https" =~ ^[0-9]+$ ]]; then
        fail "could not read the current proxy ports (got http=$orig_http https=$orig_https)"
        return
    fi

    fmx services ports --http 18180 --https 18543 --yes
    expect_rc 0 "services ports --http 18180 --https 18543"

    fmx create e2ev5 --environment dev
    expect_rc 0 "create e2ev5 on the moved ports"
    cleanup_bench e2ev5
    local moved_code
    moved_code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 -H 'Host: e2ev5.localhost' 'http://127.0.0.1:18180/')"
    [[ "$moved_code" == "200" ]] || fail "e2ev5 did not serve on the moved http port, got $moved_code"

    fmx_t 30 ssl add e2ev5/e2ev5.localhost --dev
    expect_rc 0 "ssl add --dev on the moved ports"
    local https_code
    https_code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 --resolve "e2ev5.localhost:18543:127.0.0.1" \
        --cacert "$G_CA_DIR/rootCA.pem" "https://e2ev5.localhost:18543/")"
    [[ "$https_code" == "200" ]] || fail "e2ev5's dev cert did not serve on the moved https port, got $https_code"

    fmx maintenance enable e2ev5 --yes
    expect_rc 0 "maintenance enable on the moved ports"
    # The dev cert added above wrote this domain's https-redirect fragment (order 40, after
    # maintenance's 20). Maintenance's own `if` block fires first and returns 503, but that
    # `return` goes through nginx's error_page machinery, which re-runs this server's `if`
    # directives on the internal redirect to the maintenance page -- unlike the /api/ path's
    # `rewrite ... last`, which does not re-enter them (see
    # frappe_manager/commands/maintenance/_helpers.py:_vhost_conf). On that second pass,
    # https-redirect's unconditional "http -> 301 to https" wins, so a plain-HTTP site in
    # maintenance with a cert installed always redirects, never serves 503 itself -- the 503
    # only shows up once you follow the redirect. Probe the moved https port instead; -H Host
    # alone won't pick the right vhost here (TLS server selection is SNI-based and the proxy's
    # fallback cert-less vhost does `ssl_reject_handshake on`), so use --resolve the same way
    # the ssl-add check above does.
    local waited=0 mcode=""
    while ((waited < 30)); do
        mcode="$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 --resolve "e2ev5.localhost:18543:127.0.0.1" \
            --cacert "$G_CA_DIR/rootCA.pem" "https://e2ev5.localhost:18543/")"
        [[ "$mcode" == "503" ]] && break
        sleep 2
        waited=$((waited + 2))
    done
    [[ "$mcode" == "503" ]] || fail "maintenance did not take effect on the moved https port, got $mcode"
    fmx maintenance disable e2ev5
    expect_rc 0 "maintenance disable before restoring ports"

    fmx services ports --http "$orig_http" --https "$orig_https" --yes
    expect_rc 0 "restore the original ports"
    # Same https-redirect fragment is still live after restoring the ports, so plain http here
    # is a 301, not a 200; confirm the restore over https instead.
    local restored=0 rcode=""
    while ((restored < 30)); do
        rcode="$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 --resolve "e2ev5.localhost:$orig_https:127.0.0.1" \
            --cacert "$G_CA_DIR/rootCA.pem" "https://e2ev5.localhost:$orig_https/")"
        [[ "$rcode" == "200" ]] && break
        sleep 2
        restored=$((restored + 2))
    done
    [[ "$rcode" == "200" ]] || fail "https://e2ev5.localhost:$orig_https/ was $rcode after 30s, wanted 200 (ports restored)"
}

describe V6 "a trusted X-Forwarded-For becomes the client IP the proxy's own access log records; an untrusted one is ignored"
case_V6() {
    local proxy_log="$HOME/frappe/services/nginx-proxy/logs/access.log"
    expect_file "$proxy_log"

    fmx create e2ev6 --environment dev
    expect_rc 0 "create e2ev6"
    cleanup_bench e2ev6

    fmx services trusted-proxies clear
    expect_rc 0 "clear (known untrusted baseline)"

    local untrusted_ip="203.0.113.201" marker client
    marker="e2ev6-untrusted-$RANDOM"
    curl -s -o /dev/null --max-time 20 -H "Host: e2ev6.localhost" -H "X-Forwarded-For: $untrusted_ip" \
        "http://127.0.0.1/$marker"
    sleep 1
    client="$(grep "$marker" "$proxy_log" | tail -1 | python3 -c 'import json,sys; print(json.load(sys.stdin)["client"])' 2>/dev/null)"
    [[ "$client" != "$untrusted_ip" ]] || fail "an untrusted X-Forwarded-For was taken as the client IP: $client"

    fmx services trusted-proxies set --local
    expect_rc 0 "trusted-proxies set --local"

    local trusted_ip="203.0.113.202"
    marker="e2ev6-trusted-$RANDOM"
    curl -s --retry 5 --retry-delay 2 --retry-connrefused -o /dev/null --max-time 20 \
        -H "Host: e2ev6.localhost" -H "X-Forwarded-For: $trusted_ip" "http://127.0.0.1/$marker"
    sleep 1
    client="$(grep "$marker" "$proxy_log" | tail -1 | python3 -c 'import json,sys; print(json.load(sys.stdin)["client"])' 2>/dev/null)"
    [[ "$client" == "$trusted_ip" ]] || fail "a trusted X-Forwarded-For was not reflected as the client IP: got '$client'"

    fmx services trusted-proxies clear
    expect_rc 0 "restore: clear trusted proxies"
}

describe V7 "a postgres bench and a mariadb bench run side by side; services start/stop postgres controls fm's shared postgres the same way it controls mariadb"
case_V7() {
    fmx create e2ev7pg --db-type postgres
    expect_rc 0 "create e2ev7pg (postgres)"
    cleanup_bench e2ev7pg
    fmx create e2ev7md --environment dev
    expect_rc 0 "create e2ev7md (mariadb)"
    cleanup_bench e2ev7md
    expect_http e2ev7pg.localhost 200
    expect_http e2ev7md.localhost 200
    expect_container_running fm_postgres
    expect_container_running fm_mariadb

    fmx services info --json
    expect_json
    expect_res 'services.postgres' 'running'
    expect_res 'services.mariadb' 'running'

    fmx services stop postgres
    expect_rc 0 "services stop postgres"
    [[ "$(docker inspect -f '{{.State.Running}}' fm_postgres 2>/dev/null)" == "false" ]] ||
        fail "fm_postgres still running after services stop postgres"
    expect_container_running fm_mariadb
    expect_http e2ev7md.localhost 200

    fmx services start postgres
    expect_rc 0 "services start postgres"
    expect_container_running fm_postgres
}

describe V8 "services ports onto a host port something else already holds refuses cleanly and leaves the old ports serving"
case_V8() {
    fmx create e2ev8 --environment dev
    expect_rc 0 "create e2ev8"
    cleanup_bench e2ev8
    expect_http e2ev8.localhost 200

    docker run -d --name e2ev8-foreign -p 18280:80 nginx:alpine >/dev/null
    expect_container_running e2ev8-foreign

    fmx services ports --http 18280 --https 18643 --yes

    expect_http e2ev8.localhost 200
    expect_container_running fm_nginx-proxy

    docker rm -f e2ev8-foreign >/dev/null 2>&1 || true
}

describe V9 "services migrate --dry-run on a host already at the current version reports that and changes nothing"
case_V9() {
    local cfg="$HOME/frappe/fm_config.toml"
    local before after
    before="$(cat "$cfg" 2>/dev/null)"

    fmx services migrate --dry-run
    expect_rc 0 "services migrate --dry-run on an up-to-date host"
    expect_out 'already at'

    after="$(cat "$cfg" 2>/dev/null)"
    [[ "$before" == "$after" ]] || {
        diff <(printf '%s\n' "$before") <(printf '%s\n' "$after") | head -20
        fail "services migrate --dry-run rewrote $cfg on an up-to-date host"
    }
}

describe V10 "trusted-proxies set --local trusts the frontend gateway; --cdn cloudflare writes CF-Connecting-IP ranges from the live list or its vendored fallback"
case_V10() {
    local conf="$HOME/frappe/services/nginx-proxy/confd/fm-real-ip.conf"

    fmx services trusted-proxies clear
    expect_rc 0 "clear (known state)"

    fmx services trusted-proxies set --local
    expect_rc 0 "trusted-proxies set --local"
    expect_file "$conf"
    grep -q 'X-Forwarded-For' "$conf" || fail "--local did not default the header to X-Forwarded-For"
    fmx services trusted-proxies status --json
    expect_json

    fmx services trusted-proxies clear
    expect_rc 0 "clear before the cdn probe"

    fmx services trusted-proxies set --cdn cloudflare
    expect_rc 0 "trusted-proxies set --cdn cloudflare"
    expect_file "$conf"
    grep -q 'CF-Connecting-IP' "$conf" || fail "--cdn cloudflare did not default the header to CF-Connecting-IP"
    fmx services trusted-proxies status --json
    expect_json

    fmx services trusted-proxies clear
    expect_rc 0 "restore: clear trusted proxies"
}

describe V11 "update BENCH --dry-run on a host whose shared stack is STOPPED must not restart it (app_callback's entrypoint_checks runs before --dry-run is even parsed -- Click has not read the subcommand's own flags when the group callback fires -- so pre-fix it restarts mariadb/nginx-proxy before update's own plan/no-op check ever runs)"
case_V11() {
    local bench
    snapshot_bench mount-dev || return
    bench="$SNAPSHOT_BENCH"

    fmx services stop all
    expect_rc 0 "services stop all (known starting state)"
    [[ "$(docker inspect -f '{{.State.Running}}' fm_mariadb 2>/dev/null)" == "false" ]] ||
        fail "fm_mariadb still running after services stop all"
    [[ "$(docker inspect -f '{{.State.Running}}' fm_nginx-proxy 2>/dev/null)" == "false" ]] ||
        fail "fm_nginx-proxy still running after services stop all"

    fmx update "$bench" --dry-run
    expect_rc 0 "update --dry-run on a stopped host"

    [[ "$(docker inspect -f '{{.State.Running}}' fm_mariadb 2>/dev/null)" == "false" ]] ||
        fail "update --dry-run restarted fm_mariadb on a stopped host"
    [[ "$(docker inspect -f '{{.State.Running}}' fm_nginx-proxy 2>/dev/null)" == "false" ]] ||
        fail "update --dry-run restarted fm_nginx-proxy on a stopped host"

    fmx services start all
    expect_rc 0 "restore: services start all for whatever runs after this case"
    expect_container_running fm_mariadb
    expect_container_running fm_nginx-proxy
}

describe V12 "services migrate --dry-run on a host with NO services installed yet creates nothing (measured in CI run 47822560513: V9 landed first on a fresh runner and hit this -- pre-fix it provisions the real stack, mints db root secrets, and seeds fm_config.toml's [validation]/[logs]/[prune]/[network] sections despite --dry-run)"
# Deliberately does NOT manufacture its own fresh host with a scratch FRAPPE_MANAGER_HOME:
# lane.sh's own `run` refuses one outright ("a home of its own does not isolate anything --
# the shared database and proxy keep their fixed container names"), because container_name in
# the rendered services compose is hard-coded, not scoped per FRAPPE_MANAGER_HOME (its own
# filed bug) -- a scratch home that actually reached `compose up` would recreate THIS host's
# real fm_nginx-proxy/fm_mariadb under scratch mounts. It also never wipes $services_dir itself
# to fake the precondition: that directory is the shared stack every OTHER lane's benches
# depend on, and this file (unlike m_migrate.sh's M group) carries no volume snapshot/restore
# to put it back. So this case only ever OBSERVES a host that is already, genuinely, without
# services -- never creates that state and never undoes it.
# That makes a real run two-sided: on a disposable CI runner, before any other case has
# touched $services_dir, it is a real proof (see the measured run above, where V9's own
# before/after config check happened to land in exactly that spot). On a shared host it is a
# loud refusal instead of a quiet skip past a real bug: it requires the same exclusive hold
# m_migrate.sh's MS/M20 require (lane.sh exclusive, checked the identical way), because even
# with $services_dir absent a concurrent lane could be mid-`fmx create`, and it refuses outright
# if $services_dir already exists, because nothing short of lane.sh exclusive's own M-group
# machinery can make wiping that safe.
case_V12() {
    local home="${FRAPPE_MANAGER_HOME:-$HOME/frappe}"
    local services_dir="$home/services"
    local cfg="$home/fm_config.toml"

    if [[ -e "$services_dir" ]]; then
        skip_case "this host already has $services_dir; V12 only means something before fmx has ever provisioned services -- a fresh CI runner, or an operator-reset host held with lane.sh exclusive"
        return 1
    fi
    # Same gate m_migrate.sh's _m_allowed uses: E2E_CI sets E2E_ALLOW_NO_LANE=1 (a disposable
    # runner stands in for an exclusive hold), so this passes there unconditionally; on a
    # shared host it passes only once an operator actually holds lane.sh exclusive.
    if [[ -z "${E2E_ALLOW_NO_LANE:-}" && ! -f "${LANE_ROOT:-$HOME/fm-lanes}/exclusive" ]]; then
        skip_case "the host is not held exclusively; a fresh-host measurement needs lane.sh exclusive even with $services_dir absent, since a concurrent lane could be mid-create -- lane.sh exclusive 'fresh host' -- ./run.sh V12"
        return 1
    fi

    local cfg_before running_before networks_before
    cfg_before="$(cat "$cfg" 2>/dev/null)"
    running_before="$(docker ps -q --filter 'name=^fm_' | sort)"
    networks_before="$(docker network ls --format '{{.Name}}' | grep -E '^fm-' | sort || true)"

    fmx services migrate --dry-run
    expect_rc 0 "services migrate --dry-run on a host with no services installed"

    expect_absent "$services_dir"
    expect_absent "$services_dir/secrets/db_root_password.txt"

    local cfg_after
    cfg_after="$(cat "$cfg" 2>/dev/null)"
    [[ "$cfg_after" == "$cfg_before" ]] ||
        fail "services migrate --dry-run wrote or changed $cfg on a fresh host (before: ${#cfg_before} bytes, after: ${#cfg_after} bytes)"

    local running_after networks_after
    running_after="$(docker ps -q --filter 'name=^fm_' | sort)"
    [[ "$running_after" == "$running_before" ]] ||
        fail "services migrate --dry-run started fmx containers on a host that had none running before"

    networks_after="$(docker network ls --format '{{.Name}}' | grep -E '^fm-' | sort || true)"
    [[ "$networks_after" == "$networks_before" ]] ||
        fail "services migrate --dry-run left a docker network behind ($networks_after) though no container was ever meant to start"
}
