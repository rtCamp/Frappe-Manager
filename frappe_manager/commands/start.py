import typer
from typer_examples import example

from frappe_manager.commands import check_bench_migration_required
from frappe_manager.commands.arguments import BenchNameArgument
from frappe_manager.output_manager import get_global_output_handler, spinner
from frappe_manager.site_manager.modules.bench_orchestrator import missing_web_containers
from frappe_manager.site_manager.modules.leftovers import mismatched_containers
from frappe_manager.site_manager.site import Bench


@example(
    "Start a bench",
    "{benchname}",
    benchname="mybench",
)
def start(
    ctx: typer.Context,
    benchname: BenchNameArgument = None,
):
    """
    Start what is stopped, from the files as they are, and nothing else.

    Every start refreshes the bench's own nginx config and its entry in the global proxy, so a bench that predates a change fmx makes there heals by being started. It does NOT rewrite the supervisord config, common_site_config.json or the workers compose file, and it never recreates a container whose compose file has drifted -- not even a stopped one, and not on an already-running bench: a mismatch is reported, naming the command that applies it. Those are 'fmx update' (config rewrites) and 'fmx restart --recreate' (replacing containers), both of which plan, confirm and drain.
    """

    output = get_global_output_handler()

    check_bench_migration_required(benchname)

    services_manager = ctx.obj["services"]

    bench = Bench.get_object(benchname, services_manager, output_handler=output)

    from frappe_manager.site_manager.modules.deploy_progress import unfinished_switch_warning

    warning = unfinished_switch_warning(bench.name, bench.bench_config.deployments)
    parked = warning is not None
    if warning:
        output.warning(warning)

    with spinner(output, f"Starting {benchname}"):
        bench.start()

        mismatched = mismatched_containers(bench)
        if mismatched:
            worker_services = (
                set(bench.workers.compose_file_manager.get_services_list())
                if bench.workers.compose_file_manager.exists()
                else set()
            )
            scope = "worker " if worker_services and set(mismatched) <= worker_services else ""
            output.warning(
                f"{len(mismatched)} {scope}container(s) do not match their compose file.\n"
                f"  Run 'fmx restart {benchname} --recreate' to apply it; it waits for running jobs first."
            )

        missing_web = missing_web_containers(bench)
        if missing_web:
            output.warning(
                f"No web container under fmx's name for {benchname}; the site cannot be served. "
                f"Run fmx restart {benchname} --recreate."
            )
            raise typer.Exit(1)

        # Parked: the maintenance page is deliberate and answers 503, not 200/404/401 -- skip the probe.
        if bench.bench_config.sites and not parked:
            try:
                bench.orchestrator.verify_site_serving()
            except Exception as e:
                output.display_error(f"Start completed but the site is not being served: {e}")
                raise typer.Exit(1) from e
