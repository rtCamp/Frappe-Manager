#!/usr/bin/env bash
# docker-load-verify.sh <tar-path> [--degrade]
#
# `docker save <ID>` drops RepoTags, so `docker load` reports "Loaded image ID:" instead
# of "Loaded image: ref:tag" and the image becomes unnameable -- a later reference to it
# silently re-pulls from the registry instead of using this cache. Callers only run this
# behind an `actions/cache` hit, so a missing tar is the gate lying, not a cold cache.
#
# "<tar>-manifest.txt" (docker-save-digest-manifest.sh's own output, written by the matching
# save step) lists digest-pinned stock images saved by ID: "<id> <repo>:<tag>" per line. A
# digest can never come back from a load (RepoDigests is dropped), so after loading this
# script re-tags each id instead -- the paired tag is the exact evidence `stock_image_present`
# (frappe_manager/utils/site.py) accepts in place of the digest it can't resolve.
#
# Default (no flag): a bad tar is FATAL. For jobs that PRODUCE a cache (prewarm,
# migrations_fixture_prewarm's own restore-before-save) -- those must never bless a
# poisoned entry by finishing green, or the entry stays poisoned under its own key forever.
#
# --degrade: a bad tar is logged loudly and treated as a cache MISS instead (exit 0,
# `usable=false` written to $GITHUB_OUTPUT). For jobs that only CONSUME a cache someone
# else produced (the A-Y matrix slices, migrations_ms/mb/disk) -- someone else's bad entry
# should cost them a rebuild, never wedge their job. The caller's own build/pull step reads
# `usable` alongside `cache-hit` so it actually runs the rebuild instead of silently
# carrying on short of images.

set -euo pipefail

tar_path="$1"
mode="${2:-}"
manifest_path="${tar_path%.tar}-manifest.txt"

# Routes a bad-tar message to either a hard failure or a logged, exit-0 miss, per $mode.
bad() {
  if [ "$mode" = "--degrade" ]; then
    echo "::warning::$1 -- treating as a cache miss" >&2
    [ -n "${GITHUB_OUTPUT:-}" ] && echo "usable=false" >>"$GITHUB_OUTPUT"
    exit 0
  fi
  echo "::error::$1" >&2
  exit 1
}

if [ ! -f "$tar_path" ]; then
  bad "$tar_path is missing despite a cache hit"
fi

load_output="$(docker load <"$tar_path")"
echo "$load_output"

if ! grep -q '^Loaded image:' <<<"$load_output"; then
  bad "$tar_path loaded no named image -- it was saved by ID and lost its tags"
fi

if [ -s "$manifest_path" ]; then
  retagged=0
  while IFS=' ' read -r id ref; do
    [ -n "$id" ] || continue
    if docker tag "$id" "$ref" 2>/dev/null; then
      retagged=$((retagged + 1))
    else
      echo "::warning::$manifest_path names $ref ($id) but that id did not load -- stock_image_present will see it as missing and fmx will re-pull it" >&2
    fi
  done <"$manifest_path"
  if [ "$retagged" -eq 0 ]; then
    bad "$manifest_path named $(wc -l <"$manifest_path" | tr -d ' ') digest-pinned image(s) but none could be re-tagged after load"
  fi
fi

[ -n "${GITHUB_OUTPUT:-}" ] && echo "usable=true" >>"$GITHUB_OUTPUT"
