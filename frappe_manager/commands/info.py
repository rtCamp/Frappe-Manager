from typing import Annotated

import typer
from typer_examples import example

from frappe_manager.commands import check_bench_migration_required
from frappe_manager.commands.arguments import BenchNameArgument, JsonFieldsOption, JsonResultOption, _apply_fields
from frappe_manager.output_manager import get_global_output_handler, spinner
from frappe_manager.site_manager.site import Bench


@example(
    "Show everything about a bench",
    "{benchname}",
    benchname="mybench",
)
@example(
    "Read one fact out of it",
    "{benchname} --json",
    benchname="mybench",
    detail="fmx info mybench --json | jq -r '.result.url'",
)
def info(
    ctx: typer.Context,
    benchname: BenchNameArgument = None,
    json_result: JsonResultOption = False,
    fields: JsonFieldsOption = None,
    check_registry: Annotated[
        bool,
        typer.Option(
            "--check-registry",
            help="Ask the registry whether a newer image was published, instead of reporting what was last seen.",
        ),
    ] = False,
):
    """
    Show a bench's URL, credentials, apps, deploy history and live service state

    Every secret on the card is printed in cleartext: the administrator password, the site database password, and the basic auth password while a surface is protected. The shared mariadb root credentials moved to fmx services info.
    """

    check_bench_migration_required(benchname)

    services_manager = ctx.obj["services"]
    verbose = ctx.obj["verbose"]

    output = get_global_output_handler()
    if json_result:
        output.set_json_results()
        _apply_fields(fields)
    bench = Bench.get_object(benchname, services_manager, output_handler=output)

    with spinner(output, "Getting bench info"):
        bench.info(check_registry=check_registry)
