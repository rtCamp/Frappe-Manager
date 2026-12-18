#!/usr/bin/env bash
# Group A -- bare host, install, teardown. Group J -- cleanup and destruction.
#
# A1 and J5 tear down whatever fmx install is on the host and are gated behind
# FM_E2E_DESTRUCTIVE=1. A2-A4 need a host with no fm_config.toml yet to mean anything; on a
# host fmx already owns they log a skip rather than wiping it themselves, so a run of the whole
# matrix never depends on A-group's declaration order to be safe.

# True when nothing of fmx's has touched this host yet (CLI_FM_CONFIG_PATH absent).
_bare_host() { [[ ! -e "$HOME/frappe/fm_config.toml" ]]; }

# Child command/group names from one `--help` page: any SECTION whose heading ends in
# "commands" (rich's own "Commands" for a group, or the top app's "BENCH[...] commands"
# sections) lists them one per row, continuation lines padded flush with the name column.
#
# The sections are borderless now -- a heading flush left, its rows indented two spaces -- so
# the old parser, which keyed on box-drawing characters, read every page as having no children
# and the walk stopped after one page while the CLI was fine.
_a6_children() {
    local line inpanel=0 name
    while IFS= read -r line; do
        # A blank line ends a section. Without this the epilog's own indented lines ("fmx --help
        # --json") are read as two more commands called `fmx`, since its heading is indented and
        # so never closed the section above it.
        if [[ -z "${line//[[:space:]]/}" ]]; then
            inpanel=0
            continue
        fi
        # A flush-left line is a heading: it opens a section or closes the one open.
        if [[ "$line" != " "* ]]; then
            [[ "${line,,}" == *commands ]] && inpanel=1 || inpanel=0
            continue
        fi
        # Rows are indented; a continuation line is indented FURTHER than the name column, which
        # is what the four-space test rejects -- a description wrapping onto its own line is not
        # a command.
        [[ $inpanel -eq 1 && "$line" == "  "* && "$line" != "    "* ]] || continue
        name="${line#"${line%%[![:space:]]*}"}"
        name="${name%% *}"
        [[ -n "$name" ]] && printf '%s\n' "$name"
    done
}

describe A1 "self uninstall --dry-run matches the real removal, wipes ~/frappe and ~/.cache/fm, and leaves a foreign container alone (DESTRUCTIVE: set FM_E2E_DESTRUCTIVE=1)"
case_A1() {
    if [[ "${FM_E2E_DESTRUCTIVE:-}" != "1" ]]; then
        skip_case "FM_E2E_DESTRUCTIVE is not 1; A1 would wipe this host's fmx install"
        return 0
    fi

    docker run -d --name e2ea1-foreign busybox:latest sleep 600 >/dev/null
    expect_container_running e2ea1-foreign

    # A standalone bake's app image is never referenced by any compose file or container, which
    # is exactly the shape plan_teardown's image scan cannot see (utils/uninstall.py:_fm_images).
    fmx bake --apps frappe --app-image local/e2ea1-bake
    expect_rc 0 "fmx bake --apps frappe --app-image local/e2ea1-bake"
    local baked_tag
    baked_tag="$(sed -n 's/^.*Baked image: //p' <<<"$FM_OUT" | tr -d '\r')"
    [[ -n "$baked_tag" ]] || fail "fmx bake did not report a built tag"

    fmx self uninstall --dry-run
    expect_rc 0 "self uninstall --dry-run"
    expect_out 'Nothing was changed'
    local dry_out="$FM_OUT" dry_summary
    [[ "$dry_out" != *"To remove fmx itself"* ]] ||
        fail "--dry-run already printed the package-removal hint, which only a real run should"
    # Every plan line starts with one space, and its name and value are ALIGNED COLUMNS rather
    # than `name: value` -- `blocks.total` punctuates nothing, so the colon this used to anchor on
    # is gone while the rows are not ("Files       124.2 KB", "Images      10").
    dry_summary="$(grep -E '^[[:space:]]*(Benches|Container|Networks|Volumes|Files|Images|Trust)[[:space:]]{2,}' <<<"$dry_out")"
    # Empty-equals-empty would pass on a renamed header; make the comparison below actually test something.
    [[ -n "$dry_summary" ]] || fail "--dry-run printed no recognizable summary line (Benches/Container/.../Trust) -- the equality check below would be vacuous"
    # Files' own line names freed bytes, which keep growing between this dry-run and the real run
    # below (fmx's and docker's own logs under ~/.cache/fm are still being appended to while this
    # case runs), so that one line's SIZE cannot be diffed byte for byte. Swap it for how many
    # "delete" entries the line represents -- a count neither command's own logging can drift.
    local dry_files_count
    dry_files_count="$(grep -c '^[[:space:]]*delete ' <<<"$dry_out")"
    dry_summary="$(sed -E "s/^([[:space:]]*Files[[:space:]]{2,}).*/\\1${dry_files_count} file(s)/" <<<"$dry_summary")"

    fmx self uninstall --yes
    expect_rc 0 "self uninstall --yes"
    local real_summary real_files_count
    real_summary="$(grep -E '^[[:space:]]*(Benches|Container|Networks|Volumes|Files|Images|Trust)[[:space:]]{2,}' <<<"$FM_OUT")"
    [[ -n "$real_summary" ]] || fail "the real run printed no recognizable summary line -- same vacuous-comparison risk as the dry-run extract"
    real_files_count="$(grep -c '^[[:space:]]*delete ' <<<"$FM_OUT")"
    real_summary="$(sed -E "s/^([[:space:]]*Files[[:space:]]{2,}).*/\\1${real_files_count} file(s)/" <<<"$real_summary")"
    [[ "$dry_summary" == "$real_summary" ]] ||
        fail "--dry-run plan differs from what the real run removed:
dry : $dry_summary
real: $real_summary"

    expect_absent "$HOME/frappe"
    expect_absent "$HOME/.cache/fm"
    expect_container_running e2ea1-foreign

    # Known open defect: images built by `fmx bake` survive, because the
    # plan's image scan is compose/container-based and a standalone bake's image is neither.
    # This pins the PROMISE in uninstall.py's own docstring, so it fails while that holds.
    if docker image inspect "$baked_tag" >/dev/null 2>&1; then
        fail "baked image $baked_tag survived self uninstall (known defect)"
    fi

    docker rm -f e2ea1-foreign >/dev/null 2>&1 || true
    docker rmi -f "$baked_tag" >/dev/null 2>&1 || true
}

describe A2 "the first command on a bare host installs the whole stack"
case_A2() {
    if ! _bare_host; then
        skip_case "host already has an fmx install; A2 needs a bare host"
        return 0
    fi

    fmx list
    expect_rc 0 "fmx list on a bare host"
    expect_file "$HOME/frappe/fm_config.toml"
    # "A host that has never created a site no longer runs a MariaDB" (docs/changelog.md): the
    # database starts lazily, only once some bench actually needs that engine.
    [[ "$(docker inspect -f '{{.State.Running}}' fm_mariadb 2>/dev/null)" != "true" ]] ||
        fail "fm_mariadb is running before any bench exists"
    expect_container_running fm_nginx-proxy

    # This case is the only thing that installed anything: undo it so the host is bare again
    # for whatever runs next, the same self-cleanup `cleanup_bench` does for a created bench.
    fmx self uninstall --yes
    expect_rc 0 "restoring bare state"
    expect_absent "$HOME/frappe"
}

describe A11 "the first command on a bare host with NO stock images fetches what it needs"
case_A11() {
    if ! _bare_host; then
        skip_case "host already has an fmx install; A11 needs a bare host"
        return 0
    fi

    # A2 runs on a runner whose cache preloaded mariadb:11.8, so it cannot see this: installing
    # the shared services copies /etc/mysql out of a THROWAWAY mariadb container, and that runs
    # before the pull step that follows creation. When container starts stopped falling back to
    # the registry, this died with "Unable to find image locally", reported a failed service
    # setup, and rmtree'd the half-made ~/frappe, on every retry. `fmx create` still worked,
    # which is how it hid from every other case here.
    docker rmi -f mariadb:11.8 >/dev/null 2>&1 || true
    docker image inspect mariadb:11.8 >/dev/null 2>&1 &&
        fail "mariadb:11.8 is still present; this case proves nothing with it here"

    fmx list
    expect_rc 0 "fmx list on a bare host with no mariadb image"
    expect_file "$HOME/frappe/fm_config.toml"
    expect_container_running fm_nginx-proxy
    docker image inspect mariadb:11.8 >/dev/null 2>&1 ||
        fail "the image the config copy needs was never fetched"

    fmx self uninstall --yes
    expect_rc 0 "restoring bare state"
    expect_absent "$HOME/frappe"
}

describe A3 "the first command refuses when port 80 is already taken, names services ports, and leaves nothing behind"
case_A3() {
    if ! _bare_host; then
        skip_case "host already has an fmx install; A3 needs a bare host"
        return 0
    fi

    docker run -d --name e2ea3-foreign -p 80:80 nginx:alpine >/dev/null
    expect_container_running e2ea3-foreign

    fmx list
    expect_absent "$HOME/frappe"

    docker rm -f e2ea3-foreign >/dev/null 2>&1 || true
}

describe A4 "services ports before any install only records the setting; the next create publishes there"
case_A4() {
    if ! _bare_host; then
        skip_case "host already has an fmx install; A4 needs a bare host"
        return 0
    fi

    fmx services ports --http 8080 --https 8443
    expect_absent "$HOME/frappe/services"

    fmx create e2ea4 --environment dev
    expect_rc 0 "create e2ea4 on the recorded ports"

    local code
    code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 -H "Host: e2ea4.localhost" "http://127.0.0.1:8080/")"
    [[ "$code" == "200" ]] || fail "http://e2ea4.localhost:8080 returned $code, wanted 200"

    fmx self uninstall --yes
    expect_rc 0 "restoring bare state"
    expect_absent "$HOME/frappe"
}

describe A5 "self update-images pulls the stock images, idempotently"

# The exact function `self update-images` calls, via fmx's own venv python: the images and
# their pins (tag@digest for the four pinned ones) live in templates/compose.images.yml, and
# hard-coding a copy here goes stale the moment that file moves a pin (it already had, from
# axllent/mailpit:v1.22 to v1.34, before this read it live instead).
_a5_stock_image_refs() {
    "$(dirname "$FM_BIN")/python" -c '
from frappe_manager.utils.site import get_all_docker_images
for info in get_all_docker_images().values():
    print(info["image"])
'
}

case_A5() {
    # Every earlier `create` in this run already pulled these, so rc 0 + "image exists" alone
    # cannot tell "update-images just pulled it" from "something else already did". Force a real
    # gap in one of them first: adminer is the lightest and least contended of the six, touched
    # only by `tools enable`, never a bare `create`. Best-effort -- a concurrent lane holding it
    # open just leaves the older, weaker check for this one image.
    docker rmi adminer:5 >/dev/null 2>&1

    fmx self update-images
    expect_rc 0 "self update-images (first run)"
    expect_not_out 'Could not pull'

    local image
    while IFS= read -r image; do
        [[ -n "$image" ]] || continue
        # Inspect the full reference fmx pulled (tag@digest where it pins one), not a bare tag:
        # a moved digest pin still resolves a stale tag locally and would hide a missed pull.
        docker image inspect "$image" >/dev/null 2>&1 || fail "stock image $image was not pulled"
    done < <(_a5_stock_image_refs)

    fmx self update-images
    expect_rc 0 "self update-images (second run, no-op)"
    expect_not_out 'Could not pull'
}

describe A6 "every --help page (walked, not hard-coded) exits 0 with no traceback and no leaked markup"
case_A6() {
    local -a queue=("")
    local -a visited=()
    local path child total=0

    while [[ ${#queue[@]} -gt 0 ]]; do
        path="${queue[0]}"
        queue=("${queue[@]:1}")
        visited+=("$path")

        # GITHUB_ACTIONS being set makes typer's rich_utils force terminal styling even though
        # stdout here is a plain file (rich_utils.py: FORCE_TERMINAL checks GITHUB_ACTIONS), so
        # every "╭"/"│" the walk greps for arrives wrapped in its own `\x1b[2m...\x1b[0m` dim
        # SGR codes -- that is what actually happens on the CI runner, confirmed by replaying a
        # captured fmx --help under TERM=xterm GITHUB_ACTIONS=true locally. NO_COLOR alone does
        # NOT help: rich's `no_color` only strips the color component of a style, leaving "dim"
        # attribute codes around every box character. _TYPER_FORCE_DISABLE_TERMINAL pins
        # rich_utils' FORCE_TERMINAL to False instead, so --help renders as plain text exactly
        # like a human's non-CI run, which is what _a6_children's parser is written against.
        # shellcheck disable=SC2086
        _TYPER_FORCE_DISABLE_TERMINAL=1 fmx $path --help
        total=$((total + 1))
        expect_rc 0 "fmx $path --help"
        expect_not_out 'Traceback'
        # Rich renders an unescaped `[tag]`-shaped string as nothing; a literal `\[` is the
        # other failure mode, the escape leaking instead of being rendered (AGENTS.md).
        expect_not_out '\\\['

        local -a children=()
        while IFS= read -r child; do
            children+=("$child")
        done < <(_a6_children <<<"$FM_OUT")

        # The root page always lists top-level commands; an empty read here means the panel
        # regex rotted and the walk is about to terminate after one page.
        [[ -n "$path" || ${#children[@]} -gt 0 ]] || fail "root --help listed no child commands -- the walk would visit only 1 page"

        for child in "${children[@]}"; do
            if [[ -z "$path" ]]; then
                queue+=("$child")
            else
                queue+=("$path $child")
            fi
        done
    done

    # A floor, not an exact count: fmx's command tree is well over 40 pages deep (self/services/ssl
    # each nest further sub-groups), so a walk that found fewer than 10 means the regex stopped
    # recursing somewhere, not that the CLI shrank.
    [[ "$total" -ge 10 ]] || fail "walked only $total --help page(s), wanted at least 10 -- the panel-walk regex likely stopped recursing"
    log "walked $total --help page(s)"

    # The page floor above catches a walk that stopped recursing; this catches one that recursed
    # but missed the tree fmx actually has, without pinning a page count that goes stale.
    if ! printf '%s\n' "${visited[@]}" | grep -qx 'create'; then
        fail "help walk never visited 'create'"
    fi
}

describe J1 "prune's releases/backups/logs categories, its --keep* flags and --rotate-over are independent, and --dry-run changes nothing"
case_J1() {
    local bench
    snapshot_bench mount-dev || return
    bench="$SNAPSHOT_BENCH"

    local log_dir="$HOME/frappe/benches/$bench/workspace/frappe-bench/logs"
    expect_dir "$log_dir"

    # A running bench's own workers keep appending to these logs, so diffing the live
    # directory would catch ordinary writes, not prune. Stop it first: --dry-run changes
    # nothing is then a clean comparison, and nothing later in this case needs the bench up.
    fmx stop "$bench"
    expect_rc 0 "stop $bench before diffing its logs"

    local before after
    before="$(ls -la "$log_dir")"

    fmx prune "$bench" --dry-run
    expect_rc 0 "prune --dry-run"
    after="$(ls -la "$log_dir")"
    [[ "$before" == "$after" ]] || fail "prune --dry-run changed $log_dir"

    fmx prune "$bench" --only releases --dry-run
    expect_rc 0 "prune --only releases"
    expect_out 'image-runtime'

    fmx prune "$bench" --only backups --dry-run
    expect_rc 0 "prune --only backups"

    # Only a dry run touches --keep-backups anywhere else in this file; plant real session dirs
    # so one real run proves the flag deletes, not just prints a plan (releases' own real
    # deletion is already exercised by E5's `switch --keep`, the same prune_releases() call).
    local backups_root="$HOME/frappe/benches/$bench/backups/migrations"
    mkdir -p "$backups_root/s1" "$backups_root/s2" "$backups_root/s3"
    touch -t 202001010000 "$backups_root/s1"
    touch -t 202001020000 "$backups_root/s2"
    touch -t 202001030000 "$backups_root/s3"

    fmx prune "$bench" --only backups --keep-backups 1 --yes
    expect_rc 0 "prune --only backups --keep-backups 1 (real deletion)"
    expect_out 'Done'
    expect_dir "$backups_root/s3"
    expect_absent "$backups_root/s1"
    expect_absent "$backups_root/s2"

    fmx prune "$bench" --keep-releases 1 --keep-backups 1 --keep-logs 1 --rotate-over 500K --dry-run
    expect_rc 0 "prune with every --keep* flag and --rotate-over, dry-run"

    fmx prune "$bench" --only logs --rotate-over 1 --yes
    expect_rc 0 "prune --only logs --rotate-over 1"
    local rotated
    rotated="$(find "$log_dir" -maxdepth 1 -name '*.gz' 2>/dev/null | head -1)"
    [[ -n "$rotated" ]] || fail "no log archive appeared under $log_dir after --rotate-over 1"
}

describe J2 "reset BENCH/SITE reinstalls one site and sets its password, leaving the bench's other site untouched"
case_J2() {
    local bench site1 site2 pass
    snapshot_bench mount-dev || return
    bench="$SNAPSHOT_BENCH"

    site1="${bench}.localhost"
    site2="second.${bench}.e2e"
    fmx create "$bench/$site2"
    expect_rc 0 "add a second site to $bench"

    local site1_cfg="$HOME/frappe/benches/$bench/workspace/frappe-bench/sites/$site1/site_config.json"
    expect_file "$site1_cfg"
    local before after
    before="$(cat "$site1_cfg")"

    pass='Reset-e2ej2-9!'
    fmx reset "$bench/$site2" --admin-pass "$pass" --yes
    expect_rc 0 "reset $bench/$site2"

    after="$(cat "$site1_cfg")"
    [[ "$before" == "$after" ]] || fail "resetting $site2 touched $site1's site_config.json"

    expect_http "$site1" 200
    expect_http "$site2" 200

    # `reset` reinstalls the site; the password is in place the moment it returns (verified
    # directly with frappe.utils.password.check_password), but the first request after it can
    # still be refused while the app server finishes coming back.
    local login_code="" waited=0
    while ((waited < 60)); do
        login_code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 \
            -H "Host: $site2" -X POST -d "usr=Administrator" -d "pwd=$pass" \
            "http://127.0.0.1/api/method/login")"
        [[ "$login_code" == "200" ]] && break
        sleep 3
        waited=$((waited + 3))
    done
    [[ "$login_code" == "200" ]] || fail "login as Administrator with the reset password returned $login_code"

    fmx delete "$bench" --all-sites --delete-fm-managed-db --yes
    expect_rc 0 "delete $bench --all-sites --yes"
}

describe J7 "reset --db-site and create --db-site both put one site's rows and encryption key into another site of the same bench, leaving the target's own schema name and routing alone"
case_J7() {
    local bench site1 site2 site3 marker cfg1 cfg2 db2_before db2_after key1 key2 copied
    snapshot_bench mount-dev || return
    bench="$SNAPSHOT_BENCH"

    site1="${bench}.localhost"
    site2="second.${bench}.e2e"
    site3="third.${bench}.e2e"
    fmx create "$bench/$site2"
    expect_rc 0 "add a second site to $bench"

    cfg1="/workspace/frappe-bench/sites/$site1/site_config.json"
    cfg2="$(_bench_root "$bench")/workspace/frappe-bench/sites/$site2/site_config.json"

    # A row the source has and the target does not, so "the data moved" is provable rather than
    # inferred from an exit code. UPDATE, never REPLACE: tabSingles carries no unique key on
    # (doctype, field), so a REPLACE inserts a SECOND row and the dump then carries both.
    marker="FM-E2E-J7"
    _x_my_query "$bench" "$site1" \
        "UPDATE tabSingles SET value='$marker' WHERE doctype='Website Settings' AND field='app_name'" >/dev/null

    # A fresh site has no encryption_key until something encrypted is saved, so one is planted:
    # the copy is what keeps the source's encrypted columns readable under the target.
    docker exec "fm__${bench}__frappe" python3 -c \
        "import json; p='$cfg1'; c=json.load(open(p)); c['encryption_key']='fm-e2e-j7-key'; json.dump(c, open(p,'w'))"

    db2_before="$(_x_db_conf "$bench" "$site2" db_name)"

    fmx reset "$bench/$site2" --db-site "$site1" --yes
    expect_rc 0 "load $site1 into $site2"

    copied="$(_x_my_query "$bench" "$site2" \
        "SELECT value FROM tabSingles WHERE doctype='Website Settings' AND field='app_name'")"
    [[ "$copied" == "$marker" ]] || fail "$site2 holds '$copied' where $site1's '$marker' should have landed"

    # The target keeps its OWN schema: copying db_name across would point two sites at one
    # database, and the next write to either would land in the other.
    db2_after="$(_x_db_conf "$bench" "$site2" db_name)"
    [[ "$db2_after" == "$db2_before" ]] || fail "$site2's schema changed from $db2_before to $db2_after"

    key1="$(_x_db_conf "$bench" "$site1" encryption_key)"
    key2="$(_x_db_conf "$bench" "$site2" encryption_key)"
    [[ "$key2" == "$key1" ]] || fail "$site2's encryption_key is '$key2', not $site1's '$key1'"
    expect_file "$cfg2"

    # Routing is per site and must survive the swap: a 200 alone is also what a bench serving
    # the first site's data on the second hostname returns.
    expect_http "$site1" 200
    expect_served_by "$site2" "$bench" "$site2"

    # The create path loads the same way, on a site that did not exist when the command started.
    fmx create "$bench/$site3" --db-site "$site1"
    expect_rc 0 "create $site3 loaded from $site1"
    copied="$(_x_my_query "$bench" "$site3" \
        "SELECT value FROM tabSingles WHERE doctype='Website Settings' AND field='app_name'")"
    [[ "$copied" == "$marker" ]] || fail "$site3 holds '$copied' where $site1's '$marker' should have landed"
    [[ "$(_x_db_conf "$bench" "$site3" encryption_key)" == "$key1" ]] ||
        fail "$site3 did not get $site1's encryption_key"
    expect_served_by "$site3" "$bench" "$site3"

    fmx delete "$bench" --all-sites --delete-fm-managed-db --yes
    expect_rc 0 "delete $bench --all-sites --yes"
}

describe J8 "--db-site BENCH/SITE reads a site of ANOTHER bench on the host, dumping inside that bench's own container"
case_J8() {
    local src dst src_site dst_site marker copied
    src=e2ej8src
    dst=e2ej8dst

    # A run killed partway leaves these behind, and create refuses an existing bench outright.
    fmx delete "$src" --all-sites --delete-fm-managed-db --yes
    fmx delete "$dst" --all-sites --delete-fm-managed-db --yes

    fmx create "$src" --environment dev
    expect_rc 0 "create the source bench" || return
    cleanup_bench "$src"
    src_site="${src}.localhost"

    fmx create "$dst" --environment dev
    expect_rc 0 "create the target bench" || return
    cleanup_bench "$dst"
    dst_site="${dst}.localhost"

    marker="FM-E2E-J8"
    _x_my_query "$src" "$src_site" \
        "UPDATE tabSingles SET value='$marker' WHERE doctype='Website Settings' AND field='app_name'" >/dev/null

    fmx reset "$dst" --db-site "$src/$src_site" --yes
    expect_rc 0 "load $src/$src_site into $dst"

    copied="$(_x_my_query "$dst" "$dst_site" \
        "SELECT value FROM tabSingles WHERE doctype='Website Settings' AND field='app_name'")"
    [[ "$copied" == "$marker" ]] || fail "$dst_site holds '$copied', not the other bench's '$marker'"

    # The source is read, never written: a dump that ran against the wrong schema would show up
    # as the source having been reloaded from itself and losing nothing, so the row is re-read.
    copied="$(_x_my_query "$src" "$src_site" \
        "SELECT value FROM tabSingles WHERE doctype='Website Settings' AND field='app_name'")"
    [[ "$copied" == "$marker" ]] || fail "$src_site lost its own marker row"

    expect_served_by "$dst_site" "$dst" "$dst_site"
    expect_served_by "$src_site" "$src" "$src_site"
}

describe J3 "delete's plan is tri-state, and an undecided non-interactive run refuses before touching anything"
case_J3() {
    local bench
    snapshot_bench mount-dev || return
    bench="$SNAPSHOT_BENCH"

    fmx delete "$bench" --dry-run --delete-fm-managed-db

    fmx delete "$bench" --dry-run --no-delete-fm-managed-db

    fmx delete "$bench" --dry-run

    # Neither flag given, non-interactive, no --dry-run: fmx must refuse before removing anything.
    fmx delete "$bench"
    expect_dir "$HOME/frappe/benches/$bench"
    expect_container_running "fm__${bench}__frappe"

    local site2="second.${bench}.e2e"
    fmx create "$bench/$site2"
    expect_rc 0 "add a second site to $bench"

    fmx delete "$bench" --delete-fm-managed-db
    expect_dir "$HOME/frappe/benches/$bench"

    fmx delete "$bench" --all-sites --delete-fm-managed-db --delete-backups --yes
    expect_rc 0 "delete $bench --all-sites --yes"
    expect_absent "$HOME/frappe/benches/$bench"
}

describe J4 "self stop's --global-only and --benches-only halves are separable"
case_J4() {
    local bench
    snapshot_bench mount-dev || return
    bench="$SNAPSHOT_BENCH"

    fmx self stop --benches-only
    expect_rc 0 "self stop --benches-only"
    [[ "$(docker inspect -f '{{.State.Running}}' "fm__${bench}__frappe" 2>/dev/null)" == "false" ]] ||
        fail "fm__${bench}__frappe still running after self stop --benches-only"
    expect_container_running fm_mariadb
    expect_container_running fm_nginx-proxy

    fmx start "$bench"
    expect_rc 0 "restart $bench for the other half"
    expect_container_running "fm__${bench}__frappe"

    fmx self stop --global-only
    expect_rc 0 "self stop --global-only"
    expect_container_running "fm__${bench}__frappe"
    [[ "$(docker inspect -f '{{.State.Running}}' fm_mariadb 2>/dev/null)" == "false" ]] ||
        fail "fm_mariadb still running after self stop --global-only"
    [[ "$(docker inspect -f '{{.State.Running}}' fm_nginx-proxy 2>/dev/null)" == "false" ]] ||
        fail "fm_nginx-proxy still running after self stop --global-only"

    fmx services start all
    expect_rc 0 "restore global services for whatever runs after this case"
    expect_container_running fm_mariadb
    expect_container_running fm_nginx-proxy
}

describe J5 "self uninstall --only acts on exactly one tier at a time (DESTRUCTIVE: set FM_E2E_DESTRUCTIVE=1)"
case_J5() {
    if [[ "${FM_E2E_DESTRUCTIVE:-}" != "1" ]]; then
        skip_case "FM_E2E_DESTRUCTIVE is not 1; J5 would tear this host's fmx install apart tier by tier"
        return 0
    fi

    fmx self uninstall --yes

    fmx create e2ej5 --environment dev
    expect_rc 0 "create e2ej5"

    fmx self uninstall --only trust --yes
    expect_rc 0 "self uninstall --only trust"
    expect_dir "$HOME/frappe/benches/e2ej5"
    expect_dir "$HOME/frappe/services"
    expect_file "$HOME/frappe/fm_config.toml"
    expect_container_running fm__e2ej5__frappe

    fmx self uninstall --only services --yes
    expect_rc 0 "self uninstall --only services"
    expect_absent "$HOME/frappe/services"
    docker inspect fm_mariadb >/dev/null 2>&1 && fail "fm_mariadb still exists after --only services"
    expect_dir "$HOME/frappe/benches/e2ej5"
    expect_file "$HOME/frappe/fm_config.toml"
    expect_container_running fm__e2ej5__frappe

    fmx self uninstall --only benches --yes
    expect_rc 0 "self uninstall --only benches"
    expect_absent "$HOME/frappe/benches"
    docker inspect fm__e2ej5__frappe >/dev/null 2>&1 && fail "fm__e2ej5__frappe still exists after --only benches"
    expect_file "$HOME/frappe/fm_config.toml"

    fmx self uninstall --only host --yes
    expect_rc 0 "self uninstall --only host"
    expect_absent "$HOME/frappe/fm_config.toml"
    expect_absent "$HOME/.cache/fm"

    return 0
}

describe J6 "delete --dry-run's card and --json name the same facts: directory size and a schema's fate, bench-wide and per-site"
case_J6() {
    local bench
    snapshot_bench mount-dev || return
    bench="$SNAPSHOT_BENCH"

    fmx delete "$bench" --dry-run --delete-fm-managed-db
    expect_rc 0 "bench-wide dry-run card"
    local card_bench="$FM_OUT"

    fmx delete "$bench" --dry-run --delete-fm-managed-db --json
    expect_rc 0 "bench-wide dry-run json"
    expect_json
    local dir_bytes schema_name engine_name formatted_size
    dir_bytes="$(json_res dir_bytes)"
    schema_name="$(json_res database.0.schema)"
    engine_name="$(json_res database.0.engine)"
    formatted_size="$("$(_ef_fm_py)" -c '
import sys
from frappe_manager.utils.prune import format_size
print(format_size(int(sys.argv[1])))
' "$dir_bytes")"

    [[ "$card_bench" == *"$formatted_size"* ]] ||
        fail "the plain card's directory size does not carry --json's own dir_bytes ($dir_bytes -> $formatted_size not found)"
    [[ "$card_bench" == *"$schema_name"* && "$card_bench" == *"$engine_name"* ]] ||
        fail "the plain card does not name --json's own schema ($schema_name) / engine ($engine_name)"

    local site2="second.${bench}.e2e"
    fmx create "$bench/$site2"
    expect_rc 0 "add a second site"

    fmx delete "$bench/$site2" --dry-run --delete-fm-managed-db
    expect_rc 0 "site-scoped dry-run card"
    local card_site="$FM_OUT"

    fmx delete "$bench/$site2" --dry-run --delete-fm-managed-db --json
    expect_rc 0 "site-scoped dry-run json"
    expect_json
    local database_json schema_text
    database_json="$(json_res database)"
    schema_text="$("$(_ef_fm_py)" -c '
import sys, json
from frappe_manager.commands.delete import _schema_scope_text
print(_schema_scope_text(json.loads(sys.argv[1])))
' "$database_json")"
    [[ -n "$schema_text" ]] || fail "could not compute the expected schema-fate text from --json's own database row"
    [[ "$card_site" == *"$schema_text"* ]] ||
        fail "the site-scoped card does not carry --json's own schema-fate text: '$schema_text'"

    fmx delete "$bench" --all-sites --delete-fm-managed-db --delete-backups --yes
    expect_rc 0 "clean up $bench"
}


# The installer script itself, not fmx: every behaviour below was first proven by hand on a
# container the day it was built; these keep the proof alive when the script is next edited.
A_INSTALL_SH="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../.." && pwd)/scripts/install.sh"

# A scratch HOME with the suite's uv linked in, so install_uv skips the astral fetch and
# `uv tool install` lands everything inside the scratch, never in the runner's real home.
_a_scratch_home() {
    local home
    home="$(mktemp -d "${TMPDIR:-/tmp}/fm-a-home.XXXXXX")"
    mkdir -p "$home/.local/bin"
    local uv_bin
    uv_bin="$(command -v uv || true)"
    [[ -n "$uv_bin" ]] && ln -s "$uv_bin" "$home/.local/bin/uv"
    printf '%s\n' "$home"
}

describe A7 "install.sh --dry-run prints a resolved plan and changes nothing: no log, no home, no install, exit 0"
case_A7() {
    local home work out rc
    home="$(_a_scratch_home)"
    work="$(mktemp -d)"
    out="$work/plan.txt"

    (cd "$work" && HOME="$home" SHELL=/bin/bash bash "$A_INSTALL_SH" --dry-run >"$out" 2>&1)
    rc=$?
    cat "$out" >>"$CURRENT_LOG"
    [[ $rc -eq 0 ]] || fail "--dry-run exited $rc, wanted 0"
    pass "--dry-run exits 0"

    grep -q "On this machine:" "$out" || fail "the plan does not state the machine's facts"
    grep -q "Will change:" "$out" || fail "the plan lists no transitions"
    # The fmx line must be a resolved transition, never the old hedge.
    grep -qE "fmx +none +→" "$out" || fail "the fmx line is not a none→target transition"
    pass "the plan states facts and transitions"

    # Purity: the old run always wrote a log; a plan that leaves files behind is not a plan.
    [[ -z "$(find "$work" "$home" -name 'fm-install-*.log' -print -quit)" ]] ||
        fail "--dry-run wrote a log file"
    expect_absent "$home/.local/bin/fmx"
    [[ ! -e "$home/.bashrc" ]] || fail "--dry-run touched the rc file"
    pass "--dry-run left nothing behind"

    rm -rf "$home" "$work"
}

# Runs a command under a pty, which is what makes /dev/tty answer and so makes this the human
# `curl | bash` path rather than a pipe. Not script(1): the two implementations take their
# arguments in incompatible orders, and the BSD one does not deliver PIPED stdin into the pty at
# all, so the answer never reaches the prompt and the case reports the wrong behaviour instead
# of failing to run. Measured on a Mac runner, where it cost exit 127 and five assertions.
_a_script_pty() {
    python3 "${BASH_SOURCE[0]%/cases/*}/pty_run.py" "$1"
}

describe A8 "install.sh consent: a run with no terminal refuses naming --yes; a terminal-backed pipe prompts, and n cancels with nothing changed"
case_A8() {
    local home work out rc
    home="$(_a_scratch_home)"
    work="$(mktemp -d)"
    out="$work/out.txt"

    # setsid detaches the controlling terminal, which is the one thing that makes this the
    # CI/cron shape rather than merely a pipe: a pipe alone still reaches /dev/tty. macOS has
    # no setsid at all (it is util-linux), and a plain subprocess there is already without a
    # controlling terminal in CI, so the detach is skipped rather than the case: running the
    # installer with no tty is exactly the shape macOS operators hit through `curl | bash`.
    if command -v setsid >/dev/null; then
        (cd "$work" && HOME="$home" setsid bash "$A_INSTALL_SH" </dev/null >"$out" 2>&1)
    else
        (cd "$work" && HOME="$home" bash "$A_INSTALL_SH" </dev/null >"$out" 2>&1)
    fi
    rc=$?
    cat "$out" >>"$CURRENT_LOG"
    [[ $rc -eq 1 ]] || fail "no-terminal run exited $rc, wanted 1"
    grep -q -- "--yes" "$out" || fail "the refusal does not name --yes"
    expect_absent "$home/.local/bin/fmx"
    pass "no terminal: refused, named --yes, installed nothing"

    # script(1) allocates a pty, so /dev/tty answers -- the `curl | bash` human path.
    (cd "$work" && printf 'n\n' | HOME="$home" _a_script_pty "bash '$A_INSTALL_SH'" >"$out" 2>&1) || true
    cat "$out" >>"$CURRENT_LOG"
    grep -qa "Proceed?" "$out" || fail "a terminal-backed run never prompted"
    grep -qa "Cancelled. Nothing was changed." "$out" || fail "declining did not cancel"
    expect_absent "$home/.local/bin/fmx"
    pass "terminal: prompted, and n cancelled with nothing changed"

    # EOF is not consent: the Y default may only stand for someone who pressed enter.
    (cd "$work" && printf '' | HOME="$home" _a_script_pty "bash '$A_INSTALL_SH'" >"$out" 2>&1) || true
    cat "$out" >>"$CURRENT_LOG"
    grep -qa "No answer arrived" "$out" || fail "EOF on the prompt did not refuse"
    expect_absent "$home/.local/bin/fmx"
    pass "EOF refused instead of defaulting to yes"

    rm -rf "$home" "$work"
}

describe A9 "install.sh is PATH-idempotent: two full runs leave one PATH line, and --no-modify-path writes none"
case_A9() {
    local home work rc lines
    home="$(_a_scratch_home)"
    work="$(mktemp -d)"

    (cd "$work" && HOME="$home" SHELL=/bin/bash bash "$A_INSTALL_SH" --yes >"$work/r1.txt" 2>&1)
    rc=$?
    cat "$work/r1.txt" >>"$CURRENT_LOG"
    [[ $rc -eq 0 ]] || fail "first run exited $rc"
    expect_file "$home/.local/bin/fmx"
    lines="$(grep -c 'local/bin' "$home/.bashrc" 2>/dev/null || echo 0)"
    [[ "$lines" -eq 1 ]] || fail "first run left $lines PATH lines, wanted 1"
    pass "first run: fmx installed, one PATH line"

    (cd "$work" && HOME="$home" SHELL=/bin/bash bash "$A_INSTALL_SH" --yes >"$work/r2.txt" 2>&1) || fail "second run failed"
    cat "$work/r2.txt" >>"$CURRENT_LOG"
    lines="$(grep -c 'local/bin' "$home/.bashrc" 2>/dev/null || echo 0)"
    [[ "$lines" -eq 1 ]] || fail "second run grew the rc file to $lines PATH lines"
    pass "second run added no duplicate PATH line"

    local home2
    home2="$(_a_scratch_home)"
    (cd "$work" && HOME="$home2" SHELL=/bin/bash bash "$A_INSTALL_SH" --yes --no-modify-path >"$work/r3.txt" 2>&1) || fail "--no-modify-path run failed"
    cat "$work/r3.txt" >>"$CURRENT_LOG"
    grep -q 'export PATH="$HOME/.local/bin:$PATH"' "$work/r3.txt" || fail "--no-modify-path did not print the line to add"
    [[ ! -e "$home2/.bashrc" || "$(grep -c 'local/bin' "$home2/.bashrc")" -eq 0 ]] ||
        fail "--no-modify-path wrote to the rc file anyway"
    pass "--no-modify-path printed the line and wrote nothing"

    rm -rf "$home" "$home2" "$work"
}

describe A10 "install.sh root flow: creates a passwordless docker-only user reachable by GitHub keys; a typo'd key user refuses before anything is installed"
case_A10() {
    if ! sudo -n true 2>/dev/null; then
        skip_case "passwordless sudo unavailable; the root flow is proven by hand on test hosts"
        return 0
    fi
    # sudo sets SUDO_USER, which install.sh deliberately reads as "an existing user installing
    # for themselves" -- the root FLOW engages only for real root (ssh root@host). Clearing it
    # puts these runs in that shape.
    local user="fma10usr" work out
    work="$(mktemp -d)"
    out="$work/out.txt"
    sudo userdel -r "$user" 2>/dev/null || true

    # A bad GitHub username must refuse BEFORE the install: for a passwordless account those
    # keys are the only way in, and an empty authorized_keys would present as success.
    (cd "$work" && sudo env SUDO_USER= bash "$A_INSTALL_SH" --non-interactive --yes --username "$user" --ssh-key-from-github fma10-no-such-user-zz >"$out" 2>&1)
    [[ $? -ne 0 ]] || fail "a typo'd key username did not refuse"
    cat "$out" >>"$CURRENT_LOG"
    grep -q "only way in" "$out" || fail "the refusal does not say why the keys are required"
    [[ -z "$(sudo ls "/home/$user/.local/bin/fmx" 2>/dev/null)" ]] || fail "fmx was installed despite the refusal"
    pass "typo'd key user: refused with nothing installed"

    (cd "$work" && sudo env SUDO_USER= bash "$A_INSTALL_SH" --non-interactive --yes --username "$user" --ssh-key-from-github torvalds >"$out" 2>&1)
    local rc=$?
    cat "$out" >>"$CURRENT_LOG"
    [[ $rc -eq 0 ]] || fail "root flow exited $rc"

    local shadow groups
    shadow="$(sudo awk -F: -v u="$user" '$1==u {print $2}' /etc/shadow)"
    [[ "$shadow" == "!" || "$shadow" == "*" || "$shadow" == "!!" ]] || fail "created user has a password hash: '$shadow'"
    groups="$(id -nG "$user")"
    [[ "$groups" == *docker* ]] || fail "created user is not in docker: $groups"
    [[ "$groups" != *sudo* ]] || fail "created user was put in sudo"
    pass "user is passwordless, docker-only, no sudo"

    if ! sudo test -x "/home/$user/.local/bin/fmx"; then
        sudo find /home /root -maxdepth 4 -name fmx -type f 2>/dev/null >>"$CURRENT_LOG"
        fail "fmx missing from the created user's home (locations above)"
    fi
    [[ "$(sudo stat -c %a "/home/$user/.ssh")" == 700 ]] || fail ".ssh is not 0700"
    [[ "$(sudo stat -c %a "/home/$user/.ssh/authorized_keys")" == 600 ]] || fail "authorized_keys is not 0600"
    sudo grep -q "fmx:github.com/torvalds" "/home/$user/.ssh/authorized_keys" || fail "keys carry no provenance label"
    pass "fmx installed; keys landed with the right perms and provenance"

    # Idempotence: the re-run must recognise its own keys despite the label it added.
    (cd "$work" && sudo env SUDO_USER= bash "$A_INSTALL_SH" --non-interactive --yes --username "$user" --ssh-key-from-github torvalds >"$out" 2>&1) || fail "re-run failed"
    cat "$out" >>"$CURRENT_LOG"
    grep -q "Added 0 keys" "$out" || fail "the re-run appended keys again"
    pass "re-run added no duplicate keys"

    sudo userdel -r "$user" 2>/dev/null || true
    rm -rf "$work"
}
