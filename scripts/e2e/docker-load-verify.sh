#!/usr/bin/env bash
# docker-load-verify.sh <tar-path>
#
# `docker save <ID>` drops RepoTags, so `docker load` reports "Loaded image ID:" instead
# of "Loaded image: ref:tag" and the image becomes unnameable -- a later reference to it
# silently re-pulls from the registry instead of using this cache. Callers only run this
# behind an `actions/cache` hit, so a missing tar is the gate lying, not a cold cache.

set -euo pipefail

tar_path="$1"

if [ ! -f "$tar_path" ]; then
  echo "::error::$tar_path is missing despite a cache hit" >&2
  exit 1
fi

load_output="$(docker load <"$tar_path")"
echo "$load_output"

if ! grep -q '^Loaded image:' <<<"$load_output"; then
  echo "::error::$tar_path loaded no named image -- it was saved by ID and lost its tags" >&2
  exit 1
fi
