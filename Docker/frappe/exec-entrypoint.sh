#!/bin/bash
# Lightweight entrypoint for quick command execution
# ONLY handles UID/GID mismatch - skips supervisor setup and workspace configuration
#
# PERFORMANCE: Eliminates 16+ second usermod/groupmod delay on every 'docker compose run'
# - entrypoint.sh: Full setup with usermod + chown (slow, but needed for long-running services)
# - exec-entrypoint.sh: Direct numeric UID execution (ultra-fast, perfect for one-off commands)
#
# FILE PERMISSIONS: Cache directories are pre-created with 777 at build time (Dockerfile)
# - /workspace/.cache/ writable by any UID (npm, yarn/pnpm via Corepack, pip, uv)
# - USER=frappe env var fixes Python's getpass.getuser() without /etc/passwd entry
# - No runtime chown needed = instant execution

set -e

# Set up environment paths (same as entrypoint.sh)
export FNM_DIR=/workspace/frappe-bench/.fnm
export FNM_NODE_DIST_MIRROR=https://nodejs.org/dist
export FNM_MULTISHELL_PATH=/workspace/frappe-bench/.fnm

if [ -d "/workspace/frappe-bench/.uv/python-default/bin" ]; then
	export PATH="/workspace/frappe-bench/.uv/python-default/bin:/workspace/frappe-bench/.fnm/aliases/default/bin:/usr/local/bin:/opt/user/.bin:${PATH}"
else
	export PATH="/workspace/frappe-bench/.fnm/aliases/default/bin:/usr/local/bin:/opt/user/.bin:${PATH}"
fi

# Validate required environment variables
[[ "${USERID:-}" ]] || {
	echo "[ERROR] Please provide USERID environment variable."
	exit 1
}
[[ "${USERGROUP:-}" ]] || {
	echo "[ERROR] Please provide USERGROUP environment variable."
	exit 1
}

# ssh refuses to start for a uid with no account ("No user exists for uid 501") and resolves ~
# from this entry rather than $HOME, so host keys must land in the workspace.
if ! getent passwd "${USERID}" >/dev/null 2>&1; then
	echo "frappe:x:${USERID}:${USERGROUP}::/workspace:/bin/bash" >>/etc/passwd
fi

# Execute command using numeric UID:GID (NO usermod needed!): no /etc/passwd rewrite happens on
# this fast path, so the baked `frappe:x:1000:1000` passwd line still resolves `frappe` by NAME
# to 1000 -- `gosu frappe` here would silently run as the image's build uid, not the host's.
# Group-shared images (`/etc/fm-group-shared`) use setpriv instead of gosu: it sets groups
# numerically (`--reuid`/`--regid`), picking up the baked gid-1000 group without any passwd
# lookup, which gosu's own setgroups() call would otherwise wipe. Both entrypoints call gosu
# as `uid:gid`, not by name, so it grants no supplementary groups beyond the primary one
# either -- setpriv's explicit list below matches that exactly.
if [ -f /etc/fm-group-shared ]; then
	DROP_CMD=(setpriv --reuid="${USERID}" --regid="${USERGROUP}" --groups="${USERGROUP},1000" --)
else
	DROP_CMD=(gosu "${USERID}:${USERGROUP}")
fi

exec "${DROP_CMD[@]}" env \
	HOME=/workspace \
	USER=frappe \
	GROUP=frappe \
	PATH="${PATH}" \
	FNM_DIR="${FNM_DIR}" \
	FNM_NODE_DIST_MIRROR="${FNM_NODE_DIST_MIRROR}" \
	FNM_MULTISHELL_PATH="${FNM_MULTISHELL_PATH}" \
	FNM_COREPACK_ENABLED=true \
	UV_PYTHON_INSTALL_DIR=/workspace/frappe-bench/.uv/python \
	UV_CACHE_DIR=/workspace/frappe-bench/.uv/cache \
	BENCH_USE_UV=true \
	PYTHONUNBUFFERED=1 \
	LC_ALL=en_US.UTF-8 \
	LANG=en_US.UTF-8 \
	LANGUAGE=en_US.UTF-8 \
	"$@"
