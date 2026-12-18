#!/bin/bash

export FNM_DIR=/workspace/frappe-bench/.fnm
export FNM_NODE_DIST_MIRROR=https://nodejs.org/dist
export FNM_MULTISHELL_PATH=/workspace/frappe-bench/.fnm

if [ -d "/workspace/frappe-bench/.uv/python-default/bin" ]; then
	export PATH="/workspace/frappe-bench/.uv/python-default/bin:/workspace/frappe-bench/.fnm/aliases/default/bin:/usr/local/bin:/opt/user/.bin:${PATH}"
else
	export PATH="/workspace/frappe-bench/.fnm/aliases/default/bin:/usr/local/bin:/opt/user/.bin:${PATH}"
fi

source /scripts/helper-function.sh

cleanup() {
	echo "Received signal SIGTERM, stopping..."
	if [ -n "$running_script_pid" ]; then
		kill -s SIGTERM "$running_script_pid"
		# Exiting here instead would end PID 1, and docker tears the container down the moment it
		# does -- the stop grace period is never spent and supervisor's children (a worker mid-job)
		# are killed outright.
		wait "$running_script_pid"
	fi
	exit 0
}

trap cleanup SIGTERM

if [[ -n "${WORKER_NAME:-}" ]]; then
	SERVICE_NAME="${WORKER_NAME}"
fi

[[ "${USERID:-}" ]] || emer "[ERROR] Please provide USERID environment variable."
[[ "${USERGROUP:-}" ]] || emer "[ERROR] Please provide USERGROUP environment variable."
[[ "${SERVICE_NAME:-}" ]] || emer "[ERROR] Please provide SERVICE_NAME environment variable."

echo "Setting up user"

update_uid_gid "${USERID}" "${USERGROUP}" "frappe" "frappe"

SOCK_DIR='/fm-sockets'
SOCK_SERVICE_PATH="$SOCK_DIR/$SERVICE_NAME.sock"

echo "Setting supervisord sock directory to $SOCK_SERVICE_PATH"

mkdir -p $SOCK_DIR
chown "$USERID:$USERGROUP" $SOCK_DIR /opt/user /opt/user/conf.d

# A docker volume starts empty and ROOT-owned, and the flow daemon runs as the bench user: it
# cannot even write its own pid file there. The mount is over a subdirectory of the workspace,
# so nothing else gives it the host user's ownership the way the bind mount does.
FLOW_DIR='/workspace/frappe-bench/flow-server'
if [[ -d "$FLOW_DIR" ]]; then
	chown "$USERID:$USERGROUP" "$FLOW_DIR"
fi

rm -rf "$SOCK_SERVICE_PATH"

sed -i "s|/opt/user/supervisor\.sock|${SOCK_SERVICE_PATH}|g" /opt/user/supervisord.conf
echo "supervisord configured $?"

# group_add is dropped by both gosu and setpriv (neither preserves docker's compose-level
# supplementary groups -- measured, see bake changelog entry), so the baked gid-1000 group is
# named explicitly instead. setpriv sets it numerically, no /etc/passwd lookup needed, unlike
# `gosu <name>` which would resolve to the image's build-time uid, not the host's. Both
# entrypoints call gosu as `uid:gid`, not by name, so it grants no supplementary groups beyond
# the primary one either -- setpriv's explicit list below matches that, not a named gosu call.
if [ -f /etc/fm-group-shared ]; then
	# setpriv does none of gosu's passwd-entry setup, so $HOME is never touched -- it stays
	# entrypoint's own /root, and supervisord, bench build's caches, pip and the chromium
	# download all then hit EACCES trying to write there.
	export HOME=/workspace
	DROP_CMD=(setpriv --reuid="$USERID" --regid="$USERGROUP" --groups="$USERGROUP,1000" --)
else
	DROP_CMD=(gosu "$USERID:$USERGROUP")
fi

if [ "$#" -gt 0 ]; then
	script_path="/scripts/$1"
	shift
	"${DROP_CMD[@]}" "$script_path" "$@" &
	running_script_pid=$!
else
	"${DROP_CMD[@]}" /scripts/user-script.sh &
	running_script_pid=$!
fi

configure_workspace

wait $running_script_pid
