from typing import Annotated

import typer
from typer_examples import example

from frappe_manager.output_manager import get_global_output_handler, spinner
from frappe_manager.services_manager import ServicesEnum
from frappe_manager.services_manager.services import ServicesManager


@example(
    "Apply a change to the proxy",
    "nginx-proxy",
    detail="A restart is what puts a new proxy config into effect, for instance after fmx services trusted-proxies set.",
)
@example(
    "Restart the whole global stack",
    "all",
    detail="Benches are unreachable until the proxy is back up.",
)
@example(
    "Apply a port moved by fmx services ports",
    "nginx-proxy --recreate",
    detail="A plain restart bounces the process inside the same container, which keeps the OLD published port; recreating is what picks up a port, image or compose-file change already saved to disk.",
)
def restart_services(
    ctx: typer.Context,
    service_name: Annotated[ServicesEnum, typer.Argument()],
    recreate: Annotated[
        bool,
        typer.Option(
            "--recreate",
            help="Replace the container (compose up --force-recreate) instead of restarting the process inside it: the one way a change already written to disk -- a port moved by 'fmx services ports', a pulled image, an edited compose file -- actually takes effect.",
        ),
    ] = False,
):
    """
    Restart the global services shared by every bench

    Every bench is reached through nginx-proxy and keeps its data in mariadb, so restarting these is a brief outage for every bench on this host. In place by default: the container is restarted, never recreated, so a newly pulled image or an edited compose file is not picked up -- pass --recreate for that.
    """
    services_manager: ServicesManager = ctx.obj["services"]
    output = get_global_output_handler()

    def refuse_if_switched_off(name: str) -> bool:
        reason = services_manager.switched_off_reason(name)
        if reason is None:
            return False
        output.warning(reason)
        return True

    # A restart pulls any missing image and then waits for the database to answer again; both
    # ran with nothing on screen.
    with spinner(output, f"Restarting {service_name.value}"):
        if service_name.value == ServicesEnum.all:
            for service in ServicesEnum:
                if service == ServicesEnum.all:
                    continue

                if refuse_if_switched_off(service.value):
                    continue

                output.change_head(f"Restarting {service.value}")
                services_manager.restart_service(services=[service.value], force_recreate=recreate)
                output.effect(f"Restarted service {service.value}")
        elif not refuse_if_switched_off(service_name.value):
            services_manager.restart_service(services=[service_name.value], force_recreate=recreate)
            output.effect(f"Restarted service {service_name.value}")
