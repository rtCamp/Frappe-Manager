#!/usr/bin/env bash
# Group S -- the four measured, now-fixed behaviours: nginx follows the web containers' own
# address changes without being told to restart; a switch that would migrate always has its
# backup or refuses before touching anything; a Ctrl-C mid-migrate unwinds like any other
# interrupt (exit 130, not 1); and `fmx start` checks the site it just brought up, the way
# `fmx restart` already does. Reuses e_deploy.sh's shared baked fixture (`_ef_ensure_baked_image`,
# `EF_APP_IMAGE`) and TOML helper (`_ef_toml_set_str`) rather than re-deriving them.

# _s_container_image <container> -- the image a running container was actually created from,
# '' when the container is absent. Distinct from the compose FILE's `image:` field: an abort
# that restores the compose snapshot can leave the file pointing at the old image again while
# a container that was never recreated already agreed -- this is what proves nothing moved.
_s_container_image() {
    docker inspect -f '{{.Config.Image}}' "$1" 2>/dev/null
}

# _s_maintenance_on <bench> -- "1" when frappe's own maintenance_mode flag is set in
# common_site_config.json, "" otherwise (including when the file is missing).
_s_maintenance_on() {
    local csc="$EF_FRAPPE_HOME/sites/$1/workspace/frappe-bench/sites/common_site_config.json"
    [[ -f "$csc" ]] || return 0
    json_get maintenance_mode <"$csc"
}

# _s_rq_suspended <bench> -- "1"/"0", RQ's own suspension key on the bench's queue redis.
_s_rq_suspended() {
    docker exec "fm__${1}__redis-queue" redis-cli EXISTS rq:suspended 2>/dev/null
}

# _s_assert_untouched <bench> <before_image> <before_compose> <what> -- the shape every S1/S3b
# refusal shares: the deploy record, the running container's image, the drain flag and the
# maintenance flag all still read exactly as they did before the attempt, and the site serves.
_s_assert_untouched() {
    local bench="$1" before_image="$2" before_compose="$3" what="$4"
    fmx info "$bench" --json
    expect_res 'image' "$before_image"
    local after_compose
    after_compose="$(_s_container_image "fm__${bench}__frappe")"
    [[ "$after_compose" == "$before_compose" ]] ||
        fail "$what: container image changed ($before_compose -> $after_compose)"
    [[ "$(_s_rq_suspended "$bench")" == "0" ]] || fail "$what: rq:suspended left set"
    [[ "$(_s_maintenance_on "$bench")" == "1" ]] && fail "$what: maintenance_mode left on"
    expect_http_until "${bench}.localhost" 200
    return 0
}

# _s_build_schema_diff_image <base-image> <field> -- builds an image with one extra DocType
# field baked onto todo.json and prints its tag, so a bench migrate against it has a real
# ALTER TABLE to run (same reason S5 builds one: a bare retag can finish its migrate before
# anything here gets a chance to see it running). Prints nothing and returns 1 on a failed
# build.
_s_build_schema_diff_image() {
    local base="$1" field="$2" tmpdir tag rc
    tmpdir="$(mktemp -d)"
    tag="localhost/fm-e2e-matrix/${field}:$(date +%s)"
    cat >"$tmpdir/Dockerfile" <<DOCKERFILE
FROM $base
USER frappe
RUN python3 - <<'EOF'
import json
p = "/workspace/frappe-bench/apps/frappe/frappe/desk/doctype/todo/todo.json"
d = json.load(open(p))
d["fields"].append({"fieldname": "$field", "fieldtype": "Data", "label": "E2E $field"})
d["field_order"].append("$field")
json.dump(d, open(p, "w"), indent=1)
EOF
USER root
DOCKERFILE
    log "  $(c_dim "building a schema-diff image ($field) for the park cases")"
    docker build -t "$tag" "$tmpdir" >>"$CURRENT_LOG" 2>&1
    rc=$?
    rm -rf "$tmpdir"
    [[ $rc -eq 0 ]] || return 1
    printf '%s' "$tag"
}

# _s_wait_for_oneoff_migrate <bench> [deadline-seconds] -- blocks until the one-shot container
# running `bench ... migrate` for this bench shows up (the boot check is a one-shot container
# too; only the one running migrate counts); returns 1 once the deadline passes with none seen.
_s_wait_for_oneoff_migrate() {
    local bench="$1" secs="${2:-120}" deadline
    deadline=$((SECONDS + secs))
    while ((SECONDS < deadline)); do
        if docker ps --no-trunc --filter label=com.docker.compose.oneoff=True \
            --format '{{.Label "com.docker.compose.project"}} {{.Command}}' 2>/dev/null |
            grep "$bench" | grep -q migrate; then
            return 0
        fi
        sleep 1
    done
    return 1
}

# _s_wait_for_no_oneoff_migrate <bench> [deadline-seconds] -- the inverse: blocks until an
# orphaned one-shot migrate container (left behind when fmx itself was killed out from under
# it) has exited on its own, so the commands that follow never race an in-flight migrate they
# have no way to see. Not a correctness assertion -- callers only log on timeout.
_s_wait_for_no_oneoff_migrate() {
    local bench="$1" secs="${2:-120}" deadline
    deadline=$((SECONDS + secs))
    while ((SECONDS < deadline)); do
        docker ps --no-trunc --filter label=com.docker.compose.oneoff=True \
            --format '{{.Label "com.docker.compose.project"}} {{.Command}}' 2>/dev/null |
            grep "$bench" | grep -q migrate || return 0
        sleep 1
    done
    return 1
}

# _s_switch_site_status <site> -- the status of one site inside `fmx info --json`'s
# `result.unfinished_switch.sites` map, off FM_STDOUT. json_get/json_res cannot reach it: a
# dotted-path reader splits a site hostname like "second.bench.e2e" into three keys instead of
# using it as one.
_s_switch_site_status() {
    python3 -c '
import json, sys
site = sys.argv[1]
try:
    doc = json.load(sys.stdin)
except Exception:
    print("<missing>")
    sys.exit(0)
sw = (doc.get("result") or {}).get("unfinished_switch") or {}
site_info = (sw.get("sites") or {}).get(site) or {}
print(site_info.get("status", "<missing>"))
' "$1" <<<"$FM_STDOUT"
}

# _s_list_field <bench> <field> -- the value of one `fmx list --json` row field for <bench>,
# off FM_STDOUT; '<missing>' when the bench is not in the list. Same reason as
# _s_switch_site_status: not every string here is a dotted-path-safe key.
_s_list_field() {
    python3 -c '
import json, sys
bench, field = sys.argv[1], sys.argv[2]
try:
    doc = json.load(sys.stdin)
except Exception:
    print("<missing>")
    sys.exit(0)
for row in doc.get("result") or []:
    if row.get("name") == bench:
        v = row.get(field)
        print("true" if v is True else "false" if v is False else ("<missing>" if v is None else v))
        sys.exit(0)
print("<missing>")
' "$1" "$2" <<<"$FM_STDOUT"
}

# _s_signal_gunicorn <bench> <STOP|CONT> -- signals the web server, gunicorn on prod and `bench
# serve` on dev. The bench image ships no procps (no ps, no pkill), so it walks /proc. The shell
# skips itself: its own command line names the pattern too, and stopping it hangs the exec forever.
_s_signal_gunicorn() {
    docker exec -u root "fm__${1}__frappe" sh -c \
        "for p in /proc/[0-9]*; do [ \"\${p#/proc/}\" = \"\$\$\" ] && continue; grep -qaE 'gunicorn|serve' \"\$p/cmdline\" 2>/dev/null && kill -$2 \"\${p#/proc/}\"; done; true" \
        >/dev/null 2>&1
}

describe S1 "a switch stops cleanly before the schema moves"
case_S1() {
    local bench
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    expect_http_until "${bench}.localhost" 200

    local cfg="$EF_FRAPPE_HOME/sites/$bench/bench_config.toml"
    local before_image before_compose
    fmx info "$bench" --json
    before_image="$(json_res 'image')"
    before_compose="$(_s_container_image "fm__${bench}__frappe")"

    # (a) an explicit image AND --previous: refused before the bench is even resolved.
    fmx switch "$bench" "$EF_APP_IMAGE" --previous
    expect_rc 1 "image + --previous together"
    _s_assert_untouched "$bench" "$before_image" "$before_compose" "image+--previous"

    # (b) a repository with no tag is not a valid switch target.
    fmx switch "$bench" "${EF_APP_IMAGE%:*}"
    expect_rc 1 "a repository with no tag"
    _s_assert_untouched "$bench" "$before_image" "$before_compose" "untagged repository"

    # (c) --keep below the floor: refused even before --keep 0 is interpreted the way --keep 1 is.
    fmx switch "$bench" "$EF_APP_IMAGE" --keep 0
    expect_rc 2 "--keep 0"
    _s_assert_untouched "$bench" "$before_image" "$before_compose" "--keep 0"

    # (d) the bench lock already held by someone else.
    local lockfile="$EF_FRAPPE_HOME/locks/bench-$bench.lock"
    mkdir -p "$(dirname "$lockfile")"
    (
        exec 9>"$lockfile"
        flock -x 9
        printf 'switch (pid 99999)' >&9
        sleep 8
    ) &
    local holder_pid=$!
    sleep 1
    fmx switch "$bench" "$EF_APP_IMAGE"
    expect_rc 1 "switch while the bench lock is held"
    wait "$holder_pid" 2>/dev/null
    _s_assert_untouched "$bench" "$before_image" "$before_compose" "lock held"

    # (e) a target image that cannot be fetched at all.
    fmx switch "$bench" "localhost/fm-e2e-matrix/s1-no-such-image:1"
    expect_rc 1 "a nonexistent image"
    _s_assert_untouched "$bench" "$before_image" "$before_compose" "nonexistent image"

    # (f) a host before_migrate hook that fails: refused before maintenance/drain/backup touch
    # anything (the hook runs after the compose render, but the swap itself is still ahead).
    _ef_toml_set_str "$cfg" switch.hooks.host.before_migrate 'echo boom; exit 7'
    local second=""
    second="${EF_APP_IMAGE%:*}:s1f-$(date +%s)"
    docker tag "$EF_APP_IMAGE" "$second"
    fmx switch "$bench" "$second"
    expect_rc 1 "a failing host before_migrate hook"
    _ef_toml_set_str "$cfg" switch.hooks.host.before_migrate ""
    docker rmi -f "$second" >/dev/null 2>&1 || true
    _s_assert_untouched "$bench" "$before_image" "$before_compose" "before_migrate hook failure"

    # (g) drain times out: a worker is still busy when the drain budget runs out, so the deploy
    # aborts before backup/migrate/swap rather than dump a database mid-write.
    _ef_toml_set_str "$cfg" workers.drain_timeout "5"
    # frappe.enqueue resolves `method` by importing everything before the last dot as a
    # MODULE, so the target must be a real importable path -- `frappe.db.sql` fails that
    # (frappe.db is a runtime attribute, not a module) and crashes with ModuleNotFoundError
    # the instant the worker dequeues it, instead of actually sleeping 180s (same trap
    # z_drain_race.sh's own comment documents; test_job is frappe's dummy job for exactly
    # this). Measured: the broken call left the job "started" for under a second, so the
    # 5s-interval poll below missed it for the whole 600s budget on this run.
    fmx shell "$bench" --bench-console -c 'import frappe; frappe.enqueue("frappe.utils.background_jobs.test_job", s=180, queue="default", timeout=600)'
    expect_rc 0 "enqueue a 180s job ahead of the drain"
    # An image worker container's own entrypoint (launch_supervisor_service.sh) waits for its
    # supervisor conf file before even starting supervisord, and the group-share marker's fix
    # for update_uid_gid's old per-file chown walk still leaves real, measured startup cost on
    # image runtime (Docker/frappe/helper-function.sh: 12.4s quiet / 20.5s under 8-core load at
    # a host uid other than 1000) -- until a worker has the job, there is nothing to drain. The
    # loop below budgets a full 600s for that, which on its own eats more than the 20-minute
    # default case deadline once the fresh-build steps ahead of it (create, tag, failed-hook
    # switch) have already run -- extend explicitly rather than let the hang guard race it.
    _case_extend_hang 15
    local waited=0 started=""
    while ((waited < 600)); do
        started="$(docker exec "fm__${bench}__redis-queue" sh -c \
            'for k in $(redis-cli --scan --pattern "rq:*"); do case "$k" in *wip*|*started*) redis-cli zcard "$k";; esac; done' 2>/dev/null |
            awk '{s+=$1} END {print s+0}')"
        ((started > 0)) && break
        sleep 5
        waited=$((waited + 5))
    done
    # The question this loop answers for the next person reading its log: how long did the
    # fresh image's workers actually take to pick up a job, not just whether they eventually
    # did. 600s is a budget, not an expectation, and the two should not look the same.
    if ((started > 0)); then
        log "  $(c_dim "worker picked up the job after ${waited}s")"
    else
        log "  $(c_dim "no worker had picked up the job after ${waited}s")"
    fi
    ((started > 0)) || fail "no worker picked up the job within 600s"
    local third=""
    third="${EF_APP_IMAGE%:*}:s1g-$(date +%s)"
    docker tag "$EF_APP_IMAGE" "$third"
    fmx switch "$bench" "$third"
    expect_rc 1 "switch while a job outlives the drain budget"
    _ef_toml_set_str "$cfg" workers.drain_timeout "300"
    docker rmi -f "$third" >/dev/null 2>&1 || true
    _s_assert_untouched "$bench" "$before_image" "$before_compose" "drain timeout"
}

describe S2 "nginx follows the web containers' new addresses"
case_S2() {
    local bench
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    expect_http_until "${bench}.localhost" 200

    local nginx_before
    nginx_before="$(docker inspect -f '{{.State.StartedAt}}' "fm__${bench}__nginx" 2>/dev/null)"

    # Recreate ONLY the frappe container, entirely outside fmx: no switch, no restart, so nginx
    # is never told anything changed. If nginx still resolves the upstream itself (Docker's
    # embedded DNS + `resolve` on the server line), the site recovers on its own within seconds.
    fmx compose "$bench" up -d --force-recreate frappe
    expect_rc 0 "recreate the frappe container outside fmx entirely"

    local nginx_after
    nginx_after="$(docker inspect -f '{{.State.StartedAt}}' "fm__${bench}__nginx" 2>/dev/null)"
    [[ "$nginx_after" == "$nginx_before" ]] ||
        fail "nginx was restarted by the frappe recreate ($nginx_before -> $nginx_after)"

    # Gunicorn boots in its own time after a recreate; time nginx only from the moment the app
    # answers inside its container, so a slow boot is not misread as a stale address.
    local waited=0
    until [[ "$(docker exec "fm__${bench}__frappe" curl -s -o /dev/null -w '%{http_code}' -H "Host: ${bench}.localhost" http://localhost:80/ 2>/dev/null)" == 200 ]]; do
        ((waited >= 180)) && break
        sleep 2
        waited=$((waited + 2))
    done
    expect_http_until "${bench}.localhost" 200 / 10

    fmx restart "$bench" --recreate
    expect_rc 0 "fmx restart --recreate also recovers"
    expect_http_until "${bench}.localhost" 200
}

describe S3 "a switch that would migrate takes its backup or refuses"
case_S3() {
    local bench second="" third=""
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    expect_http_until "${bench}.localhost" 200

    second="${EF_APP_IMAGE%:*}:s3a-$(date +%s)"
    docker tag "$EF_APP_IMAGE" "$second"

    # (a) stopped bench. A migrating switch refuses up front: its one-shot migrate cannot reach
    # the bench's own redis, which `fmx stop` took down. A non-migrating switch still dumps, via
    # a one-shot container, now that the `_frappe_running()` gate on the backup is gone.
    fmx stop "$bench"
    expect_rc 0 "stop before switching"

    fmx switch "$bench" "$second" --migrate
    expect_rc 1 "a migrating switch on a stopped bench refuses"
    expect_out "is stopped, and this switch migrates. Start it first \('fmx start $bench'\)"
    [[ -d "$EF_FRAPPE_HOME/sites/$bench/backups" ]] && compgen -G "$EF_FRAPPE_HOME/sites/$bench/backups/deploy-*" >/dev/null &&
        fail "the refused switch still wrote a deploy backup directory"

    fmx switch "$bench" "$second" --no-migrate
    expect_rc 0 "a non-migrating switch on a stopped bench proceeds"

    local backup_dirs=("$EF_FRAPPE_HOME/sites/$bench/backups/deploy-"*)
    local backup_dir="${backup_dirs[-1]}"
    [[ -d "$backup_dir" ]] || fail "no backups/deploy-* directory for this switch"
    local dumps=("$backup_dir"/db-*.sql)
    [[ -f "${dumps[0]}" ]] || fail "no db-*.sql dump under $backup_dir"

    expect_http_until "${bench}.localhost" 200

    # (b) bench running, the dump itself fails: this switch would migrate, so it refuses
    # outright rather than migrate a schema it would have nothing to restore for.
    fmx info "$bench" --json
    local before_image before_compose
    before_image="$(json_res 'image')"
    before_compose="$(_s_container_image "fm__${bench}__frappe")"

    # fmx restarts the shared mariadb before every command, so stopping it breaks nothing; hide
    # the dump client inside this bench's frappe container instead (the refusal never recreates it).
    docker exec -u root "fm__${bench}__frappe" sh -c 'p=$(command -v mariadb-dump) && mv "$p" "$p.off"'
    third="${EF_APP_IMAGE%:*}:s3b-$(date +%s)"
    docker tag "$EF_APP_IMAGE" "$third"

    fmx switch "$bench" "$third" --migrate
    expect_rc 1 "switch refuses when the backup failed and this switch migrates"
    expect_out 'No database backup for'

    docker exec -u root "fm__${bench}__frappe" sh -c 'for p in /usr/bin/mariadb-dump.off /usr/local/bin/mariadb-dump.off; do [ -e "$p" ] && mv "$p" "${p%.off}"; done; true'

    fmx info "$bench" --json
    expect_res 'image' "$before_image"
    local after_compose
    after_compose="$(_s_container_image "fm__${bench}__frappe")"
    [[ "$after_compose" == "$before_compose" ]] || fail "container image changed despite the refusal"
    [[ "$(_s_rq_suspended "$bench")" == "0" ]] || fail "rq:suspended left set after the refusal"
    [[ "$(_s_maintenance_on "$bench")" == "1" ]] && fail "maintenance_mode left on after the refusal"
    expect_http_until "${bench}.localhost" 200

    docker rmi -f "$second" "$third" >/dev/null 2>&1 || true
}

describe S4 "fmx start checks the site"
case_S4() {
    local bench
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    expect_http_until "${bench}.localhost" 200

    # Containers stay up; only gunicorn is frozen, so `fmx start` sees nothing to recreate and
    # would exit 0 on the container count alone without the site check. SIGSTOP rather than a
    # supervisor stop: no supervisor config to locate, and SIGCONT undoes it exactly.
    _s_signal_gunicorn "$bench" STOP
    [[ "$(_http_code "${bench}.localhost")" == 200 ]] && fail "the site still answers 200 with gunicorn frozen"

    fmx start "$bench"

    _s_signal_gunicorn "$bench" CONT
    expect_http_until "${bench}.localhost" 200

    fmx start "$bench"
    expect_http_until "${bench}.localhost" 200

    local bo=e2es4bo
    fmx create "$bo" --runtime image --app-image "$EF_APP_IMAGE" --bench-only --environment dev
    cleanup_bench "$bo"
    expect_rc 0 "create a bench-only bench with no site"

    fmx start "$bo"
}

describe S5 "Ctrl-C during the migrate exits 130 and parks the bench; --dismiss releases it"
case_S5() {
    local bench
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    expect_http_until "${bench}.localhost" 200

    fmx info "$bench" --json
    local before_image before_compose
    before_image="$(json_res 'image')"
    before_compose="$(_s_container_image "fm__${bench}__frappe")"

    # A real schema change (not just a retag): bench migrate against an identical schema can
    # finish before the poll below ever sees the one-shot container. One extra column gives the
    # ALTER TABLE a real window to be interrupted in.
    local tmpdir second
    tmpdir="$(mktemp -d)"
    second="localhost/fm-e2e-matrix/s5-schema:$(date +%s)"
    cat >"$tmpdir/Dockerfile" <<DOCKERFILE
FROM $EF_APP_IMAGE
USER frappe
RUN python3 - <<'EOF'
import json
p = "/workspace/frappe-bench/apps/frappe/frappe/desk/doctype/todo/todo.json"
d = json.load(open(p))
d["fields"].append({"fieldname": "e2e_s5_extra", "fieldtype": "Data", "label": "E2E S5 Extra"})
d["field_order"].append("e2e_s5_extra")
json.dump(d, open(p, "w"), indent=1)
EOF
USER root
DOCKERFILE
    log "  $(c_dim "building a schema-diff image for the migrate window")"
    docker build -t "$second" "$tmpdir" >>"$CURRENT_LOG" 2>&1
    local build_rc=$?
    rm -rf "$tmpdir"
    if [[ $build_rc -ne 0 ]]; then
        fail "could not build the schema-diff image for S5"
        return
    fi

    local out err
    out="$(mktemp)"
    err="$(mktemp)"
    log "  $(c_dim "\$ fmx switch $bench $second --migrate  (backgrounded, interrupted mid-migrate)")"
    # Own session, so the SIGINT below reaches fmx AND its migrate container's client together,
    # the way a terminal's Ctrl-C does, without also hitting this harness.
    # The build slot is taken INSIDE this backgrounded subshell, right before it execs into
    # setsid/fmx with no further fork in between -- $switch_pid below still names fmx's own
    # process, not a wrapper's, so the kill -INT further down closes fd 8 with it and frees
    # the slot the same way any other process exit would, instead of this case having to
    # release it on every one of its own kill/timeout paths. The slotmark lets the parent wait
    # out a contended slot (another lane's 5-10 minute bake) BEFORE the 120s migrate-detection
    # deadline below starts counting, instead of that budget being eaten by the queue.
    local slotmark; slotmark="$(mktemp -u)"
    ( acquire_build_slot; : >"$slotmark"; COLUMNS=500 exec setsid "$FM_BIN" --non-interactive switch "$bench" "$second" --migrate ) >"$out" 2>"$err" &
    local switch_pid=$!
    bg_slot_wait_ready "$slotmark"
    rm -f "$slotmark"

    # The boot check is a one-shot frappe container too; only the one running migrate counts.
    local deadline=$((SECONDS + 120)) migrating=""
    while ((SECONDS < deadline)); do
        if docker ps --no-trunc --filter label=com.docker.compose.oneoff=True \
            --format '{{.Label "com.docker.compose.project"}} {{.Command}}' 2>/dev/null |
            grep "$bench" | grep -q migrate; then
            migrating=1
            break
        fi
        sleep 1
    done

    if [[ -z "$migrating" ]]; then
        fail "the one-shot migrate container never appeared within 120s"
        kill -9 "$switch_pid" 2>/dev/null
        wait "$switch_pid" 2>/dev/null
        cat "$out" "$err" >>"$CURRENT_LOG"
        rm -f "$out" "$err"
        docker rmi -f "$second" >/dev/null 2>&1 || true
        return
    fi

    kill -INT -- -"$switch_pid"

    wait "$switch_pid"
    # shellcheck disable=SC2034  # read by expect_rc() in lib.sh, a different file
    FM_RC=$?
    FM_STDOUT="$(cat "$out")"
    FM_STDERR="$(cat "$err")"
    FM_OUT="$FM_STDOUT"
    [[ -n "$FM_STDERR" ]] && FM_OUT="${FM_OUT:+$FM_OUT$'\n'}$FM_STDERR"
    printf '%s\n' "$FM_OUT" >>"$CURRENT_LOG"
    rm -f "$out" "$err"

    expect_rc 130 "Ctrl-C during the migrate"

    # The site's migration had started, so the bench parks: old image kept (compose restored),
    # page on, jobs held, and the record names the site.
    fmx info "$bench" --json
    expect_res 'image' "$before_image"
    expect_res 'unfinished_switch.app_image' "$second"
    local after_compose
    after_compose="$(_s_container_image "fm__${bench}__frappe")"
    [[ "$after_compose" == "$before_compose" ]] || fail "container image changed after the interrupt"
    [[ "$(_s_rq_suspended "$bench")" == "1" ]] || fail "rq:suspended lifted on a parked bench"
    [[ "$(_s_maintenance_on "$bench")" == "1" ]] || fail "maintenance_mode cleared on a parked bench"

    fmx switch "$bench" --dismiss
    expect_rc 0 "--dismiss accepts the parked bench"
    [[ "$(_s_rq_suspended "$bench")" == "0" ]] || fail "rq:suspended left set after --dismiss"
    [[ "$(_s_maintenance_on "$bench")" == "1" ]] && fail "maintenance_mode left on after --dismiss"
    # The maintenance flag takes about a minute to clear in a running web process.
    expect_http_until "${bench}.localhost" 200 / 90

    docker rmi -f "$second" >/dev/null 2>&1 || true
}

describe S6 "a switch that fails after a schema moved parks the bench and records it"
case_S6() {
    local bench
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    expect_http_until "${bench}.localhost" 200

    local site1="${bench}.localhost" site2="second.${bench}.e2e"
    fmx create "$bench/$site2"
    expect_rc 0 "add a second site, so the park has two to name" || return
    expect_http_until "$site2" 200

    local cfg="$EF_FRAPPE_HOME/sites/$bench/bench_config.toml"
    local img
    img="$(_s_build_schema_diff_image "$EF_APP_IMAGE" e2e_s6_extra)"
    [[ -n "$img" ]] || {
        fail "could not build the schema-diff image for S6"
        return
    }

    # after_migrate fires once every site has already moved, so this is the "schema moved,
    # then the switch failed" case the task names -- not a mid-migrate interrupt (that's S7).
    _ef_toml_set_str "$cfg" switch.hooks.host.after_migrate 'exit 1'

    fmx switch "$bench" "$img" --migrate

    fmx info "$bench" --json
    expect_res 'unfinished_switch.app_image' "$img"
    local site
    for site in "$site1" "$site2"; do
        [[ "$(_s_switch_site_status "$site")" == "done" ]] ||
            fail "unfinished_switch.sites[$site].status is not done after the park"
    done
    [[ "$(_s_rq_suspended "$bench")" == "1" ]] || fail "rq:suspended not set while parked"
    [[ "$(_s_maintenance_on "$bench")" == "1" ]] || fail "maintenance_mode not left on while parked"

    local other
    other="${img%:*}:retag-$(date +%s)"
    docker tag "$img" "$other"
    fmx switch "$bench" "$other"
    docker rmi -f "$other" >/dev/null 2>&1 || true

    fmx start "$bench"
    expect_out 'did not finish'
    [[ "$FM_RC" -eq 0 || "$FM_RC" -eq 1 ]] || fail "fmx start on a parked bench exited $FM_RC, wanted 0 or 1"


    # Clear the hook and re-run the SAME image: a parked switch to the image it is already
    # parked at proceeds and finishes, rather than refuse the way a different image does.
    _ef_toml_set_str "$cfg" switch.hooks.host.after_migrate ""
    fmx switch "$bench" "$img"

    fmx info "$bench" --json
    expect_res 'unfinished_switch' 'None'
    [[ "$(_s_rq_suspended "$bench")" == "0" ]] || fail "rq:suspended left set after the switch finished"
    [[ "$(_s_maintenance_on "$bench")" == "1" ]] && fail "maintenance_mode left on after the switch finished"
    expect_http_until "${bench}.localhost" 200 / 120

    # --dismiss on a fresh park: re-arm the hook, move to a second schema-diff tag, dismiss it.
    _ef_toml_set_str "$cfg" switch.hooks.host.after_migrate 'exit 1'
    local img2
    img2="$(_s_build_schema_diff_image "$EF_APP_IMAGE" e2e_s6_extra2)"
    [[ -n "$img2" ]] || {
        fail "could not build the second schema-diff image for S6"
        return
    }

    fmx switch "$bench" "$img2" --migrate
    expect_rc 1 "a fresh park, to be dismissed"
    expect_out 'parked'

    fmx switch "$bench" --dismiss
    expect_rc 0 "--dismiss clears a parked switch"

    fmx info "$bench" --json
    expect_res 'unfinished_switch' 'None'
    [[ "$(_s_rq_suspended "$bench")" == "0" ]] || fail "rq:suspended left set after --dismiss"
    [[ "$(_s_maintenance_on "$bench")" == "1" ]] && fail "maintenance_mode left on after --dismiss"
    expect_http_until "${bench}.localhost" 200 / 120

    _ef_toml_set_str "$cfg" switch.hooks.host.after_migrate ""
    docker rmi -f "$img" "$img2" >/dev/null 2>&1 || true
}

describe S7 "fmx killed outright mid-migrate leaves a record the next command reports"
case_S7() {
    local bench
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    expect_http_until "${bench}.localhost" 200

    fmx info "$bench" --json
    local before_image
    before_image="$(json_res 'image')"

    local img
    img="$(_s_build_schema_diff_image "$EF_APP_IMAGE" e2e_s7_extra)"
    [[ -n "$img" ]] || {
        fail "could not build the schema-diff image for S7"
        return
    }

    local out err
    out="$(mktemp)"
    err="$(mktemp)"
    log "  $(c_dim "\$ fmx switch $bench $img --migrate  (backgrounded, killed outright mid-migrate)")"
    # Slot taken inside the subshell (see S5 above) so $switch_pid is still fmx's own pid and
    # the kill -9 below frees the slot as a side effect of the process exiting. The slotmark
    # lets the parent wait out a contended slot before the 120s migrate-detection deadline
    # below starts counting (see S5).
    local slotmark; slotmark="$(mktemp -u)"
    ( acquire_build_slot; : >"$slotmark"; COLUMNS=500 exec setsid "$FM_BIN" --non-interactive switch "$bench" "$img" --migrate ) >"$out" 2>"$err" &
    local switch_pid=$!
    bg_slot_wait_ready "$slotmark"
    rm -f "$slotmark"

    if ! _s_wait_for_oneoff_migrate "$bench" 120; then
        fail "the one-shot migrate container never appeared within 120s"
        kill -9 "$switch_pid" 2>/dev/null
        wait "$switch_pid" 2>/dev/null
        rm -f "$out" "$err"
        docker rmi -f "$img" >/dev/null 2>&1 || true
        return
    fi

    # Kill the fmx process ITSELF, not its session/group: the one-shot migrate container it
    # spawned is left running, orphaned, the way an OOM kill or a `kill -9` from outside fmx's
    # own terminal would do it -- no unwind code of fmx's own ever gets to run.
    kill -9 "$switch_pid"
    wait "$switch_pid" 2>/dev/null
    rm -f "$out" "$err"
    _s_wait_for_no_oneoff_migrate "$bench" 120 ||
        log "  $(c_dim "the orphaned migrate one-shot was still running after 120s; continuing anyway")"

    fmx info "$bench" --json
    [[ "$(_s_switch_site_status "${bench}.localhost")" == "started" ]] ||
        fail "unfinished_switch.sites[${bench}.localhost].status is not started after the kill"
    [[ "$(_s_maintenance_on "$bench")" == "1" ]] || fail "maintenance_mode not set after fmx was killed mid-migrate"
    [[ "$(_s_rq_suspended "$bench")" == "1" ]] || fail "rq:suspended not set after fmx was killed mid-migrate"

    fmx start "$bench"

    fmx restart "$bench"
    [[ "$(_s_rq_suspended "$bench")" == "1" ]] || fail "fmx restart on a parked bench resumed job processing"

    fmx switch "$bench" --previous --restore-db --yes
    expect_rc 0 "--previous --restore-db resolves a kill -9 park"

    fmx info "$bench" --json
    expect_res 'image' "$before_image"
    [[ "$(_s_rq_suspended "$bench")" == "0" ]] || fail "rq:suspended left set after the restore"
    [[ "$(_s_maintenance_on "$bench")" == "1" ]] && fail "maintenance_mode left on after the restore"
    expect_http_until "${bench}.localhost" 200 / 120

    docker rmi -f "$img" >/dev/null 2>&1 || true
}

# _s9_build_fakeapp_schema_image <base-image> <field> -- `_s_build_schema_diff_image`'s one
# extra DocType field (so this switch really migrates) plus an empty apps/fakeapp directory
# baked alongside it: enough for finalize's `ls -1 apps/` to treat "fakeapp" as a new app to
# install, with nothing real behind it, so `bench install-app fakeapp` fails -- the
# finishing-phase failure S9(b) parks on. Prints the tag, '' on a failed build.
_s9_build_fakeapp_schema_image() {
    local base="$1" field="$2" tmpdir tag rc
    tmpdir="$(mktemp -d)"
    tag="localhost/fm-e2e-matrix/s9-fakeapp:$(date +%s)"
    cat >"$tmpdir/Dockerfile" <<DOCKERFILE
FROM $base
USER frappe
RUN mkdir -p /workspace/frappe-bench/apps/fakeapp
RUN python3 - <<'EOF'
import json
p = "/workspace/frappe-bench/apps/frappe/frappe/desk/doctype/todo/todo.json"
d = json.load(open(p))
d["fields"].append({"fieldname": "$field", "fieldtype": "Data", "label": "E2E $field"})
d["field_order"].append("$field")
json.dump(d, open(p, "w"), indent=1)
EOF
USER root
DOCKERFILE
    log "  $(c_dim "building a fakeapp + schema-diff image ($field) for the finalize-phase park")"
    docker build -t "$tag" "$tmpdir" >>"$CURRENT_LOG" 2>&1
    rc=$?
    rm -rf "$tmpdir"
    [[ $rc -eq 0 ]] || return 1
    printf '%s' "$tag"
}

# _s8_assert_clean_bench <bench> <what> -- the shape every clean rolling-swap exit shares,
# whichever side it unwound onto (B15): exactly one frappe and one nginx container, both
# canonically named (never a stray scaled replica or a rolling-render compose with no
# container_name -- the defect this case defends against), the compose file still carries
# container_name for both, `fmx info`/`fmx list` still work, and the site serves.
_s8_assert_clean_bench() {
    local bench="$1" what="$2" fc nc
    fc="$(docker ps -a --filter "label=com.docker.compose.project=$bench" \
        --filter "label=com.docker.compose.service=frappe" --format '{{.Names}}')"
    nc="$(docker ps -a --filter "label=com.docker.compose.project=$bench" \
        --filter "label=com.docker.compose.service=nginx" --format '{{.Names}}')"
    [[ "$fc" == "fm__${bench}__frappe" ]] ||
        fail "$what: expected exactly one frappe container named fm__${bench}__frappe, got: ${fc:-<none>}"
    [[ "$nc" == "fm__${bench}__nginx" ]] ||
        fail "$what: expected exactly one nginx container named fm__${bench}__nginx, got: ${nc:-<none>}"

    local compose="$EF_FRAPPE_HOME/sites/$bench/docker-compose.yml"
    grep -q "container_name: fm__${bench}__frappe" "$compose" ||
        fail "$what: docker-compose.yml has no container_name for frappe"
    grep -q "container_name: fm__${bench}__nginx" "$compose" ||
        fail "$what: docker-compose.yml has no container_name for nginx"

    fmx info "$bench" --json
    expect_rc 0 "$what: fmx info after the swap"
    expect_json

    fmx list --json
    expect_rc 0 "$what: fmx list after the swap"
    [[ "$(_s_list_field "$bench" name)" == "$bench" ]] || fail "$what: fmx list --json does not list $bench"

    expect_http_until "${bench}.localhost" 200
}

# _s8_wait_new_container <bench> <service> <timeout> -- the scaled replica's container id,
# pre-rename (never the canonical fm__<bench>__<service> name a rolling swap keeps the OLD
# container under until the swap finishes). Polls because compose's own `up --scale` can take
# a moment past the log line that announces it starting.
_s8_wait_new_container() {
    local bench="$1" service="$2" timeout="${3:-10}" waited=0 cid name
    while ((waited < timeout * 5)); do
        for cid in $(docker ps --filter "label=com.docker.compose.project=$bench" \
            --filter "label=com.docker.compose.service=$service" -q); do
            name="$(docker inspect -f '{{.Name}}' "$cid" 2>/dev/null | sed 's#^/##')"
            [[ "$name" != "fm__${bench}__${service}" ]] && { printf '%s' "$cid"; return 0; }
        done
        sleep 0.2
        waited=$((waited + 1))
    done
    return 1
}

describe S8 "a rolling swap that fails late leaves a normal bench"
case_S8() {
    local bench
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    expect_http_until "${bench}.localhost" 200

    fmx info "$bench" --json
    local before_image
    before_image="$(json_res 'image')"

    # (a) the new nginx replica is disconnected from the shared front network the instant it
    # exists -- well before its own health check even starts, let alone before fmx reaches
    # "waiting for the front proxy to add" -- so docker-gen never has anything to render for
    # it in the first place. A deterministic miss of the 15s PROXY_CONFIRM_DEADLINE
    # (deploy_orchestrator.py), not a race: pausing the WHOLE proxy at that LATER log line
    # used to try to win a race it almost always lost -- docker-gen reacts to the container's
    # own network-attach event, which fires the moment it is created, typically seconds
    # before "waiting for the front proxy" prints (once the health check in between has run),
    # so the render was usually already done by the time anything reacted to that later line.
    # A hang bug in proxy_confirm.py's own docker-exec briefly masked that the race never
    # actually landed; fixed separately.
    local retag_a
    retag_a="${EF_APP_IMAGE%:*}:s8a-$(date +%s)"
    docker tag "$EF_APP_IMAGE" "$retag_a"
    local combined_a
    combined_a="$(mktemp)"
    log "  $(c_dim "\$ fmx switch $bench $retag_a --rolling --no-migrate  (backgrounded, disconnecting the new nginx replica the instant it exists)")"
    # Slot taken inside the subshell (see S5 above); this one just finishes on its own (no
    # kill), so the slot frees the normal way once the `wait` below returns.
    # PYTHONUNBUFFERED=1 + _mr_wait_for: same trap as S5 -- a fast run can bundle a marker with
    # fmx's own exit before Python's buffered stdout ever flushes it.
    local slotmark; slotmark="$(mktemp -u)"
    ( acquire_build_slot
      : >"$slotmark"
      COLUMNS=500 PYTHONUNBUFFERED=1 exec setsid "$FM_BIN" --non-interactive switch "$bench" "$retag_a" --rolling --no-migrate
    ) >"$combined_a" 2>&1 &
    local switch_pid_a=$!
    bg_slot_wait_ready "$slotmark"
    rm -f "$slotmark"
    if ! _mr_wait_for "$combined_a" 'Rolling: starting new nginx replica' 90; then
        kill -9 "$switch_pid_a" 2>/dev/null
        wait "$switch_pid_a" 2>/dev/null
        rm -f "$combined_a"
        docker rmi -f "$retag_a" >/dev/null 2>&1 || true
        setup_error "never saw 'starting new nginx replica' within 90s; nothing to disconnect, so this run tested nothing"
        return 1
    fi
    local new_nginx_a
    new_nginx_a="$(_s8_wait_new_container "$bench" nginx 10)"
    if [[ -z "$new_nginx_a" ]]; then
        kill -9 "$switch_pid_a" 2>/dev/null
        wait "$switch_pid_a" 2>/dev/null
        rm -f "$combined_a"
        docker rmi -f "$retag_a" >/dev/null 2>&1 || true
        setup_error "could not find the new (scaled) nginx replica to disconnect within 10s"
        return 1
    fi
    docker network disconnect fm-frontend-network "$new_nginx_a" 2>/dev/null
    wait "$switch_pid_a"
    FM_RC=$?
    FM_STDOUT="$(cat "$combined_a")"
    FM_STDERR=""
    FM_OUT="$FM_STDOUT"
    printf '%s\n' "$FM_OUT" >>"$CURRENT_LOG"
    rm -f "$combined_a"

    expect_rc 1 "a rolling swap whose new nginx replica never reaches the front proxy"
    grep -q 'Rolling: swap failed before old left' <<<"$FM_OUT" ||
        fail "expected 'swap failed before old left' with the new replica disconnected, got: $FM_OUT"
    _s8_assert_clean_bench "$bench" "new replica disconnected before the proxy ever saw it (before old left)"
    fmx info "$bench" --json
    expect_res 'image' "$before_image"
    [[ "$(_s_container_image "fm__${bench}__frappe")" == "$before_image" ]] ||
        fail "the frappe container is not running the old (pre-switch) image after the abort"
    docker rmi -f "$retag_a" >/dev/null 2>&1 || true

    # (b) the bench directory is made read-only the instant fmx says it is retiring old -- by
    # then `old_retiring` is already true (deploy_orchestrator.py), so ANY later failure must
    # unwind FORWARD onto the new replicas (`_finish_rolling_after_old_retired`), never back
    # onto old. `render_image_compose`'s own atomic write (temp file + rename, same directory)
    # is the last real step of a successful rolling swap and the easiest to break purely on
    # the host side: a read-only bench directory cannot hold the temp file the rename needs,
    # so a genuinely late failure is produced on every run, not raced into.
    local retag_b
    retag_b="${EF_APP_IMAGE%:*}:s8b-$(date +%s)"
    docker tag "$EF_APP_IMAGE" "$retag_b"
    local bench_dir="$EF_FRAPPE_HOME/sites/$bench"
    # Restored however this case exits: a read-only bench directory left behind would fail
    # every later case that touches it.
    trap 'chmod u+w "'"$bench_dir"'" 2>/dev/null || true; trap - RETURN' RETURN
    local combined_b
    combined_b="$(mktemp)"
    log "  $(c_dim "\$ fmx switch $bench $retag_b --rolling --no-migrate  (backgrounded, bench directory made read-only the instant old starts retiring)")"
    local slotmark; slotmark="$(mktemp -u)"
    ( acquire_build_slot
      : >"$slotmark"
      COLUMNS=500 PYTHONUNBUFFERED=1 exec setsid "$FM_BIN" --non-interactive switch "$bench" "$retag_b" --rolling --no-migrate
    ) >"$combined_b" 2>&1 &
    local switch_pid_b=$!
    bg_slot_wait_ready "$slotmark"
    rm -f "$slotmark"
    if ! _mr_wait_for "$combined_b" 'retiring old nginx replica' 90; then
        kill -9 "$switch_pid_b" 2>/dev/null
        wait "$switch_pid_b" 2>/dev/null
        rm -f "$combined_b"
        docker rmi -f "$retag_b" >/dev/null 2>&1 || true
        setup_error "never saw 'retiring old nginx replica' within 90s; the bench directory was never made read-only, so this run tested nothing"
        return 1
    fi
    chmod 555 "$bench_dir"
    # `_finish_rolling_after_old_retired` re-renders this SAME compose file to restore the
    # canonical container_name once the ORIGINAL render has already failed and landed here --
    # restoring write access the instant fmx prints that it has (not after `wait` below
    # returns, by which point fmx's own recovery render has already failed too) is what lets
    # THAT second render actually succeed, instead of leaving the file stuck in its mid-swap
    # (container_name-less) shape for every assertion below to trip over.
    ( tail -F -n0 "$combined_b" 2>/dev/null | grep -m1 'Rolling: swap failed after old left' >/dev/null
      chmod u+w "$bench_dir" 2>/dev/null ) &
    local restore_watcher_pid=$!
    wait "$switch_pid_b"
    FM_RC=$?
    FM_STDOUT="$(cat "$combined_b")"
    FM_STDERR=""
    FM_OUT="$FM_STDOUT"
    printf '%s\n' "$FM_OUT" >>"$CURRENT_LOG"
    rm -f "$combined_b"
    kill "$restore_watcher_pid" 2>/dev/null
    wait "$restore_watcher_pid" 2>/dev/null
    chmod u+w "$bench_dir" 2>/dev/null

    expect_rc 1 "a rolling swap whose late compose write is blocked"
    grep -q 'Rolling: swap failed after old left' <<<"$FM_OUT" ||
        fail "expected 'swap failed after old left' with the bench directory read-only, got: $FM_OUT"
    _s8_assert_clean_bench "$bench" "bench directory read-only once old started retiring (after old left)"
    fmx info "$bench" --json
    expect_res 'image' "$retag_b"
    [[ "$(_s_container_image "fm__${bench}__frappe")" == "$retag_b" ]] ||
        fail "the frappe container is not running the new image after the forward-unwind"
    docker rmi -f "$retag_b" >/dev/null 2>&1 || true
}

describe S9 "a hook or finishing-step failure is recorded truthfully"
case_S9() {

    # (a) B18: a post-restart host hook that fails. The deploy already swapped onto the new
    # image before this hook runs, so a failing hook is surfaced but the outcome is still
    # success: the image stays, the failure is noted on the deploy record, nothing parks.
    local bench_a
    snapshot_bench image-prod || return
    bench_a="$SNAPSHOT_BENCH"
    expect_http_until "${bench_a}.localhost" 200

    local cfg_a="$EF_FRAPPE_HOME/sites/$bench_a/bench_config.toml"
    local retag_a
    retag_a="${EF_APP_IMAGE%:*}:s9a-$(date +%s)"
    docker tag "$EF_APP_IMAGE" "$retag_a"
    _ef_toml_set_str "$cfg_a" switch.hooks.host.after_restart 'exit 1'

    fmx switch "$bench_a" "$retag_a"
    expect_rc 1 "a switch whose host after_restart hook fails"

    _ef_toml_set_str "$cfg_a" switch.hooks.host.after_restart ""

    fmx info "$bench_a" --json
    [[ "$(_s_maintenance_on "$bench_a")" == "1" ]] && fail "maintenance_mode left on after a hook-only failure"
    [[ "$(_s_rq_suspended "$bench_a")" == "0" ]] || fail "rq:suspended left set after a hook-only failure"
    expect_http_until "${bench_a}.localhost" 200
    docker rmi -f "$retag_a" >/dev/null 2>&1 || true

    # (b) B31: a finishing-phase failure after the schema already moved. install-app fails
    # against an app the image carries with nothing real behind it, so finalize's new-app
    # install -- running after the new image is already live and every site has migrated --
    # fails and the bench parks instead of resuming into a half-finished finalize.
    local bench_b=e2es9b
    fmx create "$bench_b" --runtime image --app-image "$EF_APP_IMAGE" --environment prod
    cleanup_bench "$bench_b"
    expect_rc 0 "create an image bench for the finishing-phase failure" || return
    expect_http_until "${bench_b}.localhost" 200

    local img
    img="$(_s9_build_fakeapp_schema_image "$EF_APP_IMAGE" e2e_s9_extra)"
    [[ -n "$img" ]] || {
        fail "could not build the fakeapp+schema-diff image for S9b"
        return
    }

    fmx switch "$bench_b" "$img" --migrate
    expect_rc 1 "a switch whose finalize step fails after the schema moved"

    fmx info "$bench_b" --json
    expect_res 'unfinished_switch.app_image' "$img"
    [[ "$(_s_maintenance_on "$bench_b")" == "1" ]] || fail "maintenance_mode not left on after a finalize-phase park"
    [[ "$(_s_rq_suspended "$bench_b")" == "1" ]] || fail "rq:suspended not set after a finalize-phase park"

    fmx switch "$bench_b" --dismiss
    expect_rc 0 "--dismiss clears a finalize-phase park"

    fmx info "$bench_b" --json
    [[ "$(_s_rq_suspended "$bench_b")" == "0" ]] || fail "rq:suspended left set after --dismiss"
    [[ "$(_s_maintenance_on "$bench_b")" == "1" ]] && fail "maintenance_mode left on after --dismiss"
    expect_http_until "${bench_b}.localhost" 200 / 120

    docker rmi -f "$img" >/dev/null 2>&1 || true
}

describe S10 "fmx restart --rolling killed between the new replica going healthy and the old one retiring leaves a bench fmx can still read, and fmx start repairs it"
case_S10() {
    local bench
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    expect_http_until "${bench}.localhost" 200

    local combined
    combined="$(mktemp)"
    log "  $(c_dim "\$ fmx restart $bench --rolling  (backgrounded, killed right after the new nginx replica goes healthy)")"
    COLUMNS=500 setsid "$FM_BIN" --non-interactive restart "$bench" --rolling >"$combined" 2>&1 &
    local pid=$!

    timeout 90 tail -F -n0 "$combined" 2>/dev/null | grep -m1 'Rolling: new nginx replica .* healthy' >/dev/null
    kill -9 "$pid" 2>/dev/null
    wait "$pid" 2>/dev/null
    cat "$combined" >>"$CURRENT_LOG"
    rm -f "$combined"

    fmx info "$bench" --json
    expect_rc 0 "fmx info right after the kill"

    fmx start "$bench"
    expect_rc 0 "fmx start repairs the stranded bench"

    _s8_assert_clean_bench "$bench" "after fmx start repaired a killed rolling restart"
}

describe S11 "a switch killed mid-migrate pins the workers compose and the deploy record to its target; going back repins the workers compose and the running worker/schedule containers to the image the bench serves"
case_S11() {
    local bench
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"
    expect_http_until "${bench}.localhost" 200

    local img
    img="$(_s_build_schema_diff_image "$EF_APP_IMAGE" e2e_s11_extra)"
    [[ -n "$img" ]] || {
        fail "could not build the schema-diff image for S11"
        return
    }

    local out err
    out="$(mktemp)"
    err="$(mktemp)"
    log "  $(c_dim "\$ fmx switch $bench $img --migrate  (backgrounded, killed outright mid-migrate)")"
    # Slot taken inside the subshell (see S5 above). The slotmark lets the parent wait out a
    # contended slot before the 120s migrate-detection deadline below starts counting.
    local slotmark; slotmark="$(mktemp -u)"
    ( acquire_build_slot; : >"$slotmark"; COLUMNS=500 exec setsid "$FM_BIN" --non-interactive switch "$bench" "$img" --migrate ) >"$out" 2>"$err" &
    local pid=$!
    bg_slot_wait_ready "$slotmark"
    rm -f "$slotmark"

    if ! _s_wait_for_oneoff_migrate "$bench" 120; then
        fail "the one-shot migrate container never appeared within 120s"
        kill -9 "$pid" 2>/dev/null
        wait "$pid" 2>/dev/null
        rm -f "$out" "$err"
        docker rmi -f "$img" >/dev/null 2>&1 || true
        return
    fi

    kill -9 "$pid"
    wait "$pid" 2>/dev/null
    rm -f "$out" "$err"
    _s_wait_for_no_oneoff_migrate "$bench" 120 ||
        log "  $(c_dim "the orphaned migrate one-shot was still running after 120s; continuing anyway")"

    # ruamel's round-trip dumper only PRESERVES a scalar's original quoting; once
    # `_pin_workers`/`generate_compose` assign a freshly-computed image string the quotes are
    # gone (a plain docker reference has no character that forces one), so the image: line
    # reads `image: repo:tag`, not `image: "repo:tag"` -- the quoted-only pattern this used to
    # be matched nothing and silently read as "" instead of failing loudly on a mismatch.
    local workers_compose="$EF_FRAPPE_HOME/sites/$bench/docker-compose.workers.yml"
    local file_images
    file_images="$(sed -nE 's/^[[:space:]]*image: *"?([^"[:space:]]+)"?[[:space:]]*$/\1/p' "$workers_compose" | sort -u)"
    [[ "$file_images" == "$img" ]] ||
        fail "docker-compose.workers.yml pins workers to: $file_images, wanted only $img"

    fmx switch "$bench" --previous --restore-db --yes
    expect_rc 0 "--previous --restore-db resolves the kill -9 park"
    expect_http_until "${bench}.localhost" 200 / 120

    # The web/worker/schedule tiers stay on the OLD image until an actual swap runs -- by
    # design, see --no-drain's own `restart_workers_containers_services(recreate=False, ...)`
    # a few lines above the migrate call -- so the real-container half of "one writer for
    # worker pins" (400ba160) is provable only once the recovery swap above has actually run,
    # not mid-migrate. Check it here, against what the bench serves again: EF_APP_IMAGE.
    file_images="$(sed -nE 's/^[[:space:]]*image: *"?([^"[:space:]]+)"?[[:space:]]*$/\1/p' "$workers_compose" | sort -u)"
    [[ "$file_images" == "$EF_APP_IMAGE" ]] ||
        fail "after the rollback, docker-compose.workers.yml pins workers to: $file_images, wanted only $EF_APP_IMAGE"

    local sched_image longw_image
    sched_image="$(docker inspect -f '{{.Config.Image}}' "fm__${bench}__schedule" 2>/dev/null)"
    longw_image="$(docker inspect -f '{{.Config.Image}}' "fm__${bench}__long-worker" 2>/dev/null)"
    [[ "$sched_image" == "$EF_APP_IMAGE" ]] ||
        fail "after the rollback, the running schedule container is on '$sched_image', wanted $EF_APP_IMAGE"
    [[ "$longw_image" == "$EF_APP_IMAGE" ]] ||
        fail "after the rollback, the running long-worker container is on '$longw_image', wanted $EF_APP_IMAGE"

    docker rmi -f "$img" >/dev/null 2>&1 || true
}
