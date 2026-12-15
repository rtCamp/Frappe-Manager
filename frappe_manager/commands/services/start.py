from typing import Annotated

import typer
from typer_examples import example

from frappe_manager.output_manager import get_global_output_handler, spinner
from frappe_manager.services_manager import ServicesEnum
from frappe_manager.services_manager.services import ServicesManager


@example(
    "Bring the global stack up",
    "all",
    detail="Services already running are left alone, so this is safe to re-run.",
)
@example(
    "Start the database only",
    "mariadb",
)
def start_services(
    ctx: typer.Context,
    service_name: Annotated[ServicesEnum, typer.Argument()],
):
    """Start the global services shared by every bench"""
    services_manager: ServicesManager = ctx.obj["services"]
    output = get_global_output_handler()

    def refuse_if_switched_off(name: str) -> bool:
        reason = services_manager.switched_off_reason(name)
        if reason is None:
            return False
        output.warning(reason)
        return True

    # Starting a database service waits for it to answer -- the warm-up budget, longer while
    # InnoDB recovers -- and that whole wait used to run with nothing on screen.
    with spinner(output, f"Starting {service_name.value}"):
        if service_name.value == ServicesEnum.all:
            for service in ServicesEnum:
                if service == ServicesEnum.all:
                    continue

                if refuse_if_switched_off(service.value):
                    continue

                if services_manager.is_service_running(service.value):
                    continue

                output.change_head(f"Starting {service.value}")
                services_manager.start_service(services=[service.value])
                output.effect(f"Started service {service.value}")
        elif services_manager.switched_off_reason(service_name.value) is not None:
            services_manager.start_disabled_database_service(service_name.value)
        elif not services_manager.is_service_running(service_name.value):
            services_manager.start_service(services=[service_name.value])
            output.effect(f"Started service {service_name.value}")
        else:
            output.print(f"Skipped {service_name.value}: already running")
