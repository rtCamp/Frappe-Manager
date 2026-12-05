#!/bin/bash

# Path to actual bench binary (not the wrapper)
# /usr/local/bin/bench is a symlink created by 'uv tool install frappe-bench'
# pointing to /opt/uv-tools/frappe-bench/bin/bench (the real Python script)
REAL_BENCH="/usr/local/bin/bench"

show_fm_helper_commands() {
	echo -e "\nFrappe Manager Helper Commands (integrated with bench):"
	echo "  restart  Restart services with optional RQ worker coordination and migration"
	echo "  status   Show detailed status of services"
	echo "  stop     Stop services or specific processes"
	echo -e "\nThese commands can be executed in two ways:"
	echo "  1. Using bench: bench status/stop/restart"
	echo "  2. Using fmx:   fmx status/stop/restart"
	echo -e "\nFor more details on any command:"
	echo "  bench <command> --help"
	echo "  fmx <command> --help"
}

if [[ "$1" == "restart" ]]; then
	shift
	exec fmx restart "$@"

elif [[ "$1" == "status" ]]; then
	shift
	exec fmx status "$@"

elif [[ "$1" == "stop" ]]; then
	shift
	exec fmx stop "$@"

elif [[ "$1" == "worker" ]]; then
	# Exec so supervisor's tracked PID is the real RQ worker process, not this
	# wrapper. That lets fmx's kill ladder (fmx/supervisor/stop_helpers.py) send
	# RQ's own warm/cold shutdown signals (SIGINT) straight to the worker: RQ
	# itself kills its forked work-horse (which runs in its own process group)
	# on the second signal, so nothing here needs to track or pkill a child tree.
	exec "$REAL_BENCH" "$@"

elif [[ -z "$1" ]]; then
	"$REAL_BENCH"
	show_fm_helper_commands
	exit $?

else
	exec "$REAL_BENCH" "$@"
fi
