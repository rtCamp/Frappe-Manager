#!/usr/bin/env bash
# Group Z -- see agent://InvS6MigratePerm: the one-shot migrate container used to override
# /entrypoint.sh outright (`compose run --entrypoint <bench> --user frappe`), which skips the
# gosu/setpriv uid remap and resolves "frappe" to the image's baked uid 1000 -- a bare
# PermissionError on the bind-mounted logs/ the instant a uid-1001 host's migrate wrote to it.
# This recreates B17's uid-1001 setup (b_create.sh) on an image bench and drives a REAL
# migrating `fmx switch` across it, the one path B17 itself never exercises.
#
# Reuses s_restart_deploy.sh's _s_build_schema_diff_image and x_switch_combos.sh's _x_my_query --
# every case file is sourced into one process, so these names are already shared.

describe Z60 "a migrating switch on an image bench recreated at a host uid other than 1000 completes instead of halting the one-shot migrate container on a permission error"
case_Z60() {
    _ef_ensure_baked_image || return
    local bench=e2ez60
    fmx create "$bench" --runtime image --app-image "$EF_APP_IMAGE" --environment prod
    expect_rc 0 "create an image bench for the uid-switch case" || return
    cleanup_bench "$bench"
    expect_http_until "${bench}.localhost" 200

    local compose="$EF_FRAPPE_HOME/sites/$bench/docker-compose.yml"
    sed -i -E 's/^([[:space:]]*)USERID:.*/\1USERID: 1001/; s/^([[:space:]]*)USERGROUP:.*/\1USERGROUP: 1001/' "$compose"

    # Same as B17: the entrypoint's uid remap only reshapes the BAKED /workspace/frappe-bench
    # tree that ships inside the image -- the bind-mounted sites/logs/config data dirs
    # (compose_shape.data_binds) pass host ownership straight through untouched. A real uid-1001
    # host created those directories itself, so they are already 1001-owned; sedding
    # USERID/USERGROUP alone fakes a container identity no such host would ever pair with
    # mismatched host dirs. Chown them here too, through a throwaway root container, exactly as
    # B17 does.
    local bench_root="$EF_FRAPPE_HOME/sites/$bench"
    local -a z60_data_dirs=(
        "$bench_root/workspace/frappe-bench/sites"
        "$bench_root/workspace/frappe-bench/logs"
        "$bench_root/workspace/frappe-bench/config"
    )
    local d
    for d in "${z60_data_dirs[@]}"; do
        docker run --rm -v "$d:/d" alpine chown -R 1001:1001 /d >/dev/null
    done

    fmx compose "$bench" up -d --force-recreate frappe
    expect_rc 0 "recreate the frappe container at host uid 1001" || return
    expect_http_until "${bench}.localhost" 200

    # `docker exec` alone would run as the image's configured user, not whatever PID 1 dropped
    # to -- only `docker top` reads the real, host-visible uid of a running process.
    local container="fm__${bench}__frappe" uids
    uids="$(docker top "$container" -o pid,uid | awk 'NR>1{print $2}' | sort -u | tr '\n' ' ')"
    [[ "$uids" == *1001* ]] || fail "no process in $container runs as uid 1001 after the recreate (saw: $uids)"

    # A real schema change (not just a retag), so the migrate this case exists to prove runs
    # clean actually has an ALTER TABLE to apply.
    local img
    img="$(_s_build_schema_diff_image "$EF_APP_IMAGE" e2e_z60_extra)"
    [[ -n "$img" ]] || { fail "could not build the schema-diff image for Z60"; return; }

    fmx switch "$bench" "$img" --migrate
    expect_rc 0 "a migrating switch on a uid-1001 image bench" || return
    expect_out 'Rolling web swap'

    expect_http_until "${bench}.localhost" 200

    local col
    col="$(_x_my_query "$bench" "${bench}.localhost" \
        "SELECT COUNT(*) FROM information_schema.COLUMNS WHERE TABLE_NAME='tabToDo' AND COLUMN_NAME='e2e_z60_extra';" \
        | tail -1)"
    [[ "$col" == "1" ]] || fail "the migrating switch did not actually run bench migrate (column missing)"

    docker rmi -f "$img" >/dev/null 2>&1
}
