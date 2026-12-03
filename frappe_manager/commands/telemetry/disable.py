from typing import Annotated

import typer
from typer_examples import example

from frappe_manager import TelemetryProviderEnum
from frappe_manager.commands import check_bench_migration_required
from frappe_manager.commands.arguments import BenchNameArgument, JsonFieldsOption, JsonResultOption, _apply_fields
from frappe_manager.output_manager import get_global_output_handler, spinner
from frappe_manager.site_manager.exceptions import BenchNotRunning
from frappe_manager.site_manager.site import Bench
from frappe_manager.utils.process_lock import bench_lock

from ._helpers import apply_newrelic, describe_newrelic, telemetry_result


@example(
    "Stop reporting to NewRelic",
    "{benchname} newrelic",
    detail="The stored license key and your config/newrelic.ini are kept, so enabling again is one command.",
    benchname="mybench",
)
@example(
    "Check whether it actually stopped reporting, as data",
    "{benchname} newrelic --json",
    detail="enabled comes back false; the recorded license_key and app_name are untouched, so re-enabling needs no arguments.",
    benchname="mybench",
)
@example(
    "Does not touch any other bench",
    "{benchname} newrelic",
    detail="Disabling is per bench, not host-wide: a second bench with NewRelic enabled keeps reporting until you run this against it by name too.",
    benchname="otherbench",
)
@bench_lock(param="benchname", operation="telemetry disable")
def disable(
    ctx: typer.Context,
    benchname: BenchNameArgument = None,
    provider: Annotated[
        TelemetryProviderEnum,
        typer.Argument(
            metavar="PROVIDER",
            help="APM backend to disable.",
            show_default=False,
        ),
    ] = TelemetryProviderEnum.newrelic,
    json_result: JsonResultOption = False,
    fields: JsonFieldsOption = None,
):
    """
    Turn off APM reporting for a bench.

    The web process is recreated without the agent, and the provider's license key is removed from the compose file. Nothing on disk is deleted: the recorded key stays in bench_config.toml and the agent's config file keeps your tuning, so re-enabling needs no arguments. Sweep an orphaned agent config with fmx prune.
    """

    services_manager = ctx.obj["services"]
    output = get_global_output_handler()
    if json_result:
        output.set_json_results()
        _apply_fields(fields)
    check_bench_migration_required(benchname)

    bench = Bench.get_object(benchname, services_manager, output_handler=output)

    if not bench.running:
        raise BenchNotRunning(bench_name=bench.name)

    enabled, _ = describe_newrelic(bench)
    if not enabled:
        # Not raised: an already-disabled bench is this command's goal state, the same way
        # `fm tools disable` treats it. Answers too: empty stdout on a --json run cannot be
        # told apart from a command that printed nothing.
        if output.wants_structured_data:
            output.print_data(telemetry_result(bench))
        return

    with spinner(output, f"Disabling {provider.value}"):
        apply_newrelic(bench, output, enabled=False)

    output.effect(f"Disabled {provider.value} on {bench.name}")

    if output.wants_structured_data:
        output.print_data(telemetry_result(bench))
