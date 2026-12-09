#!/usr/bin/env bash
# Group W -- the flags the flag-gap sweep (agent://E2eFlagGapMatrix) ranked as having a real
# host effect and zero e2e: `services ports --bind`, `delete --delete-baked-images`,
# `self update-images --check`, `ssl add --wait-for-dns`, and `stop --drain`/`--no-drain`.
# `self upgrade`'s own never-downgrades effect is already pinned by K6 (k_output.sh) and plain
# `self update-images` (pull, idempotent) by A5 (a_install.sh); neither is repeated here.
# `ssl add --skip-dns-check` is already exercised by G7 (g_ssl.sh); W4 below closes the other
# half of that same pair, --wait-for-dns, which G7 deliberately left out as unbounded. W5
# mirrors U6's (u_update_restart.sh) job-draining technique for `stop`, whose own D5 was
# deleted for asserting wording instead of the real wait/interrupt.

# _w5_enqueue_and_wait <bench> <seconds> <budget> -- enqueues a sleep job and waits for it to
# show in-flight, same as _u_wait_job_started, but retries the enqueue once on a shared,
# multi-tenant host: the job itself is real either way, this only tolerates a worker whose
# first poll cycle after a restore/restart lands just outside the budget under load, not a
# wrong assertion about drain.
_w5_enqueue_and_wait() {
    local bench="$1" seconds="$2" budget="$3" attempt
    for attempt in 1 2; do
        _u_enqueue_sleep_job "$bench" "$seconds"
        _u_wait_job_started "$bench" "$budget" && return 0
        log "  $(c_dim "attempt $attempt: the ${seconds}s job never showed as in-flight, retrying the enqueue")"
    done
    return 1
}

describe W1 "services ports --bind only publishes the proxy on that address; the bound port still serves, and a routable non-loopback address on the same host is refused"
case_W1() {
    fmx services info --json
    expect_json
    local orig_http orig_https orig_bind
    orig_http="$(_json_field proxy ports http)"
    orig_https="$(_json_field proxy ports https)"
    orig_bind="$(_json_field proxy ports bind)"
    [[ "$orig_bind" == "<missing>" ]] && orig_bind=""
    if [[ ! "$orig_http" =~ ^[0-9]+$ || ! "$orig_https" =~ ^[0-9]+$ ]]; then
        fail "could not read the current proxy ports (got http=$orig_http https=$orig_https)"
        return
    fi

    local bound_http=18280 bound_https=18643
    fmx services ports --http "$bound_http" --https "$bound_https" --bind 127.0.0.1 --yes
    expect_rc 0 "services ports --bind 127.0.0.1"

    # The real, docker-level fact --bind buys: NOT a config file saying so, the actual published
    # address the daemon is listening the container on.
    local mapping
    mapping="$(docker port fm_nginx-proxy 2>/dev/null)"
    [[ "$mapping" == *"127.0.0.1:${bound_http}"* ]] ||
        fail "docker port fm_nginx-proxy does not show the http port bound to 127.0.0.1: $mapping"
    [[ "$mapping" == *"127.0.0.1:${bound_https}"* ]] ||
        fail "docker port fm_nginx-proxy does not show the https port bound to 127.0.0.1: $mapping"
    [[ "$mapping" != *"0.0.0.0:${bound_http}"* ]] ||
        fail "the http port is ALSO published on every interface despite --bind: $mapping"

    fmx create e2ew1 --environment dev
    expect_rc 0 "create e2ew1 on the bound ports"
    cleanup_bench e2ew1
    local loop_code
    loop_code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 -H 'Host: e2ew1.localhost' "http://127.0.0.1:${bound_http}/")"
    [[ "$loop_code" == "200" ]] || fail "e2ew1 did not serve over the bound loopback port, got $loop_code"

    # The whole point of --bind (docs/guides/hosting.md, concepts/web-serving.md): the SAME
    # request against a routable, non-loopback address on this host must be refused.
    local host_ip
    host_ip="$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p')"
    if [[ -n "$host_ip" && "$host_ip" != 127.* ]]; then
        local outside_code
        outside_code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 --connect-timeout 3 \
            -H 'Host: e2ew1.localhost' "http://${host_ip}:${bound_http}/" 2>/dev/null)"
        [[ "$outside_code" != "200" ]] ||
            fail "e2ew1 answered 200 on this host's routable address ${host_ip}:${bound_http} despite --bind 127.0.0.1"
    else
        log "  $(c_dim "no routable non-loopback address found on this host; skipped the external-refusal probe")"
    fi

    # Restore: an explicit bind value every time (even empty), never an omitted --bind -- apply_proxy_ports
    # (services.py) falls back to whatever bind is ALREADY on disk when the CLI's own value is
    # unset, so leaving --bind off here would not reopen every interface the way it looks like it should.
    fmx services ports --http "$orig_http" --https "$orig_https" --bind "$orig_bind" --yes
    expect_rc 0 "restore the original ports/bind"
    if [[ -z "$orig_bind" ]]; then
        mapping="$(docker port fm_nginx-proxy 2>/dev/null)"
        [[ "$mapping" == *"0.0.0.0:${orig_http}"* ]] ||
            fail "restoring with an explicit empty --bind did not reopen every interface: $mapping"
    fi
}

describe W2 "delete --delete-baked-images removes the image this bench alone owns, and leaves a neighbour's shared image and its nginx companion untouched"
case_W2() {
    local owner=e2ew2owner share=e2ew2share sole=e2ew2sole
    local shared_tag="localhost/fm-e2e-matrix/w2-shared:$(date +%s)"
    local shared_nginx="${shared_tag%:*}-nginx:${shared_tag##*:}"
    local sole_tag="localhost/fm-e2e-matrix/w2-sole:$(date +%s)"
    local sole_nginx="${sole_tag%:*}-nginx:${sole_tag##*:}"

    # Measured on a slow CI runner (190.log): create ~3.5min, the first bake ~5.25min,
    # create onto the shared image ~2.8min, the second create ~3.8min, its bake ~6.1min --
    # together well past the 20min default case deadline before delete/assert even starts.
    _case_extend_hang 10
    fmx create "$owner" --environment dev
    expect_rc 0 "create $owner (the bench the shared image is baked from)"
    cleanup_bench "$owner"
    _case_extend_hang 15
    fmx bake "$owner" --app-image "$shared_tag" --source workspace
    expect_rc 0 "bake $shared_tag from $owner"
    docker image inspect "$shared_tag" >/dev/null 2>&1 || fail "$shared_tag was not built"
    docker image inspect "$shared_nginx" >/dev/null 2>&1 || fail "$shared_nginx (nginx companion) was not built"

    # A second bench deployed onto the SAME image: this is the neighbour _baked_images (delete.py)
    # must find via bench_config.toml's [deployments].current.app_image before it ever touches a tag.
    _case_extend_hang 10
    fmx create "$share" --runtime image --app-image "$shared_tag" --environment dev
    expect_rc 0 "create $share onto the shared image"
    cleanup_bench "$share"
    expect_http_until "${share}.localhost" 200

    fmx delete "$owner" --delete-baked-images --delete-fm-managed-db --yes
    expect_rc 0 "delete $owner --delete-baked-images"
    expect_absent "$HOME/frappe/benches/$owner"
    docker image inspect "$shared_tag" >/dev/null 2>&1 ||
        fail "$shared_tag was removed even though $share still deploys it"
    docker image inspect "$shared_nginx" >/dev/null 2>&1 ||
        fail "$shared_nginx was removed even though $share still deploys its app image"
    expect_container_running "fm__${share}__frappe"

    # A second, dedicated image with no neighbour at all: --delete-baked-images must actually
    # remove it, not just report that it would.
    _case_extend_hang 10
    fmx create "$sole" --environment dev
    expect_rc 0 "create $sole (sole owner of its own image)"
    cleanup_bench "$sole"
    _case_extend_hang 15
    fmx bake "$sole" --app-image "$sole_tag" --source workspace
    expect_rc 0 "bake $sole_tag from $sole"
    docker image inspect "$sole_tag" >/dev/null 2>&1 || fail "$sole_tag was not built"

    fmx delete "$sole" --delete-baked-images --delete-fm-managed-db --yes
    expect_rc 0 "delete $sole --delete-baked-images"
    expect_absent "$HOME/frappe/benches/$sole"
    docker image inspect "$sole_tag" >/dev/null 2>&1 &&
        fail "$sole_tag still exists after deleting its sole owner with --delete-baked-images"
    docker image inspect "$sole_nginx" >/dev/null 2>&1 &&
        fail "$sole_nginx still exists after deleting its sole owner with --delete-baked-images"

    # $share is the last thing keeping $shared_tag alive; take it, and the image, down ourselves --
    # generic cleanup never passes --delete-baked-images (b_create.sh's own convention), and a 2nd
    # bake's worth of image left behind is exactly the disk leak the matrix floor exists to catch.
    fmx delete "$share" --delete-baked-images --delete-fm-managed-db --yes
    expect_rc 0 "delete $share --delete-baked-images (last reference to the shared image)"
    docker rmi -f "$shared_tag" "$shared_nginx" >/dev/null 2>&1 || true
}

describe W3 "self update-images --check reports without pulling: the local image set is byte-for-byte unchanged"
case_W3() {
    local before after
    before="$(docker images --format '{{.Repository}}:{{.Tag}} {{.ID}}' | sort)"

    fmx self update-images --check
    expect_rc 0 "self update-images --check"

    after="$(docker images --format '{{.Repository}}:{{.Tag}} {{.ID}}' | sort)"
    [[ "$before" == "$after" ]] || fail "self update-images --check changed the local image set"
}

describe W4 "ssl add --standalone --wait-for-dns polls the live resolver on its own real 30s/300s schedule before giving up -- the other half of G7's pair, which only covered --skip-dns-check"
case_W4() {
    local domain="e2ew4.invalid" cname="delegate.e2ew4.invalid"
    local confpath="$HOME/frappe/services/nginx-proxy/confd/zz-fm-standalone-${domain}.conf"

    # Baseline: one real DNS query against a CNAME that can never exist fails within seconds.
    # This is the floor --wait-for-dns is measured against below.
    local t0 t1 baseline_elapsed
    t0=$(date +%s)
    fmx_t 30 ssl add "$domain" --standalone --challenge dns01 --cname "$cname"
    t1=$(date +%s)
    baseline_elapsed=$((t1 - t0))
    expect_rc 1 "dns01 cname check, no wait flag, delegation cannot resolve"
    expect_absent "$confpath"
    (( baseline_elapsed < 25 )) ||
        fail "the unflagged DNS check took ${baseline_elapsed}s; expected one fast query, not a wait"

    # --wait-for-dns polls every 30s for up to 300s (frappe_manager/ssl_manager/dns_validator.py,
    # hard-coded, not a CLI knob) before giving up. There is no DNS infrastructure this host can
    # stand up to make a CNAME actually propagate mid-test, so the one real effect provable here
    # is the poll itself: the wall clock it actually spends talking to the live resolver, not a
    # mocked/instant refusal.
    t0=$(date +%s)
    fmx_t 340 ssl add "$domain" --standalone --challenge dns01 --cname "$cname" --wait-for-dns
    t1=$(date +%s)
    local wait_elapsed=$((t1 - t0))
    expect_rc 1 "--wait-for-dns gives up once its own 300s budget runs out"
    expect_absent "$confpath"
    (( wait_elapsed >= 270 )) ||
        fail "--wait-for-dns returned after ${wait_elapsed}s (baseline alone took ${baseline_elapsed}s); expected it to poll for close to 300s before giving up"
    (( wait_elapsed < 330 )) ||
        fail "--wait-for-dns took ${wait_elapsed}s, past its own 300s budget plus a cleanup margin"
}

describe W5 "stop's drain gate: the default --drain run waits out a short in-flight job before stopping; --no-drain stops immediately and cuts a longer one short"
case_W5() {
    local bench cfg
    snapshot_bench mount-dev || return
    bench="$SNAPSHOT_BENCH"
    cfg="$(_b_bench_root "$bench")/bench_config.toml"
    # Long enough that neither stop call below ever hits the abort-on-timeout arm (that is a
    # different contract: "wait, then refuse" vs the "wait, then actually stop" proven here).
    _ef_toml_set_str "$cfg" workers.drain_timeout "60"

    _w5_enqueue_and_wait "$bench" 8 60 || fail "the 8s job never showed as in-flight on redis-queue"

    local t0 t1 drain_elapsed
    t0=$(date +%s)
    fmx stop "$bench"
    t1=$(date +%s)
    drain_elapsed=$((t1 - t0))
    expect_rc 0 "stop (default --drain) on a bench with an 8s job in flight"
    [[ "$(docker inspect -f '{{.State.Running}}' "fm__${bench}__frappe" 2>/dev/null)" == "false" ]] ||
        fail "fm__${bench}__frappe is still running after stop"
    # The real effect of waiting rather than cutting: the call takes real wall-clock time, not
    # the sub-second a plain stop (or --no-drain) would. _u_wait_job_started's own 2s poll
    # granularity means several seconds of the 8s were already gone before this timer started.
    (( drain_elapsed >= 4 )) ||
        fail "stop --drain returned after only ${drain_elapsed}s with an 8s job in flight; expected it to wait the job out"
    (( drain_elapsed < 40 )) ||
        fail "stop --drain took ${drain_elapsed}s; expected it to finish once the 8s job did, not stall"

    fmx start "$bench"
    expect_rc 0 "start to bring the bench back for the --no-drain half"
    expect_http_until "${bench}.localhost" 200

    # A longer budget than the first job's: that one started right after snapshot_bench's own
    # restore (already warmed up by its own reachability check); this one follows a full stop
    # tearing every worker container down and a fresh start, which measurably takes longer
    # before a worker is actually polling the queue, not just before nginx answers.
    _w5_enqueue_and_wait "$bench" 30 90 || fail "the 30s job never showed as in-flight on redis-queue"

    t0=$(date +%s)
    fmx stop "$bench" --no-drain
    t1=$(date +%s)
    local nodrain_elapsed=$((t1 - t0))
    expect_rc 0 "stop --no-drain on a bench with a 30s job in flight"
    [[ "$(docker inspect -f '{{.State.Running}}' "fm__${bench}__frappe" 2>/dev/null)" == "false" ]] ||
        fail "fm__${bench}__frappe is still running after stop --no-drain"
    # The contrast that proves --no-drain actually cuts the job instead of waiting for it: this
    # stop finishes well short of the 30s the job needed, unlike the drained stop above. The
    # floor is not tight against 30s -- stopping 8 containers (bench + workers + redis tiers)
    # has its own real teardown time (measured 17s on a loaded host) that has nothing to do with
    # the job; 25s still leaves no room for "it waited the job out".
    (( nodrain_elapsed < 25 )) ||
        fail "stop --no-drain took ${nodrain_elapsed}s against a 30s job; expected it to interrupt rather than wait"

    fmx start "$bench"
    expect_rc 0 "start to leave the bench running for whatever runs next"
    expect_http_until "${bench}.localhost" 200
}

