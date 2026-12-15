import typer
from typer_examples import example

from frappe_manager.commands import check_bench_migration_required
from frappe_manager.commands.arguments import BenchNameArgument
from frappe_manager.output_manager import get_global_output_handler, spinner
from frappe_manager.site_manager.modules.bench_orchestrator import missing_web_containers
from frappe_manager.site_manager.site import Bench
from frappe_manager.utils.process_lock import bench_lock


@example(
    "Start a bench",
    "{benchname}",
    benchname="mybench",
)
@bench_lock(operation="start")
def start(
    ctx: typer.Context,
    benchname: BenchNameArgument = None,
):
    """
    Start what is stopped, from the files as they are, and nothing else.

    Every start refreshes the bench's own nginx config and its entry in the global proxy, so a bench that predates a change fmx makes there heals by being started. It does NOT rewrite the supervisord config, common_site_config.json or the workers compose file, and it never recreates a container whose compose file has drifted -- not even a stopped one, and not on an already-running bench: a mismatch is reported, naming the command that applies it. Those are 'fmx update' (config rewrites) and 'fmx restart --recreate' (replacing containers), both of which plan, confirm and drain.
    """

    output = get_global_output_handler()

    # Started before the migration gate and bench resolution, which take seconds on a loaded host
    # and until now printed nothing at all, which reads as a hang.
    with spinner(output, f"Starting {benchname}"):
        check_bench_migration_required(benchname)

        services_manager = ctx.obj["services"]

        bench = Bench.get_object(benchname, services_manager, output_handler=output)

        from frappe_manager.site_manager.modules.deploy_progress import unfinished_switch_warning

        warning = unfinished_switch_warning(bench.name, bench.bench_config.deployments)
        parked = warning is not None
        if warning:
            output.warning(warning)

        bench.start()

        # Mismatched containers are reported by the `@bench_lock` leftovers hook (same wording
        # every other bench-mutating command uses), checked before `bench.start()` even runs -- a
        # plain start never recreates a drifted container, so the answer cannot change here.
        missing_web = missing_web_containers(bench)
        if missing_web:
            output.warning(
                f"No web container under fmx's name for {benchname}; the site cannot be served. "
                f"Run fmx start {benchname} again (if that reports a container name conflict, something "
                f"is squatting on fm__{benchname}__nginx -- remove it first: docker rm -f fm__{benchname}__nginx)."
            )
            raise typer.Exit(1)

        # Parked: the maintenance page is deliberate and answers 503, not 200/404/401 -- skip the probe.
        if bench.bench_config.sites and not parked:
            try:
                bench.orchestrator.verify_site_serving()
            except Exception as e:
                output.display_error(f"Start completed but the site is not being served: {e}")
                raise typer.Exit(1) from e
            bench.orchestrator.confirm_proxy_serving()
