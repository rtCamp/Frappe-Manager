#!/usr/bin/env bash
# Group M -- upgrading an install that already exists, split into two groups on different terms.
#
# MS is the services tier: the engine, the rename, disk tiers, the rollback ladder, every
# interrupt, and the gate's own refusal before the services tier is done. It still REPLACES
# ~/frappe and restarts the shared services, so it still takes the whole host instead of a lane:
#   scripts/e2e/lane.sh exclusive 'migration' -- env FM_E2E_DESTRUCTIVE=1 ./run.sh MS
#
# MB is the bench tier: it only ever rewrites one bench's own directory, compose files and
# database schema against services already at MS's version, so it runs in a lane instead (see
# _mb_source below). Its fixture cache is built OUTSIDE a lane -- an MS run builds the 'prod'
# cache as a side effect of _m_source; M20 is the only MS case that touches a 'dev' bench, so
# it alone builds and caches that one (cheap once snap-dev exists, same restore-and-reseed
# every other MS case already pays for 'prod'; expensive, like M2's own 570s used to be, only
# the first time it has no snapshot to restore from). `run.sh M` is kept as the union of both,
# unchanged.
#
# The install to migrate FROM is built once by the old fmx and kept under $M_STATE as ~/frappe
# PLUS every fm docker volume. The volumes are not an optimisation: a bench's database lives in
# one, so restoring the directory alone would migrate an 0.18 config over an already-upgraded
# datadir and the case would be measuring a host that never existed.
#
# This file's own snapshot/restore shape -- _m_snapshot/_m_restore's tar layout,
# _mb_snapshot/_mb_restore's dump format, or e2e-matrix.yml's image-save filter -- is NOT
# in the migrations-fixture cache KEY: a file hash there busted the cache on nearly every
# harness commit that never touched any of this, so it was dropped for a hand-bumped version
# instead. Changing any of those four means bumping E2E_MIGRATIONS_FIXTURE_CACHE_VERSION in
# e2e-matrix.yml, or a later run restores a fixture built the OLD way under this NEW code.

# The last published release: what an operator actually upgrades from. M5 overrides this with
# 0.19.0, the oldest version fmx will migrate at all.
M_OLD_SPEC="${M_OLD_SPEC:-frappe-manager==0.20.0}"
# MB (M2/M4/M6, and every MS case that doesn't override M_OLD_SPEC) always restores THIS spec;
# only M5 overrides it (to the oldest supported release), so a fixture keyed to that one is
# never read by anything -- compared against in _m_seed_bench_cache to skip seeding it.
readonly M_MB_SPEC="$M_OLD_SPEC"
# 0.19.0 and 0.20.0 both pin >=3.13,<3.14; an older release needs an older interpreter here.
M_OLD_PYTHON="${M_OLD_PYTHON:-3.13}"
# The day after $M_OLD_SPEC was published. An old release's transitive dependencies are not
# pinned, so resolving them today installs wheels that removed the API it calls: 0.18.0 picks
# up a pyOpenSSL without X509Req and cannot be imported at all. Move this with M_OLD_SPEC.
M_OLD_AS_OF="${M_OLD_AS_OF:-2026-10-27}"
M_STATE="${M_STATE:-$HOME/fm-migsnap}"

# Skip rather than fail: a plain `./run.sh` inside a lane must not report six red cases for a
# group that is simply not allowed to run there.
_m_allowed() {
    if [[ "${FM_E2E_DESTRUCTIVE:-}" != "1" ]]; then
        skip_case "FM_E2E_DESTRUCTIVE is not 1; the M group replaces ~/frappe"
        return 1
    fi
    if [[ -z "${E2E_ALLOW_NO_LANE:-}" && ! -f "${LANE_ROOT:-$HOME/fm-lanes}/exclusive" ]]; then
        skip_case "the host is not held; run: lane.sh exclusive 'migration' -- env FM_E2E_DESTRUCTIVE=1 ./run.sh M"
        return 1
    fi
    # `lane.sh exclusive` waits for lanes to go IDLE; it does not end their leases. That is
    # enough for every other group, which only adds benches of its own, and not enough here:
    # this one deletes ~/frappe, and with it the benches a leaseholder is still working on.
    local lease
    for lease in "${LANE_ROOT:-$HOME/fm-lanes}"/*.lease; do
        [[ -e "$lease" ]] || continue
        [[ "$(basename "$lease" .lease)" == "${LANE:-}" ]] && continue
        skip_case "lane $(basename "$lease" .lease) is leased and this group would delete its benches"
        return 1
    done
    local stale
    stale="$(_m_migrations_dir)/migrate_zz_rollback_drill.py"
    if [[ -f "$stale" ]]; then
        log "  $(c_dim "removing an injected migration a killed run left behind")"
        rm -f "$stale"
    fi
    return 0
}

_m_py() { "$(dirname "$FM_BIN")/python" "$@"; }

_m_migrations_dir() {
    _m_py -c 'import frappe_manager.migration_manager.migrations as m; print(m.__path__[0])' 2>/dev/null
}

# Sets $M_UV. Call plainly: a `$( )` would run the `setup_error` inside a subshell, where
# CASE_SETUP_ERROR dies with it and the case reports no verdict at all. ERROR, not FAIL: a
# missing `uv` says nothing about fmx, only about this host's ability to build the OLD release
# the case needs as a fixture.
_m_uv() {
    local uv
    uv="$(command -v uv || true)"
    [[ -n "$uv" ]] || uv="$HOME/.local/bin/uv"
    [[ -x "$uv" ]] || { setup_error "no uv on this host, so the old fmx cannot be built"; return 1; }
    M_UV="$uv"
}

# An executable file is not a working interpreter: `uv venv` points bin/python at an absolute
# path (a symlink to, or a copy tied to, the interpreter that built it), and the fixture cache
# now restores this venv onto a DIFFERENT runner than the one that built it -- so `bin/fm`
# stays executable while its shebang target is gone. `--help` is the cheapest thing every
# supported release's Typer app answers, so running it is what actually proves the interpreter
# resolves, not just that the file's permission bit survived the tar.
_m_old_bin_usable() {
    local bin="$1"
    [[ -x "$bin" ]] || return 1
    "$bin" --help >/dev/null 2>&1
}

# The binary to migrate FROM, built into a venv of its own, in $M_OLD_BIN. Releases before 1.0.0
# ship only the `fm` entry point, later ones only `fmx`, so the name is discovered rather than
# assumed. Call plainly, never in a `$( )`: every `setup_error` below would be lost in the
# subshell. ERROR, not FAIL, throughout: building the OLD release is fixture setup, never the
# case's own subject.
_m_old_bin() {
    local dir key bin
    _m_uv || return 1
    key="$(printf '%s-%s' "$M_OLD_SPEC" "$M_OLD_AS_OF" | tr -c 'A-Za-z0-9._-' '_')"
    dir="$M_STATE/old-$key"
    for bin in "$dir/bin/fm" "$dir/bin/fmx"; do
        if _m_old_bin_usable "$bin"; then
            M_OLD_BIN="$bin"
            _m_patch_old_fm_subnets "$dir"
            return 0
        fi
    done
    if [[ -d "$dir" ]]; then
        log "  $(c_dim "the cached old fmx under $dir will not run (a venv is not relocatable); rebuilding it")"
    fi
    log "  $(c_dim "building the fmx to migrate from: $M_OLD_SPEC")"
    mkdir -p "$M_STATE"
    rm -rf "$dir"
    if ! "$M_UV" venv --python "$M_OLD_PYTHON" "$dir" >>"$CURRENT_LOG" 2>&1; then
        setup_error "uv venv --python $M_OLD_PYTHON failed"
        return 1
    fi
    if ! "$M_UV" pip install --python "$dir/bin/python" --exclude-newer "$M_OLD_AS_OF" \
        "$M_OLD_SPEC" >>"$CURRENT_LOG" 2>&1; then
        setup_error "installing $M_OLD_SPEC as of $M_OLD_AS_OF failed"
        return 1
    fi
    for bin in "$dir/bin/fm" "$dir/bin/fmx"; do
        if _m_old_bin_usable "$bin"; then
            M_OLD_BIN="$bin"
            _m_patch_old_fm_subnets "$dir"
            return 0
        fi
    done
    setup_error "$M_OLD_SPEC installed neither an fm nor an fmx entry point that runs"
    return 1
}

# Captures combined stdout+stderr into $M_OLD_RUN_OUTPUT (a global, not local: callers like
# _m_old_create classify it) as well as appending it to $CURRENT_LOG as before -- a plain
# `>>` redirect cannot also hand the text back to the caller.
_m_old_run() {
    local old="$1" flags=() rc
    shift
    "$old" --help 2>&1 | grep -q -- '--non-interactive' && flags+=(--non-interactive)
    log "  $(c_dim "\$ $(basename "$old") $*")"
    M_OLD_RUN_OUTPUT="$("$old" ${flags[@]+"${flags[@]}"} "$@" 2>&1)"
    rc=$?
    printf '%s\n' "$M_OLD_RUN_OUTPUT" >>"$CURRENT_LOG"
    return "$rc"
}

# Same bound and backoff clone_errors.py's B156 fix uses for its own transient-clone retry --
# chosen there (and reused here rather than invented fresh) because three tries absorbs one bad
# connection without paying for a repeat of an answer that will never change.
_M_PULL_MAX_ATTEMPTS=3
_M_PULL_RETRY_BACKOFF_SECONDS=2

# Substrings (matched case-insensitively) that mark the old release's OWN registry pull as
# transient -- worth retrying -- rather than a real answer ghcr.io gave. Deliberately NOT here,
# so NOT retried: an unknown tag/"manifest unknown", an auth refusal ("unauthorized"/"denied"),
# or a full disk ("no space left") -- B177's reasoning: retrying a real answer costs the same
# minutes for the same result every time.
_M_TRANSIENT_PULL_ERROR_PATTERNS=(
    'connection reset'
    'unexpected eof'
    'early eof'
    '\beof\b'
    'i/o timeout'
    'tls handshake'
)
_m_pull_error_is_transient() {
    local text pattern
    text="$(tr '[:upper:]' '[:lower:]' <<<"$1")"
    for pattern in "${_M_TRANSIENT_PULL_ERROR_PATTERNS[@]}"; do
        grep -qE "$pattern" <<<"$text" && return 0
    done
    grep -qE '\b5[0-9]{2}\b' <<<"$text"  # a 5xx from the registry itself
}

# The one line worth showing for a pull failure, out of `fm create`'s own much longer output --
# same idiom _m_snapshot_sound uses on mariadb-dump's stderr (B167: a failed tool's own last
# relevant line, not a generic wrapper message), widened to the last matching line here because
# `fm create` keeps printing well past the point docker gave its real reason.
_m_pull_error_detail() {
    local text="$1" line
    line="$(grep -iE 'error|failed|denied|unauthorized|manifest|timeout|reset|eof|handshake|no space|refused' <<<"$text" | tail -n1)"
    line="${line:-${text##*$'\n'}}"
    sed -E 's/^[[:space:]]+//' <<<"$line"
}

# A cold `fm create` (no fixture restored) has the old release pull its OWN images straight
# from ghcr.io, inside a pinned pip install and outside fmx's own retry logic entirely -- a
# single registry blip there used to cost the whole case (measured: CI run 47837773527, M13
# ERRORED in 8s on "read tcp ...: read: connection reset by peer"). Retried up to
# _M_PULL_MAX_ATTEMPTS times ONLY when _m_pull_error_is_transient recognises the cause; anything
# else fails on the first attempt, with the registry's own words via _m_pull_error_detail.
_m_old_create() {
    local old="$1" attempt
    shift
    for ((attempt = 1; attempt <= _M_PULL_MAX_ATTEMPTS; attempt++)); do
        _m_old_run "$old" create "$@" && return 0
        if ! _m_pull_error_is_transient "$M_OLD_RUN_OUTPUT"; then
            log "  $(c_dim "old fm create failed: $(_m_pull_error_detail "$M_OLD_RUN_OUTPUT")")"
            return 1
        fi
        if [[ "$attempt" -eq "$_M_PULL_MAX_ATTEMPTS" ]]; then
            log "  $(c_dim "old fm create still hitting a transient registry error after $_M_PULL_MAX_ATTEMPTS attempts: $(_m_pull_error_detail "$M_OLD_RUN_OUTPUT")")"
            return 1
        fi
        log "  $(c_dim "old fm create hit a transient registry error (attempt $attempt/$_M_PULL_MAX_ATTEMPTS): $(_m_pull_error_detail "$M_OLD_RUN_OUTPUT") -- retrying in ${_M_PULL_RETRY_BACKOFF_SECONDS}s")"
        sleep "$_M_PULL_RETRY_BACKOFF_SECONDS"
    done
    return 1
}

# The old fmx's own `fm start` can lose a race baked into 0.20.0's compose: bench nginx
# declares no `depends_on` and no restart policy, so a recreate that starts it before frappe
# has joined the network kills it for good --
#
#   nginx: [emerg] host not found in upstream "frappe:80"
#
# -- and the OLD admin-tools health probe then runs `compose exec nginx wait-for-it <tool>`
# straight THROUGH that dead nginx, swallowing every exec error with a bare `continue` across
# all 30 attempts before raising AdminToolsFailedToStart, one step before the old
# orchestrator's own (too-late) nginx heal. 1.0.0 fixes both halves (migration step 16 adds
# the missing `depends_on`; the new probe checks nginx first) -- see migrate_0_20_0.py's own
# `_ensure_nginx_running` for the same race on the migration side. Retried ONCE, and only when
# the dead-nginx evidence actually confirms it: an unmatched failure (a missing image, the
# tools genuinely broken) is left alone, because this fixture race is the only thing a retry
# here is allowed to paper over -- the exit status alone decides nothing.
_m_old_start_bench() {
    local old="$1" bench="$2" prefix container state logtail
    _m_old_run "$old" start "$bench" && return 0
    prefix="fm__${bench//./_}"
    container="${prefix}__nginx"
    # Evidence captured unconditionally, not just on the nginx match: a failure caused by a
    # missing image (the OTHER known fixture flake, _m_pull_restored_images) looks identical
    # from the exit code alone, and without this the real cause scrolls past in the log while
    # the retry gate below silently declines to fire.
    log "  $(c_dim "old fm start failed; capturing $prefix* container state before deciding whether to retry")"
    docker ps -a --filter "name=^${prefix}" >>"$CURRENT_LOG" 2>&1
    logtail="$(docker logs --tail 30 "$container" 2>&1)"
    printf '%s\n' "--- $container, last 30 lines ---" "$logtail" >>"$CURRENT_LOG"
    state="$(docker inspect -f '{{.State.Status}}' "$container" 2>/dev/null)"
    if [[ "$state" != "exited" && "$state" != "dead" ]] || ! grep -q 'host not found in upstream' <<<"$logtail"; then
        return 1
    fi
    log "  $(c_dim "$container is $state on \"host not found in upstream\" -- the known 0.20.0 nginx/frappe startup race; retrying old fm start once")"
    _m_old_run "$old" start "$bench"
}

# `services_fm-global-db-data` (and any future services_* volume) is fm's own too: docker
# compose prefixes an UNNAMED volume with its project name, and the global services stack's
# project is always `services` (the directory name, singular and shared). Missing that prefix
# here left a pre-rename named-volume datadir surviving `_m_wipe_docker`/`_m_restore`
# untouched across runs -- carrying whatever engine version a PRIOR run last upgraded it to
# into a fixture that assumes a clean pre-upgrade datadir, and a snapshot/restore that silently
# never captured or replaced it at all. Measured live: a restored (pre-upgrade, 10.6) compose
# booting against a volume an earlier run had already upgraded to 11.8, crashing with
# "Unsupported redo log format" exactly like a halted real migration would.
_m_volumes() { docker volume ls -q | grep -E '^(fm|services_)' || true; }

_m_containers_gone() {
    docker ps -aq --filter 'name=^fm' | xargs -r docker rm -f >/dev/null 2>&1
    return 0
}

# 0.19.0 and 0.20.0 both hardcode fm-global-frontend-network at 10.1.0.0/16 and
# fm-global-backend-network at 10.2.0.0/16 into their OWN services template (confirmed by
# pulling both wheels off PyPI: templates/docker-compose.services*.tmpl) -- no `external:`,
# so a GitHub runner whose own NIC route shadows one of those /16s (measured: `10.1.0.0/20 dev
# eth0`) sends every host-originated packet for a container there out the NIC instead of the
# docker bridge, and it vanishes -- containers stay healthy, every host-side wait just hangs.
#
# The obvious fix -- recreate the network at a safe subnet before `fm create`/`docker compose
# up` runs -- is NOT one: that network is not `external:`, so Compose refuses to adopt a
# same-named network it did not label itself ("network X was found but has incorrect label
# com.docker.compose.network set to \"\" (expected: Y)"), exactly what this project's own
# migrate_1_0_0 rename tests already found ("creating them by hand first would leave unlabeled
# networks compose then refuses to adopt"). So the subnet is rewritten in the SOURCE instead,
# before compose ever creates anything: the installed template, patched once the old fmx's own
# venv exists (_m_patch_old_fm_subnets, called from _m_old_bin on every resolution, cached venv
# included -- a cache hit must not skip it); and the restored compose file, patched the moment
# it lands on disk and before anything -- _m_snapshot_sound's own dump check included -- brings
# it up (below, in _m_restore). Either way compose only ever creates and labels one network.
M_OLD_FRONTEND_SUBNET="10.1.0.0/16"
M_SAFE_FRONTEND_SUBNET="172.30.0.0/16"
M_OLD_BACKEND_SUBNET="10.2.0.0/16"
M_SAFE_BACKEND_SUBNET="172.31.0.0/16"

# True if $1 is shadowed by a MORE SPECIFIC route already on this host's own NIC -- mirrors
# frappe_manager/utils/network.py's get_host_routed_subnets. Scoped to one subnet at a time: a
# runner whose NIC instead sits in 10.2.x must still get ITS OWN collision fixed, not whichever
# one a different host happened to hit first.
_m_subnet_collides() {
    python3 - "$1" <<'PY'
import ipaddress
import subprocess
import sys

target = ipaddress.ip_network(sys.argv[1])
out = subprocess.run(["ip", "-4", "-o", "route", "show", "scope", "link"], capture_output=True, text=True).stdout
for line in out.splitlines():
    fields = line.split()
    dest = fields[0]
    dev = fields[fields.index("dev") + 1] if "dev" in fields else ""
    if dest == "default" or dev.startswith(("docker", "br-", "veth")):
        continue
    try:
        net = ipaddress.ip_network(dest, strict=False)
    except ValueError:
        continue
    if net.prefixlen > target.prefixlen and net.subnet_of(target):
        sys.exit(0)
sys.exit(1)
PY
}

# Memoized: the same answer for every case in this run, and re-running ip route/python per
# file patched below would be pure waste.
declare -A _M_SUBNET_COLLIDES_CACHE=()
_m_subnet_collides_cached() {
    local subnet="$1"
    if [[ -z "${_M_SUBNET_COLLIDES_CACHE[$subnet]:-}" ]]; then
        _M_SUBNET_COLLIDES_CACHE["$subnet"]=0
        _m_subnet_collides "$subnet" && _M_SUBNET_COLLIDES_CACHE["$subnet"]=1
    fi
    [[ "${_M_SUBNET_COLLIDES_CACHE[$subnet]}" == 1 ]]
}

# A no-op unless $2 actually collides on THIS host, and a no-op on a file holding neither
# literal. "#" as the sed delimiter: the subnets themselves contain "/". Checks the
# REPLACEMENT against the same route table too -- a host whose NIC shadows the safe subnet as
# well must not get swapped from one silent hang onto another.
_m_rewrite_subnet_if_colliding() {
    local file="$1" old="$2" new="$3"
    [[ -f "$file" ]] || return 0
    _m_subnet_collides_cached "$old" || return 0
    if _m_subnet_collides_cached "$new"; then
        log "  $(c_dim "both $old and its replacement $new collide with a host route; leaving $file untouched")"
        return 1
    fi
    sed -i "s#$old#$new#g" "$file"
}

# The proxy's own docker-socket gid is baked at `fmx services create` time
# (services_manager/services.py's get_unix_groups()["docker"]) and survives every migration
# byte-identical -- a fixture built on one runner and restored on another therefore carries the
# BUILDER's gid, not the RESTORER's. A live socket owned by a different group than `user:`
# leaves docker-gen unable to list containers at all, so nginx-proxy never renders a single
# vhost and every later case sees 502/503 with no error of its own (measured: CI run
# 47676267818, gid 111 baked vs 112 live, zero "Generated" lines for the whole job). Same
# nginx-proxy/global-nginx-proxy either-name lookup migrate_1_0_0.py itself uses (services.py
# lines 835/880/995), so this runs on both sides of the rename; mariadb/postgres use the host
# user's own primary group, which is stable across runners and is left alone. Best-effort like
# the subnet rewrite above: logged, never fatal -- a parse failure here must not sink a restore
# that would otherwise be fine.
_m_rewrite_proxy_gid() {
    local file="$1"
    [[ -f "$file" ]] || return 0
    _m_py - "$file" <<'PYEOF' >>"$CURRENT_LOG" 2>&1 || log "  $(c_dim "could not rewrite nginx-proxy's docker gid in $file")"
import sys
from ruamel.yaml import YAML
from frappe_manager.utils.helpers import get_unix_groups

path = sys.argv[1]
try:
    gid = get_unix_groups()["docker"]
except KeyError:
    sys.exit(0)

yaml = YAML(typ="rt")
yaml.default_flow_style = False
yaml.width = 4096
with open(path) as f:
    doc = yaml.load(f)

services = doc.get("services") or {}
proxy = services.get("nginx-proxy") or services.get("global-nginx-proxy")
if not isinstance(proxy, dict):
    sys.exit(0)

user = proxy.get("user")
if not isinstance(user, str) or ":" not in user:
    sys.exit(0)

new_user = f"{user.split(':', 1)[0]}:{gid}"
if new_user != user:
    proxy["user"] = new_user
    with open(path, "w") as f:
        yaml.dump(doc, f)
PYEOF
}

# Patches the OLD release's OWN installed template(s), before its `fm create` ever renders one
# into a real compose file. Called from _m_old_bin on EVERY resolution (fresh build or a cache
# hit on $M_STATE's own persisted venv) -- idempotent, so a venv patched by a prior run on a
# colliding host costs nothing on one that is not.
_m_patch_old_fm_subnets() {
    local dir="$1" tmpl
    while IFS= read -r -d '' tmpl; do
        _m_rewrite_subnet_if_colliding "$tmpl" "$M_OLD_FRONTEND_SUBNET" "$M_SAFE_FRONTEND_SUBNET"
        _m_rewrite_subnet_if_colliding "$tmpl" "$M_OLD_BACKEND_SUBNET" "$M_SAFE_BACKEND_SUBNET"
    done < <(find "$dir" -name 'docker-compose.services*.tmpl' -print0 2>/dev/null)
}

# Networks as well as volumes: an 0.18 install asks the daemon for its own subnet, and a
# network a later fmx left behind holds that pool, so `fm create` dies on "Pool overlaps with
# other one on this address space" before it reaches anything this group is measuring. It
# never touches the SUBNET a recreated network lands on -- that collision is fixed upstream,
# by _m_patch_old_fm_subnets above and _m_restore's own rewrite below, never by recreating a
# network here (see the block above for why a bare recreate is not a fix at all).
_m_wipe_docker() {
    _m_containers_gone
    docker network ls -q --filter 'name=^fm' | xargs -r docker network rm >/dev/null 2>&1
    while read -r v; do
        [[ -n "$v" ]] || continue
        docker volume rm -f "$v" >/dev/null 2>&1
    done < <(_m_volumes)
    return 0
}
# tar runs inside a container because the bench tree holds root-owned files the host user can
# neither read nor restore with their ownership intact, and the matrix has no sudo. Compressed
# because an uncompressed bench tree is ~7 GB a case, and the matrix stops the whole run when
# the host drops under its disk floor.
_m_snapshot() {
    local dir="$1" v
    # The engine must be shut down GRACEFULLY first, not killed: a datadir tarred at kill-point
    # carries unapplied redo, and every case restoring this cached fixture then inherits it.
    # Measured twice as `mariadb-dump` refusing with "Table ... doesn't exist in engine (1932)",
    # a table definition whose tablespace was never finished, and blamed on fmx both times.
    if [[ -f "$HOME/frappe/services/docker-compose.yml" ]]; then
        (cd "$HOME/frappe/services" && docker compose stop) >>"$CURRENT_LOG" 2>&1 || true
    fi
    _m_containers_gone
    rm -rf "$dir"
    mkdir -p "$dir"
    # ERROR, not FAIL: this tars a bench the old fmx already built, with nothing left to fall
    # back to -- a failure here is the host's tar/docker, never fmx's subject. node_modules is
    # deliberately NOT excluded despite being pure build-time bloat: the M1/M20 prove-it-serves
    # gate below tests the LIVE tree, not this tar, so a bad guess here would only surface on a
    # DIFFERENT runner restoring it later, air-gapped and with no yarn cache to reinstall from
    # -- exactly the poisoned-fixture failure this cache's own soundness checks exist to rule
    # out, not reintroduce. __pycache__ and logs are regenerable and nothing reads them back,
    # so those two stay excluded.
    if ! docker run --rm -v "$HOME/frappe:/d:ro" -v "$dir:/snap" busybox:latest \
        tar -czf /snap/home.tgz --exclude='*/__pycache__' --exclude='*/logs/*' \
            -C /d . >>"$CURRENT_LOG" 2>&1; then
        setup_error "could not snapshot ~/frappe"
        return 1
    fi
    while read -r v; do
        [[ -n "$v" ]] || continue
        if ! docker run --rm -v "$v:/d:ro" -v "$dir:/snap" busybox:latest \
            tar -czf "/snap/vol-$v.tgz" -C /d . >>"$CURRENT_LOG" 2>&1; then
            setup_error "could not snapshot volume $v"
            return 1
        fi
    done < <(_m_volumes)
}

# A restore failure raises NO verdict of its own: the same corrupt-cache shape
# `_m_snapshot_sound` already heals below, so `_m_source` treats a failed restore exactly like
# an unsound one -- delete the cache and rebuild from the old fmx -- and only THAT rebuild path
# (which does raise setup_error) speaks if nothing works at all.
_m_restore() {
    local dir="$1" tarball v
    _m_wipe_docker
    rm -rf "$HOME/frappe"
    mkdir -p "$HOME/frappe"
    if ! docker run --rm -v "$HOME/frappe:/d" -v "$dir:/snap:ro" busybox:latest \
        tar -xzf /snap/home.tgz -C /d >>"$CURRENT_LOG" 2>&1; then
        log "  $(c_dim "could not restore ~/frappe from $dir")"
        return 1
    fi
    # Same drift as the subnet rewrite below, for the proxy's own docker-socket gid (see
    # _m_rewrite_proxy_gid): fixed here, before _m_snapshot_sound or anything else brings
    # the restored services up.
    _m_rewrite_proxy_gid "$HOME/frappe/services/docker-compose.yml"

    # The RESTORE path never re-renders a template -- this subnet is whatever the ORIGINAL
    # capture baked in. Same risk, same fix as _m_patch_old_fm_subnets, applied to the file
    # on disk before anything (_m_snapshot_sound's own dump check included) brings it up.
    _m_rewrite_subnet_if_colliding "$HOME/frappe/services/docker-compose.yml" \
        "$M_OLD_FRONTEND_SUBNET" "$M_SAFE_FRONTEND_SUBNET"
    _m_rewrite_subnet_if_colliding "$HOME/frappe/services/docker-compose.yml" \
        "$M_OLD_BACKEND_SUBNET" "$M_SAFE_BACKEND_SUBNET"

    for tarball in "$dir"/vol-*.tgz; do
        [[ -e "$tarball" ]] || continue
        v="$(basename "$tarball" .tgz)"
        v="${v#vol-}"
        # REPLACE the volume, never extract over it: `docker volume create` is a no-op when the
        # volume already exists, so a snapshot taken at 10.6 and restored after a run that
        # upgraded to 11.8 left the newer engine's redo logs in place, and the old engine then
        # refused to start at all -- "Unsupported redo log format. The redo log was created with
        # MariaDB 11.8.10". Measured live; it also produced the torn-tablespace 1932 errors,
        # since which files survived depended on what the extract happened to overwrite.
        docker volume rm -f "$v" >/dev/null 2>&1
        docker volume create "$v" >/dev/null
        if ! docker run --rm -v "$v:/d" -v "$dir:/snap:ro" busybox:latest \
            tar -xzf "/snap/$(basename "$tarball")" -C /d >>"$CURRENT_LOG" 2>&1; then
            log "  $(c_dim "could not restore volume $v")"
            return 1
        fi
    done
    _m_pull_restored_images
}

# A snapshot restores ~/frappe and the volumes, never the images its compose files name. A host
# that has had `docker image prune` run on it since then starts a bench that cannot find them,
# and the old fmx reports it as its own failure, in the SETUP of a case that is about something
# else entirely.
_m_pull_restored_images() {
    local image
    while read -r image; do
        [[ -n "$image" ]] || continue
        docker image inspect "$image" >/dev/null 2>&1 && continue
        docker pull --quiet "$image" >>"$CURRENT_LOG" 2>&1 ||
            log "  $(c_dim "could not pull $image; a start may fail")"
    done < <(grep -rhoE "^[[:space:]]+image:[[:space:]]*['\"]?[^'\"[:space:]]+" "$HOME/frappe" --include='docker-compose*.yml' 2>/dev/null |
        sed -E "s/^[[:space:]]*image:[[:space:]]*['\"]?//" | sort -u)
}

# A restored snapshot can be structurally complete and hold a database nobody can read: a
# datadir tarred at kill-point carries unapplied redo, and the damage only surfaces later as
# `mariadb-dump` refusing with "Table ... doesn't exist in engine (1932)" -- measured twice, and
# blamed on fmx both times, because every case restores the same cached fixture. So the engine
# itself is asked, with the cheapest question that reads every table's definition: a schema-only
# dump. A snapshot that cannot answer it is deleted and rebuilt rather than handed to a case.
_m_snapshot_sound() {
    local compose="$HOME/frappe/services/docker-compose.yml" pw out
    [[ -f "$compose" ]] || return 1
    pw="$(cat "$HOME/frappe/services/secrets/db_root_password.txt" 2>/dev/null)" || return 1
    [[ -n "$pw" ]] || return 1
    (cd "$HOME/frappe/services" && docker compose up -d global-db) >>"$CURRENT_LOG" 2>&1 || return 1
    local i
    for ((i = 0; i < 60; i++)); do
        out="$(cd "$HOME/frappe/services" && docker compose exec -T global-db \
            mariadb-admin -uroot -p"$pw" ping 2>&1)" && break
        sleep 2
    done
    [[ "$out" == *"alive"* ]] || { log "  $(c_dim "snapshot engine never answered: $out")"; return 1; }
    if ! out="$(cd "$HOME/frappe/services" && docker compose exec -T global-db \
        mariadb-dump -uroot -p"$pw" --all-databases --no-data 2>&1 >/dev/null)"; then
        log "  $(c_dim "snapshot database is unreadable: ${out##*$'\n'}")"
        return 1
    fi
    return 0
}

# MB restores one bench rather than a whole home, and building that cache needs the old release
# on disk -- which is exactly the state MS is in right here and MB never is. So MS seeds it in
# passing. Best-effort: a failure costs MB a skip naming MS, never MS its own case.
_m_seed_bench_cache() {
    local env_name="$1" bench="$2" dir
    [[ "$M_OLD_SPEC" == "$M_MB_SPEC" ]] || return 0
    dir="$M_STATE/benchsnap-$(_mb_key "$env_name")"
    [[ -s "$dir/sites.tsv" ]] && return 0
    _mb_snapshot "$bench" "$dir" ||
        log "  $(c_dim "could not seed the per-bench fixture for $env_name; MB will skip until MS runs again")"
    return 0
}

# Sets $M_SOURCE_BENCH to the bench name of an install sitting at $M_OLD_SPEC, restored from
# the snapshot when there is one ($M_FRESH=1 rebuilds it from the old fmx instead). MUST be
# called as a plain statement, never `bench="$(_m_source env)"`: a command substitution runs
# the whole function in a SUBSHELL, so every skip_case/fail/setup_error it raises is discarded
# silently -- measured live as M6 logging a skip and the report recording a bare FAIL with no
# failure text.
_m_source() {
    local env_name="$1" bench snap old
    bench="${LANE_PREFIX:-}mig${env_name}.localhost"
    # _mb_key, not a second printf here: MB's own benchsnap-* dir is keyed by the same call, so
    # the two can never name mismatched snapshots -- see _mb_source/_mb_restore.
    snap="$M_STATE/snap-$(_mb_key "$env_name")"
    cleanup_bench "$bench"

    # A failed restore is handled exactly like an unsound one (_m_snapshot_sound below): no
    # verdict of its own, just a cleared cache and a fall-through to rebuilding from the old
    # fmx. Only that rebuild path raises setup_error if nothing works.
    #
    # bench_name as well as home.tgz: a snapshot saved before that sidecar existed restores
    # perfectly well, so home.tgz alone kept re-selecting it forever -- measured on the second
    # test host, where a 2.5 GB snapshot from five weeks earlier failed M20's seed check on
    # every run and left every MB case without a fixture. Missing sidecar is a cache miss.
    if [[ -z "${M_FRESH:-}" && -f "$snap/home.tgz" && -s "$snap/bench_name" ]]; then
        if _m_restore "$snap" && [[ -d "$HOME/frappe/sites/$bench" ]] && _m_snapshot_sound; then
            _m_seed_bench_cache "$env_name" "$bench"
            M_SOURCE_BENCH="$bench"
            return 0
        fi
        log "  $(c_dim "the cached fixture for $bench could not be used; rebuilding it")"
        rm -rf "$snap"
    fi

    # Measured (CI run 47773736130): M1/M3/M5/M7 all missed the fixture cache at once (a
    # deliberate `env.ImageVersion` cache-key change) and paid this cold build -- 19m04s,
    # 19m45s, 25m02s, 26m40s -- against the 20min default case deadline; M3 and M7 were killed
    # mid-build or just past it, M7 1.5s after it had already printed success. 35min leaves
    # ~8min above the slowest observed build for the case's own work after it (M7's four real
    # migration steps: ~104s; M3's rollback-and-retry: more, still well inside the margin).
    _case_extend_hang 35
    _m_old_bin || return 1
    old="$M_OLD_BIN"
    _m_wipe_docker
    rm -rf "$HOME/frappe"
    if [[ "$env_name" == dev ]]; then
        _m_old_create "$old" "$bench" --environment dev
    else
        _m_old_create "$old" "$bench"
    fi || {
        setup_error "the old fmx could not create $bench"
        return 1
    }
    # Seed the per-bench cache HERE, while the old fmx's own global-db from the create above is
    # still up: _m_snapshot below stops and force-removes every fm* container for the tar, and
    # _mb_snapshot's mariadb-dump needs a running global-db -- called after that teardown it
    # always fails ("service "global-db" is not running"). Measured live building the 'dev'
    # fixture, which (unlike 'prod') has no later MS case to retry it from _m_source's restore
    # branch, where _m_snapshot_sound happens to bring global-db back up first.
    _m_seed_bench_cache "$env_name" "$bench"
    _m_containers_gone
    _m_snapshot "$snap" || return 1
    # The one fact _mb_restore needs and cannot safely guess: the bench directory's name AS
    # BAKED INTO home.tgz, which carries whatever $LANE_PREFIX was active on THIS build (bare on
    # a real host's `lane.sh exclusive`, "l1-" under CI's single fixed lane) -- not necessarily
    # the prefix of whichever lane restores it as MB later.
    printf '%s\n' "$bench" >"$snap/bench_name"
    M_SOURCE_BENCH="$bench"
}

# A site's own [db_name, db_user, db_password] off site_config.json, one per line; db_user
# falls back to db_name, the same convention fmx's own site creation uses.
_mb_site_creds() {
    _m_py - "$1" <<'PYEOF'
import json, sys

cfg = json.load(open(sys.argv[1]))
print(cfg["db_name"])
print(cfg.get("db_user") or cfg["db_name"])
print(cfg["db_password"])
PYEOF
}

# Every real site directory under a bench, not common_site_config.json.
_mb_bench_sites() {
    local bench="$1" d
    for d in "$(_bench_root "$bench")"/workspace/frappe-bench/sites/*/; do
        [[ -f "${d}site_config.json" ]] || continue
        basename "${d%/}"
    done
}

_mb_key() { printf '%s-%s-%s' "$M_OLD_SPEC" "$M_OLD_AS_OF" "$1" | tr -c 'A-Za-z0-9._-' '_'; }

# Captures a per-site dump of one bench's own database -- never the engine's mysql/
# information_schema tables, never a volume: a dump restores onto ANY already-migrated engine,
# a datadir tar only onto the exact MariaDB version that wrote it (_m_restore's own invariant,
# applied here at one schema instead of the whole engine). The bench's own directory tree is NOT
# captured here any more -- it used to be, byte-for-byte identical to the subtree _m_snapshot
# already tars into the sibling snap-*/home.tgz in the same MS run (measured: 2.4G of
# duplication per env, 4.8G of the whole fixture cache's 9.4G); _mb_restore now pulls that
# subtree out of the shared tarball instead. sites.tsv still carries the BARE site name (lane
# prefix stripped): _mb_restore re-prefixes the extracted tree for whichever lane restores it.
_mb_snapshot() {
    local bench="$1" dir="$2" site bare_site creds name user pass pw ping i
    rm -rf "$dir"
    mkdir -p "$dir/db"
    pw="$(cat "$HOME/frappe/services/secrets/db_root_password.txt" 2>/dev/null)"
    [[ -n "$pw" ]] || { log "  $(c_dim "no mariadb root secret to dump $bench's own database")"; return 1; }
    # Mirrors the bypass in _mb_restore below: a caller is not required to seed this fixture
    # before any teardown, so this does not trust timing either -- it brings global-db up
    # itself. Named explicitly, `docker compose up` starts a service regardless of its profile.
    (cd "$HOME/frappe/services" && docker compose up -d global-db) >>"$CURRENT_LOG" 2>&1
    for ((i = 0; i < 60; i++)); do
        ping="$(cd "$HOME/frappe/services" && docker compose exec -T global-db mariadb-admin -uroot -p"$pw" ping 2>&1)" && break
        sleep 2
    done
    [[ "$ping" == *"alive"* ]] || { log "  $(c_dim "global-db never answered before dumping $bench's own database")"; return 1; }
    : >"$dir/sites.tsv"
    while read -r site; do
        [[ -n "$site" ]] || continue
        bare_site="${site#"${LANE_PREFIX:-}"}"
        creds="$(_mb_site_creds "$(_bench_root "$bench")/workspace/frappe-bench/sites/$site/site_config.json")" ||
            { log "  $(c_dim "could not read $site's db credentials")"; return 1; }
        name="$(sed -n 1p <<<"$creds")"
        user="$(sed -n 2p <<<"$creds")"
        pass="$(sed -n 3p <<<"$creds")"
        if ! (cd "$HOME/frappe/services" && docker compose exec -T global-db \
            mariadb-dump -uroot -p"$pw" --single-transaction --quick --routines --events --triggers "$name") \
            >"$dir/db/$bare_site.sql" 2>>"$CURRENT_LOG"; then
            log "  $(c_dim "could not dump $site's database ($name)")"
            return 1
        fi
        [[ -s "$dir/db/$bare_site.sql" ]] || { log "  $(c_dim "the dump of $site's database is empty")"; return 1; }
        printf '%s\t%s\t%s\t%s\n' "$bare_site" "$name" "$user" "$pass" >>"$dir/sites.tsv"
    done < <(_mb_bench_sites "$bench")
    [[ -s "$dir/sites.tsv" ]] || { log "  $(c_dim "$bench carries no site to dump")"; return 1; }
}

# Rewrites one hostname throughout a restored bench directory: the raw name (the site
# directory, bench_config.toml's own keys) and get_container_name_prefix's dot-to-underscore
# form (every container, volume and network name a compose file carries literally, baked in at
# CREATE time and never re-derived). Without this, two lanes restoring the SAME cached
# snapshot would fight over one container set and one site directory.
_mb_rename_site() {
    local path="$1" old="$2" new="$3" old_u="${2//./_}" new_u="${3//./_}" f
    [[ "$old" == "$new" ]] && return 0
    while IFS= read -r -d '' f; do
        sed -i "s/${old//./\\.}/${new}/g; s/${old_u}/${new_u}/g" "$f"
    done < <(find "$path" -type f \( -name '*.yml' -o -name '*.yaml' -o -name '*.toml' -o -name '*.json' -o -name '*.conf' \) -print0)
    [[ -d "$path/workspace/frappe-bench/sites/$old" ]] &&
        mv "$path/workspace/frappe-bench/sites/$old" "$path/workspace/frappe-bench/sites/$new"
}

_mb_set_site_db() {
    _m_py - "$1" "$2" "$3" <<'PYEOF'
import json, sys

path, name, user = sys.argv[1], sys.argv[2], sys.argv[3]
with open(path) as f:
    cfg = json.load(f)
cfg["db_name"] = name
cfg["db_user"] = user
with open(path, "w") as f:
    json.dump(cfg, f, indent=1)
PYEOF
}

# Resolves to whatever this host's shared database service is ACTUALLY called: "mariadb" once
# `fmx services migrate` has renamed it, "global-db" on a host still mid-upgrade -- the same
# two names `wait_for_database_services` (services_manager/services.py) checks for, read off
# the compose file instead of assumed, since hardcoding either one is wrong on the other host.
_mb_db_service() {
    local compose="$HOME/frappe/services/docker-compose.yml" name
    for name in mariadb global-db; do
        grep -q "^  $name:" "$compose" 2>/dev/null && { printf '%s' "$name"; return; }
    done
    printf 'mariadb'
}

# Restores the bench directory under THIS lane's own name and recreates each site's database
# AND its own login on the CURRENT engine, both lane-suffixed: a schema-only dump carries
# neither CREATE USER nor CREATE DATABASE, and the cached name is shared by every lane.
#
# The bench directory itself comes out of ms_dir (the companion MS snap's own home.tgz), never
# a dedicated bench.tgz any more -- see _mb_snapshot. ms_dir is handed in by _mb_source rather
# than reconstructed here: the two already share one key (_mb_key), but the bench-directory NAME
# baked inside that home.tgz is whatever $LANE_PREFIX was active when MS built it, which need not
# match the lane restoring it as MB now -- ms_bench, read back from the sidecar file _m_source
# wrote next to its own home.tgz, is the one fact that says what to look for. A missing ms_dir,
# a missing sidecar, or a bench path home.tgz turns out not to carry are all the SAME failure
# here: loud and immediate, never a partial bench left for a later step to trip over.
_mb_restore() {
    local old_bench="$1" dir="$2" new_bench="$3" ms_dir="$4"
    local pw site name user pass new_site new_name new_user suffix sql ping i db_service ms_bench ms_prefix
    if [[ ! -f "$ms_dir/home.tgz" ]]; then
        log "  $(c_dim "no MS snapshot at $ms_dir/home.tgz -- $old_bench needs its matching MS snap built first (run MS)")"
        return 3
    fi
    ms_bench="$(cat "$ms_dir/bench_name" 2>/dev/null)"
    if [[ -z "$ms_bench" ]]; then
        log "  $(c_dim "$ms_dir carries no bench_name sidecar -- the MS snapshot predates this cache shape or is corrupt")"
        return 3
    fi
    # sites.tsv rows are bare (lane prefix stripped at capture, see _mb_snapshot); the tree just
    # extracted instead carries whatever prefix MS used when IT built home.tgz. Stripping
    # old_bench off the back of ms_bench recovers that prefix, so each site's rename target below
    # is matched against what the files actually say -- never a bare substring of it, which
    # doubles the prefix the instant MS's lane and this lane happen to agree (ms_prefix ==
    # LANE_PREFIX, the normal case under CI's one fixed lane): _mb_rename_site's own old==new
    # no-op guard only fires when it is handed the name that is really there.
    ms_prefix="${ms_bench%"$old_bench"}"
    rm -rf "$HOME/frappe/benches/$new_bench"
    mkdir -p "$HOME/frappe/benches/$new_bench"
    # Every exit below is non-zero so `_mb_source` always turns it into a skip (its own `case`
    # has no branch that leaves a failure standing) -- `fail` here would double-report the same
    # event as both a counted FAIL and the skip that follows it, and lib.sh's run_case counts
    # the FAIL first. Use the dim, uncounted log `_m_seed_bench_cache` already uses for the same
    # best-effort shape.
    #
    # --strip-components=3 drops ".", "sites" and "$ms_bench" itself, landing the bench's own
    # files directly under $new_bench -- the same shape a dedicated bench.tgz used to extract
    # to. A member name tar cannot find scans the WHOLE archive before reporting "not found in
    # archive" and failing non-zero: that is the point, not a flaw -- a wrong or stale ms_bench
    # must surface HERE, not three steps later as an empty or wrong-content bench.
    if ! docker run --rm -v "$HOME/frappe/benches/$new_bench:/d" -v "$ms_dir:/snap:ro" busybox:latest \
        tar -xzf /snap/home.tgz -C /d --strip-components=3 "./sites/$ms_bench" >>"$CURRENT_LOG" 2>&1 ||
        [[ ! -d "$HOME/frappe/benches/$new_bench/workspace" ]]; then
        log "  $(c_dim "could not restore sites/$ms_bench out of $ms_dir/home.tgz for $old_bench")"
        rm -rf "$HOME/frappe/benches/$new_bench"
        return 3
    fi
    db_service="$(_mb_db_service)"
    # _m_restore already fixes this when MS ran first in the same process (every M job does:
    # workflow runs `run.sh M1 M20 <case>`), but _mb_restore restores-and-starts the services
    # directly too and must not assume that ordering -- see _m_rewrite_proxy_gid.
    _m_rewrite_proxy_gid "$HOME/frappe/services/docker-compose.yml"

    # The previous case may have left the shared stack down (M18 does). M16/M17 never hit this:
    # their first action is `fmx bake`/`fmx create`, and app_callback brings services up before
    # either runs. This is the only MB path that talks to the engine over raw `docker compose
    # exec` before any fmx command has had the chance to.
    if ! "$FM_BIN" services start all >>"$CURRENT_LOG" 2>&1; then
        log "  $(c_dim "could not start the global services before restoring $old_bench")"
        return 2
    fi
    # `services start` SKIPS $db_service with only a warning when bench_config.toml's CURRENTLY
    # registered sites don't need it (switched_off_reason, services_manager/services.py) --
    # true whenever the only bench still registered uses a different engine (M18 leaves a
    # postgres-only bench registered) or none is registered at all, since the bench this
    # function is about to restore is raw files on disk, never registered through fmx. Named
    # explicitly on the command line, `docker compose up` starts a service regardless of its
    # profile -- the same bypass `_m_snapshot_sound` above already relies on. Measured live as
    # M4/M6 still failing to provision ("service "global-db" is not running") after b10cf077,
    # despite `services start all` reporting success.
    if ! (cd "$HOME/frappe/services" && docker compose up -d "$db_service") >>"$CURRENT_LOG" 2>&1; then
        log "  $(c_dim "could not start $db_service before restoring $old_bench")"
        return 2
    fi
    pw="$(cat "$HOME/frappe/services/secrets/db_root_password.txt" 2>/dev/null)"
    [[ -n "$pw" ]] || { log "  $(c_dim "no mariadb root secret to restore $old_bench's own database")"; return 2; }
    for ((i = 0; i < 60; i++)); do
        ping="$(cd "$HOME/frappe/services" && docker compose exec -T "$db_service" mariadb-admin -uroot -p"$pw" ping 2>&1)" && break
        sleep 2
    done
    [[ "$ping" == *"alive"* ]] || { log "  $(c_dim "$db_service never answered before restoring $old_bench: $ping")"; return 2; }
    suffix="${LANE:-0}"
    while IFS=$'\t' read -r site name user pass; do
        [[ -n "$name" ]] || continue
        if [[ "$site" == "$old_bench" ]]; then
            new_site="$new_bench"
        else
            new_site="${LANE_PREFIX:-}${site}"
        fi
        _mb_rename_site "$HOME/frappe/benches/$new_bench" "${ms_prefix}${site}" "$new_site"
        new_name="${name}_l${suffix}"
        new_user="${user}_l${suffix}"
        _mb_set_site_db "$HOME/frappe/benches/$new_bench/workspace/frappe-bench/sites/$new_site/site_config.json" \
            "$new_name" "$new_user" || {
            log "  $(c_dim "could not rewrite $new_site's db_name/db_user")"
            return 1
        }
        # DROP first: this name is lane-scoped, not case-scoped, so M4 and M6 (both 'prod')
        # provision the SAME db/user here. cleanup_bench's `fmx delete` refuses a directory it
        # did not create ("exists on disk but is not in bench_config.toml") and leaves the
        # schema behind, so without the drop a migration M4 ran leaks into what M6 restores as
        # a supposedly fresh fixture -- the dump's own DROP TABLEs cover only tables the dump
        # itself holds, never ones a migration added since.
        sql="DROP DATABASE IF EXISTS \`$new_name\`;
CREATE DATABASE \`$new_name\`;
CREATE USER IF NOT EXISTS '$new_user'@'%' IDENTIFIED BY '$pass';
GRANT ALL PRIVILEGES ON \`$new_name\`.* TO '$new_user'@'%';
FLUSH PRIVILEGES;"
        if ! printf '%s\n' "$sql" | (cd "$HOME/frappe/services" && docker compose exec -T "$db_service" mariadb -uroot -p"$pw") \
            >>"$CURRENT_LOG" 2>&1; then
            log "  $(c_dim "could not provision the database/login for $new_site ($new_name)")"
            return 2
        fi
        if ! (cd "$HOME/frappe/services" && docker compose exec -T "$db_service" \
            mariadb -uroot -p"$pw" "$new_name") <"$dir/db/$site.sql" >>"$CURRENT_LOG" 2>&1; then
            log "  $(c_dim "could not import $new_site's database dump")"
            return 1
        fi
    done <"$dir/sites.tsv"
    _mb_restore_names_sound "$new_bench" "$old_bench" "$dir" "$ms_prefix" || return 1
}

# The exact invariant the prefix rewrite above exists to establish, checked rather than assumed:
# every compose/config file under the restored bench must name ONLY this lane's own bench, never
# MS's build lane and never a doubled prefix. Both incidents that shipped today (9d8743a2,
# d1ccf96) surfaced three steps later as `fmx start` waiting on a container that could never
# exist; this catches the same class here, before any case runs. Glob matches _mb_rename_site's
# own fileset -- app code, site assets, fm-web-server.sh's own NewRelic error-hint text are never
# an identity and are never scanned.
_mb_restore_names_sound() {
    local new_bench="$1" old_bench="$2" dir="$3" ms_prefix="$4"
    local root="$HOME/frappe/benches/$new_bench"
    local f files=() site name user pass new_site stale stale_u new_site_u hit_files remaining
    while IFS= read -r -d '' f; do files+=("$f"); done < <(find "$root" -type f \( -name '*.yml' -o -name '*.yaml' -o -name '*.toml' -o -name '*.json' -o -name '*.conf' \) -print0)
    [[ ${#files[@]} -gt 0 ]] || {
        log "  $(c_dim "restored $new_bench: no compose/config file found to verify its own names")"
        return 1
    }
    # Doubled prefix first, unconditionally: the shape BOTH incidents actually took (a name
    # otherwise correct, prefixed a second time) and the one pattern that can never occur in a
    # genuine name -- no bench is ever named for its own lane twice.
    if [[ -n "${LANE_PREFIX:-}" ]]; then
        mapfile -t hit_files < <(grep -lF -- "${LANE_PREFIX}${LANE_PREFIX}" "${files[@]}" 2>/dev/null)
        if [[ ${#hit_files[@]} -gt 0 ]]; then
            log "  $(c_dim "restored $new_bench carries a doubled lane prefix (${LANE_PREFIX}${LANE_PREFIX}...) in ${hit_files[*]} -- a naming mismatch from an incomplete rename, not a container health problem")"
            return 1
        fi
    fi
    # Per site: the name _mb_rename_site was actually asked to replace (ms_prefix+site, what the
    # extracted tree really carries) must leave no trace once every CORRECT occurrence of the
    # renamed name is stripped first -- new_site always CONTAINS the bare site name as its own
    # tail (LANE_PREFIX + site), so grepping for the bare name directly would fail on every
    # healthy restore, not just a broken one.
    while IFS=$'\t' read -r site name user pass; do
        [[ -n "$name" ]] || continue
        if [[ "$site" == "$old_bench" ]]; then
            new_site="$new_bench"
        else
            new_site="${LANE_PREFIX:-}${site}"
        fi
        stale="${ms_prefix}${site}"
        [[ "$stale" == "$new_site" ]] && continue
        stale_u="${stale//./_}"
        new_site_u="${new_site//./_}"

        mapfile -t hit_files < <(grep -lF -- "$stale" "${files[@]}" 2>/dev/null)
        if [[ ${#hit_files[@]} -gt 0 ]]; then
            remaining="$(grep -hF -- "$stale" "${hit_files[@]}" | sed "s/${new_site//./\\.}//g" | grep -F -- "$stale")"
            if [[ -n "$remaining" ]]; then
                log "  $(c_dim "restored $new_bench: '$stale' still appears in ${hit_files[*]} where '$new_site' was expected -- a naming mismatch from an incomplete rename, not a container health problem")"
                return 1
            fi
        fi

        mapfile -t hit_files < <(grep -lF -- "$stale_u" "${files[@]}" 2>/dev/null)
        if [[ ${#hit_files[@]} -gt 0 ]]; then
            remaining="$(grep -hF -- "$stale_u" "${hit_files[@]}" | sed "s/${new_site_u}//g" | grep -F -- "$stale_u")"
            if [[ -n "$remaining" ]]; then
                log "  $(c_dim "restored $new_bench: '$stale_u' still appears in ${hit_files[*]} where '$new_site_u' was expected -- a naming mismatch from an incomplete rename, not a container health problem")"
                return 1
            fi
        fi
    done <"$dir/sites.tsv"
    [[ -d "$root/workspace/frappe-bench/sites/$new_bench" ]] || {
        log "  $(c_dim "restored $new_bench: no sites/$new_bench directory after rename -- a naming mismatch, not a container health problem")"
        return 1
    }
}

# The bench directory was captured (inside MS's own home.tgz) on whatever runner built the
# fixture, numeric ownership intact; `fmx migrate`/`fmx start` next read and write these files
# NATIVELY, as THIS job's own unprivileged
# user, no container and no sudo involved. A runner image rollout that moves that runner's own
# uid leaves every restored file owned by a number this job's user no longer has, and the first
# sign is one of those commands failing deep inside a case, blamed on fmx itself rather than the
# fixture. Ask the same two things they are about to: read one site's own config, write next to
# it -- cheap, and the exact operations a real migrate/start performs first.
_mb_restore_sound() {
    local bench="$1" site cfg probe
    site="$(_mb_bench_sites "$bench" | head -1)"
    [[ -n "$site" ]] || return 1
    cfg="$HOME/frappe/benches/$bench/workspace/frappe-bench/sites/$site/site_config.json"
    [[ -r "$cfg" ]] || { log "  $(c_dim "restored $bench: $site/site_config.json is not readable by this job's own user")"; return 1; }
    probe="$HOME/frappe/benches/$bench/.e2e-restore-probe"
    if ! { : >"$probe"; } 2>/dev/null; then
        log "  $(c_dim "restored $bench: this job's own user cannot write into its own directory")"
        return 1
    fi
    rm -f "$probe"
}

# MB's own gate: fmx migrate itself refuses until the services tier is current (M1's own
# assertion), so a host still behind is a reason to skip a scoped bench migrate, not to fail it.
_mb_allowed() {
    local current schema
    current="$(_m_py -c 'from frappe_manager.utils.helpers import get_current_fm_version; print(get_current_fm_version())' 2>/dev/null)"
    # NOT `_m_ledger`: that one deliberately reads only the keys before the first table, because
    # a pre-1.0 release writes a bare top-level `version` and the new CLI rewrites
    # `[schema].version` on every read -- trusting it would report a migration that never ran.
    # Here the question is the opposite one, "is this host ALREADY current", and on a migrated
    # host `[schema]` is the only place the version lives.
    schema="$(sed -n '/^\[schema\]/,/^\[/p' "${FM_HOME:-$HOME/frappe}/fm_config.toml" 2>/dev/null |
        sed -n 's/^version[[:space:]]*=[[:space:]]*"\(.*\)"$/\1/p' | head -1)"
    if [[ -z "$current" || "$schema" != "$current" ]]; then
        skip_case "the host's services tier is not migrated yet; run MS first: lane.sh exclusive 'migration' -- env FM_E2E_DESTRUCTIVE=1 ./run.sh MS"
        return 1
    fi
    return 0
}

# MB's analogue of _m_source: a single-site bench at $M_OLD_SPEC, restored under this lane's
# own name onto the host's already-current services. Same contract: sets $M_SOURCE_BENCH and
# MUST be called as a plain statement, never `$(_mb_source env)` -- see _m_source's own note.
_mb_source() {
    local env_name="$1" old_bench new_bench dir ms_dir
    old_bench="mig${env_name}.localhost"
    new_bench="${LANE_PREFIX:-}${old_bench}"
    dir="$M_STATE/benchsnap-$(_mb_key "$env_name")"
    # Same _mb_key call as $dir above and as _m_source's own $snap: the companion MS snapshot
    # this restore depends on is NAMED here, never re-derived from a second formula that could
    # quietly drift from the one _m_source actually used.
    ms_dir="$M_STATE/snap-$(_mb_key "$env_name")"
    cleanup_bench "$new_bench"

    if [[ ! -s "$dir/sites.tsv" ]]; then
        # Building the cache goes through `_m_source`, which restores a whole 0.20 HOME and so
        # puts the host's services BACK to the old release -- the opposite of what every MB case
        # needs. Measured: it ran here once, M2's own migrate then failed because the services
        # tier was behind, and every later MB case skipped for the same reason. A missing cache
        # is a skip whatever the lane state; MS builds it as a side effect of its own run.
        skip_case "no per-bench fixture cached for '$env_name' yet -- run MS first, which builds it; rebuilding it here would restore a 0.20 home over this host's migrated services"
        return 1
    fi

    # Exit 2 means the HOST was wrong (no engine, no secret), not the fixture. Deleting the cache
    # then costs an hour of MS to rebuild something that was never broken -- measured, once.
    # Exit 3 means the companion MS SNAPSHOT was the problem (missing, or missing its own
    # bench_name/bench path) -- the per-bench dumps in $dir are unaffected and kept; only MS
    # needs rebuilding.
    _mb_restore "$old_bench" "$dir" "$new_bench" "$ms_dir"
    case $? in
        0)
            # Structurally restored but not provably usable: same shape as _m_snapshot_sound's
            # own gate, and the same reason it reports ERROR, not a bare restore failure -- this
            # is fixture setup finding itself broken, never the case's own subject.
            if ! _mb_restore_sound "$new_bench"; then
                rm -rf "$dir"
                setup_error "the cached per-bench fixture for '$env_name' restored but failed a soundness check (see the log); it has been cleared -- run MS again to rebuild it"
                return 1
            fi
            ;;
        2)
            skip_case "the host could not serve the cached fixture for '$env_name' (see the log); the cache is kept"
            return 1
            ;;
        3)
            skip_case "no usable MS snapshot at $ms_dir for '$env_name' (see the log); run MS again to rebuild it -- the per-bench dumps are kept"
            return 1
            ;;
        *)
            rm -rf "$dir"
            skip_case "the cached per-bench fixture for '$env_name' failed to restore and has been cleared -- run MS again to rebuild it"
            return 1
            ;;
    esac
    M_SOURCE_BENCH="$new_bench"
}

# The services-tier ledger. Current spelling first, then the two a pre-1.0.0 release writes --
# 0.20.0 keeps a bare top-level `version`. Only lines BEFORE the first table count: `[schema]`
# also holds a `version`, rewritten on every read by the new CLI, and falling back to that one
# reports a migration that never happened.
_m_ledger() {
    local cfg="$HOME/frappe/fm_config.toml" v
    v="$(awk -F'"' '/^migrated_to/ {print $2; exit}' "$cfg" 2>/dev/null)"
    [[ -n "$v" ]] || v="$(awk -F'"' '/^system_migrated_to/ {print $2; exit}' "$cfg" 2>/dev/null)"
    [[ -n "$v" ]] || v="$(awk -F'"' '/^\[/ {exit} /^version/ {print $2; exit}' "$cfg" 2>/dev/null)"
    printf '%s' "$v"
}

# A full upgrade is exactly these two commands in this order: fmx migrate refuses to pull the
# services tier in implicitly.
_m_migrate_tiers() {
    fmx services migrate --yes --on-failure rollback
    expect_rc 0 "fmx services migrate"
    fmx migrate all --yes --on-failure rollback
    expect_rc 0 "fmx migrate all"
}

# Asserts the claim an HTTP 200 alone cannot make: every container the bench is running NOW
# matches its CURRENT compose file, not a pre-migration stack `fmx start` left untouched
# because it was already up. `fmx info --json`'s `leftovers.mismatched_containers` is the
# same drift `fmx start` itself prints as "N container(s) ... do not match their compose
# file" and then leaves alone ("already running") -- a retag that never reaches the daemon
# serves fine on its old containers and would pass an HTTP-only check whole. M3, M7 and M10
# pass this only because their migration leaves the bench STOPPED, so the `fmx start` right
# before this check recreates every container fresh -- a green result there proves `fmx start`
# itself doesn't drift, not that a migration leaving containers RUNNING doesn't.
_m_expect_no_drift() {
    local bench="$1" mismatched
    fmx info "$bench" --json
    expect_rc 0 "fmx info $bench --json, to check for container drift"
    mismatched="$(json_res 'leftovers.mismatched_containers')"
    [[ "$mismatched" == "[]" ]] || fail "$bench has containers that do not match its current compose file after migrating: $mismatched"
}

# A real migration class dropped into the package fmx is running from: discovery picks it up
# like any shipped one, and its VERSION decides where in the chain it fails. No fmx code knows
# the file exists.
#   _m_inject_failure            at the current version, so every real migration has already
#                                run and the rollback is the deepest one
#   _m_inject_failure 0.20.1     between the last release and 1.0.0, so nothing has been
#                                mutated yet and the rollback has nothing to undo
# Sets $M_INJECTED. Call plainly: a `$( )` would run the `fail` inside a subshell, where
# CASE_FAILURES dies with it and the case reports no failure at all.
_m_inject_failure() {
    local at="${1:-}" dir file
    dir="$(_m_migrations_dir)"
    [[ -d "$dir" ]] || { fail "cannot locate the migrations package of $FM_BIN"; return 1; }
    file="$dir/migrate_zz_rollback_drill.py"
    cat >"$file" <<PYEOF
"""E2E rollback drill: an always-failing migration injected by the matrix M group."""

from packaging.version import Version as PV

from frappe_manager.migration_manager.migration_base import MigrationBase
from frappe_manager.migration_manager.version import Version
from frappe_manager.utils.helpers import get_current_fm_version

_AT = "${at}"


class MigrationRollbackDrill(MigrationBase):
    version = Version(_AT) if _AT else Version(PV(get_current_fm_version()).base_version)

    def up(self):
        raise RuntimeError("e2e rollback drill: injected failure")

    def down(self):
        self.output.print("e2e rollback drill: nothing to undo for the injected failure")
PYEOF
    M_INJECTED="$file"
}

# Named volumes only. Bind-mount sources carry the bench name and the host's home, which differ
# by design; a named volume the bench's own compose fails to declare is the drift that stops its
# workers from starting at all.
_m_shape() {
    _m_py - "$1" "$2" <<'PYEOF'
import sys

from ruamel.yaml import YAML

path, bench = sys.argv[1], sys.argv[2]
with open(path) as handle:
    doc = YAML().load(handle) or {}
services = doc.get("services") or {}
aliases = {bench, bench.replace(".", ""), bench.replace(".", "_"), bench.replace(".", "-")}


def norm(value):
    for alias in sorted(aliases, key=len, reverse=True):
        value = value.replace(alias, "<bench>")
    return value


print("volumes", " ".join(sorted(norm(v) for v in (doc.get("volumes") or {}))))
for name in sorted(services):
    named = [
        norm(str(mount).split(":", 1)[0])
        for mount in (services[name].get("volumes") or [])
        if not str(mount).startswith(("/", ".", "~", "$"))
    ]
    print(f"service {name}", " ".join(sorted(named)))
PYEOF
}

describe M1 "an install on the last release upgrades: fmx migrate refuses until the services tier is done, and the bench serves afterwards"
case_M1() {
    _m_allowed || return 0
    local bench before
    _m_source prod || return 1
    bench="$M_SOURCE_BENCH"

    before="$(_m_ledger)"
    [[ -n "$before" ]] || fail "the restored install carries no services-tier ledger version"

    fmx migrate all --yes
    [[ "$(_m_ledger)" == "$before" ]] || fail "a refused bench migration moved the services ledger"

    _m_migrate_tiers
    [[ "$(_m_ledger)" != "$before" ]] || fail "the services ledger is still v$before after migrating"

    fmx start "$bench"
    expect_rc 0 "fmx start after migrating"
    expect_http_until "$bench" 200
    # The canonical upgrade, so the one place worth proving the site is not just answering but
    # still ITS OWN: a bench serving somebody else's site, or a shell that renders and can no
    # longer dispatch, returns 200 on `/` exactly the same.
    expect_site_dispatches "$bench"
    _m_expect_no_drift "$bench"
    _assert_host_healthy "$bench"
}

describe M20 "MS seeds the dev bench fixture cache M2 needs, since no MS case otherwise touches a dev bench"
# A dedicated case over folding this into M1/M3/M5/M7's own `_m_source prod`: those four share
# one snap-prod/benchsnap-prod pair, but a dev fixture needs its OWN old-fmx create and
# snapshot, and piling that onto an existing case would make all four pay for a dev install
# only M2 consumes. `_m_source` already does the whole build+cache dance for env_name=dev
# (see its own dev branch); this case only has to call it. Once snap-dev exists it is cache-
# restore-cheap like the other four already are; the first run pays the old fmx's own dev
# create, well under M2's old 570s standalone figure since there is no migrate or http check
# here -- just the fixture.
#
# Every check below is a fact about the ARTIFACTS this case produced, never a token assertion
# riding on `_m_source dev`'s own success: M20's one job is leaving behind a fixture M2 (via
# _mb_restore) and every other MB case can actually restore, so that is the only thing worth
# proving. `expect_file`/`expect_dir` count on both branches -- a case whose only checks were
# bare `[[ ]] || fail` conditionals reported success with zero assertions recorded despite
# genuinely seeding the cache, because the guard that catches that only fires on a FAIL path.
case_M20() {
    _m_allowed || return 0
    local bench cache snap ms_bench want got site bare_site
    _m_source dev || return 1
    bench="$M_SOURCE_BENCH"
    expect_dir "$HOME/frappe/sites/$bench"

    cache="$M_STATE/benchsnap-$(_mb_key dev)"
    snap="$M_STATE/snap-$(_mb_key dev)"

    # sites.tsv: one row per site the bench actually has -- _mb_restore's own per-site
    # db/user recreation reads nothing else, so a short or empty one silently restores less
    # than the bench really needs.
    expect_file "$cache/sites.tsv"
    want="$(_mb_bench_sites "$bench" | wc -l | tr -d ' ')"
    got="$(wc -l <"$cache/sites.tsv" 2>/dev/null | tr -d ' ')"
    [[ "$got" -gt 0 && "$got" == "$want" ]] ||
        fail "$cache/sites.tsv lists $got site(s), the bench has $want -- _mb_snapshot did not actually seed it"

    # Each site's own dump, non-empty: _mb_restore's import has no fallback for one missing
    # or truncated.
    while read -r site; do
        [[ -n "$site" ]] || continue
        bare_site="${site#"${LANE_PREFIX:-}"}"
        expect_file "$cache/db/$bare_site.sql"
    done < <(_mb_bench_sites "$bench")

    # The companion MS snapshot _mb_restore pulls the bench directory out of -- missing
    # either file is exit 3 ("no usable MS snapshot") for every MB case that restores this
    # fixture, not just a slow path.
    expect_file "$snap/home.tgz"
    expect_file "$snap/bench_name"
    ms_bench="$(cat "$snap/bench_name" 2>/dev/null)"

    # The one fact _mb_restore trusts without re-checking at restore time: that ms_bench's own
    # path is really inside home.tgz. Proving it here, once, at seed time is worth more than
    # proving it later -- a stale or wrong sidecar would otherwise surface only as every MB
    # case's own --strip-components extract failing, one restore at a time. Captured into a
    # variable rather than piped straight into `grep -q`: under this file's own `pipefail`, a
    # `grep -q` that matches and exits before `tar` finishes writing kills `tar` with SIGPIPE,
    # and pipefail reports THAT as the pipeline's status -- a false fail on a genuinely sound
    # archive (confirmed live: `set -o pipefail; seq 1 1000000 | grep -q 5` exits 141).
    local tar_list=""
    [[ -n "$ms_bench" ]] && tar_list="$(tar -tzf "$snap/home.tgz" 2>/dev/null)"
    [[ -n "$ms_bench" ]] && grep -qF "./sites/$ms_bench/workspace/" <<<"$tar_list" ||
        fail "$snap/home.tgz does not carry sites/$ms_bench/workspace -- _mb_restore would fail to extract it"
}

describe M2 "a dev bench upgrades and serves"
case_M2() {
    _mb_allowed || return 0
    local bench
    _mb_source dev || return 1
    bench="$M_SOURCE_BENCH"

    fmx migrate "$bench" --yes --on-failure rollback
    expect_rc 0 "fmx migrate $bench"
    # Bench-tier migrate drains, remigrates and restarts the bench itself (migrate.py's own
    # docstring: "the page comes down once the bench answers again"), so this is the state the
    # migration itself actually left -- before the `fmx start` below can paper over it.
    _assert_host_healthy "$bench"

    fmx start "$bench"
    expect_rc 0 "fmx start after migrating a dev bench"
    expect_http_until "$bench" 200
    _assert_host_healthy "$bench"
}

describe M3 "a migration that fails at the END of the chain rewinds the ledger, leaves the site serving, and succeeds on retry"
# This case is why the rollback was rebuilt. Measured on 2 December, it was red for the worst
# possible reason: the services tier upgraded the MariaDB datadir in place, which is one-way,
# so the rollback restored a 10.6 compose onto an 11.8 datadir, the stack could not boot, and
# "Rollback complete" printed over a host with no database. The datadir is now COPIED before
# the engine is touched and restored from that copy, which is what makes this green.
case_M3() {
    _m_allowed || return 0
    local bench injected old
    _m_source prod || return 1
    bench="$M_SOURCE_BENCH"
    _m_old_bin || return 1
    old="$M_OLD_BIN"

    _m_old_start_bench "$old" "$bench" || { setup_error "the old fmx could not start $bench"; return 1; }
    expect_http_until "$bench" 200

    _m_inject_failure || return 1
    injected="$M_INJECTED"
    fmx services migrate --yes --on-failure rollback
    [[ $FM_RC -ne 0 ]] || fail "services migrate succeeded with a failing migration injected"
    # The rewind is asserted through what the operator sees, not by parsing a key: the ledger's
    # spelling MOVES across this very version boundary (0.20 writes a top-level `version`, and the
    # new CLI rewrites that file into `[schema]` on any read), so a parsed key cannot say whether
    # a rollback rewound anything. A host whose services tier is still behind refuses here.
    fmx migrate all --yes
    expect_rc 1 "fmx migrate after a rolled-back services migration"
    expect_out "services migrate"
    # curl, not an fmx command: the bench is legitimately behind the new CLI here, and serving
    # over HTTP is exactly what a rolled-back host must still do. The deadline is generous
    # because this fixture runs Frappe's dev server rather than gunicorn, and on a loaded box
    # that takes minutes to listen: the claim is that a rollback leaves a SERVING host, not that
    # a dev server boots fast.
    expect_http_until "$bench" 200 / 240

    rm -f "$injected"
    _m_migrate_tiers
    fmx start "$bench"
    expect_rc 0 "fmx start after the retried migration"
    expect_http_until "$bench" 200 / 240
    _m_expect_no_drift "$bench"
    _assert_host_healthy "$bench"
}

describe M4 "a migrated bench declares every named volume a bench created today declares"
case_M4() {
    _mb_allowed || return 0
    local bench fresh migrated_shape fresh_shape
    _mb_source prod || return 1
    bench="$M_SOURCE_BENCH"
    fmx migrate "$bench" --yes --on-failure rollback
    expect_rc 0 "fmx migrate $bench"
    # Bench-tier migrate leaves the bench running (it drains and restarts itself), so the
    # migration's own claim to serve is checked here, not only through the later `fmx create`.
    _assert_host_healthy "$bench"

    fresh="${LANE_PREFIX:-}migfresh.localhost"
    cleanup_bench "$fresh"
    fmx create "$fresh"
    expect_rc 0 "fmx create on the migrated host"

    migrated_shape="$(_m_shape "$HOME/frappe/benches/$bench/docker-compose.yml" "$bench")"
    fresh_shape="$(_m_shape "$HOME/frappe/benches/$fresh/docker-compose.yml" "$fresh")"
    if [[ "$migrated_shape" != "$fresh_shape" ]]; then
        fail "the migrated bench's compose differs from one created today (< today, > migrated):
$(diff <(printf '%s\n' "$fresh_shape") <(printf '%s\n' "$migrated_shape") | sed 's/^/    /')"
    fi
}

describe M5 "the oldest supported install upgrades, serves, and leaves behind no key fmx warns about"
case_M5() {
    _m_allowed || return 0
    # Not 0.19.0's own release date: it depends on typer-examples, first published months
    # later, so resolving as of that day has no solution at all.
    local M_OLD_SPEC="frappe-manager==0.19.0" M_OLD_AS_OF="2026-10-27"
    local bench
    _m_source prod || return 1
    bench="$M_SOURCE_BENCH"
    _m_migrate_tiers

    fmx start "$bench"
    expect_rc 0 "fmx start after migrating the oldest supported install"
    expect_http_until "$bench" 200
    _m_expect_no_drift "$bench"
    _assert_host_healthy "$bench"

    # A key the migration leaves behind that the model does not know is not inert: once the
    # bench reads as current, every later command prints an unrecognised-key warning for it.
    fmx info "$bench"
    expect_rc 0 "fmx info after migrating"

    # Prove the warning fires at all before trusting its absence -- otherwise a renamed message
    # leaves this green for the wrong reason. Plant a top-level key (before any `[table]`
    # header, since a key placed after one belongs to THAT table, not the document root) no
    # model recognises, confirm `fmx info` names it, then restore the migrated file byte-for-byte
    # and recheck: that second check is the real leftover-key contract.
    local toml="$HOME/frappe/benches/$bench/bench_config.toml" backup
    backup="$(mktemp)"
    cp "$toml" "$backup"
    { printf 'e2e_m5_leftover_probe = "x"\n'; cat "$backup"; } >"$toml"
    fmx info "$bench"
    expect_rc 0 "fmx info with a planted unrecognised key"
    expect_out "check for a typo"
    cp "$backup" "$toml"
    rm -f "$backup"

    fmx info "$bench"
    expect_rc 0 "fmx info after migrating"
    expect_not_out "check for a typo"
}

describe M6 "migrating a second time changes nothing but the timestamp, and the bench still serves"
case_M6() {
    _mb_allowed || return 0
    local bench root before after planted
    _mb_source prod || return 1
    bench="$M_SOURCE_BENCH"
    fmx migrate "$bench" --yes --on-failure rollback
    expect_rc 0 "fmx migrate $bench"

    # What a re-run must not touch, including things fmx has never heard of. Exit 0 and a
    # serving site were the whole of this case, so it passed whatever the second run did to an
    # operator's settings -- the property an operator actually asks about went unguarded.
    root="$(_bench_root "$bench")"
    planted="$root/bench_config.toml"
    printf '\n[custom_team]\nowner = "e2e"\n' >>"$planted"
    before="$(mktemp -d)"
    after="$(mktemp -d)"
    _m6_snapshot "$root" "$before"

    fmx migrate "$bench" --yes --rerun
    expect_rc 0 "fmx migrate $bench --rerun on an up-to-date bench"
    _m6_snapshot "$root" "$after"

    CASE_ASSERTIONS=$((CASE_ASSERTIONS + 1))
    grep -q 'owner = "e2e"' "$planted" ||
        fail "the re-migration dropped a section fmx does not own from $planted"

    # `last_migration_date` is the one legitimate difference: it records WHEN this ran.
    CASE_ASSERTIONS=$((CASE_ASSERTIONS + 1))
    local changed
    changed="$(diff -ru "$before" "$after" | grep -E '^[+-][^+-]' | grep -v last_migration_date)"
    [[ -z "$changed" ]] ||
        fail "a re-migration rewrote config beyond its own timestamp:
$changed"
    rm -rf "$before" "$after"

    # Same claim as M2: bench-tier migrate drains and restarts the bench itself, so this is
    # the state the (re)migration actually left before `fmx start` can mask it.
    _assert_host_healthy "$bench"

    fmx start "$bench"
    expect_rc 0 "fmx start after the second migration"
    expect_http_until "$bench" 200
    _assert_host_healthy "$bench"
}

# Everything a migration may legitimately own, in one place: the bench's own config, the two
# compose files, frappe's common config and every supervisor conf.
_m6_snapshot() {
    local root="$1" dest="$2"
    cp "$root/bench_config.toml" "$dest/" 2>/dev/null
    cp "$root/docker-compose.yml" "$dest/" 2>/dev/null
    cp "$root/workers/docker-compose.workers.yml" "$dest/" 2>/dev/null
    cp "$root/workspace/frappe-bench/sites/common_site_config.json" "$dest/" 2>/dev/null
    cp "$root"/workspace/frappe-bench/config/*.conf "$dest/" 2>/dev/null
    return 0
}


describe M7 "a migration that fails BEFORE the engine upgrade rolls back clean, and the retry succeeds"
# M3's twin, and the reason both exist: this one fails while nothing has been mutated yet, so a
# red M7 means rollback itself is broken, while a red M3 alone means only the datadir upgrade is
# one-way.
case_M7() {
    _m_allowed || return 0
    local bench injected old
    _m_source prod || return 1
    bench="$M_SOURCE_BENCH"
    _m_old_bin || return 1
    old="$M_OLD_BIN"

    _m_old_start_bench "$old" "$bench" || { setup_error "the old fmx could not start $bench"; return 1; }
    expect_http_until "$bench" 200

    _m_inject_failure 0.20.1 || return 1
    injected="$M_INJECTED"
    fmx services migrate --yes --on-failure rollback
    [[ $FM_RC -ne 0 ]] || fail "services migrate succeeded with a failing migration injected"
    # Same reasoning as M3: the rewind is read from the refusal, not from a key whose spelling
    # changes across this boundary.
    fmx migrate all --yes
    expect_rc 1 "fmx migrate after a rolled-back services migration"
    expect_out "services migrate"
    expect_http_until "$bench" 200

    rm -f "$injected"
    _m_migrate_tiers
    fmx start "$bench"
    expect_rc 0 "fmx start after the retried migration"
    expect_http_until "$bench" 200
    _m_expect_no_drift "$bench"
    _assert_host_healthy "$bench"
}

describe M21 "a parked mariadb datadir refuses services start/restart --recreate/migrate, but a sibling service and a restored host still work"
# Parks the datadir the way a real rollback leaves it -- utils/datadir_park.py's own
# write_marker, plus the bind mount genuinely moved aside -- instead of timing a SIGINT into a
# live migration the way M12/M19 do: this case is about the three refusal FUNNELS
# (start_service/restart_service, and the path services-migrate shares with them), not about
# the rollback that normally writes the marker. `--rerun` is what makes `services migrate`
# reach that funnel at all: the ledger is already current after _m_migrate_tiers, so without it
# the command would short-circuit to "already at vX" before ever trying to start mariadb.
# `--no-drain --no-maintenance` keep migration_guard a true no-op (its own early
# `if not (drain or maintenance): yield`), so a stopped, parked mariadb is never asked to drain
# the fixture bench's RQ queue through it.
case_M21() {
    _m_allowed || return 0
    local bench services_dir datadir park_dir marker
    _m_source prod || return 1
    bench="$M_SOURCE_BENCH"
    _m_migrate_tiers
    fmx start "$bench"
    expect_rc 0 "fmx start before parking the datadir"
    expect_http_until "$bench" 200

    services_dir="$HOME/frappe/services"
    datadir="$services_dir/mariadb/data"
    park_dir="$HOME/frappe/backups/e2e-M21-park/mariadb-datadir-upgraded"
    marker="$services_dir/mariadb-datadir-parked.json"

    (cd "$services_dir" && docker compose stop mariadb) >>"$CURRENT_LOG" 2>&1
    mkdir -p "$(dirname "$park_dir")"
    _m_py - "$park_dir" <<'PYEOF' >>"$CURRENT_LOG" 2>&1 || { setup_error "could not write M21's own park marker"; return 1; }
import sys
from pathlib import Path
from frappe_manager import CLI_SERVICES_DIRECTORY
from frappe_manager.utils.datadir_park import write_marker

write_marker(CLI_SERVICES_DIRECTORY, engine="mariadb", parked_to=Path(sys.argv[1]))
PYEOF
    mv "$datadir" "$park_dir"

    fmx services start mariadb
    expect_rc 1 "services start mariadb over a parked datadir"
    expect_out 'parked mid-rollback'
    [[ ! -e "$datadir" ]] || fail "services start mariadb created a fresh datadir over the parked gap"

    fmx services restart mariadb --recreate
    expect_rc 1 "services restart mariadb --recreate over a parked datadir"
    expect_out 'parked mid-rollback'
    [[ ! -e "$datadir" ]] || fail "services restart --recreate created a fresh datadir over the parked gap"

    fmx services migrate --yes --rerun --no-drain --no-maintenance
    expect_rc 1 "services migrate over a parked datadir"
    expect_out 'parked mid-rollback'
    [[ ! -e "$datadir" ]] || fail "services migrate created a fresh datadir over the parked gap"

    [[ -f "$marker" ]] || fail "the park marker did not survive all three refusals"
    [[ -d "$park_dir" && -n "$(ls -A "$park_dir" 2>/dev/null)" ]] || fail "the parked datadir lost its contents"

    # Scoping proof, not just the refusals: starting a sibling service must stay possible, since
    # a host mid-rollback is exactly where an operator needs the rest of the stack back.
    (cd "$services_dir" && docker compose stop nginx-proxy) >>"$CURRENT_LOG" 2>&1
    fmx services start nginx-proxy
    expect_rc 0 "services start nginx-proxy, scoped past the parked mariadb engine"

    mv "$park_dir" "$datadir"
    rm -f "$marker"
    fmx services start mariadb
    expect_rc 0 "services start mariadb after restoring the parked datadir"
    expect_http_until "$bench" 200
    _assert_host_healthy "$bench"
}
describe M22 "an upgrade whose datadir has HISTORY: the pre-upgrade backup check survives a directory whose own size diverges from its copy"
# Every other migration case migrates a datadir built minutes earlier and never written to
# since, and on a pristine directory `du` on the source and on the copy agree by construction --
# so no fixture can show what a real one does. A directory's OWN inode size grows as entries are
# added and does not shrink when they go, while `cp -a` rebuilds it at the size its final
# contents need. On an operator's host that divergence refused a byte-perfect backup and rolled
# the whole migration back (B256). This case manufactures the history a year of use produces:
# three thousand files created and all but a handful removed, inside the engine's own data
# directory, before the services tier runs its upgrade.
case_M22() {
    _m_allowed || return 0
    local bench volume before after mount aged
    _m_source prod || return 1
    bench="$M_SOURCE_BENCH"

    # Whichever tier the fixture happens to be on. A 0.20 install keeps its datadir as a named
    # volume on some hosts and as a bind mount under services/mariadb/data on others -- and the
    # bind one takes _verify_datadir_copy, the verifier B256 actually refused on. Demanding the
    # volume made this case skip itself on every GitHub runner (measured, run 49589693513), so
    # the one shape whose bug this is went untested.
    volume="services_fm-global-db-data"
    if docker volume inspect "$volume" >/dev/null 2>&1; then
        mount="$volume:/d"
    elif [[ -d "$HOME/frappe/services/mariadb/data" ]]; then
        mount="$HOME/frappe/services/mariadb/data:/d"
    else
        skip_case "the fixture has neither $volume nor services/mariadb/data to age"
        return 0
    fi

    # The engine stays UP. Taking the stack down to age the datadir -- one service or the whole
    # project, both measured (49607408048, 49610900747) -- ended the same way: the migration
    # brought it back and could not bind port 80, "driver failed programming external
    # connectivity on endpoint fm_nginx-proxy", four failures none of which were this case's
    # subject. Every case that passes leaves the stack alone, and this one has no reason not to:
    # the files below are created and removed inside one schema directory, which grows that
    # directory's own inode without the engine reading or writing any of them.
    # In the engine's own directory, never a new one: a stray top-level directory reads as a
    # database to mariadb-dump, and this case must not change what the dump contains.
    #
    # Prints the schema directory's OWN size either side of the churn, because the rest of this
    # case is only worth running if that number moved. On ext4 a directory grows as entries are
    # added and never shrinks when they go, which is the whole divergence B256 refused on; on a
    # filesystem that reclaims the space there is no divergence to migrate across, and a case
    # that quietly tested a pristine datadir would pass exactly as this one does.
    aged="$(docker run --rm -v "$mount" alpine:3 sh -c '
        d=$(find /d -mindepth 1 -maxdepth 1 -type d ! -name mysql ! -name performance_schema ! -name sys | head -1)
        [ -n "$d" ] || exit 7
        before=$(stat -c %s "$d")
        i=0; while [ $i -lt 3000 ]; do : > "$d/e2e_m22_$i"; i=$((i+1)); done
        i=0; while [ $i -lt 3000 ]; do rm -f "$d/e2e_m22_$i"; i=$((i+1)); done
        echo "$before $(stat -c %s "$d")"
    ' 2>>"$CURRENT_LOG")"
    case $? in
        0) ;;
        7) skip_case "the fixture datadir holds no site schema directory to age"; return 0 ;;
        *) setup_error "could not age the datadir"; return 1 ;;
    esac
    before="${aged% *}"
    after="${aged#* }"
    log "  $(c_dim "the aged schema directory's own size: ${before}B -> ${after}B")"
    [[ -n "$before" && -n "$after" ]] || { setup_error "could not size the aged datadir"; return 1; }
    if [[ "$after" -le "$before" ]]; then
        skip_case "this filesystem reclaims directory space (${before}B -> ${after}B), so there is no divergence for the backup check to survive"
        return 0
    fi

    _m_migrate_tiers
    # The refusal this case exists to catch names the backup, not the engine, so a plain rc 0 on
    # a run that rolled back cleanly would read as a pass.
    expect_not_out "Refusing to upgrade on an unverified backup"

    fmx start "$bench"
    expect_rc 0 "fmx start after migrating an aged datadir"
    expect_http_until "$bench" 200
    expect_site_dispatches "$bench"
    _assert_host_healthy "$bench"
}

describe M23 "a tolerated services failure leaves on the WARNING channel, not a print wearing a warning emoji"
# The one thing every other case here is blind to. Asserting on sentences cannot see which
# channel carried them, and migration_orchestrator._ensure_global_services_running shipped this
# exact line as a `print` with a warning emoji: it read as a warning to a human and was not one
# to anything that treats warnings as warnings, and all 22 text assertions in this group passed
# it. On `--events json` the channel IS the event name, so one assertion settles it.
#
# A port clash is the honest trigger, and the only one that lands. Two config faults were
# measured and neither reaches this code: removing the compose file is no failure at all (fmx
# writes it back and the migration finishes ok, 49613330634), and emptying it is caught earlier
# still, by fmx's own setup check refusing "has no usable services" before the orchestrator runs
# (49621912101). The tolerated list is about DOCKER failing, which is why its first entry names
# "daemon down, image missing, port clash".
case_M23() {
    _m_allowed || return 0
    _m_source prod || return 1

    # The stack comes down so something else can hold port 80; the migration then cannot bring it
    # back, which is the DockerException the orchestrator tolerates. Unlike M22, a stack that
    # fails to start IS this case's subject.
    (cd "$HOME/frappe/services" && docker compose stop) >>"$CURRENT_LOG" 2>&1
    docker rm -f m23-port-squatter >/dev/null 2>&1
    docker run -d --name m23-port-squatter -p 80:80 alpine:3 sleep 900 >>"$CURRENT_LOG" 2>&1 ||
        { setup_error "could not take port 80 to provoke a services failure"; return 1; }

    # `services migrate`, not `migrate all`: with the services tier still at the old version,
    # `migrate all` refuses on that gate alone ("global services & configuration are behind")
    # and never reaches _ensure_global_services_running, so the case asserted on a path it had
    # not run -- measured on a runner (49609923139).
    #
    # The migration is expected to struggle here; its outcome is not this case's subject. Port
    # 80 is given back and the stack restarted BEFORE anything asserts, so a failed assertion
    # cannot strand the host for the cases that follow.
    fmx --events json services migrate --yes
    docker rm -f m23-port-squatter >>"$CURRENT_LOG" 2>&1
    (cd "$HOME/frappe/services" && docker compose up -d) >>"$CURRENT_LOG" 2>&1

    expect_event warning "fmx services start"
}
