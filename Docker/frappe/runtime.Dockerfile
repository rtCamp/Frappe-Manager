ARG BASE_IMAGE=ghcr.io/rtcamp/frappe-manager-frappe:latest
FROM ${BASE_IMAGE}
COPY --chown=frappe:frappe ./frappe-bench /workspace/frappe-bench
# NOTE: no `USER frappe` — the supervisor entrypoint must start as root to
# update_uid_gid/chown and gosu-drop to the host UID (same model as dev). The
# COPY above keeps the tree frappe-owned; the entrypoint aligns UID at runtime.
WORKDIR /workspace/frappe-bench
# `BakeManager._apply_group_share` chmods every file and subdirectory of the staged tree g=u
# BEFORE this COPY, but COPY creates /workspace/frappe-bench itself fresh (0755, measured --
# it does not carry the staging root's own mode the way it does for everything under it), and
# the base image's /workspace is 700 (frappe's home, built by useradd). Both need their own
# g=u here, or a container joining gid 1000 can touch files that already exist but cannot
# traverse into frappe-bench as a non-owner, or create a new top-level entry under /workspace
# (`.yarn/`, `.cache/`, `chromium/` -- all measured) the way `bench build`/PDF rendering do.
RUN chmod g=u /workspace /workspace/frappe-bench
# This marker's presence tells helper-function.sh's `update_uid_gid` to skip the per-file
# chown walk (measured 123s/4GB per container at a real uid mismatch, 15.3min under load) and
# join gid 1000 instead. An image built before this marker existed has none, so it keeps
# walking -- unaffected, just slow as before.
RUN touch /etc/fm-group-shared
ENTRYPOINT ["/bin/bash","/entrypoint.sh"]
