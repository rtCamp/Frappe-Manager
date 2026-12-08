#!/usr/bin/env bash
# Group E -- bake, switch, deploy state. Group F -- update and migrate.

EF_FRAPPE_HOME="${FRAPPE_MANAGER_HOME:-$HOME/frappe}"

# fmx's own venv python: guaranteed to have tomlkit (fmx itself imports it to run at all),
# unlike a bare system python3, which this host may not have it on.
_ef_fm_py() {
    local dir
    dir="$(dirname "$FM_BIN")"
    if [[ -x "$dir/python3" ]]; then
        printf '%s' "$dir/python3"
    else
        printf '%s' python3
    fi
}

# _ef_toml_get <file> <dotted.path> -- the scalar at that path, or empty when absent. jq is
# not installable on this host; a hand-rolled TOML reader is too easy to misquote.
_ef_toml_get() {
    "$(_ef_fm_py)" -c '
import sys, tomlkit
doc = tomlkit.parse(open(sys.argv[1]).read())
node = doc
for key in sys.argv[2].split("."):
    if not isinstance(node, dict) or key not in node:
        print("")
        sys.exit(0)
    node = node[key]
print(node)
' "$1" "$2" 2>/dev/null
}

# _ef_toml_set_str <file> <dotted.path> <value> -- writes a string scalar, creating any
# missing intermediate table.
_ef_toml_set_str() {
    "$(_ef_fm_py)" -c '
import sys, tomlkit
path, dotted, value = sys.argv[1], sys.argv[2], sys.argv[3]
doc = tomlkit.parse(open(path).read())
node = doc
keys = dotted.split(".")
for key in keys[:-1]:
    if key not in node or not isinstance(node[key], dict):
        node[key] = tomlkit.table()
    node = node[key]
node[keys[-1]] = value
with open(path, "w") as fh:
    fh.write(tomlkit.dumps(doc))
' "$1" "$2" "$3"
}

# _ef_json_len <dotted.path> -- length of the list/dict/string on stdin at that path, or -1.
# Same convention as lib.sh's own json_get (python3, since jq is absent), kept here because
# counting a list is the one thing json_get does not do.
_ef_json_len() {
    python3 -c '
import json, sys
try:
    doc = json.load(sys.stdin)
except Exception:
    print(-1)
    sys.exit(0)
for key in sys.argv[1].split("."):
    if not key:
        continue
    if isinstance(doc, list) and key.isdigit():
        doc = doc[int(key)]
    elif isinstance(doc, dict) and key in doc:
        doc = doc[key]
    else:
        print(-1)
        sys.exit(0)
print(len(doc) if isinstance(doc, (list, dict, str)) else -1)
' "$1"
}

describe E1 "bake builds an app image + nginx companion from a bench's live workspace and loads both locally"
case_E1() {
    _ef_ensure_baked_image || return

    [[ -n "$(docker images -q "$EF_APP_IMAGE" 2>/dev/null)" ]] || fail "$EF_APP_IMAGE is not on the local daemon"
    [[ -n "$(docker images -q "$EF_NGINX_IMAGE" 2>/dev/null)" ]] || fail "$EF_NGINX_IMAGE is not on the local daemon"

    local apps
    apps="$(docker inspect -f '{{index .Config.Labels "fm.apps"}}' "$EF_APP_IMAGE" 2>/dev/null)"
    [[ "$apps" == *frappe* ]] || fail "fm.apps label does not record frappe: $apps"
}

describe E2 "a standalone bake needs no bench: --apps and --config both drive it, --python/--node honoured"
case_E2() {
    local tag1 node_label
    tag1="localhost/fm-e2e-matrix/e2-apps:$(date +%s)"
    fmx bake --apps frappe --app-image "$tag1" --python 3.14 --node 24
    expect_rc 0 "standalone bake driven by --apps/--python/--node, no bench involved"
    expect_out 'Baked image'
    [[ "$(docker inspect -f '{{index .Config.Labels "fm.python.version"}}' "$tag1" 2>/dev/null)" == 3.14* ]] ||
        fail "fm.python.version label does not reflect --python 3.14"
    node_label="$(docker inspect -f '{{index .Config.Labels "fm.node.version"}}' "$tag1" 2>/dev/null)"
    # The label carries fnm's own alias verbatim, which is a `v`-prefixed full version.
    [[ "$node_label" == v24* || "$node_label" == 24* ]] ||
        fail "fm.node.version label does not reflect --node 24"

    local tag2
    tag2="localhost/fm-e2e-matrix/e2-config:$(date +%s)"
    fmx bake --app-image "$tag2" --config $'[[apps]]\nname = "frappe"\nrepo = "frappe/frappe"\n' --source provision
    expect_rc 0 "standalone bake driven entirely by --config: no --apps, no bench"
    expect_out 'Baked image'

    docker rmi -f "$tag1" "${tag1%:*}-nginx:${tag1##*:}" "$tag2" "${tag2%:*}-nginx:${tag2##*:}" >/dev/null 2>&1 || true
}

describe E3 "bake's --nginx-image names the companion; switch resolves it from the fm.nginx.image label, never a derived name"
case_E3() {
    _ef_ensure_baked_image || return

    local tag
    tag="localhost/fm-e2e-matrix/e3-app:$(date +%s)"
    local nginx_tag="localhost/fm-e2e-matrix/e3-side-assets:custom"
    local naive_derived="${tag%:*}-nginx:${tag##*:}"

    fmx bake --apps frappe --app-image "$tag" --nginx-image "$nginx_tag"
    expect_rc 0 "standalone bake with an explicit --nginx-image"
    if [[ $FM_RC -eq 0 ]]; then
        [[ "$(docker inspect -f '{{index .Config.Labels "fm.nginx.image"}}' "$tag" 2>/dev/null)" == "$nginx_tag" ]] ||
            fail "fm.nginx.image label on $tag is not $nginx_tag"
        docker image inspect "$naive_derived" >/dev/null 2>&1 &&
            fail "the naively-derived companion $naive_derived exists locally; it would mask a derivation bug"

        fmx create e2ee3 --runtime image --app-image "$EF_APP_IMAGE" --environment prod
        cleanup_bench e2ee3
        expect_rc 0 "create an image bench to switch from"
        if [[ $FM_RC -eq 0 ]]; then
            fmx switch e2ee3 "$tag"
            expect_rc 0 "switch with no --nginx-image: resolve the companion from the label"
            expect_container_running "fm__e2ee3__nginx"
        fi
    fi

    docker rmi -f "$tag" "$nginx_tag" >/dev/null 2>&1 || true
}

describe E4 "switch refuses a mount-runtime bench by design, and moves an image bench to a new deploy"
case_E4() {
    local second=""
    local mount_bench
    snapshot_bench mount-dev || return
    mount_bench="$SNAPSHOT_BENCH"

    fmx switch "$mount_bench" "$EF_APP_IMAGE"
    expect_rc 1 "switch refuses a mount-runtime bench"
    expect_out 'image runtime'

    local img_bench
    snapshot_bench image-prod || return
    img_bench="$SNAPSHOT_BENCH"

    second="${EF_APP_IMAGE%:*}:e4-$(date +%s)"
    docker tag "$EF_APP_IMAGE" "$second"

    fmx switch "$img_bench" "$second"
    expect_rc 0 "switch to a second deploy"

    fmx info "$img_bench" --json
    expect_res 'image' "$second"
    expect_res 'previous_image' "$EF_APP_IMAGE"

    [[ -n "$second" ]] && docker rmi -f "$second" >/dev/null 2>&1
}

describe E5 "switch --previous rolls back by reading the state table, and --keep N trims history"
case_E5() {
    local bench img_b="" img_c=""
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"

    img_b="${EF_APP_IMAGE%:*}:e5b-$(date +%s)"
    img_c="${EF_APP_IMAGE%:*}:e5c-$(date +%s)"
    docker tag "$EF_APP_IMAGE" "$img_b"
    docker tag "$EF_APP_IMAGE" "$img_c"

    fmx switch "$bench" "$img_b"
    expect_rc 0 "first switch"
    fmx switch "$bench" "$img_c"
    expect_rc 0 "second switch"

    fmx switch "$bench" --previous
    expect_rc 0 "switch --previous"
    fmx info "$bench" --json
    # The target comes from [deployments].previous.app_image, read off bench_config.toml --
    # never from docker's own notion of "latest" or which tag was built most recently.
    expect_res 'image' "$img_b"
    expect_res 'previous_image' "$img_c"

    fmx switch "$bench" "$img_c" --keep 1
    expect_rc 0 "forward switch with --keep 1"
    fmx info "$bench" --json
    local depth
    depth="$(_ef_json_len 'result.deploys' <<<"$FM_STDOUT")"
    [[ "$depth" -eq 1 ]] || fail "deploy history has $depth row(s) after --keep 1, wanted 1"

    [[ -n "$img_b" ]] && { docker rmi -f "$img_b" "$img_c" >/dev/null 2>&1 || true; }
}

describe E6 "switch --restore-db needs --yes to proceed unattended; --no-migrate still skips the bench migrate"
case_E6() {
    local bench second=""
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"

    second="${EF_APP_IMAGE%:*}:e6-$(date +%s)"
    docker tag "$EF_APP_IMAGE" "$second"

    fmx shell "$bench" --bench-console -c 'import frappe; frappe.get_doc({"doctype": "ToDo", "description": "fm-e2e-e6-before"}).insert(ignore_permissions=True); frappe.db.commit()'
    expect_rc 0 "write a row the pre-switch backup must carry"

    fmx switch "$bench" "$second"
    expect_rc 0 "first switch records a DB backup on the deploy it leaves behind"

    fmx shell "$bench" --bench-console -c 'import frappe; frappe.get_doc({"doctype": "ToDo", "description": "fm-e2e-e6-after"}).insert(ignore_permissions=True); frappe.db.commit()'
    expect_rc 0 "write a row only --restore-db's snapshot should lack"

    fmx switch "$bench" "$EF_APP_IMAGE" --restore-db --no-migrate
    expect_rc 1 "--restore-db refuses unattended without --yes"

    fmx switch "$bench" "$EF_APP_IMAGE" --restore-db --yes --no-migrate

    fmx info "$bench" --json
    expect_res 'image' "$EF_APP_IMAGE"
    expect_res 'deploys.0.migrate_status' 'skipped'

    # Proves --restore-db actually moved data, not just the words and the image field: the
    # row written before the backed-up switch survives, the row written only afterward does
    # not -- a restore that moves zero rows, or imports the wrong dump, fails one of these.
    fmx shell "$bench" --bench-console -c 'import frappe; before = 1 if frappe.db.exists("ToDo", {"description": "fm-e2e-e6-before"}) else 0; after = 1 if frappe.db.exists("ToDo", {"description": "fm-e2e-e6-after"}) else 0; print(f"RESTORE_CHECK before={before} after={after}")'
    expect_rc 0 "read back the restored data"
    expect_out 'RESTORE_CHECK before=1 after=0'

    [[ -n "$second" ]] && docker rmi -f "$second" >/dev/null 2>&1
}

describe E7 "switch --rolling minimises dropped requests through the swap and recovers; --no-rolling recreates and makes no such claim"
case_E7() {
    local bench img_b="" img_c=""
    snapshot_bench image-prod || return
    bench="$SNAPSHOT_BENCH"

    expect_http "${bench}.localhost" 200

    img_b="${EF_APP_IMAGE%:*}:e7b-$(date +%s)"
    img_c="${EF_APP_IMAGE%:*}:e7c-$(date +%s)"
    docker tag "$EF_APP_IMAGE" "$img_b"
    docker tag "$EF_APP_IMAGE" "$img_c"

    local probe_log probe_pid
    probe_log="$(mktemp)"
    (
        while true; do
            curl -s -o /dev/null -w '%{http_code}\n' --max-time 2 -H "Host: ${bench}.localhost" http://127.0.0.1/ >>"$probe_log" 2>/dev/null
            sleep 0.2
        done
    ) &
    probe_pid=$!

    fmx switch "$bench" "$img_b" --rolling --no-migrate
    expect_rc 0 "rolling switch"
    expect_out 'Rolling web swap'

    kill "$probe_pid" 2>/dev/null
    wait "$probe_pid" 2>/dev/null

    local bad total
    total="$(wc -l <"$probe_log" | tr -d ' ')"
    # bad=0 on an empty file is not "nothing dropped", it is "nothing probed" -- the switch
    # finished before the background loop above ever ran.
    [[ "${total:-0}" -gt 0 ]] || fail "rolling switch's probe loop produced no samples -- the drop count below would pass on nothing"
    bad="$(grep -vc '^200$' "$probe_log" 2>/dev/null)"
    # A rolling swap minimises the request-drop window, it does not close it: the shared
    # proxy is a stock image whose workers re-read routing asynchronously. A manual
    # 769-probe repro of this exact swap measured exactly one dropped probe; 3 absorbs that
    # known race three times over while still failing loudly on a regression toward the
    # mechanism this matrix once measured at 2118 bad probes (docker network disconnect).
    [[ "${bad:-0}" -le 3 ]] || fail "rolling swap served $bad non-200 probe(s): $(sort -u "$probe_log" | tr '\n' ' ')"
    rm -f "$probe_log"
    expect_http "${bench}.localhost" 200

    fmx switch "$bench" "$img_c" --no-rolling --no-migrate
    expect_rc 0 "non-rolling switch"
    expect_out 'recreate'
    expect_not_out 'Rolling web swap'

    [[ -n "$img_b" ]] && { docker rmi -f "$img_b" "$img_c" >/dev/null 2>&1 || true; }
}

describe E8 "bake reconstructs a detached-HEAD app's exact tagged commit, never falling back to its default branch"
case_E8() {
    local bench=e2ee8
    fmx create "$bench" --environment dev --bench-only
    expect_rc 0 "create a bench to detach frappe's HEAD in"
    cleanup_bench "$bench"

    local frappe_dir
    frappe_dir="$(_b_workspace "$bench")/apps/frappe"
    expect_dir "$frappe_dir"

    # A real, already-pushed tag: bake re-clones from origin, so a tag that only existed in
    # this local checkout would be invisible to it. v16.0.0 is the same major line the base
    # image already targets, so this is a content difference (an old version string), not a
    # python/node compatibility gamble the way an older major version would be.
    #
    # Upstream never bumped __version__ off "16.0.0-dev" for this exact tag -- v16.1.0 onward
    # carry a clean bumped string, but v16.0.0's own commit (frappe/frappe@fcbe4d62) still reads
    # "16.0.0-dev" (confirmed against raw.githubusercontent.com/frappe/frappe/v16.0.0). develop's
    # default branch is "17.0.0-dev" at the time of writing, so this string still distinguishes
    # "cloned the tag" from "fell back to the default branch".
    if ! (cd "$frappe_dir" && git fetch --quiet --depth 1 origin tag v16.0.0 && git checkout --quiet --detach v16.0.0); then
        fail "could not detach frappe's HEAD onto v16.0.0"
        return
    fi

    local tag nginx_tag
    tag="localhost/fm-e2e-matrix/e8-detached:$(date +%s)"
    nginx_tag="${tag%:*}-nginx:${tag##*:}"
    fmx_t 1800 bake "$bench" --app-image "$tag" --source provision
    expect_rc 0 "bake from a detached-HEAD bench"
    if [[ $FM_RC -ne 0 ]]; then
        docker rmi -f "$tag" "$nginx_tag" >/dev/null 2>&1
        return
    fi

    docker run --rm --entrypoint bash "$tag" \
        -c "grep -q \"__version__ = \\\"16.0.0-dev\\\"\" /workspace/frappe-bench/apps/frappe/frappe/__init__.py"
    [[ $? -eq 0 ]] ||
        fail "baked image's frappe is not v16.0.0's own version string -- the detached tag was not what got cloned"

    docker rmi -f "$tag" "$nginx_tag" >/dev/null 2>&1 || true
}

describe E9 "a workspace-source bake never copies a site's own data, and leaves .uv/cache empty but writable"
case_E9() {
    local bench
    snapshot_bench mount-dev || return
    bench="$SNAPSHOT_BENCH"
    expect_http_until "${bench}.localhost" 200

    local fb big_file uv_cache
    fb="$(_b_workspace "$bench")"
    big_file="$fb/sites/${bench}.localhost/private/files/e2e_b123_big.bin"
    mkdir -p "$(dirname "$big_file")"
    head -c 20M /dev/urandom >"$big_file"

    uv_cache="$fb/.uv/cache"
    mkdir -p "$uv_cache"
    head -c 1M /dev/urandom >"$uv_cache/e2e_b124_wheel.whl"

    local tag nginx_tag
    tag="localhost/fm-e2e-matrix/e9-workspace:$(date +%s)"
    nginx_tag="${tag%:*}-nginx:${tag##*:}"
    fmx bake "$bench" --app-image "$tag" --source workspace
    expect_rc 0 "workspace-source bake"
    if [[ $FM_RC -ne 0 ]]; then
        docker rmi -f "$tag" "$nginx_tag" >/dev/null 2>&1
        return
    fi

    docker run --rm --entrypoint bash "$tag" \
        -c "test -f /workspace/frappe-bench/sites/${bench}.localhost/private/files/e2e_b123_big.bin" &&
        fail "the baked image carries the site's own private file -- workspace bake copied site data"

    docker run --rm --entrypoint bash "$tag" -c 'test -d /workspace/frappe-bench/.uv/cache' ||
        fail "the baked image has no .uv/cache directory at all"
    docker run --rm --entrypoint bash "$tag" \
        -c 'test -f /workspace/frappe-bench/.uv/cache/e2e_b124_wheel.whl' &&
        fail "the baked image's .uv/cache still carries the host's wheel cache"
    docker run --rm --entrypoint bash "$tag" \
        -c 'touch /workspace/frappe-bench/.uv/cache/e2e_b124_probe && rm /workspace/frappe-bench/.uv/cache/e2e_b124_probe' ||
        fail ".uv/cache in the baked image is not writable"

    docker rmi -f "$tag" "$nginx_tag" >/dev/null 2>&1 || true
}

describe F1 "update --dry-run plans the same change --yes later applies: environment, restart-policy, upload-limit"
case_F1() {
    local bench
    snapshot_bench mount-dev || return
    bench="$SNAPSHOT_BENCH"

    fmx update "$bench" --environment prod --developer-mode disable --restart-policy on-failure --upload-limit 50M --dry-run
    expect_rc 0 "update --dry-run"
    expect_out 'prod'
    expect_out 'on-failure'
    expect_out '50M'

    fmx update "$bench" --environment prod --developer-mode disable --restart-policy on-failure --upload-limit 50M --yes
    expect_rc 0 "apply the planned update"

    fmx info "$bench" --json
    expect_res 'environment' 'prod'
    expect_res 'restart_policy' 'on-failure'
    expect_res 'sites.0.upload_limit' '50M'
    grep -Eq 'developer_mode[[:space:]]*=[[:space:]]*false' "${EF_FRAPPE_HOME}/sites/${bench}/bench_config.toml" ||
        fail "developer_mode not persisted as disabled"
}

describe F2 "update --python/--node recreate the venv; --recreate-python-env rebuilds it in place"
case_F2() {
    local bench
    snapshot_bench mount-dev || return
    bench="$SNAPSHOT_BENCH"

    fmx update "$bench" --python 3.14 --node 24 --yes
    expect_rc 0 "bump python/node (recreate is the default alongside --python)"

    fmx shell "$bench" -c 'python3 --version'
    expect_rc 0 "read the venv's python version"
    expect_out '3\.14'

    local venv_dir="${EF_FRAPPE_HOME}/sites/${bench}/workspace/frappe-bench/env"
    expect_dir "$venv_dir"
    # `recreate_venv` always builds a BRAND NEW `env/` (the old one is `mv`'d aside first), so a
    # real rebuild never keeps the old directory's inode -- unlike `find -newer` against a marker
    # file's mtime, this is immune to an NTP step correction landing mid-rebuild on a
    # freshly-booted runner (measured: a `find -newer` version of this check produced one
    # unreproducible FAIL in four otherwise-identical manual reruns of this exact command
    # sequence on a stable, non-rebooting host).
    local venv_inode_before
    venv_inode_before="$(stat -c %i "$venv_dir")"

    fmx update "$bench" --recreate-python-env --yes
    expect_rc 0 "rebuild the venv in place at the recorded versions, reinstalling every app"
    [[ "$(stat -c %i "$venv_dir" 2>/dev/null)" != "$venv_inode_before" ]] ||
        fail "--recreate-python-env left env/ untouched"

    fmx shell "$bench" -c 'python3 --version'
    expect_rc 0 "read the venv's python version after the rebuild"
    expect_out '3\.14'
    expect_http "${bench}.localhost" 200
}

# _f3_ext_redis_container -- the external redis container's name. Fixed as "ext-redis" by the
# CI workflow (.github/workflows/e2e-matrix-fork.yml); overridable for a test host that started
# its own under a different (e.g. scratch-prefixed) name.
_f3_ext_redis_container() { printf '%s' "${FM_E2E_EXT_REDIS_CONTAINER:-ext-redis}"; }

# _f3_ext_redis <db> <redis-cli args...> -- runs redis-cli against db DB on the EXTERNAL redis
# container (NOT any fm__<bench>__redis-* one), via `docker exec` -- the container is the
# redis:7 image, so it carries its own redis-cli; nothing needs installing on the runner.
_f3_ext_redis() {
    local db="$1"
    shift
    docker exec "$(_f3_ext_redis_container)" redis-cli -n "$db" "$@" 2>/dev/null
}

# _f3_ext_wip_member <db> -- same shape as u_update_restart.sh's _u_wip_member, scanning the
# EXTERNAL redis's own DB instead of a fm__<bench>__redis-queue container.
_f3_ext_wip_member() {
    local db="$1" container
    container="$(_f3_ext_redis_container)"
    docker exec "$container" sh -c \
        "for k in \$(redis-cli -n $db --scan --pattern 'rq:wip:*'); do redis-cli -n $db zrange \"\$k\" 0 -1; done" \
        2>/dev/null | tail -1
}

# _f3_wait_ext_job_started <db> [budget=60] -- blocks until the EXTERNAL redis's own DB shows an
# in-flight RQ job (same signal as _u_wait_job_started, against the external server instead of
# a fm__<bench>__redis-queue container), or returns 1 after the budget.
_f3_wait_ext_job_started() {
    local db="$1" budget="${2:-60}" waited=0 container started
    container="$(_f3_ext_redis_container)"
    while ((waited < budget)); do
        started="$(docker exec "$container" sh -c \
            "for k in \$(redis-cli -n $db --scan --pattern 'rq:*'); do case \"\$k\" in *wip*|*started*) redis-cli -n $db zcard \"\$k\";; esac; done" \
            2>/dev/null | awk '{s+=$1} END {print s+0}')"
        [[ "${started:-0}" -gt 0 ]] && return 0
        sleep 2
        waited=$((waited + 2))
    done
    return 1
}

describe F3 "update's redis flags are per-bench; --no-redis-cache/--no-redis-queue return a side to fmx's own container when already there; --redis-cache/--redis-queue really move cache reads/writes and queue execution onto an external redis; --no-redis-queue --abandon-queued and --no-redis really move them back"
case_F3() {
    local bench site
    snapshot_bench mount-dev || return
    bench="$SNAPSHOT_BENCH"
    site="${bench}.localhost"

    fmx update "$bench" --no-redis-cache
    expect_rc 0 "--no-redis-cache is a no-op when the cache is already fmx's own"
    fmx update "$bench" --no-redis-queue
    expect_rc 0 "--no-redis-queue is a no-op when the queue is already fmx's own"
    fmx update "$bench" --no-redis

    if [[ -z "${FM_E2E_EXT_REDIS_URL:-}" ]]; then
        partial_skip "FM_E2E_EXT_REDIS_URL not set -- --redis-cache/--redis-queue against a real external redis"
        return
    fi

    local rcache="fm__${bench}__redis-cache" rqueue="fm__${bench}__redis-queue"
    local site_config db_name
    site_config="$(_b_workspace "$bench")/sites/${site}/site_config.json"
    expect_file "$site_config"
    db_name="$(json_get 'db_name' <"$site_config")"
    [[ -n "$db_name" && "$db_name" != "<missing>" && "$db_name" != "<unparseable>" ]] ||
        fail "could not read this site's own db_name out of $site_config"

    fmx update "$bench" --redis-cache "${FM_E2E_EXT_REDIS_URL}/0" --redis-queue "${FM_E2E_EXT_REDIS_URL}/1" --yes
    expect_rc 0 "point both sides at the external redis"
    grep -q '\[redis\]' "${EF_FRAPPE_HOME}/sites/${bench}/bench_config.toml" || fail "[redis] table not written"

    # fmx suppresses only the container for the side moved out: both sides moved here, so
    # neither per-bench redis container should be running (compose_shape.py:BENCH_REDIS_SERVICES).
    _b_not_running "$rcache"
    _b_not_running "$rqueue"
    expect_http "$site" 200

    # Cache effect: with this site's keys ("<db_name>|*", frappe's RedisWrapper.make_key) cleared
    # from the EXTERNAL db 0, a real request must write them back there. Counting growth alone
    # fails once the cache is warm: CI measured 98 keys before and after a request.
    local cache_after
    docker exec "$(_f3_ext_redis_container)" sh -c \
        "redis-cli -n 0 --scan --pattern '${db_name}|*' | xargs -r redis-cli -n 0 del" >/dev/null 2>&1
    curl -s -o /dev/null --max-time 20 -H "Host: $site" "http://127.0.0.1/"
    cache_after="$(_f3_ext_redis 0 --scan --pattern "${db_name}|*" | wc -l)"
    ((cache_after > 0)) ||
        fail "a site request wrote no key under '${db_name}|' to external redis db 0 after it was cleared -- the cache is not really external"

    # Queue effect: an enqueued job must land in the EXTERNAL db 1's RQ structures AND actually
    # be picked up and finished by the bench's own workers -- proving they consume from the
    # external queue, not just that the job was written there.
    _u_enqueue_sleep_job "$bench" 8
    _f3_wait_ext_job_started 1 60 ||
        fail "the enqueued job never showed as in-flight on external redis db 1 -- the bench's workers are not consuming the external queue"

    local member jobid status waited=0
    member="$(_f3_ext_wip_member 1)"
    jobid="${member%:*}"
    [[ -n "$jobid" ]] || fail "could not read a job id back off external redis db 1's wip registry"
    while ((waited < 60)); do
        status="$(_f3_ext_redis 1 hget "rq:job:$jobid" status | tr -d '[:space:]')"
        [[ "$status" == "finished" ]] && break
        sleep 2
        waited=$((waited + 2))
    done
    [[ "$status" == "finished" ]] ||
        fail "job $jobid never reached status finished on external redis db 1 (last seen '${status:-<gone>}')"

    fmx update "$bench" --no-redis-queue --abandon-queued --yes
    expect_rc 0 "--abandon-queued moves the queue back without waiting for the backlog to drain"
    expect_container_running "$rqueue"

    # A fresh job must now run through the bench's OWN redis-queue container again, and nothing
    # new should land on the external db 1 -- queue execution genuinely moved back, not just config.
    local ext_jobs_before ext_jobs_after own_jobid own_status own_waited=0
    ext_jobs_before="$(_f3_ext_redis 1 --scan --pattern 'rq:job:*' | wc -l)"

    _u_enqueue_sleep_job "$bench" 8
    _u_wait_job_started "$bench" ||
        fail "a job enqueued after --no-redis-queue never showed as in-flight on the bench's own redis-queue"
    own_jobid="$(_u_wip_member "$bench")"
    own_jobid="${own_jobid%:*}"
    while ((own_waited < 60)); do
        own_status="$(_u_job_status "$bench" "$own_jobid" | tr -d '[:space:]')"
        [[ "$own_status" == "finished" ]] && break
        sleep 2
        own_waited=$((own_waited + 2))
    done
    [[ "$own_status" == "finished" ]] ||
        fail "job $own_jobid never reached status finished on the bench's own redis-queue after --no-redis-queue"

    ext_jobs_after="$(_f3_ext_redis 1 --scan --pattern 'rq:job:*' | wc -l)"
    ((ext_jobs_after == ext_jobs_before)) ||
        fail "a new job appeared on external redis db 1 after --no-redis-queue moved the queue back (before=$ext_jobs_before after=$ext_jobs_after)"

    # Return the cache side home too, so later cases sharing this snapshot bench are unaffected.
    fmx update "$bench" --no-redis --yes
    expect_rc 0 "--no-redis returns both sides to fmx's own redis"
    expect_container_running "$rcache"
    expect_container_running "$rqueue"
    # The --no-redis recreate replaces all 8 containers; the web tier needs a moment to answer.
    expect_http_until "$site" 200
}

# Mirrors scripts/e2e/fmx.sh's InjectFailingMigration/RemoveFailingMigration: a real migration
# class dropped into the installed package, version-stamped at the current release and named
# to sort after every shipped migration ('zz'), so it is the only one that ever fails. No fmx
# code knows this file exists.
_ef_migrations_dir() {
    "$(_ef_fm_py)" -c 'import frappe_manager.migration_manager.migrations as m; print(m.__path__[0])' 2>/dev/null
}

_ef_inject_failing_migration() {
    local dir
    dir="$(_ef_migrations_dir)"
    [[ -n "$dir" ]] || return 1
    cat >"$dir/migrate_zz_e2e_rollback_drill.py" <<'PYEOF'
"""E2E matrix F5: an always-failing migration, injected the same way
scripts/e2e/fmx.sh's rollback drill does."""

from packaging.version import Version as PV

from frappe_manager.migration_manager.migration_base import MigrationBase
from frappe_manager.migration_manager.version import Version
from frappe_manager.utils.helpers import get_current_fm_version


class MigrationE2ERollbackDrill(MigrationBase):
    version = Version(PV(get_current_fm_version()).base_version)

    def up(self):
        raise RuntimeError("e2e matrix F5: injected failure")

    def down(self):
        self.output.print("e2e matrix F5: nothing to undo for the injected failure")
PYEOF
}

_ef_remove_failing_migration() {
    local dir
    dir="$(_ef_migrations_dir)"
    [[ -n "$dir" ]] && rm -f "$dir/migrate_zz_e2e_rollback_drill.py"
}

describe F5 "services migrate's --on-failure rollback/halt honour --skip-*-backup under --rerun; migrate all --exclude-bench targets correctly"
case_F5() {
    local cfg="${EF_FRAPPE_HOME}/fm_config.toml"
    local before
    before="$(_ef_toml_get "$cfg" schema.version)"

    _ef_inject_failing_migration || { fail "could not inject the rollback-drill migration"; return; }

    # Rollback: the failed run undoes itself and leaves the ledger where it found it. --rerun
    # is required here: this host is already fully migrated, and without it the command would
    # see "nothing to do" and never reach the injected failure.
    fmx services migrate --yes --on-failure rollback --rerun
    expect_rc 1 "services migrate with the injected failure, --on-failure rollback"
    expect_out 'Rollback complete'
    # A failure may never stamp the ledger ABOVE the running fmx, which is the defect this
    # pins; a host carrying a poisoned value from an older fmx is CORRECTED downwards here,
    # so the invariant is the cap, not equality with whatever was there before.
    local after fmver
    after="$(_ef_toml_get "$cfg" schema.version)"
    fmver="$("$FM_BIN" --version 2>&1 | tr -d ' ')"
    [[ "$after" == "$before" || "$after" == "$fmver" ]] ||
        fail "ledger is v$after after a rolled-back migration (was v$before, fmx is v$fmver)"

    # Halt: state left exactly as the failure stopped it, with the backups it took named.
    fmx services migrate --yes --on-failure halt --rerun
    expect_rc 1 "services migrate with the injected failure, --on-failure halt"
    expect_out 'Halted as requested'
    expect_out 'Backups taken before the failure'

    # --skip-db-backup/--skip-config-backup honoured: no backups taken, so none are named.
    fmx services migrate --yes --on-failure halt --rerun --skip-db-backup --skip-config-backup
    expect_rc 1 "services migrate with the injected failure, skipping both backup kinds"
    expect_out 'Halted as requested'
    expect_not_out 'Backups taken before the failure'

    _ef_remove_failing_migration

    fmx create e2ef5a --environment dev
    cleanup_bench e2ef5a
    expect_rc 0 "create e2ef5a" || return
    fmx create e2ef5b --environment dev
    cleanup_bench e2ef5b
    expect_rc 0 "create e2ef5b" || return

    fmx migrate all --exclude-bench e2ef5b --yes --dry-run
    expect_rc 0 "migrate all --exclude-bench --dry-run"
    expect_out 'e2ef5a'
    expect_not_out 'e2ef5b'
}
