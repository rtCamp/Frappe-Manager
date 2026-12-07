#!/usr/bin/env bash
# docker-load-verify.sh <tar-path> [--degrade]
#
# `docker save <ID>` drops RepoTags, so `docker load` reports "Loaded image ID:" instead
# of "Loaded image: ref:tag" and the image becomes unnameable -- a later reference to it
# silently re-pulls from the registry instead of using this cache. Callers only run this
# behind an `actions/cache` hit, so a missing tar is the gate lying, not a cold cache.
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

[ -n "${GITHUB_OUTPUT:-}" ] && echo "usable=true" >>"$GITHUB_OUTPUT"
