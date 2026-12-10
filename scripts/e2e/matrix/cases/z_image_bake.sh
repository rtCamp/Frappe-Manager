#!/usr/bin/env bash
# Group Z -- image runtime hardening (owned by ImgBakePush; ids Z20-Z23), plus Z24 (added
# separately: every OTHER bench-source bake in this suite -- E9, W2, Z20, Z21, Z22 -- sources
# from a dev bench; Z24 is the one case that bakes FROM a real prod bench and proves the
# image it produces is the real thing a second bench actually serves).
#
#   Z20  bake --push to a throwaway local registry, then a second bench pulls it back
#   Z21  a real --base-image bake, pinned by digest, with its result's own provenance proved
#        (E2's title claims "--base-image honoured" but its body never passes the flag --
#        this is that claim, for real)
#   Z22  --include src:dest lands a new file AND overrides an existing app file
#   Z23  a monorepo subdirectory app (repo:ref#path) cloned over a real git transport
#   Z24  --source workspace FROM a real prod bench: apps land at that bench's own commits,
#        no site data rides along, and a second prod image bench it feeds actually runs
#        gunicorn and serves its real (already-minified) assets
#
# Each spins up its own throwaway fixture (registry container, tiny git-over-http server,
# disposable bench) and tears it down at case end -- nothing here is shared with any other
# case file.

# _z_registry_port <container> -- the host port a `-p 127.0.0.1::5000 registry:2` container
# published for 5000/tcp, once it actually answers /v2/. Empty on failure.
_z_registry_port() {
    local name="$1" port tries=0
    port="$(docker port "$name" 5000/tcp 2>/dev/null | head -1 | grep -oE '[0-9]+$')"
    [[ -n "$port" ]] || return 1
    until curl -s -o /dev/null "http://127.0.0.1:$port/v2/" || [[ $tries -ge 50 ]]; do
        sleep 0.2
        tries=$((tries + 1))
    done
    printf '%s' "$port"
}

describe Z20 "bake --push publishes app+nginx to a registry; a second bench pulls the exact tag back after the local copies are gone"
case_Z20() {
    local bench=e2ez20 reg=e2ez20-registry
    # Self-clearing: a `trap RETURN` set here is NOT scoped to this function -- left
    # active, it fires again on the CALLER's own return (run_case's, once case_Z20 pops),
    # by then reaching for a $reg that no longer exists. Under run.sh's `set -u` that is a
    # silent `reg: unbound variable` abort between cases, with no assertion or fail() to
    # explain it (measured: run.sh died right after Z20 PASSed, Z21-23 never even started).
    trap 'docker rm -f "$reg" >/dev/null 2>&1 || true; trap - RETURN' RETURN

    fmx create "$bench" --environment dev --bench-only
    cleanup_bench "$bench"
    expect_rc 0 "create a bench to bake from" || return

    docker rm -f "$reg" >/dev/null 2>&1 || true
    docker run -d --name "$reg" -p 127.0.0.1::5000 registry:2 >/dev/null ||
        { fail "could not start the throwaway local registry"; return; }

    local port
    port="$(_z_registry_port "$reg")"
    [[ -n "$port" ]] || { fail "throwaway registry never published a reachable port"; return; }

    local apptag nginxtag
    apptag="localhost:$port/fm-e2e-matrix/z20-app:1"
    nginxtag="${apptag%:*}-nginx:${apptag##*:}"

    fmx bake "$bench" --app-image "$apptag" --source workspace --push --json
    expect_rc 0 "bake --push to the throwaway registry"
    expect_json
    expect_res pushed true

    # Proof on the REGISTRY's own side, independent of anything the local daemon remembers.
    curl -s "http://127.0.0.1:$port/v2/fm-e2e-matrix/z20-app/tags/list" 2>/dev/null | grep -q '"1"' ||
        fail "registry's own catalog does not list the pushed app image tag"
    curl -s "http://127.0.0.1:$port/v2/fm-e2e-matrix/z20-app-nginx/tags/list" 2>/dev/null | grep -q '"1"' ||
        fail "registry's own catalog does not list the pushed nginx companion tag"

    docker rmi -f "$apptag" "$nginxtag" >/dev/null 2>&1
    [[ -z "$(docker images -q "$apptag" 2>/dev/null)" ]] || fail "local copy of $apptag survived docker rmi -f"
    [[ -z "$(docker images -q "$nginxtag" 2>/dev/null)" ]] || fail "local copy of $nginxtag survived docker rmi -f"

    local newbench=e2ez20new
    fmx create "$newbench" --runtime image --app-image "$apptag" --environment dev
    expect_rc 0 "create an image bench from a tag that exists ONLY in the registry now"
    cleanup_bench "$newbench"
    if [[ $FM_RC -eq 0 ]]; then
        [[ -n "$(docker images -q "$apptag" 2>/dev/null)" ]] ||
            fail "the bench is running but $apptag never reappeared locally -- it did not actually pull"
        [[ -n "$(docker images -q "$nginxtag" 2>/dev/null)" ]] ||
            fail "the nginx companion never reappeared locally -- it did not actually pull"
        expect_http "${newbench}.localhost" 200
    fi

    docker rmi -f "$apptag" "$nginxtag" >/dev/null 2>&1 || true
}

describe Z21 "a real --base-image bake is pinned by digest, and the result's own labels + layers prove it built FROM that base"
case_Z21() {
    local bench=e2ez21 reg=e2ez21-registry
    trap 'docker rm -f "$reg" >/dev/null 2>&1 || true; trap - RETURN' RETURN

    fmx create "$bench" --environment dev --bench-only
    cleanup_bench "$bench"
    expect_rc 0 "create a bench to bake from" || return

    local default_base
    default_base="$("$(_ef_fm_py)" -c 'from frappe_manager.utils.helpers import fm_image; print(fm_image("frappe"))' 2>/dev/null)"
    [[ -n "$default_base" ]] || { fail "could not resolve fm's own default frappe base image"; return; }
    docker pull "$default_base" >/dev/null 2>&1
    docker image inspect "$default_base" >/dev/null 2>&1 ||
        { fail "could not pull fm's default base image $default_base to derive a custom one from"; return; }

    docker rm -f "$reg" >/dev/null 2>&1 || true
    docker run -d --name "$reg" -p 127.0.0.1::5000 registry:2 >/dev/null ||
        { fail "could not start the throwaway local registry"; return; }
    local port
    port="$(_z_registry_port "$reg")"
    [[ -n "$port" ]] || { fail "throwaway registry never published a reachable port"; return; }

    # A derivative of fm's REAL base, carrying one label nothing else would ever add --
    # the only way the final app image can carry it is if THIS exact image was the FROM.
    local tmp base_tag base_digest
    tmp="$(mktemp -d)"
    cat >"$tmp/Dockerfile" <<DOCKERFILE
FROM $default_base
LABEL z21.custom_base=present
DOCKERFILE
    base_tag="localhost:$port/fm-e2e-matrix/z21-base:1"
    docker build -t "$base_tag" "$tmp" >/dev/null 2>&1 ||
        { fail "could not build the custom --base-image fixture"; rm -rf "$tmp"; return; }
    rm -rf "$tmp"
    docker push "$base_tag" >/dev/null 2>&1 ||
        { fail "could not push the custom base image to the throwaway registry"; return; }
    base_digest="$(docker inspect -f '{{index .RepoDigests 0}}' "$base_tag" 2>/dev/null)"
    [[ -n "$base_digest" ]] || { fail "pushed base image carries no RepoDigest to pin --base-image to"; return; }

    local apptag nginxtag
    apptag="localhost/fm-e2e-matrix/z21-app:$(date +%s)"
    nginxtag="${apptag%:*}-nginx:${apptag##*:}"
    fmx bake "$bench" --app-image "$apptag" --source workspace --base-image "$base_digest"
    expect_rc 0 "bake --base-image, pinned by digest"
    if [[ $FM_RC -ne 0 ]]; then
        docker rmi -f "$apptag" "$nginxtag" "$base_tag" >/dev/null 2>&1
        return
    fi

    local label
    label="$(docker inspect -f '{{index .Config.Labels "z21.custom_base"}}' "$apptag" 2>/dev/null)"
    [[ "$label" == "present" ]] ||
        fail "the baked image's labels do not carry the pinned base's own label -- --base-image was not actually the build's FROM"

    local base_layers final_layers
    base_layers="$(docker inspect -f '{{json .RootFS.Layers}}' "$base_tag" 2>/dev/null)"
    final_layers="$(docker inspect -f '{{json .RootFS.Layers}}' "$apptag" 2>/dev/null)"
    printf '%s\n%s\n' "$base_layers" "$final_layers" | python3 -c '
import json, sys
base = json.loads(sys.stdin.readline())
final = json.loads(sys.stdin.readline())
sys.exit(0 if base and final[: len(base)] == base and len(final) > len(base) else 1)
' || fail "the baked image's own layers do not start with the pinned base's layers"

    docker rmi -f "$apptag" "$nginxtag" "$base_tag" >/dev/null 2>&1 || true
}

describe Z22 "--include src:dest lands a new file in the image, and a dest inside an app overrides that app's own file"
case_Z22() {
    local bench=e2ez22
    fmx create "$bench" --environment dev --bench-only
    cleanup_bench "$bench"
    expect_rc 0 "create a bench to bake from" || return

    local workspace hooks_path
    workspace="$(_b_workspace "$bench")"
    hooks_path="$workspace/apps/frappe/frappe/hooks.py"
    expect_file "$hooks_path" || return

    local tmp marker1 marker2
    tmp="$(mktemp -d)"
    trap 'rm -rf "$tmp"; trap - RETURN' RETURN
    marker1="$tmp/z22-marker.txt"
    printf 'z22 include marker\n' >"$marker1"
    marker2="$tmp/hooks_override.py"
    cp "$hooks_path" "$marker2"
    printf '\nz22_override_marker = "present"\n' >>"$marker2"

    local apptag nginxtag
    apptag="localhost/fm-e2e-matrix/z22-app:$(date +%s)"
    nginxtag="${apptag%:*}-nginx:${apptag##*:}"

    fmx bake "$bench" --app-image "$apptag" --source workspace \
        --include "$marker1:z22-marker.txt" \
        --include "$marker2:apps/frappe/frappe/hooks.py"
    expect_rc 0 "bake with two --include src:dest entries"
    if [[ $FM_RC -ne 0 ]]; then
        docker rmi -f "$apptag" "$nginxtag" >/dev/null 2>&1
        return
    fi

    local plain
    plain="$(docker run --rm --entrypoint cat "$apptag" /workspace/frappe-bench/z22-marker.txt 2>/dev/null)"
    [[ "$plain" == "z22 include marker" ]] ||
        fail "--include did not place the plain file at the bench root: got '$plain'"

    docker run --rm --entrypoint bash "$apptag" \
        -c 'grep -q "z22_override_marker = \"present\"" /workspace/frappe-bench/apps/frappe/frappe/hooks.py' ||
        fail "--include did not override apps/frappe/frappe/hooks.py -- the app source's own file is still what shipped"

    docker rmi -f "$apptag" "$nginxtag" >/dev/null 2>&1 || true
}

describe Z23 "bake clones an app from a monorepo subdirectory (repo:ref#path) over a real git transport and installs it into the image"
case_Z23() {
    local tmp workrepo bare logf pid="" port
    tmp="$(mktemp -d)"
    trap 'kill "$pid" >/dev/null 2>&1; rm -rf "$tmp"; trap - RETURN' RETURN

    workrepo="$tmp/work"
    mkdir -p "$workrepo/apps/eftestapp/eftestapp"
    cat >"$workrepo/apps/eftestapp/pyproject.toml" <<'PYPROJECT'
[project]
name = "eftestapp"
version = "0.0.1"
PYPROJECT
    cat >"$workrepo/apps/eftestapp/eftestapp/__init__.py" <<'PYINIT'
__version__ = "0.0.1"
PYINIT
    cat >"$workrepo/apps/eftestapp/eftestapp/hooks.py" <<'HOOKS'
app_name = "eftestapp"
app_title = "Eftestapp"
app_publisher = "fmx e2e"
app_description = "Z23 monorepo subdirectory fixture"
app_license = "MIT"
HOOKS
    : >"$workrepo/apps/eftestapp/eftestapp/modules.txt"
    # Unrelated root-level content: what makes this a MONOREPO rather than just a renamed
    # app repo -- the subdirectory clone must pull out apps/eftestapp and nothing else.
    echo "unrelated monorepo root file, must never reach the image" >"$workrepo/README.md"
    (cd "$workrepo" && git init -q -b main && git add -A &&
        git -c user.email=e2e@fm.test -c user.name=e2e commit -q -m init) ||
        { fail "could not build the monorepo fixture's work tree"; return; }

    bare="$tmp/eftestapp-monorepo.git"
    git clone -q --bare "$workrepo" "$bare" || { fail "could not create the bare monorepo"; return; }
    (cd "$bare" && git update-server-info) || { fail "git update-server-info failed on the bare monorepo"; return; }

    logf="$tmp/http.log"
    python3 -u -m http.server 0 --bind 127.0.0.1 --directory "$tmp" >"$logf" 2>&1 &
    pid=$!
    local waited=0
    while [[ ! -s "$logf" && $waited -lt 50 ]]; do
        sleep 0.1
        waited=$((waited + 1))
    done
    port="$(grep -oE 'port [0-9]+' "$logf" 2>/dev/null | head -1 | grep -oE '[0-9]+')"
    [[ -n "$port" ]] || { fail "the local git-over-http fixture server never announced a port"; return; }

    local apptag nginxtag cfg
    apptag="localhost/fm-e2e-matrix/z23-app:$(date +%s)"
    nginxtag="${apptag%:*}-nginx:${apptag##*:}"
    # shallow_clone must be false: dumb HTTP (the only transport a plain static file server
    # gives a bare repo, no smart-protocol CGI needed) does not support shallow capabilities.
    cfg="$(cat <<CFGEOF
[[apps]]
name = "frappe"
repo = "frappe/frappe"
ref = "version-16"

[[apps]]
name = "eftestapp"
repo = "http://127.0.0.1:$port/eftestapp-monorepo.git"
ref = "main"
subdir_path = "apps/eftestapp"
shallow_clone = false
CFGEOF
    )"

    fmx_t 1800 bake --app-image "$apptag" --config "$cfg" --source provision
    expect_rc 0 "standalone bake of a monorepo subdirectory app over a real git transport"
    if [[ $FM_RC -ne 0 ]]; then
        docker rmi -f "$apptag" "$nginxtag" >/dev/null 2>&1
        return
    fi

    # fm.apps is git-ref metadata (read_bench_app_refs skips any app with no .git, by design --
    # a monorepo subdirectory copy never has one); apps.txt is the real "is it installed" record.
    docker run --rm --entrypoint bash "$apptag" \
        -c 'grep -q "^eftestapp$" /workspace/frappe-bench/sites/apps.txt' ||
        fail "sites/apps.txt does not list the monorepo subdirectory app"

    docker run --rm --entrypoint bash "$apptag" \
        -c 'test -f /workspace/frappe-bench/apps/eftestapp/pyproject.toml' ||
        fail "the monorepo subdirectory's own file is not inside the image at apps/eftestapp"
    docker run --rm --entrypoint bash "$apptag" \
        -c 'test ! -f /workspace/frappe-bench/apps/eftestapp/README.md' ||
        fail "apps/eftestapp carries the monorepo ROOT's README.md -- the whole repo leaked in, not just the subdirectory"
    docker run --rm --entrypoint bash "$apptag" \
        -c 'test ! -e /workspace/frappe-bench/apps/eftestapp/.git' ||
        fail "apps/eftestapp carries its own .git -- the whole monorepo was cloned verbatim instead of extracting the subdirectory"
    docker run --rm --entrypoint bash "$apptag" \
        -c '/workspace/frappe-bench/env/bin/python -c "import eftestapp"' ||
        fail "eftestapp is not pip-installed in the baked image's own venv"

    docker rmi -f "$apptag" "$nginxtag" >/dev/null 2>&1 || true
}

describe Z24 "bake --source workspace FROM A REAL PROD BENCH carries that bench's own apps (at the same commits) and its already-built assets into an image a second prod bench actually runs: gunicorn, real asset bytes, no site data riding along"
case_Z24() {
    local bench="${LANE_PREFIX}e2ez24" imgbench="${LANE_PREFIX}e2ez24img"
    local tag nginx_tag
    local fb apps_txt apps_label app src_commit img_commit stray
    local frappe_container procs page asset_path asset_code asset_body asset_bytes asset_lines

    fmx create "$bench" --environment prod
    cleanup_bench "$bench"
    expect_rc 0 "create a prod bench to bake from" || return
    expect_http_until "${bench}.localhost" 200

    tag="localhost/fm-e2e-matrix/z24-prod:$(date +%s)"
    nginx_tag="${tag%:*}-nginx:${tag##*:}"
    fmx bake "$bench" --app-image "$tag" --source workspace
    expect_rc 0 "bake --source workspace from a prod bench"
    if [[ $FM_RC -ne 0 ]]; then
        docker rmi -f "$tag" "$nginx_tag" >/dev/null 2>&1
        return
    fi

    # Apps carry the SOURCE bench's own commits. The app directories themselves ship with
    # .git stripped (bake.py's _copy_workspace ignore list drops it, same as every other
    # source), so the commit the image actually carries is readable only off its own
    # fm.apps label -- read_bench_app_refs, run against the REAL source bench before the
    # copy, is what bake.py stamps there (bake.py: labels["fm.apps"]).
    fb="$(_b_workspace "$bench")"
    apps_txt="$fb/sites/apps.txt"
    expect_file "$apps_txt"
    apps_label="$(docker inspect -f '{{index .Config.Labels "fm.apps"}}' "$tag" 2>/dev/null)"
    [[ -n "$apps_label" ]] || fail "baked image carries no fm.apps label"
    while IFS= read -r app; do
        [[ -n "$app" ]] || continue
        src_commit="$(git -C "$fb/apps/$app" rev-parse --short HEAD 2>/dev/null)"
        [[ -n "$src_commit" ]] || { fail "could not read $app's own HEAD on the source bench"; continue; }
        img_commit="$(APPS_JSON="$apps_label" APP="$app" python3 -c '
import json, os
for a in json.loads(os.environ["APPS_JSON"]):
    if a.get("name") == os.environ["APP"]:
        print(a.get("commit") or "")
        break
' 2>/dev/null)"
        [[ -n "$img_commit" && "$img_commit" == "$src_commit" ]] ||
            fail "app $app: source bench HEAD $src_commit, image's fm.apps label says ${img_commit:-<missing>}"
    done <"$apps_txt"

    # No site data rode along: sites/ carries only the built assets (symlink), never a
    # site's own directory -- the whole-tree version of what E9 proves per-file.
    stray="$(docker run --rm --entrypoint bash "$tag" -c \
        'cd /workspace/frappe-bench/sites && for e in */; do e="${e%/}"; [[ "$e" == assets ]] && continue; printf "%s\n" "$e"; done' 2>/dev/null)"
    [[ -z "$stray" ]] || fail "baked image's sites/ carries more than the assets symlink: $stray"

    # The actual point of a prod-source bake: a second bench runs it for real.
    fmx create "$imgbench" --runtime image --app-image "$tag" --environment prod
    expect_rc 0 "create an image prod bench from the prod-sourced bake"
    cleanup_bench "$imgbench"
    if [[ $FM_RC -eq 0 ]]; then
        expect_http_until "${imgbench}.localhost" 200

        frappe_container="fm__${imgbench}__frappe"
        procs="$(docker top "$frappe_container" -o pid,args 2>/dev/null)"
        grep -q 'gunicorn' <<<"$procs" ||
            fail "docker top $frappe_container lists no gunicorn process (saw: $procs)"

        page="$(curl -s --max-time 20 -H "Host: ${imgbench}.localhost" "http://127.0.0.1/")"
        asset_path="$(grep -oE '(src|href)="(/assets/[^"]+\.(js|css))"' <<<"$page" | head -1 |
            grep -oE '/assets/[^"]+\.(js|css)')"
        if [[ -z "$asset_path" ]]; then
            fail "could not find a real /assets/... link on the page the image bench serves"
        else
            asset_code="$(_http_code "${imgbench}.localhost" "$asset_path")"
            [[ "$asset_code" == 200 ]] || fail "asset $asset_path answered $asset_code through the proxy, wanted 200"
            asset_body="$(curl -s --max-time 20 -H "Host: ${imgbench}.localhost" "http://127.0.0.1${asset_path}")"
            asset_bytes="${#asset_body}"
            [[ "$asset_bytes" -gt 0 ]] || fail "asset $asset_path served an empty body through the proxy"
            # BakeSourceDiffs: source=workspace ships sites/assets verbatim, never rebuilding --
            # a bench caught mid `bench watch` would carry an unminified bundle here. This
            # source bench never ran watch, so its real `bench build` output must read as
            # minified (the whole bundle folded onto very few lines despite its real size),
            # proving the prod bench's OWN build is what made it into the image, untouched.
            if [[ "$asset_path" == *.js && "$asset_bytes" -gt 5000 ]]; then
                asset_lines="$(wc -l <<<"$asset_body")"
                (( asset_lines < 20 )) ||
                    fail "asset $asset_path is $asset_bytes bytes across $asset_lines lines -- reads as an unminified bundle, not the prod bench's real build"
            fi
        fi
    fi

    docker rmi -f "$tag" "$nginx_tag" >/dev/null 2>&1 || true
}
