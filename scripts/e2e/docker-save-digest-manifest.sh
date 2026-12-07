#!/usr/bin/env bash
# docker-save-digest-manifest.sh <out-manifest-path>
#
# Every `repo:tag@sha256:...` pin in frappe_manager/templates/compose.images.yml can pull with
# NO paired RepoTag at all -- `docker images` then lists it as `repo:<none>`, and `docker save
# repo:<none>` fails outright with "invalid reference format" (7cde04e1, measured: it failed
# the whole prewarm step for exactly this reason). `docker load` can never restore a digest
# either way (RepoDigests is dropped on load), so each such image actually present here is
# saved by ID instead, and the TAG half of its pin is written to <out-manifest-path> as
# "<id> <repo>:<tag>", one line per image. stdout gets just the id, so the caller can fold it
# straight into the same `docker save` invocation as its normally-tagged images.
# docker-load-verify.sh reads this manifest back after `docker load` and re-tags by id: that
# paired tag is the exact evidence `stock_image_present` (frappe_manager/utils/site.py)
# accepts for a reference whose digest a load can never give back.
set -euo pipefail

out_manifest="$1"
: >"$out_manifest"

while IFS= read -r repo_tag_digest; do
  [ -n "$repo_tag_digest" ] || continue
  repo_tag="${repo_tag_digest%@*}"
  image_id="$(docker image inspect "$repo_tag_digest" --format '{{.Id}}' 2>/dev/null || true)"
  if [ -n "$image_id" ]; then
    echo "$image_id $repo_tag" >>"$out_manifest"
    echo "$image_id"
  fi
done < <(grep -oE '^[[:space:]]*image:[[:space:]]*[^[:space:]]+@sha256:[0-9a-f]+' frappe_manager/templates/compose.images.yml | sed -E 's/^[[:space:]]*image:[[:space:]]*//')
