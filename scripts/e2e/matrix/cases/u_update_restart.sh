#!/usr/bin/env bash
# Group U -- `fmx update`'s reconfigure/sync arms and `fmx restart`'s scope/care flags, proven on
# a RUNNING bench: the rendered file is not the claim, the live container or process reading it
# is. Reuses b_create.sh's external-mariadb helpers/env vars, e_deploy.sh's `_ef_fm_py`/
# `_ef_toml_set_str`, and c_lifecycle.sh's `_c_wait_http`.

# _u_proc_count <bench> <service> <pattern> -- how many /proc/*/cmdline entries contain PATTERN
# inside SERVICE's container. Not ps/pgrep: the frappe image ships psmisc (fuser/killall/
# pstree), not procps, so neither is guaranteed to exist. The probe's own shell and grep carry
# PATTERN in their cmdline, so a cmdline naming /proc/ or starting with grep is skipped.
_u_proc_count() {
    local bench="$1" service="$2" pattern="$3" quoted script
    quoted=$(printf '%q' "$pattern")
    script='n=0; for p in /proc/[0-9]*/cmdline; do c=$( { tr "\0" " " <"$p"; } 2>/dev/null ); case "$c" in *"/proc/"*|grep\ *) continue;; esac; printf "%s" "$c" | grep -qF -- '"$quoted"' && n=$((n+1)); done; echo $n'
    # Redirected: under E2E_CI, fmx() itself echoes $FM_OUT to stdout for live-log visibility
    # (lib.sh _fmx_capture) -- left unredirected here, that echo lands IN the $(...) that
    # captures this function's own return value, doubling every digit the script below
    # produces (seen as a fail message quoting a stray second line: "counted 2" then a bare
    # "2"). $FM_OUT itself is unaffected: it is a plain variable assignment, set regardless of
    # where this call's stdout goes.
    fmx shell "$bench" --service "$service" -c "$script" >/dev/null
    printf '%s' "$FM_OUT" | tr -dc '0-9'
}

# _u_oldest_pid <bench> <service> <pattern> -- lowest pid among /proc entries matching PATTERN in
# SERVICE's container, or empty. The lowest pid is the longest-lived match, so a different answer
# across an action is evidence that action actually replaced the process, not just its file.
_u_oldest_pid() {
    local bench="$1" service="$2" pattern="$3" quoted script
    quoted=$(printf '%q' "$pattern")
    script='for p in /proc/[0-9]*/cmdline; do pid=${p#/proc/}; pid=${pid%/cmdline}; c=$( { tr "\0" " " <"$p"; } 2>/dev/null ); case "$c" in *"/proc/"*|grep\ *) continue;; esac; printf "%s" "$c" | grep -qF -- '"$quoted"' && echo "$pid"; done | sort -n | head -1'
    # Same double-capture risk as _u_proc_count above; see its comment.
    fmx shell "$bench" --service "$service" -c "$script" >/dev/null
    printf '%s' "$FM_OUT" | tr -d '[:space:]'
}

_u_started_at() { docker inspect -f '{{.State.StartedAt}}' "$1" 2>/dev/null; }

# _u_wait_job_started <bench> [budget=90] -- blocks until redis-queue shows an in-flight job, or
# returns 1 after the budget. 90s, not S1's 600s: mount-dev workers need no image chown, but a
# busy shared host still needs more slack than a quiet one.
_u_wait_job_started() {
    local bench="$1" budget="${2:-90}" waited=0 started=""
    while ((waited < budget)); do
        started="$(docker exec "fm__${bench}__redis-queue" sh -c \
            'for k in $(redis-cli --scan --pattern "rq:*"); do case "$k" in *wip*|*started*) redis-cli zcard "$k";; esac; done' 2>/dev/null |
            awk '{s+=$1} END {print s+0}')"
        [[ "${started:-0}" -gt 0 ]] && return 0
        sleep 2
        waited=$((waited + 2))
    done
    return 1
}

# _u_failed_depth <bench> -- total jobs sitting in any rq:failed:* registry.
_u_failed_depth() {
    docker exec "fm__${1}__redis-queue" sh -c \
        'for k in $(redis-cli --scan --pattern "rq:failed:*"); do redis-cli zcard "$k"; done' 2>/dev/null |
        awk '{s+=$1} END {print s+0}'
}

# _u_wip_member <bench> -- the MOST RECENTLY started member across every rq:wip:* registry (the
# highest-score entry: RQ's score is a future expiry timestamp, so the job started last has the
# largest one), or empty. A snapshot-restored bench can carry unrelated residue in rq:wip left
# over from its own provisioning (a scheduler-triggered job mid-flight when the snapshot was
# taken) -- the OLDEST entry would be that residue, so the LAST line of an ascending zrange,
# not the first, is the job this case just enqueued.
_u_wip_member() {
    docker exec "fm__${1}__redis-queue" sh -c \
        'for k in $(redis-cli --scan --pattern "rq:wip:*"); do redis-cli zrange "$k" 0 -1; done' 2>/dev/null |
        tail -1
}

# _u_wip_score <bench> <member> -- MEMBER's own score (RQ's execution-expiry UTC timestamp) in
# whichever rq:wip:* registry still holds it, or empty once RQ has removed it (cleaned up,
# finished, or never found). A fixed sleep estimate for "has the lease expired yet" is fragile
# against how long the restart ladder itself took to run; polling this directly is not.
_u_wip_score() {
    local bench="$1" member="$2" k score
    for k in $(docker exec "fm__${bench}__redis-queue" redis-cli --scan --pattern "rq:wip:*" 2>/dev/null); do
        score="$(docker exec "fm__${bench}__redis-queue" redis-cli zscore "$k" "$member" 2>/dev/null)"
        [[ -n "$score" ]] && { printf '%s' "$score"; return; }
    done
}

# _u_job_status <bench> <job_id> -- JOB_ID's own `status` field (started/finished/failed/...),
# or empty once the job's hash has expired (result_ttl/failure_ttl). job_id is a wip MEMBER
# with its trailing `:<execution_id>` stripped off -- RQ's StartedJobRegistry member is
# `{job_id}:{execution_id}`, and our own enqueue's job ids never contain a colon themselves
# (`<site>.localhost||<uuid4>`).
_u_job_status() {
    docker exec "fm__${1}__redis-queue" redis-cli hget "rq:job:$2" status 2>/dev/null
}

_u_enqueue_sleep_job() {
    local bench="$1" seconds="$2"
    # Not "frappe.db.sql": frappe.enqueue resolves `method` by importing everything before the
    # last dot as a MODULE, and frappe.db is a runtime attribute (frappe.local.db), not an
    # importable module, so every job died in ~25ms with ModuleNotFoundError instead of
    # sleeping. frappe.utils.background_jobs.test_job(s=...) is frappe's own dummy job for
    # exactly this: time.sleep(s) inside a real worker, a real module path.
    fmx shell "$bench" --bench-console -c \
        "import frappe; frappe.enqueue(\"frappe.utils.background_jobs.test_job\", s=$seconds, queue=\"default\", timeout=$((seconds + 30)))"
}

describe U1 "update --reconfigure-workers PICK-UP: a new custom queue and its process count land on the running bench"
# supervisord reports a just-recreated program STARTING until its startsecs pass, so counting RUNNING
# right after the recreate races it; poll until nothing is STARTING (bounded).
_u1_settled_status() {
    local bench="$1" i
    for i in $(seq 1 30); do
        fmx shell "$bench" --service u1queue-worker -c 'supervisorctl -c /opt/user/supervisord.conf status'
        grep -q 'STARTING' <<<"$FM_OUT" || return 0
        sleep 1
    done
}

case_U1() {
    local bench common_config
    snapshot_bench mount-prod || return
    bench="$SNAPSHOT_BENCH"
    common_config="$(_b_workspace "$bench")/sites/common_site_config.json"
    expect_file "$common_config"

    docker inspect "fm__${bench}__u1queue-worker" >/dev/null 2>&1 &&
        fail "u1queue-worker container exists before --reconfigure-workers ever ran"

    COMMON_CONFIG_PATH="$common_config" python3 - <<'PYEOF'
import json, os
path = os.environ["COMMON_CONFIG_PATH"]
with open(path) as fh:
    data = json.load(fh)
data["workers"] = {"u1queue": {"timeout": 60, "background_workers": 3}}
with open(path, "w") as fh:
    json.dump(data, fh)
PYEOF

    fmx update "$bench" --reconfigure-workers --yes
    expect_rc 0 "update --reconfigure-workers picks up a new custom queue"
    expect_container_running "fm__${bench}__u1queue-worker"
    grep -q 'u1queue-worker' "$(_b_bench_root "$bench")/docker-compose.workers.yml" ||
        fail "docker-compose.workers.yml does not define u1queue-worker"

    _u1_settled_status "$bench"
    expect_rc 0 "supervisorctl status inside the new worker container"
    local running
    running="$(grep -c 'RUNNING' <<<"$FM_OUT")"
    [[ "$running" -eq 3 ]] || fail "background_workers=3 should run 3 supervisor processes, counted $running"

    # Same queue, a SMALLER count: proves a follow-up reconfigure picks up a CHANGE, not just a
    # first creation.
    COMMON_CONFIG_PATH="$common_config" python3 - <<'PYEOF'
import json, os
path = os.environ["COMMON_CONFIG_PATH"]
with open(path) as fh:
    data = json.load(fh)
data["workers"]["u1queue"]["background_workers"] = 1
with open(path, "w") as fh:
    json.dump(data, fh)
PYEOF
    fmx update "$bench" --reconfigure-workers --yes
    expect_rc 0 "update --reconfigure-workers picks up a changed worker count"
    _u1_settled_status "$bench"
    expect_rc 0 "supervisorctl status after the count change"
    running="$(grep -c 'RUNNING' <<<"$FM_OUT")"
    [[ "$running" -eq 1 ]] || fail "background_workers 3->1 did not shrink the live process count (still $running)"
}

describe U2 "update --reconfigure-workers --include-default-workers/--include-custom-workers actually adds and removes the containers they name"
case_U2() {
    local bench common_config
    snapshot_bench mount-prod || return
    bench="$SNAPSHOT_BENCH"
    common_config="$(_b_workspace "$bench")/sites/common_site_config.json"

    COMMON_CONFIG_PATH="$common_config" python3 - <<'PYEOF'
import json, os
path = os.environ["COMMON_CONFIG_PATH"]
with open(path) as fh:
    data = json.load(fh)
data["workers"] = {"u2queue": {"timeout": 60}}
with open(path, "w") as fh:
    json.dump(data, fh)
PYEOF
    fmx update "$bench" --reconfigure-workers --yes
    expect_rc 0 "seed a custom worker alongside the defaults"
    expect_container_running "fm__${bench}__short-worker"
    expect_container_running "fm__${bench}__long-worker"
    expect_container_running "fm__${bench}__u2queue-worker"

    fmx update "$bench" --reconfigure-workers --no-include-default-workers --yes
    expect_rc 0 "update --no-include-default-workers drops the default workers"
    docker inspect "fm__${bench}__short-worker" >/dev/null 2>&1 &&
        fail "short-worker container still exists after --no-include-default-workers"
    docker inspect "fm__${bench}__long-worker" >/dev/null 2>&1 &&
        fail "long-worker container still exists after --no-include-default-workers"
    expect_container_running "fm__${bench}__u2queue-worker"
    grep -q 'short-worker' "$(_b_bench_root "$bench")/docker-compose.workers.yml" &&
        fail "docker-compose.workers.yml still defines short-worker after --no-include-default-workers"

    fmx update "$bench" --reconfigure-workers --yes
    expect_rc 0 "a plain --reconfigure-workers brings the defaults back"
    expect_container_running "fm__${bench}__short-worker"
    expect_container_running "fm__${bench}__long-worker"

    fmx update "$bench" --reconfigure-workers --no-include-custom-workers --yes
    expect_rc 0 "update --no-include-custom-workers drops the custom queue"
    docker inspect "fm__${bench}__u2queue-worker" >/dev/null 2>&1 &&
        fail "u2queue-worker container still exists after --no-include-custom-workers"
    expect_container_running "fm__${bench}__short-worker"
}

describe U3 "update --reconfigure-supervisor PICK-UP: a changed gunicorn worker count restarts the running web process at the new count"
case_U3() {
    local bench common_config
    # gunicorn/fm-web-server.sh only serves FRAPPE_ENV=prod; a dev bench's web program is the
    # baked-in werkzeug dev server instead (Docker/frappe/user-script.sh's dev/prod switch),
    # which never reads gunicorn_workers.
    snapshot_bench mount-prod || return
    bench="$SNAPSHOT_BENCH"
    common_config="$(_b_workspace "$bench")/sites/common_site_config.json"
    expect_file "$common_config"

    GUNICORN_N=1 COMMON_CONFIG_PATH="$common_config" python3 - <<'PYEOF'
import json, os
path = os.environ["COMMON_CONFIG_PATH"]
with open(path) as fh:
    data = json.load(fh)
data["gunicorn_workers"] = int(os.environ["GUNICORN_N"])
with open(path, "w") as fh:
    json.dump(data, fh)
PYEOF
    fmx update "$bench" --reconfigure-supervisor --yes
    expect_rc 0 "update --reconfigure-supervisor with gunicorn_workers=1"
    local count1
    count1="$(_u_proc_count "$bench" frappe 'frappe.app:application')"
    [[ "$count1" -eq 2 ]] || fail "gunicorn_workers=1 should run 2 processes (1 worker + master), counted $count1"

    GUNICORN_N=4 COMMON_CONFIG_PATH="$common_config" python3 - <<'PYEOF'
import json, os
path = os.environ["COMMON_CONFIG_PATH"]
with open(path) as fh:
    data = json.load(fh)
data["gunicorn_workers"] = int(os.environ["GUNICORN_N"])
with open(path, "w") as fh:
    json.dump(data, fh)
PYEOF
    fmx update "$bench" --reconfigure-supervisor --yes
    expect_rc 0 "update --reconfigure-supervisor picks up a changed gunicorn worker count"
    local count2
    count2="$(_u_proc_count "$bench" frappe 'frappe.app:application')"
    [[ "$count2" -eq 5 ]] || fail "gunicorn_workers=4 should run 5 processes (4 workers + master), counted $count2 (was $count1)"

    expect_http_until "${bench}.localhost" 200
}

describe U4 "update --reconfigure-common-site-config PICK-UP: a manually drifted fmx-owned setting is restored and the running frappe process answers with the restored value"
case_U4() {
    local bench common_config
    snapshot_bench mount-prod || return
    bench="$SNAPSHOT_BENCH"
    common_config="$(_b_workspace "$bench")/sites/common_site_config.json"
    expect_file "$common_config"

    local correct_redis_cache
    correct_redis_cache="$(json_get redis_cache <"$common_config")"
    [[ -n "$correct_redis_cache" && "$correct_redis_cache" != '<missing>' ]] ||
        fail "could not read the bench's own redis_cache before drifting it"

    # Drift two fmx-owned keys by hand, the way a stray operator edit would.
    COMMON_CONFIG_PATH="$common_config" python3 - <<'PYEOF'
import json, os
path = os.environ["COMMON_CONFIG_PATH"]
with open(path) as fh:
    data = json.load(fh)
data["redis_cache"] = "redis://127.0.0.1:1/9"
data["socketio_port"] = 9999
with open(path, "w") as fh:
    json.dump(data, fh)
PYEOF

    fmx update "$bench" --reconfigure-common-site-config --yes
    expect_rc 0 "update --reconfigure-common-site-config"

    local redis_after socketio_after
    redis_after="$(json_get redis_cache <"$common_config")"
    socketio_after="$(json_get socketio_port <"$common_config")"
    [[ "$redis_after" == "$correct_redis_cache" ]] ||
        fail "redis_cache not restored on disk: got $redis_after, wanted $correct_redis_cache"
    [[ "$socketio_after" == "80" ]] || fail "socketio_port not restored to 80 on disk, got $socketio_after"

    fmx shell "$bench" --bench-console -c 'print(frappe.conf.redis_cache, frappe.conf.socketio_port)'
    expect_rc 0 "read the live config back through a real frappe.conf, not the json file"
    grep -qF "$correct_redis_cache" <<<"$FM_OUT" || fail "the running frappe process still answers with the drifted redis_cache"
    grep -qE '(^| )80($| )' <<<"$FM_OUT" || fail "the running frappe process still answers with the drifted socketio_port"
}

describe U5 "update --sync-dev-packages PICK-UP: dev packages are actually (un)installed in the running venv"
case_U5() {
    local bench pkg
    snapshot_bench mount-dev || return
    bench="$SNAPSHOT_BENCH"

    # Same extraction D7 (c_lifecycle.sh) uses: the first entry under frappe's own
    # [tool.bench.dev-dependencies], read off the cloned app rather than hardcoded, so this
    # tracks whatever frappe version this run actually baked in.
    local pyproject="$(_b_workspace "$bench")/apps/frappe/pyproject.toml"
    pkg="$(awk '
        /^\[tool\.bench\.dev-dependencies\]/ { f = 1; next }
        /^\[/ { f = 0 }
        f && match($0, /^[A-Za-z0-9_.-]+/) { print substr($0, RSTART, RLENGTH); exit }
    ' "$pyproject" 2>/dev/null)"
    if [[ -z "$pkg" ]]; then
        skip_case "frappe's pinned pyproject.toml declares no [tool.bench.dev-dependencies]; nothing to sync-test"
        return 0
    fi

    fmx update "$bench" --sync-dev-packages --yes
    expect_rc 0 "sync-dev-packages on a dev bench installs"
    fmx shell "$bench" -c "/workspace/frappe-bench/env/bin/python -m pip show $pkg"
    expect_rc 0 "$pkg is actually installed in the venv after sync on a dev bench"

    fmx update "$bench" --environment prod --yes
    expect_rc 0 "switch to prod"
    fmx update "$bench" --sync-dev-packages --yes
    expect_rc 0 "sync-dev-packages on a prod bench removes"
    fmx shell "$bench" -c "/workspace/frappe-bench/env/bin/python -m pip show $pkg"
    [[ $FM_RC -ne 0 ]] || fail "$pkg is still installed in the venv after sync removed it on a prod bench"

    expect_http_until "${bench}.localhost" 200
}

describe U6 "restart's drain gate: a live job survives the default --drain run untouched; --no-drain interrupts it"
case_U6() {
    local bench cfg baseline_failed
    snapshot_bench mount-prod || return
    bench="$SNAPSHOT_BENCH"
    cfg="$(_b_bench_root "$bench")/bench_config.toml"
    _ef_toml_set_str "$cfg" workers.drain_timeout "5"
    baseline_failed="$(_u_failed_depth "$bench")"

    _u_enqueue_sleep_job "$bench" 30
    _u_wait_job_started "$bench" || { fail "the 30s job never showed as in-flight on redis-queue"; return; }

    fmx restart "$bench"
    # The real effect of the gate holding, not the refusal itself: a job only 5s into a 30s run
    # is left running, not interrupted into rq's failed registry. Compared to the BASELINE, not
    # to zero: a shared snapshot can already carry an unrelated failed job from an earlier case.
    local failed_after_drain
    failed_after_drain="$(_u_failed_depth "$bench")"
    [[ "${failed_after_drain:-0}" -eq "${baseline_failed:-0}" ]] ||
        fail "a job 5s into a 30s run was killed by the default --drain restart (failed $baseline_failed -> $failed_after_drain)"
    expect_http_until "${bench}.localhost" 200

    local job_member job_id job_seconds=120
    _u_enqueue_sleep_job "$bench" "$job_seconds"
    _u_wait_job_started "$bench" || { fail "the ${job_seconds}s job never showed as in-flight on redis-queue"; return; }
    job_member="$(_u_wip_member "$bench")"
    job_id="${job_member%:*}"

    fmx restart "$bench" --no-drain

    # Proven live (CI runs 47837773527, 47852476696, 47870673827): a job this short can finish
    # on its own before --no-drain's restart ladder (web, socketio, schedule, long-worker, THEN
    # short-worker, each its own real SIGINT/cold-shutdown round) ever reaches the worker
    # holding it, especially on a loaded host -- indistinguishable, from the failed-registry
    # count alone, from RQ refusing to fail an interrupted job. ${job_seconds}s gives the
    # restart's own overhead real margin; asserting here, rather than only via the failed count
    # several steps later, says which half actually broke.
    local status_after_interrupt
    status_after_interrupt="$(_u_job_status "$bench" "$job_id")"
    [[ "$status_after_interrupt" != "finished" ]] ||
        fail "the ${job_seconds}s job finished on its own before --no-drain's restart ever reached the worker holding it -- raise its length or speed up the ladder, not a cleanup/registry bug"

    # fmx's kill ladder only signals the worker (SIGINT, then a second SIGINT, then a
    # supervisor stop); it does not fail the job itself. RQ's OWN periodic cleanup does that,
    # but only on a worker's first dequeue-loop iteration (always runs once at startup) or
    # every ~10 minutes after -- and the execution lease this job left behind does not expire
    # until ~90s after it started (job_monitoring_interval(30)+60, capped there regardless of
    # the job's own longer timeout; see rq Worker.get_heartbeat_ttl). A freshly started worker
    # whose first check lands BEFORE that lease expires finds nothing to clean up, same as the
    # fresh workers this --no-drain restart itself just started (its OWN duration already eats
    # into that 90s, by an amount that varies with host load -- polling the job's own score
    # directly shows it has actually expired, not a fixed sleep guessing how long that took).
    local waited=0 score now
    while ((waited < 150)); do
        score="$(_u_wip_score "$bench" "$job_member")"
        [[ -z "$score" ]] && break
        now=$(date +%s)
        (( ${score%.*} <= now )) && break
        sleep 5
        waited=$((waited + 5))
    done

    # RQ cleans registries only under a per-queue redis lock (rq:clean_registries:<queue>, EX 899s)
    # that every worker on "default" races for; the previous restart's workers may still hold it,
    # and a loser retries only after maintenance_interval (600s), past this poll. Free it first.
    docker exec "fm__${bench}__redis-queue" sh -c \
        'for k in $(redis-cli --scan --pattern "rq:clean_registries:*"); do redis-cli del "$k"; done' \
        >/dev/null 2>&1

    fmx restart "$bench" --workers --no-web --no-drain
    expect_rc 0 "fast cleanup restart (a fresh worker runs RQ's maintenance on its first loop)"

    local poll_waited=0 failed="$failed_after_drain"
    while ((poll_waited < 120)); do
        failed="$(_u_failed_depth "$bench")"
        [[ "$failed" -gt "$failed_after_drain" ]] && break
        sleep 3
        poll_waited=$((poll_waited + 3))
    done
    [[ "$failed" -gt "$failed_after_drain" ]] ||
        fail "--no-drain interrupted the job, but RQ never failed it even after a fresh worker's own cleanup ran (waited ${poll_waited}s after forcing it)"

    expect_http_until "${bench}.localhost" 200
}

describe U7 "restart's scope flags restart exactly the processes/containers they name, never the others"
case_U7() {
    local bench
    # Same reason as U3: fm-web-server.sh (gunicorn) is the prod web program; a dev bench's web
    # tier is the baked-in werkzeug dev server instead. The pattern below matches U3's, not the
    # wrapper script's name: fm-web-server.sh `exec`s into gunicorn, replacing its own argv, so
    # "fm-web-server.sh" never again appears in any live process's /proc/*/cmdline.
    snapshot_bench mount-prod || return
    bench="$SNAPSHOT_BENCH"

    local nginx="fm__${bench}__nginx" rcache="fm__${bench}__redis-cache" rqueue="fm__${bench}__redis-queue"

    # Default scope (web+workers, via supervisor): the web and schedule processes bounce, the
    # nginx/redis CONTAINERS never do.
    local nginx_before rcache_before rqueue_before web_before sched_before
    nginx_before="$(_u_started_at "$nginx")"
    rcache_before="$(_u_started_at "$rcache")"
    rqueue_before="$(_u_started_at "$rqueue")"
    web_before="$(_u_oldest_pid "$bench" frappe 'frappe.app:application')"
    sched_before="$(_u_oldest_pid "$bench" schedule 'schedule')"

    fmx restart "$bench"
    expect_rc 0 "default restart (web+workers)"
    [[ "$(_u_started_at "$nginx")" == "$nginx_before" ]] || fail "default restart touched the nginx container"
    [[ "$(_u_started_at "$rcache")" == "$rcache_before" ]] || fail "default restart touched redis-cache"
    [[ "$(_u_started_at "$rqueue")" == "$rqueue_before" ]] || fail "default restart touched redis-queue"
    local web_after1 sched_after1
    web_after1="$(_u_oldest_pid "$bench" frappe 'frappe.app:application')"
    sched_after1="$(_u_oldest_pid "$bench" schedule 'schedule')"
    [[ -n "$web_after1" && "$web_after1" != "$web_before" ]] || fail "default restart did not bounce the web process"
    [[ -n "$sched_after1" && "$sched_after1" != "$sched_before" ]] || fail "default restart did not bounce the schedule process"

    # --no-web: the worker tier alone moves.
    fmx restart "$bench" --no-web
    expect_rc 0 "restart --no-web"
    [[ "$(_u_oldest_pid "$bench" frappe 'frappe.app:application')" == "$web_after1" ]] ||
        fail "--no-web restarted the web process anyway"
    [[ "$(_u_oldest_pid "$bench" schedule 'schedule')" != "$sched_after1" ]] ||
        fail "--no-web did not restart the schedule process"

    # --no-workers: the web tier alone moves.
    local web_after2
    web_after2="$(_u_oldest_pid "$bench" frappe 'frappe.app:application')"
    local sched_after2
    sched_after2="$(_u_oldest_pid "$bench" schedule 'schedule')"
    fmx restart "$bench" --no-workers
    expect_rc 0 "restart --no-workers"
    [[ "$(_u_oldest_pid "$bench" frappe 'frappe.app:application')" != "$web_after2" ]] ||
        fail "--no-workers did not restart the web process"
    [[ "$(_u_oldest_pid "$bench" schedule 'schedule')" == "$sched_after2" ]] ||
        fail "--no-workers restarted the schedule process anyway"

    # --redis alone (scoped out of web/workers): only the redis containers recreate/restart.
    rcache_before="$(_u_started_at "$rcache")"
    rqueue_before="$(_u_started_at "$rqueue")"
    local web_before3 sched_before3
    web_before3="$(_u_oldest_pid "$bench" frappe 'frappe.app:application')"
    sched_before3="$(_u_oldest_pid "$bench" schedule 'schedule')"
    fmx restart "$bench" --no-web --no-workers --redis
    expect_rc 0 "restart --no-web --no-workers --redis"
    [[ "$(_u_started_at "$rcache")" != "$rcache_before" ]] || fail "--redis did not restart redis-cache"
    [[ "$(_u_started_at "$rqueue")" != "$rqueue_before" ]] || fail "--redis did not restart redis-queue"
    [[ "$(_u_oldest_pid "$bench" frappe 'frappe.app:application')" == "$web_before3" ]] ||
        fail "--redis alone also restarted the web process"
    [[ "$(_u_oldest_pid "$bench" schedule 'schedule')" == "$sched_before3" ]] ||
        fail "--redis alone also restarted the schedule process"

    # --nginx alone: only the nginx container restarts.
    nginx_before="$(_u_started_at "$nginx")"
    fmx restart "$bench" --no-web --no-workers --nginx
    expect_rc 0 "restart --no-web --no-workers --nginx"
    [[ "$(_u_started_at "$nginx")" != "$nginx_before" ]] || fail "--nginx did not restart the nginx container"

    expect_http_until "${bench}.localhost" 200
}

describe U8 "restart --recreate replaces every targeted container's id even though nothing in the bench's own config changed"
case_U8() {
    local bench
    snapshot_bench mount-prod || return
    bench="$SNAPSHOT_BENCH"

    local frappe="fm__${bench}__frappe" schedule="fm__${bench}__schedule" nginx="fm__${bench}__nginx"
    local frappe_id_before schedule_id_before nginx_started_before
    frappe_id_before="$(docker inspect -f '{{.Id}}' "$frappe" 2>/dev/null)"
    schedule_id_before="$(docker inspect -f '{{.Id}}' "$schedule" 2>/dev/null)"
    # nginx is RESTARTED alongside a web recreate (it caches the web containers' addresses), not
    # recreated itself -- restart.py's own --recreate help says so: "The bench nginx is restarted
    # with them". Its id stays; only its StartedAt moves.
    nginx_started_before="$(_u_started_at "$nginx")"

    fmx restart "$bench" --recreate
    expect_rc 0 "restart --recreate"

    [[ "$(docker inspect -f '{{.Id}}' "$frappe" 2>/dev/null)" != "$frappe_id_before" ]] ||
        fail "--recreate did not replace the frappe container"
    [[ "$(docker inspect -f '{{.Id}}' "$schedule" 2>/dev/null)" != "$schedule_id_before" ]] ||
        fail "--recreate did not replace the schedule container"
    [[ "$(_u_started_at "$nginx")" != "$nginx_started_before" ]] ||
        fail "--recreate did not restart nginx (it caches the web containers' addresses, so a web recreate drags it along)"

    expect_http_until "${bench}.localhost" 200
}

describe U9 "update --reconfigure-workers's drain gate: a live job survives the default drain untouched and nothing new is created; --no-drain proceeds"
case_U9() {
    local bench cfg common_config baseline_failed
    snapshot_bench mount-prod || return
    bench="$SNAPSHOT_BENCH"
    cfg="$(_b_bench_root "$bench")/bench_config.toml"
    _ef_toml_set_str "$cfg" workers.drain_timeout "5"
    common_config="$(_b_workspace "$bench")/sites/common_site_config.json"
    baseline_failed="$(_u_failed_depth "$bench")"

    COMMON_CONFIG_PATH="$common_config" python3 - <<'PYEOF'
import json, os
path = os.environ["COMMON_CONFIG_PATH"]
with open(path) as fh:
    data = json.load(fh)
data["workers"] = {"u9queue": {"timeout": 60}}
with open(path, "w") as fh:
    json.dump(data, fh)
PYEOF

    _u_enqueue_sleep_job "$bench" 30
    _u_wait_job_started "$bench" || { fail "the 30s job never showed as in-flight on redis-queue"; return; }

    fmx update "$bench" --reconfigure-workers --yes
    local failed_after_drain
    failed_after_drain="$(_u_failed_depth "$bench")"
    [[ "${failed_after_drain:-0}" -eq "${baseline_failed:-0}" ]] ||
        fail "a job 5s into a 30s run was killed by the default drain (failed $baseline_failed -> $failed_after_drain)"
    docker inspect "fm__${bench}__u9queue-worker" >/dev/null 2>&1 &&
        fail "u9queue-worker was created even though the drain gate should have held"
    expect_http_until "${bench}.localhost" 200

    fmx update "$bench" --reconfigure-workers --no-drain --yes
    expect_container_running "fm__${bench}__u9queue-worker"
}

describe U10 "update --default-site flips common_site_config's default_site, and the bare bench (no site named) resolves to it live"
case_U10() {
    local bench="e2eu10"
    cleanup_bench "$bench"
    fmx create "$bench/one.localhost"
    expect_rc 0 "create first site"
    fmx create "$bench/two.localhost"
    expect_rc 0 "add second site"
    expect_http one.localhost 200
    expect_http two.localhost 200

    fmx shell "$bench" --bench-console -c 'print(frappe.local.site)'
    expect_rc 0 "bare bench (no site named) resolves before the default-site change"
    expect_out '^one\.localhost$'

    fmx update "$bench/two.localhost" --default-site --yes
    expect_rc 0 "update --default-site"

    local common
    common="$(_b_workspace "$bench")/sites/common_site_config.json"
    [[ "$(json_get default_site <"$common")" == "two.localhost" ]] ||
        fail "common_site_config.json default_site did not flip to two.localhost"

    fmx shell "$bench" --bench-console -c 'print(frappe.local.site)'
    expect_rc 0 "bare bench resolves after the default-site change"
    expect_out '^two\.localhost$'
}

describe U11 "update --db-ca reinstalls the external database CA and the site's real TLS connection keeps trusting it"
case_U11() {
    if ! _b_ext_mariadb || [[ -z "${FM_E2E_EXT_MARIADB_CA:-}" ]]; then
        _b_skip "FM_E2E_EXT_MARIADB_HOST/_ADMIN_USER/_ADMIN_PASSWORD/_CA not set"
        return 0
    fi
    local bench="e2eu11"
    cleanup_bench "$bench"
    fmx create "$bench" --environment dev \
        --db-host "$FM_E2E_EXT_MARIADB_HOST" --db-port "$B_MARIADB_PORT" --db-name "$bench" \
        --db-admin-user "$FM_E2E_EXT_MARIADB_ADMIN_USER" --db-admin-password "$FM_E2E_EXT_MARIADB_ADMIN_PASSWORD" \
        --db-ca "$FM_E2E_EXT_MARIADB_CA" --db-no-verify-hostname
    expect_rc 0 "create against an external, TLS mariadb"
    expect_http "${bench}.localhost" 200

    fmx shell "$bench" --bench-console -c "import frappe; print(frappe.db.sql(\"SHOW STATUS LIKE 'Ssl_cipher'\"))"
    expect_rc 0 "ask the real ORM connection for its TLS cipher"
    grep -qE "Ssl_cipher',? ?''" <<<"$FM_OUT" &&
        fail "the site's real DB connection is not using TLS (empty Ssl_cipher) before any rotation"

    local ca_path
    ca_path="$(_b_workspace "$bench")/config/tls/${bench}.localhost/db-ca.pem"
    expect_file "$ca_path"

    # A rotation gone stale: the file on disk goes bad without the real server's certificate
    # changing, the same shape an expired or overwritten file takes.
    printf 'not a certificate\n' >"$ca_path"

    fmx update "$bench" --db-ca "$FM_E2E_EXT_MARIADB_CA" --yes
    expect_rc 0 "update --db-ca reinstalls after the on-disk CA went stale"

    diff -q "$ca_path" "$FM_E2E_EXT_MARIADB_CA" >/dev/null 2>&1 ||
        fail "config/tls/.../db-ca.pem does not match the real CA after --db-ca reinstalled it"
    # grep -qF without `--`: a PEM's first line is a run of dashes, which grep reads as an
    # option, not the pattern, and dies with "unrecognized option" before the real check runs.
    grep -qF -- "$(cat "$FM_E2E_EXT_MARIADB_CA")" "$(_b_workspace "$bench")/config/tls/ca-bundle.pem" ||
        fail "the bench-wide ca-bundle.pem was not rebuilt from the reinstalled CA"

    fmx shell "$bench" --bench-console -c "import frappe; print(frappe.db.sql(\"SHOW STATUS LIKE 'Ssl_cipher'\"))"
    expect_rc 0 "the real ORM connection still succeeds with the reinstalled CA"
    grep -qE "Ssl_cipher',? ?''" <<<"$FM_OUT" && fail "TLS stopped being used after the CA reinstall"

    _b_drop_mariadb_schema "$FM_E2E_EXT_MARIADB_HOST" "$B_MARIADB_PORT" \
        "$FM_E2E_EXT_MARIADB_ADMIN_USER" "$FM_E2E_EXT_MARIADB_ADMIN_PASSWORD" "$bench"
}

describe U12 "update <same change> run twice: the second, already-satisfied run recreates nothing"
case_U12() {
    local bench frappe
    snapshot_bench mount-prod || return
    bench="$SNAPSHOT_BENCH"
    frappe="fm__${bench}__frappe"

    fmx update "$bench" --restart-policy on-failure --yes
    local id_after_first
    id_after_first="$(docker inspect -f '{{.Id}}' "$frappe" 2>/dev/null)"
    [[ -n "$id_after_first" ]] || fail "frappe container missing after the first --restart-policy change"

    fmx update "$bench" --restart-policy on-failure --yes
    local id_after_second
    id_after_second="$(docker inspect -f '{{.Id}}' "$frappe" 2>/dev/null)"
    [[ "$id_after_second" == "$id_after_first" ]] ||
        fail "the second, identical --restart-policy run recreated the frappe container anyway"

    expect_http_until "${bench}.localhost" 200
}

describe U13 "restart --recreate run twice: the site comes back the same way each time, no duplicate or drifted containers"
case_U13() {
    local bench
    snapshot_bench mount-prod || return
    bench="$SNAPSHOT_BENCH"

    fmx restart "$bench" --recreate
    expect_http_until "${bench}.localhost" 200
    local running_before
    running_before="$(docker ps --format '{{.Names}}' | grep -c "^fm__${bench}__")"
    fmx info "$bench" --json
    local mismatched_before
    mismatched_before="$(json_res 'leftovers.mismatched_containers')"

    fmx restart "$bench" --recreate
    expect_http_until "${bench}.localhost" 200

    local running_after
    running_after="$(docker ps --format '{{.Names}}' | grep -c "^fm__${bench}__")"
    [[ "$running_after" -eq "$running_before" ]] ||
        fail "a second restart --recreate changed the running container count ($running_before -> $running_after): a duplicate or an orphan"
    fmx info "$bench" --json
    local mismatched_after
    mismatched_after="$(json_res 'leftovers.mismatched_containers')"
    [[ "$mismatched_after" == "$mismatched_before" ]] ||
        fail "fmx info's leftovers.mismatched_containers drifted across the second --recreate (before=$mismatched_before after=$mismatched_after)"
    [[ "$mismatched_after" == "[]" ]] || fail "fmx info reports mismatched containers after restart --recreate: $mismatched_after"
}

describe U14 "services start run twice: an already-running shared service is left exactly as it is"
case_U14() {
    local bench
    snapshot_bench mount-prod || return
    bench="$SNAPSHOT_BENCH"
    expect_http_until "${bench}.localhost" 200

    fmx services start all
    local mariadb_before proxy_before
    mariadb_before="$(_u_started_at fm_mariadb)"
    proxy_before="$(_u_started_at fm_nginx-proxy)"
    [[ -n "$mariadb_before" && -n "$proxy_before" ]] || fail "shared services are not running before the idempotency check"

    fmx services start all

    [[ "$(_u_started_at fm_mariadb)" == "$mariadb_before" ]] || fail "a second 'services start all' touched fm_mariadb"
    [[ "$(_u_started_at fm_nginx-proxy)" == "$proxy_before" ]] || fail "a second 'services start all' touched fm_nginx-proxy"
}
