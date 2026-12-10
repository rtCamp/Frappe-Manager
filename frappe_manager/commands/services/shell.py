from typing import Annotated

import typer
from typer_examples import example

from frappe_manager.output_manager import get_global_output_handler
from frappe_manager.services_manager import ServicesEnum
from frappe_manager.services_manager.services import ServicesManager


@example(
    "Open a shell in the global database",
    "mariadb",
    detail="Drops you into fmx's own shared mariadb container, not a bench's database -- for that use 'fmx shell BENCH -c \"bench mariadb\"'. /var/lib/mysql, /etc/mysql and the logs are bind-mounted from the host, so edits there and the data itself survive a plain 'fmx services restart mariadb' (same container, restarted in place). Anything else you change in here -- a package installed for debugging, a file outside those paths -- lives only in the container's own layer and is gone the next time this container is recreated rather than restarted (e.g. by 'fmx services ports' or a trusted-proxies change), since a recreate rebuilds it from the compose file and image.",
)
@example(
    "Open a shell in the proxy",
    "nginx-proxy",
    detail="This is the one shared proxy fronting every bench on the host, not a per-bench nginx. certs, dhparam and conf.d are bind-mounted and survive both a restart and a recreate; anything else typed here (an installed tool, a hand-edited file elsewhere in the container) is lost the next time nginx-proxy is recreated -- which 'fmx services ports' and a trusted-proxies change both do -- since only a restart keeps the same container.",
)
def shell_services(
    ctx: typer.Context,
    service_name: Annotated[ServicesEnum, typer.Argument(help="One service; all is not accepted here.")],
    user: Annotated[
        str | None, typer.Option(help="Run the shell as this user instead of the container's default.")
    ] = None,
):
    """Open a bash shell in one of the global service containers."""
    # `all` is a valid ServicesEnum value but there is no shell for it: passing it through ran
    # `docker compose exec all /bin/bash`, whose "no such service: all" was swallowed and
    # reported as "Shell exited with error code: 1", as if the shell had run.
    if service_name == ServicesEnum.all:
        get_global_output_handler().display_error(
            f"shell requires a single service; {ServicesEnum.all.value!r} is not supported"
        )
        raise typer.Exit(2)

    services_manager: ServicesManager = ctx.obj["services"]
    services_manager.shell(service_name.value, user)
