"""Shared guard for every command that writes new proxy config and then recreates
`nginx-proxy` to apply it: `fmx services ports` and `fmx services trusted-proxies set|clear`.

A published port or an env var is fixed at container CREATION, so applying either means a
`compose up --force-recreate`, which can fail (a busy host port, a daemon hiccup) AFTER the new
config is already written to disk. Nothing docker-side undoes that: the config keeps naming a
state the container isn't in, and a reconcile loop (`services start`, the next `create`) just
replays the same failing recreate forever instead of converging. Every caller here writes
optimistically, then calls `recreate_proxy_or_restore`, whose `restore` callback puts every file
IT wrote back to what it held before -- this function only drives the container side of undoing
that.
"""

from collections.abc import Callable

import typer

from frappe_manager.services_manager.services import _cause_line, _port_hint


def recreate_proxy_or_restore(
    services,
    output,
    *,
    new_target: str,
    old_target: str,
    restore: Callable[[], None],
) -> None:
    """Force-recreate `nginx-proxy`. On failure, call `restore()` and recreate again on the state
    it put back, then exit non-zero either way -- naming the conflict, and whether the old config
    is confirmed serving again or the restore itself failed.

    Never returns on failure: `typer.Exit(1)` either names what to retry (nothing further to do,
    the old config is back and serving) or names the one command left (`fmx services restart
    nginx-proxy --recreate`) when the restore's own recreate also failed.
    """
    try:
        services.docker_client.compose.up(
            services=["nginx-proxy"], detach=True, force_recreate=True, pull="never", stream=False
        )
    except Exception as apply_error:
        restore()
        try:
            services.docker_client.compose.up(
                services=["nginx-proxy"], detach=True, force_recreate=True, pull="never", stream=False
            )
        except Exception as restore_error:
            output.display_error(
                f"Could not apply {new_target}: {_cause_line(apply_error)}{_port_hint(apply_error)}\n"
                f"Restoring {old_target} also failed: {_cause_line(restore_error)}. Run "
                "'fmx services restart nginx-proxy --recreate' to bring the proxy back up."
            )
            raise typer.Exit(code=1) from restore_error
        output.display_error(
            f"Could not apply {new_target}: {_cause_line(apply_error)}{_port_hint(apply_error)}\n"
            f"Kept {old_target}: the proxy was recreated on the old setting."
        )
        raise typer.Exit(code=1) from apply_error
