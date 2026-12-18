#!/usr/bin/env bash
# Group Z -- the day-to-day operator surface (maintenance, domain, ssl, auth, tools, logs,
# prune, restart shapes, update flags), ported onto a PROD image bench: agent://ImageLifecycleCoverage
# found every one of these running only on a mount bench, with image-PROD touched by exactly
# one unrelated case (X2). Every case below asserts a REAL effect only -- container identity or
# state, a file in a bind mount, the proxy actually answering -- never an exit code or a JSON
# shape on its own (AGENTS.md R21: "e2e asserts only real effects ... decisions go in unit
# tests"). `expect_rc 0 ... || return` is scaffolding (bail out of a case whose setup failed),
# not the assertion the case exists to make.
#
# Reuses s_restart_deploy.sh/x_switch_combos.sh's EF_APP_IMAGE/_ef_ensure_baked_image and
# g_ssl.sh's G_SSL_DIR/G_CA_DIR/_https_probe -- every case file is sourced into one process, so
# these names are already shared.

describe Z40 "stop/start/restart survive a cycle on a PROD image bench; restart --recreate really replaces the frappe container, a plain restart does not"
case_Z40() {
    local bench frappe
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    frappe="fm__${bench}__frappe"
    expect_http "${bench}.localhost" 200

    fmx stop "$bench"
    expect_rc 0 "stop" || return
    [[ "$(docker inspect -f '{{.State.Running}}' "$frappe" 2>/dev/null)" == "false" ]] ||
        fail "frappe container still running after stop"

    fmx start "$bench"
    expect_rc 0 "start" || return
    expect_container_running "$frappe"
    expect_http_until "${bench}.localhost" 200

    local id_before id_after_plain id_after_recreate
    id_before="$(docker inspect -f '{{.Id}}' "$frappe" 2>/dev/null)"

    fmx restart "$bench"
    expect_rc 0 "restart" || return
    id_after_plain="$(docker inspect -f '{{.Id}}' "$frappe" 2>/dev/null)"
    [[ "$id_after_plain" == "$id_before" ]] ||
        fail "a plain restart replaced the frappe container ($id_before -> $id_after_plain); prod restarts its web program through supervisor, not a recreate"
    expect_http_until "${bench}.localhost" 200

    fmx restart "$bench" --recreate
    expect_rc 0 "restart --recreate" || return
    id_after_recreate="$(docker inspect -f '{{.Id}}' "$frappe" 2>/dev/null)"
    [[ "$id_after_recreate" != "$id_after_plain" ]] ||
        fail "restart --recreate left the frappe container's id unchanged ($id_after_plain)"
    expect_http_until "${bench}.localhost" 200
}

describe Z41 "restart --recreate --force --service frappe replaces only the named service's container on a PROD image bench"
case_Z41() {
    local bench frappe nginx frappe_before frappe_after
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    frappe="fm__${bench}__frappe"
    nginx="fm__${bench}__nginx"
    expect_http "${bench}.localhost" 200

    frappe_before="$(docker inspect -f '{{.Id}}' "$frappe" 2>/dev/null)"

    fmx restart "$bench" --recreate --force --service frappe
    expect_rc 0 "restart --recreate --force --service frappe" || return

    frappe_after="$(docker inspect -f '{{.Id}}' "$frappe" 2>/dev/null)"
    [[ "$frappe_after" != "$frappe_before" ]] ||
        fail "restart --recreate --service frappe left the frappe container's id unchanged"
    expect_container_running "$nginx"
    expect_http_until "${bench}.localhost" 200
}

describe Z42 "maintenance enable/disable really gates a PROD image bench's proxy: 503 while on, 200 once cleared"
case_Z42() {
    local bench
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    expect_http "${bench}.localhost" 200

    fmx maintenance enable "$bench" --yes
    expect_rc 0 "maintenance enable" || return
    expect_http_until "${bench}.localhost" 503

    fmx maintenance disable "$bench"
    expect_rc 0 "maintenance disable" || return
    expect_http_until "${bench}.localhost" 200
}

describe Z43 "domain add on a PROD image bench makes the alias answer through the proxy; domain remove really stops it"
case_Z43() {
    local bench alias_host code waited
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    alias_host="alias.${bench}.e2e"
    expect_http "${bench}.localhost" 200

    fmx domain add "$bench" "$alias_host"
    expect_rc 0 "domain add $alias_host" || return
    expect_http_until "$alias_host" 200

    fmx domain remove "$bench/$alias_host"
    expect_rc 0 "domain remove $alias_host" || return
    waited=0
    while ((waited < 30)); do
        code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 -H "Host: $alias_host" "http://127.0.0.1/")"
        [[ "$code" != "200" ]] && break
        sleep 2
        waited=$((waited + 2))
    done
    [[ "$code" != "200" ]] || fail "http://$alias_host still returned 200 after domain remove"
}

describe Z44 "ssl add --dev issues and renews a certificate nginx actually serves on a PROD image bench"
case_Z44() {
    local bench ca
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    ca="$G_CA_DIR/rootCA.pem"
    expect_http_until "${bench}.localhost" 200

    fmx_t 30 ssl add "$bench/$bench.localhost" --dev
    expect_rc 0 "ssl add --dev" || return
    expect_file "$G_SSL_DIR/dev/$bench.localhost/fullchain.pem"
    expect_file "$G_SSL_DIR/dev/$bench.localhost/key.pem"
    expect_file "$ca"
    _https_probe "$bench.localhost" "200" "image-prod" --cacert "$ca"

    fmx_t 30 ssl renew "$bench/$bench.localhost" --force
    expect_rc 0 "ssl renew --force" || return
    _https_probe "$bench.localhost" "200" "image-prod after renew" --cacert "$ca"

    fmx ssl remove "$bench/$bench.localhost" --yes
    expect_rc 0 "ssl remove" || return
    expect_absent "$G_SSL_DIR/dev/$bench.localhost"
    expect_http_until "$bench.localhost" 200
}

describe Z45 "fmx logs on a PROD image bench prints the bench's own web.log/web.error.log content, not a synthesized summary"
case_Z45() {
    local bench log_dir after
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    log_dir="$HOME/frappe/benches/$bench/workspace/frappe-bench/logs"
    expect_http_until "${bench}.localhost" 200
    expect_file "$log_dir/web.log"

    fmx logs "$bench"
    expect_rc 0 "logs" || return
    [[ -n "$FM_STDOUT" ]] || fail "fmx logs printed no lines"
    expect_out 'Listening at:'

    after="$(cat "$log_dir/web.error.log" 2>/dev/null; cat "$log_dir/web.log" 2>/dev/null)"
    [[ "$after" == *"$FM_STDOUT"* ]] ||
        fail "fmx logs printed lines the bench's own log files on disk do not contain"
}

describe Z46 "prune --only releases on a PROD image bench really removes a pruned-out release image, keeps the current/previous ones, and keeps a nginx companion a SECOND bench's current deployment still names (prune.py:~280, deploy_orchestrator.py prune_releases)"
case_Z46() {
    local bench ts img1 img2 img3 shared_nginx neighbour
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    expect_http_until "${bench}.localhost" 200

    ts="$(date +%s)"
    img1="${EF_APP_IMAGE%:*}:z46a-$ts"
    img2="${EF_APP_IMAGE%:*}:z46b-$ts"
    img3="${EF_APP_IMAGE%:*}:z46c-$ts"
    # img1's own companion, distinct from every other release here: the ONLY thing that can
    # protect it once img1 is pruned out is another bench's config, never a same-bench kept row.
    shared_nginx="${EF_NGINX_IMAGE%:*}:z46shared-$ts"
    docker tag "$EF_APP_IMAGE" "$img1"
    docker tag "$EF_APP_IMAGE" "$img2"
    docker tag "$EF_APP_IMAGE" "$img3"
    docker tag "$EF_NGINX_IMAGE" "$shared_nginx"

    # Measured on a slow runner (329.log): switch 1 (restore+tag+switch) ~8.5min, switch 2
    # and 3 ~5.4min each, the neighbour create ~4.2min -- three rolling switches plus a create
    # alone eat more than the 20min default case deadline before prune/assert even runs.
    _case_extend_hang 15
    fmx switch "$bench" "$img1" --nginx-image "$shared_nginx" --no-migrate
    expect_rc 0 "switch to img1 (release 1, nginx pinned to the tag a second bench will also run)" ||
        { docker rmi -f "$img1" "$img2" "$img3" "$shared_nginx" >/dev/null 2>&1; return; }
    _case_extend_hang 10
    fmx switch "$bench" "$img2" --no-migrate
    expect_rc 0 "switch to img2 (release 2, becomes 'previous')" ||
        { docker rmi -f "$img1" "$img2" "$img3" "$shared_nginx" >/dev/null 2>&1; return; }
    _case_extend_hang 10
    fmx switch "$bench" "$img3" --no-migrate
    expect_rc 0 "switch to img3 (release 3, becomes 'current')" ||
        { docker rmi -f "$img1" "$img2" "$img3" "$shared_nginx" >/dev/null 2>&1; return; }
    expect_http_until "${bench}.localhost" 200

    # A second bench deployed with img1's nginx companion, then stopped: nothing live holds the
    # image any more, so a plain `docker rmi` would succeed -- only fmx's own neighbour scan
    # (reading this bench's config) can still keep it.
    neighbour="${LANE_PREFIX}z46nbr"
    _case_extend_hang 10
    fmx create "$neighbour" --runtime image --app-image "$EF_APP_IMAGE" --nginx-image "$shared_nginx" --environment dev
    expect_rc 0 "create a second bench deployed with img1's nginx companion" ||
        { docker rmi -f "$img1" "$img2" "$img3" "$shared_nginx" >/dev/null 2>&1; return; }
    cleanup_bench "$neighbour"
    fmx stop "$neighbour" --no-drain
    expect_rc 0 "stop the neighbour bench so nothing holds shared_nginx live when prune runs"

    fmx prune "$bench" --only releases --keep-releases 1 --yes
    expect_rc 0 "prune --only releases --keep-releases 1" ||
        { docker rmi -f "$img1" "$img2" "$img3" "$shared_nginx" >/dev/null 2>&1; return; }

    docker image inspect "$img1" >/dev/null 2>&1 &&
        fail "prune --only releases --keep-releases 1 left the pruned-out img1 tag on disk"
    docker image inspect "$img2" >/dev/null 2>&1 ||
        fail "prune removed img2, which is still the bench's recorded 'previous' image"
    docker image inspect "$img3" >/dev/null 2>&1 ||
        fail "prune removed img3, which is the bench's currently deployed image"
    docker image inspect "$shared_nginx" >/dev/null 2>&1 ||
        fail "prune removed $shared_nginx, which the second (stopped) bench's current deployment still names"
    expect_http "${bench}.localhost" 200

    docker rmi -f "$img2" "$img3" "$shared_nginx" >/dev/null 2>&1
}

describe Z47 "auth enable --web really gates a PROD image bench behind basic auth (401); auth disable lifts it (200)"
case_Z47() {
    local bench
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    expect_http "${bench}.localhost" 200

    fmx auth enable "$bench" --web --insecure --user u --password p
    expect_rc 0 "auth enable --web --insecure" || return
    expect_http_until "${bench}.localhost" 401

    fmx auth disable "$bench"
    expect_rc 0 "auth disable" || return
    expect_http_until "${bench}.localhost" 200
}

describe Z48 "tools enable on a PROD image bench makes adminer actually answer through the proxy"
case_Z48() {
    local bench
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    expect_http "${bench}.localhost" 200

    fmx tools enable "$bench"
    expect_rc 0 "tools enable" || return
    expect_container_running "fm__${bench}__adminer"
    expect_http_until "${bench}.localhost" 200 /adminer/
}

describe Z49 "update --upload-limit, --restart-policy and --reconfigure-supervisor each land on the running containers of a PROD image bench"
case_Z49() {
    local bench frappe conf_file
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    frappe="fm__${bench}__frappe"
    expect_http_until "${bench}.localhost" 200

    # --upload-limit: the per-site nginx fragment this bench's own proxy includes really
    # carries the new value (site.py:2314, custom/<site>/upload-limit.conf).
    conf_file="$HOME/frappe/benches/$bench/configs/nginx/conf/custom/${bench}.localhost/upload-limit.conf"
    fmx update "$bench" --upload-limit 77M --yes
    expect_rc 0 "update --upload-limit 77M" || return
    expect_file "$conf_file"
    grep -qi 'client_max_body_size 77m;' "$conf_file" ||
        fail "$conf_file does not carry the new 77M limit: $(cat "$conf_file" 2>/dev/null)"

    # --restart-policy: Docker cannot change a running container's restart policy in place
    # (update_plan.py: "the whole project is recreated"), so the frappe container itself must
    # come back up actually carrying it.
    fmx update "$bench" --restart-policy on-failure --yes
    expect_rc 0 "update --restart-policy on-failure" || return
    local policy
    policy="$(docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' "$frappe" 2>/dev/null)"
    [[ "$policy" == "on-failure" ]] || fail "frappe container's restart policy is '$policy', wanted on-failure"
    expect_http_until "${bench}.localhost" 200

    # --reconfigure-supervisor restarts the supervisor-managed web program IN PLACE
    # (restart_web_containers_services(use_container_restart=False) -> restart_supervisor_service),
    # never a container recreate: the container's own id must survive while the gunicorn
    # process underneath it is actually new.
    local container_before container_after pids_before pids_after
    container_before="$(docker inspect -f '{{.Id}}' "$frappe" 2>/dev/null)"
    pids_before="$(docker exec "$frappe" sh -c 'for p in /proc/[0-9]*; do grep -qaE "gunicorn" "$p/cmdline" 2>/dev/null && printf "%s " "${p#/proc/}"; done' 2>/dev/null)"

    fmx update "$bench" --reconfigure-supervisor --yes
    expect_rc 0 "update --reconfigure-supervisor" || return

    container_after="$(docker inspect -f '{{.Id}}' "$frappe" 2>/dev/null)"
    [[ "$container_after" == "$container_before" ]] ||
        fail "--reconfigure-supervisor recreated the frappe container instead of restarting the program inside it"
    pids_after="$(docker exec "$frappe" sh -c 'for p in /proc/[0-9]*; do grep -qaE "gunicorn" "$p/cmdline" 2>/dev/null && printf "%s " "${p#/proc/}"; done' 2>/dev/null)"
    [[ -n "$pids_after" ]] || fail "no gunicorn process found in the frappe container after --reconfigure-supervisor"
    [[ "$pids_after" != "$pids_before" ]] ||
        fail "--reconfigure-supervisor did not actually restart the gunicorn process (same pid set: $pids_before)"
    # gunicorn's pid was already new (checked above) but the site still answered 502 for the
    # full default 30s here (329.log: FAIL Z49 611s) -- the earlier --restart-policy recreate
    # took ~144s wall-clock to come back up on this same loaded runner (18:24:07 recreate ->
    # 18:26:31 next command), so give this lighter in-place restart a deadline past that measured baseline.
    expect_http_until "${bench}.localhost" 200 / 180
}
