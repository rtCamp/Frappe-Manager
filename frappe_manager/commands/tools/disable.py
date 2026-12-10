import typer
from typer_examples import example

from frappe_manager.commands import check_bench_migration_required
from frappe_manager.commands.arguments import BenchSiteAllArgument, JsonFieldsOption, JsonResultOption, _apply_fields
from frappe_manager.output_manager import get_global_output_handler, spinner
from frappe_manager.site_manager.site import Bench

from ._helpers import route_sites


@example(
    "Stop the admin tools containers for a bench",
    "{benchname}",
    benchname="mybench",
)
@example(
    "Read back which services the compose file actually defined, as data",
    "{benchname} --json",
    detail="The containers are stopped, not removed -- 'docker compose stop' leaves them; restart with a bare 'fmx tools enable BENCH'.",
    benchname="mybench",
)
@example(
    "Unroute one site, leaving the containers running for the rest",
    "{benchname}/site1.localhost",
    benchname="mybench",
)
@example(
    "Unroute every site the bench serves",
    "{benchname}/all",
    detail="The Adminer and Mailpit containers keep running; stop them with a bare 'fmx tools disable BENCH'.",
    benchname="mybench",
)
def disable(
    ctx: typer.Context,
    address: BenchSiteAllArgument = None,
    json_result: JsonResultOption = False,
    fields: JsonFieldsOption = None,
):
    """
    Stop the admin tools (Adminer at /adminer, Mailpit at /mailpit), or unroute a site from them.

    BENCH stops the one container pair the bench has. BENCH/SITE only drops the routes for that site's hostnames, leaving the tools running for the bench's other sites; BENCH/all drops every site's route without stopping the containers.
    """

    services_manager = ctx.obj["services"]
    output = get_global_output_handler()
    if json_result:
        output.set_json_results()
        _apply_fields(fields)
    check_bench_migration_required(address)

    # The site half of the address, put there by `bench_site_all_callback`.
    site = ctx.obj.get("site") if ctx.obj else None

    bench = Bench.get_object(address, services_manager, output_handler=output)

    if site:
        route_sites(bench, site, output, wanted=False)
        return

    if not bench.admin_tools.compose_file_manager.compose_path.exists() or not bench.bench_config.admin_tools:
        # Stop rather than raising: an already-disabled bench is not an error, it is this
        # command's own goal state already reached. Answers too: empty stdout on a --json run
        # cannot be told apart from a command that printed nothing.
        if output.wants_structured_data:
            output.print_data({"bench": bench.name, "disabled": []})
        return

    with spinner(output, "Disabling admin tools"):
        disabled_services = bench.admin_tools.compose_file_manager.get_services_list()
        bench.bench_config.admin_tools = False
        bench.admin_tools.disable()

    bench.save_bench_config()
    output.effect("Disabled Admin-tools")

    if output.wants_structured_data:
        # No `containers_removed`: `disable()` calls `compose stop`, never `compose down` --
        # the containers are left stopped, not gone, so a field claiming otherwise would resolve
        # the trial's "stopped or removed?" ambiguity the wrong way.
        output.print_data({"bench": bench.name, "disabled": disabled_services})
